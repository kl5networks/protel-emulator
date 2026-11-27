"""Timed host-pin fixture; the ROM receives bits and generates every reply.

PC6 RX, PB3 TX and PA5-gated RX-to-NMI are firmware-inferred assignments,
not a verified UPMS schematic. This adapter has no AT parser or RAM access.
Bit periods are CPU cycles, deliberately not an asserted physical baud rate.
"""

from collections import deque
from hashlib import sha256

from .protel_hw import REG_PORT_A, REG_PORT_B, REG_PORT_C

MAX_HOST_BYTES = 256
MAX_PENDING_LEVELS = MAX_HOST_BYTES * 12


class UPMSHostSerial:
    def __init__(self, machine, bit_cycles=746, *, data_bits=8,
                 parity="none", stop_bits=1):
        if (type(bit_cycles) is not int or not 128 <= bit_cycles <= 32768
                or type(data_bits) is not int or data_bits not in (7, 8)
                or parity not in ("none", "even", "odd")
                or type(stop_bits) is not int or stop_bits not in (1, 2)):
            raise ValueError("serial needs 128..32768 bit cycles, 7/8 data bits, none/even/odd parity and 1/2 stops")
        self.machine = machine
        self.bit_cycles = bit_cycles
        self.initial_bit_cycles = bit_cycles
        self.bit_period_changes = 0
        self.data_bits = data_bits
        self.parity = parity
        self.stop_bits = stop_bits
        self.rx_events = deque()
        self.rx_frame_starts = deque()
        self.rx_available_cycle = machine.cpu.processorCycles
        self.tx_level = int(bool(machine.bus.ctu._pins(REG_PORT_B) & 8))
        self.nmi_level = 1
        self.next_sample = None
        self.samples = []
        self.frame_start = None
        self.frames = deque(maxlen=128)
        self.events = deque(maxlen=128)
        self.queued_bytes = 0
        self.rx_changes = 0
        self.host_frame_starts = 0
        self.frame_start_nmi_edges = 0
        self.frame_starts_blocked_by_pa5 = 0
        self.nmi_edges = 0
        self.tx_changes = 0
        self.frame_count = 0
        self.framing_errors = 0
        self.parity_errors = 0
        self.false_starts = 0
        self.firmware_rx_bytes = deque(maxlen=128)
        self.firmware_rx_count = 0
        self.tx_captures = []
        self.tx_edge_captures = []
        self._update_nmi()

    def capture_tx_edges(self, *, start_cycle, end_cycle):
        """Retain bounded future pin transitions in an explicit cycle window."""
        now = self.machine.cpu.processorCycles
        if (type(start_cycle) is not int or type(end_cycle) is not int
                or not now <= start_cycle < end_cycle <= now + 30_000_000
                or len(self.tx_edge_captures) >= 4):
            raise ValueError('TX edge capture needs a future start/end within 30000000 cycles; at most four windows')
        self.tx_edge_captures.append(dict(start_cpu_cycle=start_cycle, end_cpu_cycle=end_cycle,
                                         edges=0, recent_edges=deque(maxlen=128)))

    def capture_tx(self, *, start_cycle):
        """Hash future pin-decoded output without increasing byte history.

        Frames starting before the deadline are excluded. Invalid frames
        remain counted separately and never enter the valid-byte digest.
        """
        now = self.machine.cpu.processorCycles
        if (type(start_cycle) is not int or not now <= start_cycle <= now + 30_000_000
                or len(self.tx_captures) >= 4):
            raise ValueError("TX capture needs a future integer start within 30000000 cycles; at most four windows")
        self.tx_captures.append(dict(start_cpu_cycle=start_cycle, frames=0,
                                     valid_bytes=0, invalid_frames=0, digest=sha256()))

    def _event(self, kind, cycle, **fields):
        self.events.append({"kind": kind, "cpu_cycle": cycle, **fields})

    def set_bit_cycles(self, bit_cycles):
        """Operator-selected host rate at an idle boundary; never alter firmware.

        Queued input and active output frames retain their original timing.
        Reject a switch until they finish, including the input trailing gap.
        """
        if type(bit_cycles) is not int or not 128 <= bit_cycles <= 32768:
            raise ValueError("host bit period must be 128..32768 CPU cycles")
        now = self.machine.cpu.processorCycles
        if (self.rx_events or now < self.rx_available_cycle or self.next_sample is not None
                or not self.tx_level or not self.machine.bus.ctu._pins(REG_PORT_C) & 0x40):
            raise ValueError("host bit period change needs an idle input/output frame boundary")
        old = self.bit_cycles
        if old != bit_cycles:
            self.bit_cycles = bit_cycles
            self.bit_period_changes += 1
            self._event("host-bit-period-change", now, old=old, new=bit_cycles)

    def observe_firmware_byte(self):
        """Passive A observation before shared E07C TAY in exact reference ROMs.

        This is the byte reconstructed by the ROM sampler, not proof that a
        command/data parser accepted it. Synthetic/unknown profiles omit it.
        """
        if self.machine.image.revision not in ("3.7", "4.1"):
            return
        self.firmware_rx_count += 1
        self.firmware_rx_bytes.append({"pc": "E07C", "cpu_cycle": self.machine.cpu.processorCycles,
                                       "value": self.machine.cpu.a})

    def queue(self, data, *, start_cycle=None, gap_bits=2):
        if not isinstance(data, (bytes, bytearray)) or not 1 <= len(data) <= MAX_HOST_BYTES:
            raise ValueError("host input must contain 1..256 bytes")
        if type(gap_bits) is not int or not 0 <= gap_bits <= 16:
            raise ValueError("host gap must be 0..16 bit periods")
        now = self.machine.cpu.processorCycles
        start = max(now + self.bit_cycles, self.rx_available_cycle) if start_cycle is None else start_cycle
        if type(start) is not int or not now < start <= now + 10_000_000 or start < self.rx_available_cycle:
            raise ValueError("host start must be a future, nonoverlapping CPU cycle within 10000000 cycles")
        if self.data_bits == 7 and any(b > 127 for b in data):
            raise ValueError("7-bit host frames require bytes below 128")
        proposed = []
        proposed_starts = []
        for byte in data:
            proposed_starts.append(start)
            bits = [(byte >> i) & 1 for i in range(self.data_bits)]
            if self.parity != "none":
                bits.append((sum(bits) & 1) ^ (self.parity == "odd"))
            levels = [0, *bits, *([1] * self.stop_bits)]
            proposed.extend((start + i * self.bit_cycles, level) for i, level in enumerate(levels))
            start += (len(levels) + gap_bits) * self.bit_cycles
        if len(self.rx_events) + len(proposed) > MAX_PENDING_LEVELS:
            raise ValueError("too many pending host bit levels")
        self.rx_events.extend(proposed)
        self.rx_frame_starts.extend(proposed_starts)
        self.rx_available_cycle = start
        self.queued_bytes += len(data)

    @property
    def next_cycle(self):
        candidates = ([self.rx_events[0][0]] if self.rx_events else [])
        if self.next_sample is not None:
            candidates.append(self.next_sample)
        return min(candidates) if candidates else None

    def process(self, cycle):
        while self.rx_events and self.rx_events[0][0] == cycle:
            _, level = self.rx_events.popleft()
            ctu = self.machine.bus.ctu
            old = ctu._pins(REG_PORT_C)
            frame_start = bool(self.rx_frame_starts and self.rx_frame_starts[0] == cycle)
            if frame_start:
                self.rx_frame_starts.popleft()
                self.host_frame_starts += 1
                gate_high = bool(ctu._pins(REG_PORT_A) & 0x20)
                falling = bool(old & 0x40) and not level
                nmi_before = self.nmi_edges
            ctu.drive_port(REG_PORT_C, level << 6, 0x40, source="upms-host-serial-fixture")
            if (old ^ ctu._pins(REG_PORT_C)) & 0x40:
                self.rx_changes += 1
                self._event("rx-edge", cycle, level=level)
            self._update_nmi()
            if frame_start:
                nmi_edge = self.nmi_edges != nmi_before
                self.frame_start_nmi_edges += nmi_edge
                self.frame_starts_blocked_by_pa5 += falling and gate_high
                self._event("host-frame-start", cycle, falling_edge=falling,
                            inferred_pa5_gate_high=gate_high, inferred_nmi_edge=nmi_edge)
        if self.next_sample == cycle:
            self._sample(cycle)

    def _update_nmi(self):
        ctu = self.machine.bus.ctu
        level = int(bool(ctu._pins(REG_PORT_C) & 0x40 or ctu._pins(REG_PORT_A) & 0x20))
        if self.nmi_level and not level:
            self.nmi_edges += 1
            self.machine.nmi_pending = True
            self._event("inferred-nmi-edge", self.machine.bus.cpu_cycle)
        self.nmi_level = level

    def on_port_write(self, address):
        if address in (REG_PORT_A, REG_PORT_C):
            self._update_nmi()
        if address != REG_PORT_B:
            return
        level = int(bool(self.machine.bus.ctu._pins(REG_PORT_B) & 8))
        if level == self.tx_level:
            return
        cycle = self.machine.bus.cpu_cycle
        self.tx_changes += 1
        pc = self.machine.bus.pc
        self._event("tx-edge", cycle, level=level, pc="%04X" % pc if pc is not None else None)
        for capture in self.tx_edge_captures:
            if capture['start_cpu_cycle'] <= cycle < capture['end_cpu_cycle']:
                capture['edges'] += 1
                capture['recent_edges'].append(dict(cpu_cycle=cycle, level=level,
                                                    pc='%04X' % pc if pc is not None else None))
        if self.tx_level and not level and self.next_sample is None:
            self.frame_start = cycle
            self.samples = []
            self.next_sample = cycle + (self.bit_cycles + 1) // 2
        self.tx_level = level

    def _sample(self, cycle):
        self.samples.append(self.tx_level)
        if len(self.samples) == 1 and self.tx_level:
            self.false_starts += 1
            self.next_sample = None
            return
        count = 1 + self.data_bits + (self.parity != "none") + self.stop_bits
        if len(self.samples) < count:
            # Integer half-bit deadlines; do not accumulate rounding drift.
            self.next_sample = self.frame_start + (self.bit_cycles * (2 * len(self.samples) + 1) + 1) // 2
            return
        bits = self.samples[1:1 + self.data_bits]
        parity_ok = (self.parity == "none" or
                     self.samples[1 + self.data_bits] == ((sum(bits) & 1) ^ (self.parity == "odd")))
        stops_ok = all(self.samples[-self.stop_bits:])
        self.frame_count += 1
        self.parity_errors += not parity_ok
        self.framing_errors += not stops_ok
        self.frames.append({"value": sum(bit << i for i, bit in enumerate(bits)),
                            "bit_period_cpu_cycles": self.bit_cycles,
                            "start_cpu_cycle": self.frame_start, "end_cpu_cycle": cycle,
                            "parity_ok": parity_ok, "stop_bits_ok": stops_ok,
                            "valid": parity_ok and stops_ok})
        frame = self.frames[-1]
        for capture in self.tx_captures:
            if frame['start_cpu_cycle'] >= capture['start_cpu_cycle']:
                capture['frames'] += 1
                if frame['valid']:
                    capture['valid_bytes'] += 1
                    capture['digest'].update(bytes([frame['value']]))
                else:
                    capture['invalid_frames'] += 1
        self.next_sample = None

    def report(self):
        return {"enabled": True, "scope": "firmware-inferred host-pin experiment; no hardware interop proved",
                "mapping": {"rx": "PC6", "tx": "PB3", "nmi_gate": "PA5 high inhibits"},
                "physical_wiring_verified": False, "bit_period_cpu_cycles": self.bit_cycles,
                "initial_bit_period_cpu_cycles": self.initial_bit_cycles,
                "host_bit_period_changes": self.bit_period_changes,
                "bit_period_changes_outside_history": self.bit_period_changes - sum(
                    e["kind"] == "host-bit-period-change" for e in self.events),
                "framing": {"data_bits": self.data_bits, "parity": self.parity, "stop_bits": self.stop_bits},
                "queued_host_bytes": self.queued_bytes, "pending_host_levels": len(self.rx_events),
                "pending_host_frame_starts": len(self.rx_frame_starts),
                "rx_changes": self.rx_changes, "nmi_edges": self.nmi_edges, "nmi_level": self.nmi_level,
                "host_frame_starts": self.host_frame_starts,
                "frame_start_nmi_edges": self.frame_start_nmi_edges,
                "frame_starts_blocked_by_inferred_pa5_gate": self.frame_starts_blocked_by_pa5,
                "tx_changes": self.tx_changes, "observed_frames": self.frame_count,
                "framing_errors": self.framing_errors, "parity_errors": self.parity_errors,
                "false_starts": self.false_starts, "tx_frame_pending": self.next_sample is not None,
                "recent_tx_frames": list(self.frames),
                "tx_frames_outside_history": self.frame_count - len(self.frames),
                "tx_captures": [{"start_cpu_cycle": c['start_cpu_cycle'], "frames": c['frames'],
                    "valid_bytes": c['valid_bytes'], "invalid_frames": c['invalid_frames'],
                    "valid_bytes_sha256": c['digest'].hexdigest()} for c in self.tx_captures],
                "tx_edge_captures": [{"start_cpu_cycle": c['start_cpu_cycle'], "end_cpu_cycle": c['end_cpu_cycle'],
                    "window_finished": self.machine.cpu.processorCycles >= c['end_cpu_cycle'],
                    "timestamp_resolution": "instruction start", "edges": c['edges'],
                    "edges_outside_history": c['edges'] - len(c['recent_edges']),
                    "recent_edges": list(c['recent_edges'])} for c in self.tx_edge_captures],
                "recent_valid_tx_text": bytes(f["value"] for f in self.frames if f["valid"]).decode("ascii", "backslashreplace"),
                "firmware_rx_observation": {
                    "enabled": self.machine.image.revision in ("3.7", "4.1"),
                    "scope": "passive A before E07C TAY; sampled bytes, not parser acceptance",
                    "sampled_bytes": self.firmware_rx_count,
                    "bytes_outside_history": self.firmware_rx_count - len(self.firmware_rx_bytes),
                    "recent_bytes": list(self.firmware_rx_bytes)},
                "recent_events": list(self.events)}
