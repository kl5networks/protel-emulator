"""Isolated real-ROM UART helper experiments; not a booted phone emulator.

The operator supplies DD8822. We enter its existing TX/RX helpers, provide
test scratch state and an explicit synthetic external NMI clock/status input,
then observe the result. No firmware instructions are patched. RX data is
presented at the helper's known sampling instruction: this proves digital
byte handling, not physical clock alignment or a complete firmware session.
"""

from .protel_observed import DD8822ObservedMachine
from .protel_hw import REG_PORT_C
from .protel_xnet_uart import RX_SAMPLE_PC


RETURN_PC = 0x7000
MAX_INSTRUCTIONS = 100000


class UARTProbeError(ValueError):
    pass


class DD8822UARTProbe:
    def __init__(self, rom, clock_cycles=300):
        self.rom = bytes(rom)
        if not DD8822ObservedMachine.supports(self.rom):
            raise UARTProbeError("UART probe requires the exact reference DD8822 image")
        self.clock_cycles = int(clock_cycles)
        if not 200 <= self.clock_cycles <= 10000:
            raise UARTProbeError("experimental clock period must be 200..10000 CPU cycles")

    def _machine(self, pc, value=0):
        machine = DD8822ObservedMachine(self.rom)
        # Experimental test state: enable modem NMI dispatch, suppress unrelated
        # housekeeping, and start UART state clean. These are NOT board defaults.
        for addr, val in ((0x23, 0), (0x24, 0xDF), (0x7A, 0x80),
                          (0x5A, 0x80), (0xC2, 0), (0xC3, 0)):
            machine.memory[addr] = val
        cpu = machine.cpu
        cpu.pc, cpu.a, cpu.sp = pc, int(value) & 0xFF, 0xFD
        cpu.p |= cpu.INTERRUPT
        machine.memory[0x1FE] = (RETURN_PC - 1) & 0xFF
        machine.memory[0x1FF] = (RETURN_PC - 1) >> 8
        machine.enable_external_clock(self.clock_cycles)
        return machine

    def _run(self, machine, receive=None):
        samples = 0
        bits = None if receive is None else [(int(receive) >> i) & 1 for i in range(8)]
        budget = max(MAX_INSTRUCTIONS, self.clock_cycles * 20)
        for _ in range(budget):
            cpu = machine.cpu
            if cpu.pc == RETURN_PC:
                return {"instructions": machine.instructions,
                        "nmis": machine.external_clock.delivered,
                        "rx_samples": samples, "value": cpu.a, "carry": bool(cpu.p & 1)}
            if bits is not None:
                if cpu.pc == RX_SAMPLE_PC:
                    if not bits:
                        raise UARTProbeError("RX helper requested more than eight data samples")
                    bit = bits.pop(0)
                    samples += 1
                    machine.memory.ctu.drive_port(REG_PORT_C, bit, 1, source="uart-helper-probe")
                elif samples == 0:
                    machine.memory.ctu.drive_port(REG_PORT_C, 0, 1, source="uart-helper-start")
            machine.step(1)
        raise UARTProbeError("UART helper did not return within the instruction budget")

    @staticmethod
    def _tx_bytes(machine):
        observer = machine.xnet_uart_observer
        if observer.framing_errors or observer.pending or observer.incomplete_frames:
            raise UARTProbeError("firmware emitted an incomplete or invalid UART frame")
        return bytes(row["value"] for row in observer.frames if row["valid"])

    def transmit(self, data):
        out = bytearray()
        for byte in bytes(data):
            machine = self._machine(0xB5A2, byte)
            self._run(machine)
            encoded = self._tx_bytes(machine)
            if len(encoded) != 1:
                raise UARTProbeError("TX helper must emit exactly one frame per byte")
            out.extend(encoded)
        return bytes(out)

    def receive(self, data):
        out = bytearray()
        for byte in bytes(data):
            machine = self._machine(0xB561)
            result = self._run(machine, receive=byte)
            if result["carry"] or result["rx_samples"] != 8:
                raise UARTProbeError("RX helper did not complete a byte")
            out.append(result["value"])
        return bytes(out)

    def acknowledgement(self):
        """Run the real packet table/checksum builder, not a Python ACK builder."""
        machine = self._machine(0xB162)
        table = machine.image.high_rom[0x322A:0x3254]
        index = table.find(b"\x02G\x00")
        if index < 0:
            raise UARTProbeError("reference ACK entry is absent")
        machine.memory[0x4B] = index
        machine.cpu.stPush(0)  # the builder's entry consumes its caller's saved Y
        result = self._run(machine)
        return self._tx_bytes(machine), result

    def description(self):
        return {
            "scope": "isolated firmware UART helpers with synthetic clock and scratch state",
            "firmware_command_handlers": "not executed; use the measured BoardSimulator separately",
            "full_firmware_call": False,
            "physical_wiring_verified": False,
            "clock_cycles": self.clock_cycles,
            "rx_timing": "data driven at $B6AC sampling boundary; analog timing not tested",
        }
