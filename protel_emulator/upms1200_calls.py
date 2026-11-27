"""Call-control experiments with electrical stimuli and passive observations.

No pin is named ring/carrier/DTR without board evidence. These fixtures do
not supply external-chip registers, call results, RAM state or audio.
"""

from collections import Counter, deque

from .protel_hw import REG_CONTROL, REG_PORT_A, REG_PORT_B, REG_PORT_C, REG_PORT_D

PORT_NAMES = {REG_PORT_A: "A", REG_PORT_B: "B", REG_PORT_C: "C", REG_PORT_D: "D"}
FIXTURE_MASKS = {"A": 0xDF, "C": 0xBF, "D": 0x07}
DEFAULT_CALL_COMMANDS = ("AT", "ATA", "ATD1", "ATH", "ATB0", "ATB1")
HISTORY = 32
MAX_PIN_EVENTS = 256


class UPMSPortObserver:
    """Keep early and recent transitions despite timer/polling trace churn."""

    def __init__(self):
        self.transitions = {}
        self.reads = {}
        self.untracked_reads = 0

    def write(self, address, old, new, pins, pc, cycle):
        if address not in PORT_NAMES and address != REG_CONTROL:
            return
        # Control observations concern mode changes, not timer/NMI flags.
        if address == REG_CONTROL:
            old, new = old & 7, new & 7
        if old == new:
            return
        name = PORT_NAMES.get(address, "communication_mode")
        row = self.transitions.setdefault(name, {"count": 0, "bits": Counter(),
                                                "first": [], "recent": deque(maxlen=HISTORY)})
        event = {"cpu_cycle": cycle, "pc": "%04X" % pc if pc is not None else None,
                 "old": old, "new": new, "pins": pins}
        row["count"] += 1
        row["bits"].update(bit for bit in range(8) if (old ^ new) & (1 << bit))
        if len(row["first"]) < HISTORY:
            row["first"].append(event)
        else:
            row["recent"].append(event)

    def read(self, address, value, pc, cycle):
        if address not in PORT_NAMES:
            return
        key = (address, pc)
        if key not in self.reads:
            if len(self.reads) == 256:
                self.untracked_reads += 1
                return
            self.reads[key] = {"count": 0, "first_cycle": cycle, "last_cycle": cycle,
                               "values": Counter()}
        row = self.reads[key]
        row["count"] += 1
        row["last_cycle"] = cycle
        row["values"][value] += 1

    def report(self):
        return {"scope": "passive latch transitions and sampled GPIO; pin roles unverified",
                "timestamp_resolution": "instruction start",
                "transitions": {name: {"count": row["count"],
                    "bit_changes": dict(sorted(row["bits"].items())),
                    "first": row["first"], "recent": list(row["recent"]),
                    "omitted": row["count"] - len(row["first"]) - len(row["recent"])}
                    for name, row in self.transitions.items()},
                "read_sites": [{"port": PORT_NAMES[address],
                    "pc": "%04X" % pc if pc is not None else None,
                    "count": row["count"], "first_cycle": row["first_cycle"],
                    "last_cycle": row["last_cycle"], "values": dict(sorted(row["values"].items()))}
                    for (address, pc), row in self.reads.items()],
                "untracked_read_count": self.untracked_reads}


