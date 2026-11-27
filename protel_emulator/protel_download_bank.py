"""Diagnostic composer for the two X28C256 Protel download EEPROMs.

DD8822's executable/initialization portion has a useful 64 KiB shape:

* EPROM offset $0000-$7FFF -> CPU high program source $8000-$FFFF
* EPROM offset $8000-$FFFF -> low-memory initialization image

The two fitted X28C256 EEPROMs also total 64 KiB. Protel documentation further
distinguishes operation from EPROM versus E2ROM/download firmware.  That makes
it useful to test whether the pair stores the same two-half program shape.

This module deliberately does NOT pick a chip order, chip-select circuit, or
boot source.  It produces both possible concatenations so a future uploaded DD
upgrade / physical-board dump can decide the ordering from evidence.
"""

from __future__ import annotations

from .protel_devices import X28C256_SIZE
from .protel_hw import EPROM_SIZE, PROGRAM_WINDOW


DOWNLOAD_PROGRAM_BYTES = 2 * X28C256_SIZE
ORDER_SLOT0_HIGH = "slot0-high-slot1-low"
ORDER_SLOT1_HIGH = "slot1-high-slot0-low"
ORDERS = (ORDER_SLOT0_HIGH, ORDER_SLOT1_HIGH)
STATUS = "hypothesis"


class DownloadBankError(ValueError):
    pass


def _chip(raw, name):
    raw = bytes(raw)
    if len(raw) != X28C256_SIZE:
        raise DownloadBankError("%s must be exactly %d bytes" %
                                (name, X28C256_SIZE))
    return raw


def program_image(slot0, slot1, ordering):
    """Return a 64 KiB high-program + low-init diagnostic image.

    The returned byte order matches the first 64 KiB of the preserved EPROM
    dump: first 32 KiB is the CPU high program source, second 32 KiB is the
    low-memory initialization half.  ``ordering`` says only which physical
    EEPROM is hypothesized to supply each half.
    """
    a = _chip(slot0, "slot0")
    b = _chip(slot1, "slot1")
    if ordering == ORDER_SLOT0_HIGH:
        return a + b
    if ordering == ORDER_SLOT1_HIGH:
        return b + a
    raise DownloadBankError("ordering must be one of: %s" % ", ".join(ORDERS))


def candidates(slot0, slot1):
    """Return both orderings; callers must not silently select one."""
    return {
        ordering: program_image(slot0, slot1, ordering)
        for ordering in ORDERS
    }


def compose_with_eprom(slot0, slot1, eprom, ordering):
    """Build an ephemeral 256 KiB execution image for a future experiment.

    Only the first 64 KiB program/initialization region is replaced. The rest
    of the operator-supplied EPROM image (including its voice/prompt region)
    remains unchanged. Nothing is written back to the private firmware file or
    to the emulated EEPROMs.

    This is intentionally a diagnostic composition operation, not proof that a
    physical Protel selects its memories this way.
    """
    eprom = bytes(eprom)
    if len(eprom) != EPROM_SIZE:
        raise DownloadBankError("reference EPROM image must be %d bytes" % EPROM_SIZE)
    out = bytearray(eprom)
    image = program_image(slot0, slot1, ordering)
    out[:PROGRAM_WINDOW] = image
    return bytes(out)


def describe():
    return {
        "status": STATUS,
        "aggregate_bytes": DOWNLOAD_PROGRAM_BYTES,
        "shape": {
            "high_program_bytes": X28C256_SIZE,
            "low_initialization_bytes": X28C256_SIZE,
        },
        "orderings": list(ORDERS),
        "auto_select": False,
        "cpu_decode": "unproven",
        "boot_select": "unproven",
        "purpose": "diagnostic downloaded-operating-program candidate",
        "reason": (
            "two fitted 32 KiB EEPROMs total the same 64 KiB as DD8822's "
            "high-program + low-initialization halves, and Protel reports "
            "EPROM versus E2ROM operating-program source"
        ),
    }
