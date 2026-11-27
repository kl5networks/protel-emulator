"""Stateful execution of actual DD8822 XNet handlers in an isolated lab.

Entry and configuration are synthetic, explicit test state. The ROM emits
its call-in, authenticates Q, parses subsequent commands, mutates SRAM and
builds replies. No BoardSimulator handles commands, no ROM instructions are
patched, and no PC/scratch repair occurs between packets. UART bits are still
driven at the known sample boundary; normal boot, modem/audio and physical
clock alignment are not established by this probe.
"""

from collections import deque

from kl5core import xnetproto as xp
from .protel_hw import REG_PORT_C
from .protel_observed import DD8822ObservedMachine
from .protel_xnet_uart import RX_SAMPLE_PC


class CommandProbeError(ValueError):
    pass


class DD8822CommandProbe:
    READY_PC = 0xAA97
    EXIT_PC = 0x86DA

    def __init__(self, rom, code="9002", ani="5555555555", clock_cycles=300,
                 instruction_budget=1000000):
        rom = bytes(rom)
        if not DD8822ObservedMachine.supports(rom):
            raise CommandProbeError("command probe requires the exact reference DD8822 image")
        if type(clock_cycles) is not int or not 200 <= clock_cycles <= 10000:
            raise CommandProbeError("clock period must be 200..10000 CPU cycles")
        if type(instruction_budget) is not int or not 1000 <= instruction_budget <= 5000000:
            raise CommandProbeError("instruction budget must be 1000..5000000 per command")
        if not isinstance(code, str) or len(code) != 4 or any(c not in "0123456789" for c in code):
            raise CommandProbeError("test security code must contain four decimal digits")
        if not isinstance(ani, str) or len(ani) != 10 or any(c not in "0123456789" for c in ani):
            raise CommandProbeError("test ANI must contain ten decimal digits")
        self.machine = DD8822ObservedMachine(rom)
        self.machine.enable_bank_map()
        mem = self.machine.memory
        # Explicit synthetic call context, not a recovered normal-boot state.
        for addr, value in ((0x22, 6), (0x45, 6), (0x23, 0), (0x24, 0xDF),
                            (0x7A, 0x80), (0x5A, 0x80), (0xC2, 0), (0xC3, 0),
                            (0x038D, 0), (0x0200, 4)):
            mem[addr] = value
        number = "0" + ani.replace("0", "a") + "0"
        for i, value in enumerate(bytes.fromhex(number)):
            mem[0x105A + i] = value
        security = bytes.fromhex(code)
        mem[0x1958], mem[0x1959] = security
        mem[0x195A] = (0x55 + sum(security)) & 0xFF
        self.machine.enable_external_clock(clock_cycles)
        cpu = self.machine.cpu
        cpu.pc, cpu.a, cpu.x, cpu.y, cpu.sp = 0xAB0F, 0, 3, 0, 0xFF
        cpu.p = (cpu.p | cpu.INTERRUPT) & ~cpu.DECIMAL
        self._drive(1, "idle")
        self.instruction_budget = instruction_budget
        self.state = "new"
        self.executions = []

    def _drive(self, level, phase):
        self.machine.memory.ctu.drive_port(
            REG_PORT_C, level, 1, source="isolated-command-" + phase)

    def _execute(self, data):
        m = self.machine
        queue = deque(data)
        current, samples = None, 0
        output = bytearray()
        start = m.instructions
        nmis = m.external_clock.delivered
        received = 0
        try:
            for _ in range(self.instruction_budget):
                pc = m.cpu.pc
                if m.instructions > start and pc in (self.READY_PC, self.EXIT_PC):
                    if queue or (current is not None and samples != 8):
                        raise CommandProbeError("ROM left dispatch before consuming the input")
                    if m.xnet_uart_observer.pending:
                        raise CommandProbeError("ROM left an incomplete UART frame")
                    self.state = "ready" if pc == self.READY_PC else "ended"
                    self.executions.append({
                        "instructions": m.instructions - start,
                        "nmis": m.external_clock.delivered - nmis,
                        "rx_bytes": received, "tx_bytes": len(output),
                        "pc": "%04X" % pc, "state": self.state,
                    })
                    return bytes(output)
                # All receive entries converge here, including $B559's
                # short-timeout drain after a rejected header. Supplying bits
                # only at $B561 would incorrectly strand those discarded bytes.
                if pc == 0xB565 and queue:
                    current, samples = queue.popleft(), 0
                    received += 1
                    self._drive(0, "start")
                if pc == RX_SAMPLE_PC:
                    if current is None or samples >= 8:
                        raise CommandProbeError("unexpected RX sample without queued data")
                    self._drive((current >> samples) & 1, "data")
                    samples += 1
                before = m.xnet_uart_observer.total_frames
                reason = m.step(1)
                if reason != "step limit":
                    raise CommandProbeError("command execution interrupted: " + reason)
                if m.xnet_uart_observer.total_frames != before:
                    row = m.xnet_uart_observer.frames[-1]
                    if not row["valid"]:
                        raise CommandProbeError("ROM emitted an invalid UART frame")
                    output.append(row["value"])
                if pc == RX_SAMPLE_PC and samples == 8:
                    self._drive(1, "stop")
            raise CommandProbeError("ROM command exceeded instruction budget at $%04X" % m.cpu.pc)
        except Exception:
            self.state = "failed"
            self._drive(1, "idle")
            raise

    def start(self):
        if self.state != "new":
            raise CommandProbeError("call-in may be started once per probe")
        out = self._execute(b"")
        packets, skipped, leftover = xp.decode(out)
        if skipped or leftover or len(packets) != 1 or packets[0].type != "!":
            self.state = "failed"
            raise CommandProbeError("ROM did not emit one valid call-in packet")
        return out

    def feed(self, data):
        if self.state != "ready":
            raise CommandProbeError("start a fresh probe before sending commands")
        data = bytes(data)
        # One complete wire frame per call; checksum failures may deliberately
        # be supplied for ROM rejection tests. Fragment/socket buffering belongs
        # to the caller and never changes the firmware's parser semantics.
        if not 4 <= len(data) <= 257 or data[0] != xp.SYNC or data[1] + 2 != len(data):
            raise CommandProbeError("feed requires one complete XNet wire frame")
        return self._execute(data)

    def sram_bytes(self, address, length, bank=0):
        """Diagnostic chip read, without altering the running selector/state."""
        if (type(bank) is not int or not 0 <= bank <= 3 or type(address) is not int
                or type(length) is not int or length < 0 or address < 0x200
                or address >= 0x8000 or address + length > 0x8000):
            raise CommandProbeError("diagnostic SRAM read must stay in one low bank window")
        start = bank * 0x8000 + address
        return bytes(self.machine.memory.devices.sram.data[start:start + length])

    def description(self):
        return {"scope": "isolated ROM call context with stateful actual command handlers",
                "state": self.state, "firmware_command_handlers": True,
                "normal_boot_program_entry": False, "full_firmware_call": False,
                "physical_wiring_verified": False, "modem_audio_tested": False,
                "clock_cycles": self.machine.external_clock.period_cycles,
                "rx_timing": "data driven at $B6AC sampling boundary",
                "initialization": "synthetic serial context, ANI and security record; Q authentication runs in ROM",
                "executions": self.executions[-32:]}
