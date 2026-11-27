"""Private-ROM UPMS1200 controller laboratory, separate from the phone model.

This is a bounded CPU/control-bus probe, not an analog modem. The CTU map,
flat external RAM and reset dispatch are explicit firmware-based hypotheses.
No carrier, Hayes response or demodulated byte is manufactured here.
"""

from __future__ import annotations

from collections import Counter, deque
import hashlib

from .protel_receive import G65SC151ReceiveGPIO
from .protel_hw import (
    G65SC151RAM, G65SC151_VECTORS, REG_PORT_B, REG_CONTROL, CTRL_PHI2_LOW_POWER, CTRL_NMI,
)
from .upms1200_timing import CLOCK_PROFILES, UPMSCTUClock
from .upms1200_calls import UPMSPortObserver

ROM_BASE = 0x8000
ROM_SIZE = 0x8000
KNOWN_IMAGES = {
    "95493c9823bf91631963eede682d426e21b966369413f4fd61868f55bd2748db": "3.7",
    "9aab16b28cddbb7dec47c625dc51128b681cc27abfd8e4b75f59573b8b61d738": "4.1",
}
CONTROL_WRITE_ENTRY = 0xEBA6
MAX_STEPS = 1_000_000


class UPMS1200Error(ValueError):
    pass


class UPMS1200Image:
    def __init__(self, raw):
        self.raw = bytes(raw)
        if len(self.raw) != ROM_SIZE:
            raise UPMS1200Error("UPMS1200 probe requires a 32768-byte raw EPROM image")
        self.sha256 = hashlib.sha256(self.raw).hexdigest()
        self.revision = KNOWN_IMAGES.get(self.sha256)

    def byte(self, address):
        if not ROM_BASE <= address < 0x10000:
            raise UPMS1200Error("address is outside the assumed upper ROM window")
        return self.raw[address - ROM_BASE]

    def word(self, address):
        return self.byte(address) | self.byte(address + 1) << 8

    def report(self):
        vectors = {name: "%04X" % self.word(address)
                   for name, address in G65SC151_VECTORS.items()}
        # Generic 6502 vector names are intentionally absent: $FFFC points
        # to a RAM-dispatched handler here, not the actual reset prologue.
        return {
            "sha256": self.sha256, "revision": self.revision,
            "known_image": self.revision is not None, "size": len(self.raw),
            "assumed_rom_window": [ROM_BASE, 0x10000],
            "blank_prefix_bytes": next((i for i, v in enumerate(self.raw)
                                        if v != 0xFF), ROM_SIZE),
            "external_ctu_vectors": vectors,
            "reset_vector_slot": "FFEE",
            "controller_identity_present": b"PROTEL 1200 BAUD MODEM" in self.raw,
            "upms_name_present": b"PROTEL-UPMS1200" in self.raw,
            "capabilities": {
                "cpu_probe": self.revision is not None,
                "normal_hayes_session_verified": False,
                "analog_modem_implemented": False,
                "proprietary_1200_modulation_verified": False,
            },
        }


