"""Rank raw G65SC151 GPIO pins by DD8822 differential response.

This module intentionally answers only an electrical/software question:
"does forcing this CTU pin low change DD8822 execution in this window?" It
never turns that response into a semantic label such as hook, PROGRAM, coin or
DTMF. A semantic board binding still requires independent evidence.
"""

from __future__ import annotations

from .protel_gpio import PORT_VALID_MASK
from .protel_hw import REGISTER_NAMES
from .protel_pin_probe import differential_probe
from .protel_rxc import DD8822ReceiveMachine


DEFAULT_PRE_STEPS = 0
DEFAULT_POST_STEPS = 5000


def candidate_pins():
    """Return every physically implemented GPIO bit on the CTU."""
    out = []
    for address in sorted(PORT_VALID_MASK):
        mask = PORT_VALID_MASK[address]
        for bit in range(8):
            if mask & (1 << bit):
                out.append({
                    "address": address,
                    "port": REGISTER_NAMES[address],
                    "bit": bit,
                })
    return out


def rank_probe_results(results):
    """Put the earliest/strongest observable responses first.

    The score is diagnostic only. Earlier control-flow divergence is stronger
    than a late divergence; RAM differences break ties. Non-diverging pins are
    retained at the end so a sweep is auditable rather than silently filtered.
    """
    def key(row):
        divergence = row.get("first_divergence") or {}
        index = divergence.get("index")
        if index is None:
            index = 1 << 30
        ram = len(row.get("ram_differences") or [])
        pin = row.get("pin") or {}
        return (
            0 if row.get("diverged") else 1,
            int(index),
            -ram,
            str(pin.get("port", "")),
            int(pin.get("bit", 0)),
        )
    return sorted(list(results), key=key)


def sweep_gpio(rom, pre_steps=DEFAULT_PRE_STEPS,
               post_steps=DEFAULT_POST_STEPS, level=0,
               machine_factory=DD8822ReceiveMachine,
               probe_func=differential_probe):
    """Run one fresh differential pair for each implemented CTU GPIO pin."""
    rows = []
    for pin in candidate_pins():
        result = probe_func(
            rom,
            pin["address"],
            pin["bit"],
            level=level,
            pre_steps=pre_steps,
            post_steps=post_steps,
            machine_factory=machine_factory,
        )
        result["candidate"] = {
            "port": pin["port"],
            "address": "%04X" % pin["address"],
            "bit": pin["bit"],
        }
        rows.append(result)

    ranked = rank_probe_results(rows)
    responsive = sum(1 for row in ranked if row.get("diverged"))
    return {
        "mode": "raw-gpio-differential-sweep",
        "level": 1 if int(level) else 0,
        "pre_steps": int(pre_steps),
        "post_steps": int(post_steps),
        "pins_tested": len(ranked),
        "responsive_pins": responsive,
        "results": ranked,
        "interpretation": (
            "response ranking only; no result identifies the physical Protel "
            "signal connected to a CTU pin"
        ),
    }
