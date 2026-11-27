"""Fresh-machine experiments for unresolved DD8822 board inputs.

The Virtual Phone UI knows the human sequence used on a physical Protel to
enter programming behavior: hold PROGRAM, lift the handset, then release
PROGRAM.  We still do not know which G65SC151 pins the Protel PCB uses for
HOOK and PROGRAM.

This module lets the lab test a *pair of raw GPIO hypotheses* without changing
live virtual-phone state or promoting either hypothesis to a hardware fact. Two
fresh DD8822 machines execute the same baseline. Only the stimulated machine
receives temporary experimental HOOK/PROGRAM bindings and the physical input
sequence. Both machines then execute equal instruction budgets and their CPU,
RAM, modem-control and candidate TX behavior are compared.

A difference proves only that the selected electrical hypotheses influence the
firmware under this sequence. It does not prove which physical switch is wired
to either pin; independent PCB/behavior evidence is still required before a
binding may be marked verified.
"""

from __future__ import annotations

from dataclasses import dataclass

from .protel_observed import DD8822ObservedMachine
from .protel_pin_probe import PinProbeError, parse_pin


MAX_PHASE_STEPS = 250000
MAX_RAM_DIFFS = 64


@dataclass(frozen=True)
class InputHypothesis:
    signal: str
    port: object
    bit: int
    active_low: bool = True


def _bounded_steps(value, default, name):
    if value is None:
        value = default
    try:
        value = int(value)
    except (TypeError, ValueError) as exc:
        raise PinProbeError("%s must be an integer" % name) from exc
    if not 0 <= value <= MAX_PHASE_STEPS:
        raise PinProbeError("%s must be 0..%d" % (name, MAX_PHASE_STEPS))
    return value


def _run(machine, count):
    """Run an instruction budget even though one machine.step call is bounded."""
    left = max(0, int(count))
    reason = None
    while left:
        batch = min(left, 100000)
        reason = machine.step(batch)
        left -= batch
        if reason and reason != "step limit":
            break
    return reason


def _cpu(machine):
    c = machine.cpu
    return {
        "pc": "%04X" % (c.pc & 0xFFFF),
        "a": "%02X" % (c.a & 0xFF),
        "x": "%02X" % (c.x & 0xFF),
        "y": "%02X" % (c.y & 0xFF),
        "sp": "%02X" % (c.sp & 0xFF),
        "p": "%02X" % (c.p & 0xFF),
        "instructions": int(machine.instructions),
        "cycles": int(c.processorCycles),
    }


def _cpu_arch(machine):
    c = machine.cpu
    return (c.pc, c.a, c.x, c.y, c.sp, c.p)


def _ram_diffs(reference, stimulated, limit=MAX_RAM_DIFFS):
    ra = getattr(reference.memory, "low_ram", b"")
    rb = getattr(stimulated.memory, "low_ram", b"")
    out = []
    for address, (a, b) in enumerate(zip(ra, rb)):
        if a != b:
            out.append({
                "address": "%04X" % address,
                "reference": "%02X" % a,
                "stimulated": "%02X" % b,
            })
            if len(out) >= int(limit):
                break
    return out


def _observer_summary(machine):
    snap = machine.snapshot()
    tx = snap.get("txd_candidate") or {}
    control = snap.get("modem_control") or {}
    status = snap.get("status_byte_0010") or {}
    return {
        "tx_bits": int(tx.get("total_bits", 0)),
        "tx_frames": int(tx.get("total_frames", 0)),
        "tx_valid_frames": int(tx.get("valid_frames", 0)),
        "tx_hex": list(tx.get("decoded_hex", [])),
        "modem_control_transactions": int(control.get("transactions", 0)),
        "status_0010_reads": int(status.get("reads", 0)),
        "status_0010_writes": int(status.get("writes", 0)),
        "status_0010_bit3_transitions": int(status.get("bit3_transitions", 0)),
    }