class UPMSControlObserver:
    """Passively decode the PB edge pattern emitted by the ROM's $EBA6.

    PB7=data, PB4=clock (falling sample), PB6=write strobe (rising
    commit), PB0..2=address. Similarity to a 73K interface does not identify
    a chip or establish its register semantics. Read samples are passively
    observed; no chip response is supplied by this observer.
    """

    def __init__(self):
        self.bits = []
        self.transactions = deque(maxlen=128)
        self.total = 0
        self.incomplete = 0
        self.read_strobes = 0
        self.read_bits = []
        self.read_address = None
        self.reads = deque(maxlen=128)
        self.read_total = 0
        self.read_values = Counter()
        self.incomplete_reads = 0

    def write(self, old, new, pc=None, cpu_cycle=None):
        if old & 0x20 and not new & 0x20:
            self.read_strobes += 1
            self.bits.clear()
            self.read_bits.clear()
            self.read_address = new & 7
        if not old & 0x20 and new & 0x20 and self.read_address is not None:
            if len(self.read_bits) == 8:
                self.read_total += 1
                value = sum(bit << i for i, bit in enumerate(self.read_bits))
                self.read_values[self.read_address, value] += 1
                self.reads.append({"address": self.read_address,
                                   "value": value,
                                   "commit_pc": "%04X" % pc if pc is not None else None,
                                   "cpu_cycle": cpu_cycle})
            else:
                self.incomplete_reads += 1
            self.read_address = None
        # Do not interpret read clocks as writes. A write helper releases RD.
        if new & 0x20 and old & 0x10 and not new & 0x10:
            if len(self.bits) >= 8:
                self.incomplete += 1
                self.bits.clear()
            self.bits.append(int(bool(new & 0x80)))
        if not old & 0x40 and new & 0x40:
            if len(self.bits) == 8:
                self.total += 1
                self.transactions.append({
                    "address": new & 7,
                    "value": sum(bit << i for i, bit in enumerate(self.bits)),
                    "commit_pc": "%04X" % pc if pc is not None else None,
                    "cpu_cycle": cpu_cycle,
                })
            else:
                self.incomplete += 1
            self.bits.clear()

    def read(self, pins):
        if self.read_address is not None and not pins & 0x20 and len(self.read_bits) < 9:
            self.read_bits.append(int(bool(pins & 0x80)))

    def report(self):
        return {
            "mapping_status": "ROM-edge-inferred; chip identity unverified",
            "writes": self.total, "incomplete_writes": self.incomplete,
            "read_strobes": self.read_strobes,
            "reads": self.read_total, "incomplete_reads": self.incomplete_reads,
            "reads_outside_history": self.read_total - len(self.reads),
            "writes_outside_history": self.total - len(self.transactions),
            "recent_reads": list(self.reads),
            "sampled_read_values": [{"address": a, "value": v, "count": n}
                                    for (a, v), n in sorted(self.read_values.items())],
            "recent_writes": list(self.transactions),
            "register_semantics": "unknown", "analog_path": "unimplemented",
        }


class UPMS1200Bus:
    """CTU-priority bus with immutable upper ROM and independent low RAM.

    Flat external RAM is a diagnostic fixture; real capacity/aliases and
    internal boot ROM are unknown. Optional timing attaches independently;
    board wiring and external-chip register meanings remain unverified.
    """

    def __init__(self, image):
        self.image = image
        self.trace = deque(maxlen=256)
        self.ram = bytearray(ROM_BASE)
        self.internal = G65SC151RAM(self.trace)
        self.ctu = G65SC151ReceiveGPIO(self.trace)
        self.control = UPMSControlObserver()
        self.pc = None
        self.cpu_cycle = 0
        self.clock = None
        self.host_serial = None
        self.call_pins = None
        self.control_inputs = None
        self.ports = UPMSPortObserver()
        self.io_events = deque(maxlen=128)
        self.io_reads = Counter()
        self.io_writes = Counter()
        self.rom_writes = 0
        self.receive_trace = None

    def __getitem__(self, address):
        address &= 0xFFFF
        if self.ctu.contains(address):
            self.io_reads[address] += 1
            value = self.ctu.read(address)
            if address == REG_CONTROL and self.host_serial:
                value = (value & ~CTRL_NMI) | (CTRL_NMI if not self.host_serial.nmi_level else 0)
            if address == REG_PORT_B:
                self.control.read(value)
            if self.clock:
                self.clock.on_read(address)
            self._observe_io("read", address, value)
            if self.receive_trace:
                self.receive_trace.io_read(address, value)
            self.ports.read(address, value, self.pc, self.cpu_cycle)
            return value
        if self.internal.contains(address):
            return self.internal.read(address)
        if address >= ROM_BASE:
            return self.image.byte(address)
        return self.ram[address]

    def __setitem__(self, address, value):
        address &= 0xFFFF
        value &= 0xFF
        if self.ctu.contains(address):
            self.io_writes[address] += 1
            old = self.ctu.control if address == REG_CONTROL else self.ctu.port_latch.get(address)
            self.ctu.write(address, value)
            if self.clock:
                self.clock.on_write(address, old, value)
            self._observe_io("write", address, value)
            if self.receive_trace:
                self.receive_trace.io_write(address, value)
            if old is not None:
                new = self.ctu.control if address == REG_CONTROL else self.ctu.port_latch[address]
                pins = new if address == REG_CONTROL else self.ctu._pins(address)
                self.ports.write(address, old, new, pins, self.pc, self.cpu_cycle)
            if address == REG_PORT_B:
                self.control.write(old, self.ctu.port_latch[address], self.pc, self.cpu_cycle)
                if self.control_inputs:
                    self.control_inputs.on_port_write(old, self.ctu.port_latch[address])
            if self.host_serial:
                self.host_serial.on_port_write(address)
        elif self.internal.contains(address):
            self.internal.write(address, value)
        elif address >= ROM_BASE:
            self.rom_writes += 1
        else:
            self.ram[address] = value
            if self.receive_trace:
                self.receive_trace.ram_write(address, value)
                self.receive_trace.accepted_byte(address, value)

    def _observe_io(self, kind, address, value):
        # Only CTU register events are exposed; internal/external RAM traces
        # may contain private data and are never included in the report.
        self.io_events.append({"kind": kind, "address": "%04X" % address,
                               "value": value, "cpu_cycle": self.cpu_cycle,
                               "pc": "%04X" % self.pc if self.pc is not None else None})


