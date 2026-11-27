"""Paired sequential host sessions through the ROM, with explicit rate changes.

Supplied control bytes remain anonymous experiments. No result parser,
carrier state, firmware RAM or program counter is supplied by this bench.
"""

DEFAULT_SESSION_COMMAND = "AT&D0S7=1A"
DEFAULT_CHECKPOINTS = (3_600_000, 5_300_000, 6_300_000)


def validate_session_options(*, command=DEFAULT_SESSION_COMMAND, final_command="ATH",
                             bit_cycles=746, post_bit_cycles=2984, start_cycle=100_000,
                             escape_cycle=4_000_000, final_cycle=5_400_000,
                             checkpoints=DEFAULT_CHECKPOINTS, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error

    commands = (command, final_command)
    if any(not isinstance(c, str) or not 1 <= len(c) <= 255
           or any(not 32 <= ord(ch) <= 126 for ch in c) for c in commands):
        raise UPMS1200Error("session commands must be 1..255 printable ASCII characters")
    if (any(type(n) is not int or not 128 <= n <= 32768 for n in (bit_cycles, post_bit_cycles))
            or not isinstance(checkpoints, (list, tuple)) or len(checkpoints) != 3
            or any(type(n) is not int or not 1 <= n <= 10_000_000
                   for n in (start_cycle, escape_cycle, final_cycle, *checkpoints))
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error("session needs bounded integer bit periods, three CPU-cycle checkpoints and 1..2000000 steps per checkpoint")
    if not (start_cycle + (len(command) + 1) * 12 * bit_cycles <= checkpoints[0]
            < escape_cycle and escape_cycle + 3 * 12 * max(bit_cycles, post_bit_cycles)
            < checkpoints[1] < final_cycle < checkpoints[2]):
        raise UPMS1200Error("session deadlines must separate the initial command, escape frames and final command")


def _checkpoint(machine, deadline, budget):
    from .upms1200 import MAX_STEPS

    remaining = budget
    while machine.cpu.processorCycles < deadline and remaining:
        chunk = min(remaining, MAX_STEPS)
        before = machine.instructions
        machine.run(chunk, stop_cycle=deadline)
        remaining -= machine.instructions - before
        if machine.stop_reason != "instruction-budget":
            break
    return {"requested_cpu_cycle": deadline,
            "deadline_reached": machine.cpu.processorCycles >= deadline,
            "instruction_boundary_overshoot": max(0, machine.cpu.processorCycles - deadline),
            **machine.report()}


def probe_session_matrix(raw, *, command=DEFAULT_SESSION_COMMAND, final_command="ATH",
                         bit_cycles=746, post_bit_cycles=2984, start_cycle=100_000,
                         escape_cycle=4_000_000, final_cycle=5_400_000,
                         checkpoints=DEFAULT_CHECKPOINTS, checkpoint_steps=2_000_000,
                         control_values=None, control_changes=(), pin_events=()):
    """Fresh reset per case; identical inputs except explicit post-answer rate.

    Checkpoints stop at instruction boundaries, never repair a pending frame.
    A rejected rate switch or unfinished checkpoint is an observed result.
    """
    from .upms1200 import UPMS1200Error, UPMS1200Machine

    validate_session_options(command=command, final_command=final_command,
        bit_cycles=bit_cycles, post_bit_cycles=post_bit_cycles, start_cycle=start_cycle,
        escape_cycle=escape_cycle, final_cycle=final_cycle, checkpoints=checkpoints,
        checkpoint_steps=checkpoint_steps)
    if not isinstance(control_changes, (tuple, list)) or not isinstance(pin_events, (tuple, list)):
        raise UPMS1200Error("session stimuli must be lists or tuples")
    cases = []
    for condition, rate in (("fixed-host-period", bit_cycles), ("changed-host-period", post_bit_cycles)):
        machine = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
        host = machine.attach_host_serial(bit_cycles)
        inputs = machine.attach_control_inputs({2: 255} if control_values is None else control_values)
        try:
            host.queue(command.encode("ascii") + b"\r", start_cycle=start_cycle)
            if control_changes:
                inputs.queue(control_changes)
            if pin_events:
                machine.attach_call_pins().queue(pin_events)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        row = {"condition": condition, "post_answer_bit_cycles": rate, "checkpoints": [],
               "session_stop_reason": "not-run", "boundary_error": None}
        checkpoint = _checkpoint(machine, checkpoints[0], checkpoint_steps)
        row["checkpoints"].append({"label": "after-answer-wait", **checkpoint})
        if checkpoint["deadline_reached"]:
            try:
                host.set_bit_cycles(rate)
                host.queue(b"+++", start_cycle=escape_cycle)
                host.queue(final_command.encode("ascii") + b"\r", start_cycle=final_cycle)
            except ValueError as exc:
                row["boundary_error"] = str(exc)
                row["session_stop_reason"] = "host-frame-boundary-rejected"
            else:
                for label, deadline in zip(("after-escape-wait", "after-final-command"), checkpoints[1:]):
                    checkpoint = _checkpoint(machine, deadline, checkpoint_steps)
                    row["checkpoints"].append({"label": label, **checkpoint})
                    if not checkpoint["deadline_reached"]:
                        break
                row["session_stop_reason"] = "all-checkpoints-reached" if len(row["checkpoints"]) == 3 and checkpoint["deadline_reached"] else "checkpoint-unfinished"
        else:
            row["session_stop_reason"] = "checkpoint-unfinished"
        cases.append(row)
    return {"scope": "sequential host/control experiment; no audio or hardware interop proved",
            "command": command, "final_command": final_command,
            "scheduled_host_bursts": [{"cpu_cycle": start_cycle, "data_hex": (command + "\r").encode().hex()},
                {"cpu_cycle": escape_cycle, "data_hex": b"+++".hex()},
                {"cpu_cycle": final_cycle, "data_hex": (final_command + "\r").encode().hex()}],
            "checkpoint_steps_limit": checkpoint_steps,
            "rate_selection": "operator-supplied; no automatic reply/firmware-state interpretation",
            "cases": cases}