class UPMSCallPins:
    """Bounded timed pull-low/release events; host/control-bus pins reserved."""

    def __init__(self, machine):
        self.machine = machine
        self.pending = deque()
        self.applied = deque(maxlen=MAX_PIN_EVENTS)
        self.queued = 0
        self.applied_count = 0

    def queue(self, events):
        if not isinstance(events, (list, tuple)) or not 1 <= len(events) <= MAX_PIN_EVENTS:
            raise ValueError("pin events must be a list of 1..256 events")
        if len(self.pending) + len(events) > MAX_PIN_EVENTS:
            raise ValueError("too many pending pin events")
        now = self.machine.cpu.processorCycles
        previous = self.pending[-1]["cpu_cycle"] if self.pending else now
        proposed = []
        for event in events:
            if not isinstance(event, dict) or set(event) != {"cpu_cycle", "port", "mask", "value"}:
                raise ValueError("pin event needs cpu_cycle, port, mask and value")
            cycle, port, mask, value = (event[k] for k in ("cpu_cycle", "port", "mask", "value"))
            if (type(cycle) is not int or not now < cycle <= now + 10_000_000 or cycle < previous
                    or not isinstance(port, str) or port not in FIXTURE_MASKS
                    or type(mask) is not int or not 1 <= mask <= 255 or mask & ~FIXTURE_MASKS[port]
                    or type(value) is not int or not 0 <= value <= 255):
                raise ValueError("pin events require ordered future cycles, A/C/D masks excluding PA5/PC6, and byte values")
            proposed.append(dict(event))
            previous = cycle
        self.pending.extend(proposed)
        self.queued += len(proposed)

    @property
    def next_cycle(self):
        return self.pending[0]["cpu_cycle"] if self.pending else None

    def process(self, cycle):
        while self.pending and self.pending[0]["cpu_cycle"] == cycle:
            event = self.pending.popleft()
            address = next(a for a, name in PORT_NAMES.items() if name == event["port"])
            ctu = self.machine.bus.ctu
            old = ctu._pins(address)
            pins = ctu.drive_port(address, event["value"], event["mask"], source="upms-call-pin-experiment")
            self.applied.append({**event, "old_pins": old, "pins": pins,
                                 "latch": ctu.port_latch[address]})
            self.applied_count += 1

    def report(self):
        return {"enabled": True, "scope": "electrical perturbation; no ring/carrier/control role assigned",
                "physical_wiring_verified": False, "queued_events": self.queued,
                "pending_events": len(self.pending), "applied_events": self.applied_count,
                "events_outside_history": self.applied_count - len(self.applied),
                "recent_applied": list(self.applied)}


def probe_call_matrix(raw, *, commands=DEFAULT_CALL_COMMANDS, steps=300_000,
                      bit_cycles=746, start_cycle=100_000, pin_events=(),
                      control_values=None, control_changes=()):
    """Fresh-reset command cases and paired GPIO/control-byte perturbations."""
    from .upms1200 import MAX_STEPS, UPMS1200Error, UPMS1200Machine

    if (not isinstance(commands, (list, tuple)) or not 1 <= len(commands) <= 8
            or any(not isinstance(c, str) or not 1 <= len(c) <= 255
                   or any(not 32 <= ord(ch) <= 126 for ch in c) for c in commands)
            or type(steps) is not int or not 1 <= steps <= MAX_STEPS):
        raise UPMS1200Error("call matrix needs 1..8 printable ASCII commands and 1..1000000 steps per case")
    if not isinstance(pin_events, (list, tuple)):
        raise UPMS1200Error("pin events must be a list or tuple")
    if (not isinstance(control_changes, (list, tuple)) or control_changes and control_values is None):
        raise UPMS1200Error("control changes need configured control read values")
    perturbation = bool(pin_events) or control_values is not None
    cases = []
    for command in commands:
        for condition in ("released", "control-perturbation" if control_values is not None else "pin-perturbation") if perturbation else ("released",):
            machine = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
            host = machine.attach_host_serial(bit_cycles)
            try:
                host.queue(command.encode("ascii") + b"\r", start_cycle=start_cycle)
                if pin_events:
                    # Validate every stimulus before executing the baseline.
                    pins = UPMSCallPins(machine)
                    pins.queue(pin_events)
                    if condition != "released":
                        machine.bus.call_pins = pins
                if control_values is not None:
                    from .upms1200_control import UPMSControlInputs
                    inputs = UPMSControlInputs(machine, control_values)
                    if control_changes:
                        inputs.queue(control_changes)
                    if condition != "released":
                        machine.bus.control_inputs = inputs
            except ValueError as exc:
                raise UPMS1200Error(str(exc)) from exc
            machine.run(steps)
            cases.append({"command": command, "condition": condition, **machine.report()})
    return {"scope": "fresh-reset call-control experiment; no audio or hardware interop proved",
            "steps_per_case": steps, "cases": cases}