def _delta(reference, stimulated):
    keys = (
        "tx_bits",
        "tx_frames",
        "tx_valid_frames",
        "modem_control_transactions",
        "status_0010_reads",
        "status_0010_writes",
        "status_0010_bit3_transitions",
    )
    return {
        key: int(stimulated.get(key, 0)) - int(reference.get(key, 0))
        for key in keys
    }


def program_entry_experiment(
        rom,
        hook_port, hook_bit,
        program_port, program_bit,
        hook_active_low=True,
        program_active_low=True,
        pre_steps=50000,
        phase_steps=1000,
        post_steps=50000,
        machine_factory=DD8822ObservedMachine):
    """Compare normal execution with one experimental PROGRAM-entry sequence."""
    raw = bytes(rom)
    if not machine_factory.supports(raw):
        raise PinProbeError(
            "PROGRAM-entry experiment is enabled only for the verified DD8822 reference image"
        )

    hook_address, hook_bit = parse_pin(hook_port, hook_bit)
    program_address, program_bit = parse_pin(program_port, program_bit)
    if hook_address == program_address and hook_bit == program_bit:
        raise PinProbeError("HOOK and PROGRAM hypotheses cannot share the same pin")

    pre_steps = _bounded_steps(pre_steps, 50000, "pre_steps")
    phase_steps = _bounded_steps(phase_steps, 1000, "phase_steps")
    post_steps = _bounded_steps(post_steps, 50000, "post_steps")

    reference = machine_factory(raw)
    stimulated = machine_factory(raw)

    _run(reference, pre_steps)
    _run(stimulated, pre_steps)
    baseline_equal = _cpu_arch(reference) == _cpu_arch(stimulated)
    baseline = {
        "reference": _cpu(reference),
        "stimulated": _cpu(stimulated),
        "equal": baseline_equal,
    }
    if not baseline_equal:
        raise PinProbeError("fresh DD8822 machines diverged before input stimulus")

    board = stimulated.memory.board_io
    hook_binding = board.bind_input(
        "hook", hook_address, hook_bit,
        active_low=bool(hook_active_low),
        status="experimental",
        evidence="automated PROGRAM-entry hypothesis",
    )
    program_binding = board.bind_input(
        "program", program_address, program_bit,
        active_low=bool(program_active_low),
        status="experimental",
        evidence="automated PROGRAM-entry hypothesis",
    )

    sequence = []

    def phase(signal, asserted):
        board.set_input(signal, asserted)
        sequence.append({"signal": signal, "asserted": bool(asserted)})
        _run(stimulated, phase_steps)
        _run(reference, phase_steps)

    # Physical operator sequence used by the existing Virtual Phone controls.
    phase("program", True)
    phase("hook", True)
    phase("program", False)

    _run(reference, post_steps)
    _run(stimulated, post_steps)

    reference_obs = _observer_summary(reference)
    stimulated_obs = _observer_summary(stimulated)
    ram = _ram_diffs(reference, stimulated)
    cpu_diverged = _cpu_arch(reference) != _cpu_arch(stimulated)
    observer_delta = _delta(reference_obs, stimulated_obs)
    behavior_changed = cpu_diverged or bool(ram) or any(observer_delta.values())

    return {
        "mode": "program-entry-input-hypothesis",
        "status": "experimental",
        "bindings": {
            "hook": hook_binding.as_dict(),
            "program": program_binding.as_dict(),
        },
        "budgets": {
            "pre_steps": pre_steps,
            "phase_steps": phase_steps,
            "post_steps": post_steps,
        },
        "sequence": sequence,
        "baseline": baseline,
        "behavior_changed": behavior_changed,
        "cpu_diverged": cpu_diverged,
        "reference": {
            "cpu": _cpu(reference),
            "observers": reference_obs,
        },
        "stimulated": {
            "cpu": _cpu(stimulated),
            "observers": stimulated_obs,
            "board_io": board.snapshot(),
        },
        "observer_delta": observer_delta,
        "ram_differences": ram,
        "ram_differences_truncated": len(ram) >= MAX_RAM_DIFFS,
        "interpretation": (
            "electrical/firmware response to a PROGRAM-entry hypothesis only; "
            "a response does not identify physical HOOK or PROGRAM wiring"
        ),
    }
