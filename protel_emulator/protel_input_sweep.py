"""Bounded response sweep for unresolved DD8822 HOOK/PROGRAM candidates.

This module builds ordered pin pairs from the static raw-GPIO candidate table
and runs the fresh-machine PROGRAM-entry experiment for each pair. Results are
sorted by *observable firmware response*, not by semantic confidence:

1. additional valid candidate TX frames;
2. additional 73K212L control transactions;
3. any overall behavior change;
4. CPU divergence;
5. amount of low-RAM divergence.

That ordering is only a lab-work prioritization aid. A top result does not mean
those pins are physically HOOK/PROGRAM; it tells us which pair deserves the
next independent PCB/behavior check.
"""

from __future__ import annotations

from .protel_input_experiment import program_entry_experiment
from .protel_pin_candidates import pin_candidates
from .protel_pin_probe import PinProbeError


MAX_CANDIDATES = 8
MAX_PAIRS = 40


def _candidate_id(row):
    return "%s%d" % (str(row.get("port", "")).upper(), int(row.get("bit", -1)))


def ordered_candidate_pairs(rows=None, candidate_limit=6, pair_limit=30):
    rows = list(pin_candidates() if rows is None else rows)
    candidate_limit = max(1, min(int(candidate_limit), MAX_CANDIDATES, len(rows)))
    pair_limit = max(1, min(int(pair_limit), MAX_PAIRS))
    selected = rows[:candidate_limit]
    out = []
    for hook in selected:
        for program in selected:
            if _candidate_id(hook) == _candidate_id(program):
                continue
            out.append((hook, program))
            if len(out) >= pair_limit:
                return out
    return out


def _response_key(row):
    # Sort high-response cases first. Use absolute deltas for control activity
    # because a hypothesis can suppress an existing path as meaningfully as it
    # can create a new one. TX frames remain directional because the manager
    # call-in goal specifically needs newly emitted firmware traffic.
    delta = row.get("observer_delta") or {}
    return (
        max(0, int(delta.get("tx_valid_frames", 0))),
        abs(int(delta.get("modem_control_transactions", 0))),
        1 if row.get("behavior_changed") else 0,
        1 if row.get("cpu_diverged") else 0,
        int(row.get("ram_difference_count", 0)),
    )


def sweep_program_entry_candidates(
        rom,
        pre_steps=25000,
        phase_steps=500,
        post_steps=25000,
        candidate_limit=6,
        pair_limit=30,
        rows=None,
        experiment_fn=program_entry_experiment):
    """Run ordered HOOK/PROGRAM electrical hypotheses and prioritize response."""
    pairs = ordered_candidate_pairs(
        rows=rows,
        candidate_limit=candidate_limit,
        pair_limit=pair_limit,
    )
    results = []
    errors = []
    for hook, program in pairs:
        try:
            result = experiment_fn(
                rom,
                hook["port"], hook["bit"],
                program["port"], program["bit"],
                True, True,
                pre_steps, phase_steps, post_steps,
            )
        except (PinProbeError, ValueError, TypeError) as exc:
            errors.append({
                "hook": _candidate_id(hook),
                "program": _candidate_id(program),
                "error": str(exc),
            })
            continue

        row = {
            "hook": {
                "id": _candidate_id(hook),
                "port": hook["port"],
                "bit": hook["bit"],
                "observations": list(hook.get("observations", [])),
                "semantic_identity": "unknown",
            },
            "program": {
                "id": _candidate_id(program),
                "port": program["port"],
                "bit": program["bit"],
                "observations": list(program.get("observations", [])),
                "semantic_identity": "unknown",
            },
            "behavior_changed": bool(result.get("behavior_changed")),
            "cpu_diverged": bool(result.get("cpu_diverged")),
            "observer_delta": dict(result.get("observer_delta") or {}),
            "ram_difference_count": len(result.get("ram_differences") or []),
            "reference_cpu": (result.get("reference") or {}).get("cpu", {}),
            "stimulated_cpu": (result.get("stimulated") or {}).get("cpu", {}),
        }
        results.append(row)

    results.sort(key=_response_key, reverse=True)
    for index, row in enumerate(results, 1):
        row["response_priority"] = index
        row["response_key"] = {
            "new_valid_tx_frames": max(
                0, int(row["observer_delta"].get("tx_valid_frames", 0))
            ),
            "modem_control_delta_abs": abs(
                int(row["observer_delta"].get("modem_control_transactions", 0))
            ),
            "behavior_changed": row["behavior_changed"],
            "cpu_diverged": row["cpu_diverged"],
            "ram_difference_count": row["ram_difference_count"],
        }

    return {
        "mode": "program-entry-candidate-response-sweep",
        "status": "experimental",
        "pairs_requested": len(pairs),
        "pairs_completed": len(results),
        "errors": errors,
        "budgets": {
            "pre_steps": int(pre_steps),
            "phase_steps": int(phase_steps),
            "post_steps": int(post_steps),
        },
        "results": results,
        "interpretation": (
            "response_priority orders electrical hypotheses by observable "
            "firmware response only; it is not a probability, confidence "
            "score, or physical HOOK/PROGRAM identification"
        ),
    }
