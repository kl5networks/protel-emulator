"""PC-targeted raw GPIO probing for DD8822 reverse engineering.

The ordinary differential probe applies a pin state after an instruction-count
baseline.  Static ROM analysis often gives us a much better trigger: the exact
instruction that samples a pin.  This module runs two identical machines until
both reach that CPU PC, applies one electrical stimulus to only one machine,
and then compares their subsequent execution/state.

It still makes no semantic claim about the pin.  `$1B95 reads PD2` is evidence;
`PD2 is PROGRAM` would require independent board/behavior confirmation.
"""

from __future__ import annotations

from .protel_machine import DD8822FirmwareMachine
from .protel_pin_probe import (
    PinProbeError,
    _ram_diff,
    _registers,
    _run_pair,
    _state_registers,
    drive_pin,
    parse_pin,
)


DEFAULT_MAX_PRE_STEPS = 250000
DEFAULT_POST_STEPS = 10000


def parse_pc(value):
    if isinstance(value, str):
        text = value.strip().lower()
        try:
            value = int(text, 16 if text.startswith("0x") else 10)
        except ValueError as exc:
            raise PinProbeError("stimulus_pc must be a 16-bit address") from exc
    try:
        value = int(value)
    except (TypeError, ValueError) as exc:
        raise PinProbeError("stimulus_pc must be a 16-bit address") from exc
    if not 0 <= value <= 0xFFFF:
        raise PinProbeError("stimulus_pc must be 0x0000..0xFFFF")
    return value


def _run_until_pc(reference, stimulated, target, max_steps):
    """Advance identical machines until both are poised at ``target``."""
    max_steps = max(1, min(int(max_steps), 1000000))
    for step in range(max_steps + 1):
        rp = reference.cpu.pc & 0xFFFF
        sp = stimulated.cpu.pc & 0xFFFF
        if rp != sp:
            raise PinProbeError(
                "baseline machines diverged before stimulus at step %d: $%04X vs $%04X"
                % (step, rp, sp)
            )
        if rp == target:
            return step
        if step == max_steps:
            break
        reference.step(1)
        stimulated.step(1)
    raise PinProbeError(
        "stimulus PC $%04X was not reached within %d baseline instructions"
        % (target, max_steps)
    )


def targeted_differential_probe(
        rom, port, bit, stimulus_pc, level=0,
        max_pre_steps=DEFAULT_MAX_PRE_STEPS,
        post_steps=DEFAULT_POST_STEPS,
        machine_factory=DD8822FirmwareMachine):
    """Stimulate one raw pin immediately before a known firmware instruction."""
    address, bit = parse_pin(port, bit)
    target = parse_pc(stimulus_pc)
    post_steps = max(1, min(int(post_steps), 250000))

    reference = machine_factory(bytes(rom))
    stimulated = machine_factory(bytes(rom))
    baseline_steps = _run_until_pc(
        reference, stimulated, target, max_pre_steps
    )

    baseline_reference = _state_registers(reference)
    baseline_stimulated = _state_registers(stimulated)
    stimulus = drive_pin(
        stimulated, address, bit, level, source="targeted-differential-probe"
    )

    first, ref_samples, stim_samples = _run_pair(
        reference, stimulated, post_steps
    )
    ram_differences = _ram_diff(reference, stimulated)
    ref_state = _state_registers(reference)
    stim_state = _state_registers(stimulated)
    control_flow_diverged = first is not None
    state_diverged = ref_state != stim_state or bool(ram_differences)

    ref_snap = reference.snapshot()
    stim_snap = stimulated.snapshot()
    return {
        "mode": "pc-targeted-raw-pin-differential",
        "pin": stimulus,
        "stimulus_pc": "%04X" % target,
        "baseline_steps": baseline_steps,
        "max_pre_steps": int(max_pre_steps),
        "post_steps": post_steps,
        "baseline_equal": baseline_reference == baseline_stimulated,
        "diverged": control_flow_diverged or state_diverged,
        "control_flow_diverged": control_flow_diverged,
        "state_diverged": state_diverged,
        "first_divergence": first,
        "released": {
            "registers": _registers(reference),
            "ctu": ref_snap.get("ctu", {}),
            "timer": ref_snap.get("timer", {}),
            "row_receive": ref_snap.get("row_receive", {}),
            "rxc": ref_snap.get("rxc", {}),
        },
        "stimulated": {
            "registers": _registers(stimulated),
            "ctu": stim_snap.get("ctu", {}),
            "timer": stim_snap.get("timer", {}),
            "row_receive": stim_snap.get("row_receive", {}),
            "rxc": stim_snap.get("rxc", {}),
        },
        "ram_differences": ram_differences,
        "pc_samples": {
            "released": ref_samples,
            "stimulated": stim_samples,
        },
        "interpretation": (
            "pin response at a known firmware sampling point only; no physical "
            "phone signal identity is implied"
        ),
    }