class UPMS1200Machine:
    def __init__(self, raw, *, timed=False, rxc_half_period=None, clock_profile="legacy",
                 receive_count_multiplier=1):
        if type(timed) is not bool:
            raise UPMS1200Error("timed must be a boolean")
        if clock_profile not in CLOCK_PROFILES or not timed and clock_profile != "legacy":
            raise UPMS1200Error("clock profile needs a recognized timed profile")
        if (type(receive_count_multiplier) is not int or receive_count_multiplier not in (1, 2)
                or not timed and receive_count_multiplier != 1):
            raise UPMS1200Error("receive counter multiplier must be 1 or 2; 2 requires timed execution")
        if rxc_half_period is not None:
            if (not timed or type(rxc_half_period) is not int
                    or not 16 <= rxc_half_period <= MAX_STEPS):
                raise UPMS1200Error("RXC half period requires timing and 16..1000000 CPU cycles")
        self.image = UPMS1200Image(raw)
        if self.image.revision is None:
            raise UPMS1200Error("execution requires an exact known UPMS1200 image SHA-256")
        try:
            from py65.devices.mpu65c02 import MPU
        except ImportError as exc:
            raise UPMS1200Error("install py65 to execute the controller probe") from exc
        self.bus = UPMS1200Bus(self.image)
        self.cpu = MPU(memory=self.bus, pc=self.image.word(0xFFEE))
        self.clock = UPMSCTUClock(self.bus, clock_profile, receive_count_multiplier) if timed else None
        self.bus.clock = self.clock
        self.nmi_pending = False
        self.rxc_half_period = rxc_half_period
        self.next_rxc_cycle = rxc_half_period
        self.rxc_level = 0
        self.rxc_edges = 0
        self.rxc_stimulus = None
        self.rel_peer = None
        self.reset_pc = self.cpu.pc
        self.instructions = 0
        self.hotspots = Counter()
        self.stop_reason = "not-run"

    def _advance(self, cycles):
        if not self.clock:
            self.bus.cpu_cycle = self.cpu.processorCycles
            return
        end = self.clock.cycles + cycles
        # Place external edges at exact integer CPU-cycle deadlines. CPU IRQ
        # delivery still happens only at instruction boundaries. IRQ entry
        # consumes seven cycles and also traverses this same scheduler.
        while True:
            deadlines = [c for c in (self.next_rxc_cycle,
                         self.bus.host_serial.next_cycle if self.bus.host_serial else None,
                         self.bus.call_pins.next_cycle if self.bus.call_pins else None,
                         self.bus.control_inputs.next_cycle if self.bus.control_inputs else None,
                         self.rxc_stimulus.next_cycle if self.rxc_stimulus else None)
                         if c is not None]
            if not deadlines or min(deadlines) > end:
                break
            deadline = min(deadlines)
            self.clock.advance(deadline - self.clock.cycles)
            if deadline == self.next_rxc_cycle:
                self.rxc_level ^= 1
                self.clock.feed_rxc(self.rxc_level, source="synthetic-cycle-train")
                self.rxc_edges += 1
                self.next_rxc_cycle += self.rxc_half_period
            if self.rxc_stimulus and self.rxc_stimulus.next_cycle == deadline:
                self.rxc_stimulus.process(deadline)
            if self.bus.host_serial and self.bus.host_serial.next_cycle == deadline:
                self.bus.host_serial.process(deadline)
            if self.bus.call_pins and self.bus.call_pins.next_cycle == deadline:
                self.bus.call_pins.process(deadline)
            if self.bus.control_inputs and self.bus.control_inputs.next_cycle == deadline:
                self.bus.control_inputs.process(deadline)
        self.clock.advance(end - self.clock.cycles)

    def attach_host_serial(self, bit_cycles=746, **framing):
        """Opt-in pin/NMI fixture; never initialize RAM or a parser PC."""
        if not self.clock or self.bus.host_serial:
            raise UPMS1200Error("host serial needs timed execution and may attach only once")
        from .upms1200_serial import UPMSHostSerial
        try:
            self.bus.host_serial = UPMSHostSerial(self, bit_cycles, **framing)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        return self.bus.host_serial

    def attach_rxc_edges(self, cycles):
        """Schedule explicit finite edges, exclusive with the periodic fixture."""
        if not self.clock or self.rxc_half_period is not None or self.rxc_stimulus:
            raise UPMS1200Error("RXC edges need timed execution without an existing RXC source")
        from .upms1200_rxc_stimulus import UPMSRXCEdges
        try:
            self.rxc_stimulus = UPMSRXCEdges(self, cycles)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        return self.rxc_stimulus

    def attach_receive_trace(self):
        """Observe receive execution without supplying bits or firmware state."""
        if not self.clock or self.bus.receive_trace:
            raise UPMS1200Error("receive trace needs timed execution and may attach only once")
        from .upms1200_receive_trace import UPMSReceiveTrace
        self.bus.receive_trace = UPMSReceiveTrace(self)
        return self.bus.receive_trace

    def attach_column_pcm(self, start_cycle, end_cycle, **options):
        """Capture a bounded future ideal column PCM window without changing CTU state."""
        if (not self.clock or not self.clock.column_tone or self.clock.column_pcm
                or type(start_cycle) is not int or start_cycle < self.cpu.processorCycles):
            raise UPMS1200Error("column PCM needs a future window, a datasheet clock and no existing capture")
        from .upms1200_pcm import UPMSColumnPCM
        try:
            capture = UPMSColumnPCM(start_cycle, end_cycle, **options)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        self.clock.column_pcm = capture
        return capture

    def attach_pcm_rxc(self, pcm, **options):
        """Supply buffered PCM crossing estimates, exclusive with other RXC sources."""
        if not self.clock or self.rxc_half_period is not None or self.rxc_stimulus:
            raise UPMS1200Error("PCM RXC needs timed execution without another RXC source")
        from .upms1200_pcm import UPMSPCMRXC
        try:
            source = UPMSPCMRXC(self, pcm, **options)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        self.rxc_stimulus = source
        return source

    def attach_column_pcm_stream(self, start_cycle, end_cycle, **options):
        """Sample actual column state into a bounded drainable queue."""
        if (not self.clock or not self.clock.column_tone or self.clock.column_pcm
                or type(start_cycle) is not int or start_cycle < self.cpu.processorCycles):
            raise UPMS1200Error("column PCM stream needs a future window, a datasheet clock and no existing capture")
        from .upms1200_pcm_stream import UPMSColumnPCMStream
        try:
            capture = UPMSColumnPCMStream(start_cycle, end_cycle, **options)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        self.clock.column_pcm = capture
        return capture

    def attach_pcm_stream(self, **options):
        """Attach incremental causal PCM, exclusive with other RXC sources."""
        if not self.clock or self.rxc_half_period is not None or self.rxc_stimulus:
            raise UPMS1200Error("stream PCM needs timed execution without another RXC source")
        from .upms1200_pcm_stream import UPMSStreamingPCMRXC
        try:
            source = UPMSStreamingPCMRXC(self, **options)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        self.rxc_stimulus = source
        return source

    def attach_rel_peer(self, frames, **options):
        """Bounded external pin/edge peer; firmware buffers remain untouched."""
        if (not self.clock or self.rxc_half_period is not None or self.rxc_stimulus
                or not self.bus.host_serial or not self.bus.receive_trace
                or self.image.revision not in ('3.7', '4.1')):
            raise UPMS1200Error("REL peer needs an exact timed image, host serial and receive trace, without another RXC source")
        from .upms1200_rel_peer import UPMSRELPeer
        peer = UPMSRELPeer(self, frames, **options)
        self.rxc_stimulus = self.rel_peer = peer
        return peer

    def feed_rxc(self, level):
        if not self.clock or self.rxc_half_period is not None or self.rxc_stimulus:
            raise UPMS1200Error("manual RXC needs timed execution without an automatic train")
        if type(level) is not int or level not in (0, 1):
            raise UPMS1200Error("RXC level must be 0 or 1")
        return self.clock.feed_rxc(level)

    def attach_call_pins(self):
        if not self.clock or self.bus.call_pins:
            raise UPMS1200Error("call pins need timed execution and may attach only once")
        from .upms1200_calls import UPMSCallPins
        self.bus.call_pins = UPMSCallPins(self)
        return self.bus.call_pins

    def attach_control_inputs(self, values):
        if not self.clock or self.bus.control_inputs:
            raise UPMS1200Error("control inputs need timed execution and may attach only once")
        if not self.bus.ctu.port_latch[REG_PORT_B] & 0x20:
            raise UPMS1200Error("attach control inputs only while the read strobe is released")
        from .upms1200_control import UPMSControlInputs
        try:
            self.bus.control_inputs = UPMSControlInputs(self, values)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        return self.bus.control_inputs

    def _service_interrupts(self):
        if not self.clock or self.bus.ctu.control & CTRL_PHI2_LOW_POWER:
            return False
        source = "nmi" if self.nmi_pending else None
        if source is None and not self.cpu.p & self.cpu.INTERRUPT:
            source = "row_receive" if self.clock.row_pending else (
                "timer" if self.clock.timer_pending else None)
        if source is None:
            return False
        c = self.cpu
        c.stPushWord(c.pc)
        c.stPush((c.p & ~c.BREAK) | c.UNUSED)
        c.p = (c.p | c.INTERRUPT) & ~c.DECIMAL
        c.pc = self.image.word(G65SC151_VECTORS[source])
        c.processorCycles += 7
        # Clear the consumed row request before advancing entry time so a new
        # RXC edge during entry remains pending. Timer stays latched until read.
        if source == "row_receive":
            self.clock.row_pending = False
        if source == "nmi":
            self.nmi_pending = False
        self.clock.delivered[source] += 1
        self.clock.event("interrupt", source=source, target="%04X" % c.pc,
                         vector="%04X" % G65SC151_VECTORS[source])
        self._advance(7)
        return True

    def run(self, steps=100_000, *, stop_pc=None, stop_cycle=None):
        if type(steps) is not int or not 1 <= steps <= MAX_STEPS:
            raise UPMS1200Error("steps must be an integer from 1 to 1000000")
        if stop_cycle is not None and (type(stop_cycle) is not int or not
                self.cpu.processorCycles < stop_cycle <= self.cpu.processorCycles + 10_000_000):
            raise UPMS1200Error("stop cycle must be a future CPU cycle within 10000000 cycles")
        self.stop_reason = "instruction-budget"
        for _ in range(steps):
            if stop_cycle is not None and self.cpu.processorCycles >= stop_cycle:
                self.stop_reason = "cycle-deadline"
                break
            if self.clock and self.bus.ctu.control & CTRL_PHI2_LOW_POWER:
                self.stop_reason = "unimplemented-low-power-clock"
                break
            pc = self.cpu.pc
            if pc == stop_pc:
                self.stop_reason = "helper-return"
                break
            # Low-RAM execution may be real downloaded code, but this initial
            # probe deliberately stops until that map is established.
            if pc < ROM_BASE:
                self.stop_reason = "unmodeled-low-memory-execution"
                break
            opcode = self.image.byte(pc)
            if opcode in (0x00, 0xFF, 0xCB, 0xDB):
                self.stop_reason = "brk-blank-or-wait"
                break
            self.bus.pc = pc
            self.bus.cpu_cycle = self.cpu.processorCycles
            if pc == 0xE07C and self.bus.host_serial:
                self.bus.host_serial.observe_firmware_byte()
            if self.bus.receive_trace:
                self.bus.receive_trace.instruction(pc, opcode)
            if self.rel_peer:
                self.rel_peer.instruction(pc)
            self.hotspots[pc] += 1
            before = self.cpu.processorCycles
            self.cpu.step()
            self.instructions += 1
            self._advance(self.cpu.processorCycles - before)
            self._service_interrupts()
        # A helper can return on the last allowed instruction.
        if (self.stop_reason == "instruction-budget" and stop_cycle is not None
                and self.cpu.processorCycles >= stop_cycle):
            self.stop_reason = "cycle-deadline"
        if self.cpu.pc == stop_pc:
            self.stop_reason = "helper-return"
        return self.stop_reason

    def report(self):
        return {
            "image": self.image.report(),
            "scope": "experimental CTU controller and modem-control bench",
            "assumptions": {
                "cpu": "65C02 / G65SC151; one UPP4.1 board photo supports identity, straps unverified",
                "external_ram": "flat independent $0000-$7FFF diagnostic fixture",
                "internal_boot_rom": "not emulated; enter external $FFEE directly",
                "timer_and_irq_delivery": self.clock.profile if self.clock else "frozen",
                "receive_counter": {"count_multiplier": self.clock.receive_count_multiplier,
                                    "physical_clock_verified": False} if self.clock else "frozen",
                "inputs": "explicit external read-byte fixture; chip/status meaning unverified" if self.bus.control_inputs else
                          "explicit timed GPIO perturbations; pin roles unverified" if self.bus.call_pins else
                          "firmware-inferred host serial fixture; other GPIO released" if self.bus.host_serial else
                          "released GPIO; optional synthetic RXC, no ring/carrier/line binding",
                "io_timestamp_resolution": "instruction start; RXC at integer CPU-cycle deadlines",
            },
            "reset_pc": "%04X" % self.reset_pc,
            "final_pc": "%04X" % self.cpu.pc,
            "instructions": self.instructions, "cpu_cycles": self.cpu.processorCycles,
            "executed_pc_count": len(self.hotspots),
            "stop_reason": self.stop_reason,
            "hotspots": [{"pc": "%04X" % pc, "executions": count}
                         for pc, count in self.hotspots.most_common(12)],
            "io_reads": {"%04X" % a: n for a, n in sorted(self.bus.io_reads.items())},
            "io_writes": {"%04X" % a: n for a, n in sorted(self.bus.io_writes.items())},
            "ignored_rom_writes": self.bus.rom_writes,
            "control_bus": self.bus.control.report(),
            "ctu": self.bus.ctu.snapshot(),
            "timing": self.clock.snapshot() if self.clock else {"enabled": False},
            "rxc_experiment": {"half_period_cpu_cycles": self.rxc_half_period,
                               "scheduled_edges": self.rxc_edges,
                               "physical_wiring_verified": False},
            "rxc_edge_stimulus": self.rxc_stimulus.report() if self.rxc_stimulus else {"enabled": False},
            "recent_io": list(self.bus.io_events),
            "receive_trace": self.bus.receive_trace.report() if self.bus.receive_trace else {"enabled": False},
            "host_serial": self.bus.host_serial.report() if self.bus.host_serial else {"enabled": False},
            "port_observations": self.bus.ports.report(),
            "call_pin_experiment": self.bus.call_pins.report() if self.bus.call_pins else {"enabled": False},
            "control_input_experiment": self.bus.control_inputs.report() if self.bus.control_inputs else {"enabled": False},
        }


