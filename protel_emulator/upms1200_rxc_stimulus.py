"""Finite, explicit RXC edge deadlines; no audio or symbol interpretation."""

from collections import deque

MAX_RXC_EDGES = 65536


class UPMSRXCEdges:
    def __init__(self, machine, cycles):
        if (not isinstance(cycles, (list, tuple)) or not 1 <= len(cycles) <= MAX_RXC_EDGES
                or any(type(c) is not int or not machine.cpu.processorCycles < c <= 10_000_000 for c in cycles)
                or any(a >= b for a, b in zip(cycles, cycles[1:]))):
            raise ValueError("RXC needs 1..65536 strictly increasing future integer edge cycles within 10000000")
        self.machine = machine
        self.cycles = deque(cycles)
        self.total = len(cycles)
        self.delivered = 0
        self.level = machine.bus.ctu.rxc_level

    @property
    def next_cycle(self):
        return self.cycles[0] if self.cycles else None

    def process(self, cycle):
        if cycle != self.next_cycle:
            return
        self.cycles.popleft()
        self.level ^= 1
        self.machine.clock.feed_rxc(self.level, source="explicit-edge-deadlines")
        self.delivered += 1

    def report(self):
        return {"enabled": True, "source": "explicit electrical edges; no audio or symbol identity",
                "queued_edges": self.total, "delivered_edges": self.delivered,
                "pending_edges": len(self.cycles), "next_cpu_cycle": self.next_cycle}
