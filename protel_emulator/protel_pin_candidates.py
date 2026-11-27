"""Static DD8822 GPIO observations used to prioritize raw-pin experiments.

These are derived from the operator-supplied reference ROM.  They describe
*how firmware treats a CTU pin*, not what the Protel PCB connects to it.
No entry in this table is a HOOK/PROGRAM/DTMF/etc. assignment.
"""

from __future__ import annotations


DD8822_PIN_CANDIDATES = (
    {
        "port": "D",
        "bit": 2,
        "electrical_role": "input",
        "observations": [
            "$807A preserves PD2 while forcing PD0/PD1 high",
            "$1B95 reads PORT_D and explicitly tests bit 2",
        ],
        "why_probe": (
            "PD0/PD1 behave as outputs while PD2 is preserved and later sampled, "
            "making PD2 the clearest dedicated Port-D input candidate"
        ),
        "semantic_identity": "unknown",
    },
    {
        "port": "C",
        "bit": 4,
        "electrical_role": "sampled input candidate",
        "observations": [
            "$C065/$C085/$C0C2 repeatedly sample PC4",
            "the PC4 path includes bounded wait/debounce behavior",
            "the containing routine is reached from periodic timer housekeeping",
        ],
        "why_probe": "steady-state transitions are deliberately filtered before firmware acts",
        "semantic_identity": "unknown",
    },
    {
        "port": "C",
        "bit": 6,
        "electrical_role": "startup/health input candidate",
        "observations": [
            "$8154 and $818D test PC6 during early startup",
            "$94A0 samples PC6, delays, samples again, and returns to $8002 if it remains low",
        ],
        "why_probe": "a sustained low level has a strong, easy-to-detect control-flow consequence",
        "semantic_identity": "unknown",
    },
    {
        "port": "C",
        "bit": 0,
        "electrical_role": "edge/pulse input candidate",
        "observations": [
            "$B67C/$B6AC/$B71F read PORT_C then shift PC0 into carry",
            "surrounding state tracks transitions/timing rather than a one-shot level check",
        ],
        "why_probe": "edge timing makes this a useful event-driven input candidate",
        "semantic_identity": "unknown",
    },
    {
        "port": "C",
        "bit": 7,
        "electrical_role": "edge/pulse input candidate",
        "observations": [
            "$D367 samples PC7 through BIT/negative-flag behavior",
            "$47BD-$481A repeatedly sample PORT_C in a pulse/interval collection path",
        ],
        "why_probe": "firmware contains repeated timing-oriented Port-C sampling involving the high bit",
        "semantic_identity": "unknown",
    },
    {
        "port": "C",
        "bit": 3,
        "electrical_role": "sampled input candidate",
        "observations": [
            "$9502, $A113, $A178 and $F07D mask PORT_C with $08",
        ],
        "why_probe": "multiple independent decision paths inspect the same physical bit",
        "semantic_identity": "unknown",
    },
)


def pin_candidates():
    """Return JSON-safe copies so callers cannot mutate the evidence table."""
    return [
        {
            **row,
            "observations": list(row["observations"]),
        }
        for row in DD8822_PIN_CANDIDATES
    ]
