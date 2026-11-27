"""Bounded observer-only probe for DD8822 zero-page status byte $0010.

The receive routine around $B8F0 polls bit 3 of $0010 at serial-bit timing.
This helper runs a fresh :class:`DD8822ObservedMachine` for a bounded number of
instructions and reports every instruction-attributed $0010 access seen by the
existing observer.  It deliberately does not drive RXD, remap memory, or assign
$0010 a physical meaning.

The practical goal is to answer one question before wiring the modem data path:
*does firmware itself ever change bit 3, or must that value come from external
board hardware?*
"""

from __future__ import annotations

from .protel_observed import DD8822ObservedMachine


DEFAULT_STEPS = 250000
MAX_STEPS = 1000000
BATCH_STEPS = 10000


class StatusByteProbeError(ValueError):
    pass


def _bounded_steps(value):
    try:
        value = int(value)
    except (TypeError, ValueError) as exc:
        raise StatusByteProbeError("steps must be an integer") from exc
    if not 1 <= value <= MAX_STEPS:
        raise StatusByteProbeError("steps must be 1..%d" % MAX_STEPS)
    return value


def probe_status_byte(rom, steps=DEFAULT_STEPS,
                      machine_factory=DD8822ObservedMachine):
    """Run a fresh verified DD8822 machine and summarize $0010 evidence.

    Execution is chunked so a future machine stop condition or breakpoint is
    respected without letting one call to ``step`` exceed its own safety cap.
    The observer itself records exact producer PCs, so batching does not reduce
    instruction attribution fidelity.
    """
    raw = bytes(rom)
    steps = _bounded_steps(steps)
    if not machine_factory.supports(raw):
        raise StatusByteProbeError(
            "$0010 probing is enabled only for the verified DD8822 reference image"
        )

    machine = machine_factory(raw)
    remaining = steps
    last_reason = "step limit"
    while remaining > 0:
        count = min(remaining, BATCH_STEPS)
        before = int(machine.instructions)
        last_reason = machine.step(count)
        executed = int(machine.instructions) - before
        remaining -= executed

        # A short batch means the emulator stopped for a real reason rather
        # than merely consuming its requested instruction budget.
        if executed < count or last_reason != "step limit":
            break
        if executed <= 0:
            break

    snap = machine.snapshot()
    status = snap.get("status_byte_0010") or {}
    producers = status.get("bit3_producer_pcs") or []
    writes = int(status.get("writes", 0))
    transitions = int(status.get("bit3_transitions", 0))

    if producers:
        conclusion = (
            "firmware changed $0010 bit 3 during this run; inspect the producer "
            "PCs before assigning an external RXD source"
        )
    elif writes:
        conclusion = (
            "firmware wrote $0010 but did not change bit 3 during this run; "
            "external hardware remains a live candidate for the receive bit"
        )
    else:
        conclusion = (
            "no firmware write to $0010 was observed during this run; this "
            "strengthens, but does not prove, the external-status/RXD hypothesis"
        )

    return {
        "mode": "dd8822-status-0010-observer",
        "requested_steps": steps,
        "executed_steps": int(machine.instructions),
        "stop_reason": last_reason,
        "pc": "%04X" % (machine.cpu.pc & 0xFFFF),
        "reads": int(status.get("reads", 0)),
        "writes": writes,
        "bit3_transitions": transitions,
        "read_pcs": status.get("read_pcs") or [],
        "write_pcs": status.get("write_pcs") or [],
        "bit3_producer_pcs": producers,
        "history": status.get("history") or [],
        "conclusion": conclusion,
        "behavior_changed": False,
        "warning": (
            "observer-only result; absence of a writer within the bounded run "
            "does not by itself prove a physical RXD mapping"
        ),
    }
