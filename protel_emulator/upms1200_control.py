"""Opt-in external control-read fixture, based on the ROM's PB protocol.

Operator-supplied bytes are experiments, not an identified modem chip or
verified status register. Writes do not change reads. No carrier, audio,
host reply or RAM state is provided. Unconfigured read addresses release
PB7 high; configured data is driven only while RD is active.
"""

from collections import Counter, deque

from .protel_hw import REG_PORT_B

MAX_CONTROL_CHANGES = 256


class UPMSControlInputs:
    def __init__(self, machine, values):
        if (not isinstance(values, dict) or not 1 <= len(values) <= 8
                or any(type(a) is not int or not 0 <= a <= 7
                       or type(v) is not int or not 0 <= v <= 255 for a, v in values.items())):
            raise ValueError("control reads need 1..8 integer addresses 0..7 with byte values")
        self.machine = machine
        self.values = dict(values)
        self.initial_values = dict(values)
        self.pending = deque()
        self.events = deque(maxlen=128)
        self.active = None
        self.read_index = None
        self.read_counts = Counter()
        self.completed = 0
        self.incomplete = 0
        self.unconfigured = 0
        self.queued_changes = 0
        self.applied_changes = 0
        self.contention = 0

    def queue(self, events):
        if not isinstance(events, (list, tuple)) or not 1 <= len(events) <= MAX_CONTROL_CHANGES:
            raise ValueError("control changes must be a list of 1..256 events")
        if len(self.pending) + len(events) > MAX_CONTROL_CHANGES:
            raise ValueError("too many pending control changes")
        now = self.machine.cpu.processorCycles
        previous = self.pending[-1]["cpu_cycle"] if self.pending else now
        proposed = []
        for event in events:
            if not isinstance(event, dict) or set(event) != {"cpu_cycle", "address", "value"}:
                raise ValueError("control change needs cpu_cycle, address and value")
            cycle, address, value = (event[k] for k in ("cpu_cycle", "address", "value"))
            if (type(cycle) is not int or not now < cycle <= now + 10_000_000 or cycle < previous
                    or type(address) is not int or not 0 <= address <= 7
                    or type(value) is not int or not 0 <= value <= 255):
                raise ValueError("control changes require ordered future cycles, addresses 0..7 and byte values")
            proposed.append(dict(event))
            previous = cycle
        self.pending.extend(proposed)
        self.queued_changes += len(proposed)

    @property
    def next_cycle(self):
        return self.pending[0]["cpu_cycle"] if self.pending else None

    def process(self, cycle):
        while self.pending and self.pending[0]["cpu_cycle"] == cycle:
            event = self.pending.popleft()
            self.values[event["address"]] = event["value"]
            self.events.append({"kind": "configured-byte-change", **event})
            self.applied_changes += 1

    def _drive(self):
        ctu = self.machine.bus.ctu
        level = ((self.active["value"] >> self.read_index) & 1
                 if self.active and self.read_index < 8 else 1)
        if level and not ctu.port_latch[REG_PORT_B] & 0x80:
            self.contention += 1
        if not ctu.external_mask[REG_PORT_B] & 0x80 or bool(ctu.external_value[REG_PORT_B] & 0x80) != bool(level):
            ctu.drive_port(REG_PORT_B, level << 7, 0x80, source="upms-control-read-fixture")

    def on_port_write(self, old, new):
        cycle = self.machine.bus.cpu_cycle
        pc = self.machine.bus.pc
        if old & 0x20 and not new & 0x20:
            address = new & 7
            value = self.values.get(address, 255)
            self.active = {"address": address, "value": value, "start_cpu_cycle": cycle,
                           "configured": address in self.values}
            self.read_index = 0
            self.read_counts[address] += 1
            self.unconfigured += address not in self.values
            self.events.append({"kind": "read-start", "cpu_cycle": cycle,
                                "pc": "%04X" % pc if pc is not None else None, **self.active})
        elif not old & 0x20 and new & 0x20:
            if self.active:
                complete = self.read_index == 7
                self.completed += complete
                self.incomplete += not complete
                self.events.append({"kind": "read-end", "cpu_cycle": cycle,
                                    "complete_clock_sequence": complete, **self.active})
            self.active = None
            self.read_index = None
        elif self.active and old & 0x10 and not new & 0x10:
            self.read_index = min(self.read_index + 1, 8)
        if self.active:
            self._drive()
        elif self.machine.bus.ctu.external_mask[REG_PORT_B] & 0x80:
            self.machine.bus.ctu.release_port(REG_PORT_B, 0x80, source="upms-control-read-fixture")

    def report(self):
        return {"enabled": True, "scope": "operator-supplied external read bytes; chip/status meaning unverified",
                "physical_wiring_verified": False, "chip_identity_verified": False,
                "read_data_pin": "PB7", "read_strobe": "PB5 low", "next_bit_clock": "PB4 falling",
                "bit_order": "LSB first", "read_byte_policy": "latched at RD assertion; writes do not alter configured reads",
                "initial_values": dict(sorted(self.initial_values.items())),
                "current_values": dict(sorted(self.values.items())),
                "read_starts": dict(sorted(self.read_counts.items())),
                "unconfigured_read_starts": self.unconfigured,
                "completed_clock_sequences": self.completed,
                "incomplete_clock_sequences": self.incomplete, "active_read": dict(self.active) if self.active else None,
                "firmware_low_contention_events": self.contention,
                "queued_changes": self.queued_changes, "applied_changes": self.applied_changes,
                "pending_changes": len(self.pending), "recent_events": list(self.events)}