def probe_timing_matrix(raw, steps=100_000, rxc_half_periods=()):
    """Fresh-reset frozen/timed/edge comparisons, bounded and metadata-only.

    No helper entry, initialized dispatch, RAM patch, carrier or Hayes result
    is supplied. Edge trains are electrical experiments, not decoded audio.
    """
    periods = tuple(rxc_half_periods)
    if (type(steps) is not int or not 1 <= steps <= MAX_STEPS
            or len(periods) > 8
            or any(type(p) is not int or not 16 <= p <= MAX_STEPS for p in periods)
            or len(set(periods)) != len(periods)):
        raise UPMS1200Error("matrix needs 1..1000000 steps and up to eight unique RXC half periods of 16..1000000")
    cases = [("frozen", False, None), ("timed", True, None)]
    cases += [("timed-rxc-%d" % p, True, p) for p in periods]
    reports = []
    for name, timed, period in cases:
        machine = UPMS1200Machine(raw, timed=timed, rxc_half_period=period)
        machine.run(steps)
        report = machine.report()
        baseline = reports[0] if reports else report
        report["comparison_with_frozen"] = {
            "final_pc_changed": report["final_pc"] != baseline["final_pc"],
            "executed_pc_count_delta": report["executed_pc_count"] - baseline["executed_pc_count"],
            "control_read_count_delta": report["control_bus"]["reads"] - baseline["control_bus"]["reads"],
            "control_write_count_delta": report["control_bus"]["writes"] - baseline["control_bus"]["writes"],
            "additional_io_read_addresses": sorted(set(report["io_reads"]) - set(baseline["io_reads"])),
        }
        reports.append({"case": name, **report})
    return {"scope": "fresh-reset electrical timing experiment; no modem connection proved",
            "steps_per_case": steps, "cases": reports}


