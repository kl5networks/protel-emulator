"""Passive observation of DD8822's executed PA3 beep waveform.

$E23D enters the tone loop, $E26D changes PA3, $E26F repeats the write,
and $E279 releases PA3. Four actual transitions establish a beep event.
This does not identify PROGRAM mode: startup and error paths also beep.
The caller and CPU-cycle interval are retained for context-specific matching.
"""

from collections import deque

from .protel_hw import REG_PORT_A
from .virtual_audio import waveform_pcm


STARTUP_BEEP_ORIGINS = frozenset(("844F", "C4D8"))
DIAGNOSTIC_BEEP_ORIGINS = frozenset(("CE5C", "CE6B"))
# The valid-config normal-boot control reaches this tone without any PROGRAM
# stimulus, at the same cycle as the tested switch hypotheses. It cannot be
# used as evidence of entry or to release the held button.
BASELINE_BEEP_ORIGINS = frozenset(("D139",))
PROGRAM_EXCLUDED_BEEP_ORIGINS = (STARTUP_BEEP_ORIGINS | DIAGNOSTIC_BEEP_ORIGINS
                                 | BASELINE_BEEP_ORIGINS)


class DD8822BeepObserver:
    def __init__(self, trace=None):
        self.trace = trace if trace is not None else []
        self.pending = None
        self.detected = 0
        self.completed = 0
        self.interrupted = 0
        self.history = deque(maxlen=32)
        self.audio_packets = deque(maxlen=16)

    def observe_instruction(self, pc, events, cpu, memory):
        pc = int(pc, 16) if isinstance(pc, str) else int(pc)
        if pc == 0xE23D:
            if self.pending is not None:
                self.interrupted += 1
            # PHX just executed; the saved JSR return is beneath that byte.
            sp = cpu.sp
            # Page-one stack bytes may live in the CTU's internal RAM alias.
            # Read through the bus, rather than the external-RAM backing array.
            ret = memory[0x100 + ((sp + 2) & 0xFF)]
            ret |= memory[0x100 + ((sp + 3) & 0xFF)] << 8
            self.pending = {"origin_pc": "%04X" % ((ret - 2) & 0xFFFF),
                            "start_cycle": cpu.processorCycles,
                            "edges": 0, "last_edge_cycle": None,
                            "edge_intervals": [], "event_id": None,
                            "waveform_edges": []}
        row = self.pending
        if row is None:
            return
        writes = [e for e in events if e.get("kind") == "ctu-write"
                  and e.get("address") == REG_PORT_A]
        if pc == 0xE26D and writes:
            event = writes[-1]
            old_level = int(event.get("old_pins", event["old"]))
            level = int(event.get("pins", event["value"]))
            if (old_level ^ level) & 8:
                if len(row["waveform_edges"]) < 20000:
                    row["waveform_edges"].append((cpu.processorCycles, int(bool(level & 8))))
                previous = row["last_edge_cycle"]
                if previous is not None and len(row["edge_intervals"]) < 8:
                    row["edge_intervals"].append(cpu.processorCycles - previous)
                row["last_edge_cycle"] = cpu.processorCycles
                row["edges"] += 1
                if row["edges"] == 4:
                    self.detected += 1
                    row["event_id"] = self.detected
                    beep = {"kind": "dd8822-firmware-beep", "event_id": self.detected,
                            "origin_pc": row["origin_pc"], "cycle": cpu.processorCycles,
                            "start_cycle": row["start_cycle"],
                            "startup_path": row["origin_pc"] in STARTUP_BEEP_ORIGINS,
                            "diagnostic_path": row["origin_pc"] in DIAGNOSTIC_BEEP_ORIGINS,
                            "baseline_path": row["origin_pc"] in BASELINE_BEEP_ORIGINS,
                            "status": "firmware-inferred", "program_mode_confirmed": False}
                    self.history.append(dict(beep))
                    self.trace.append(beep)
        elif pc == 0xE279 and writes:
            if row["event_id"] is not None:
                pcm = waveform_pcm(row["waveform_edges"], cpu.processorCycles)
                if pcm:
                    self.audio_packets.append(pcm)
            self.completed += 1
            self.trace.append({"kind": "dd8822-firmware-beep-end",
                               "event_id": row["event_id"], "origin_pc": row["origin_pc"],
                               "edges": row["edges"],
                               "cycles": cpu.processorCycles - row["start_cycle"]})
            self.pending = None

    def since(self, event_id, origin_pc=None, start_after_cycle=None, exclude_origins=()):
        for row in self.history:
            if (row["event_id"] > event_id
                    and (origin_pc is None or row["origin_pc"] == origin_pc)
                    and row["origin_pc"] not in exclude_origins
                    and (start_after_cycle is None or row["start_cycle"] > start_after_cycle)):
                return dict(row)
        return None

    def snapshot(self):
        return {"status": "firmware-inferred", "source": "PORT_A.3 at $E26D",
                "detected": self.detected, "completed": self.completed,
                "interrupted": self.interrupted, "recent": list(self.history),
                "pending_edges": self.pending["edges"] if self.pending else 0,
                "behavior_changed": False, "program_mode_confirmed": False,
                "audio_routing_verified": False}