def probe_control_writer(raw, values=range(256), addresses=range(8)):
    """Run the real ROM helper with a synthetic caller, never a ROM patch.

    Each case uses a fresh machine, A=value, Y=address, and an RTS sentinel.
    This proves helper transfer order only, not normal-boot AT dispatch.
    """
    image = UPMS1200Image(raw)
    if image.revision is None:
        raise UPMS1200Error("helper probe requires an exact known image SHA-256")
    values, addresses = tuple(values), tuple(addresses)
    if not values or not addresses or any(type(v) is not int or not 0 <= v <= 255 for v in values):
        raise UPMS1200Error("values must be nonempty bytes")
    if any(type(a) is not int or not 0 <= a <= 7 for a in addresses):
        raise UPMS1200Error("addresses must be nonempty integers from 0 to 7")
    if len(values) * len(addresses) > 2048:
        raise UPMS1200Error("helper sweep is limited to 2048 cases")
    passed = 0
    for address in addresses:
        for value in values:
            machine = UPMS1200Machine(raw)
            machine.cpu.pc = CONTROL_WRITE_ENTRY
            machine.cpu.a, machine.cpu.y = value, address
            sentinel = 0x7F00
            machine.cpu.stPushWord(sentinel - 1)
            reason = machine.run(200, stop_pc=sentinel)
            writes = list(machine.bus.control.transactions)
            if (reason != "helper-return" or machine.bus.control.total != 1
                    or writes[0]["address"] != address or writes[0]["value"] != value
                    or machine.cpu.sp != 0xFF):
                raise UPMS1200Error("ROM control-writer transfer failed at address %d value %d"
                                    % (address, value))
            passed += 1
    return {"revision": image.revision, "cases_passed": passed,
            "entry": "EBA6", "synthetic_caller": True,
            "normal_boot_hayes_verified": False,
            "chip_register_semantics_verified": False}
