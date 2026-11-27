"""Trace-derived DD8822 decode evidence for the X28C256 download bank.

This module records *derived* interoperability facts only; it contains no
Protel ROM bytes.  The reference DD8822 image contains two routines that issue
the Xicor X28C256 software-data-protection (SDP) disable algorithm:

    AA @ 5555
    55 @ 2AAA
    80 @ 5555
    AA @ 5555
    55 @ 2AAA
    20 @ 5555

The exact command/data sequence is defined by the X28C256 data sheet.  What is
not yet electrically proven is the complete Protel glue-logic equation that
maps CPU address/bank signals onto the two physical EEPROMs.  The structures
below therefore distinguish an exact command match from decode hypotheses.
"""

from __future__ import annotations


# X28C256 software-data-protection reset sequence, expressed at the device
# address pins (A14..A0).  These are manufacturer-defined values, not firmware
# bytes copied from the Protel image.
X28C256_SDP_DISABLE = (
    (0x5555, 0xAA),
    (0x2AAA, 0x55),
    (0x5555, 0x80),
    (0x5555, 0xAA),
    (0x2AAA, 0x55),
    (0x5555, 0x20),
)

# DD8822-derived CPU-side command addresses.  Values intentionally mirror only
# the small command tuples needed to describe the decode; no surrounding ROM
# or disassembly is stored here.
DIRECT_WINDOW_CPU_SEQUENCE = (
    (0xD555, 0xAA),
    (0xAAAA, 0x55),
    (0xD555, 0x80),
    (0xD555, 0xAA),
    (0xAAAA, 0x55),
    (0xD555, 0x20),
)

# The second DD8822 path calls its bank-selector helper with low-nibble 9 for
# command address 5555 and 8 for 2AAA.  Both CPU accesses are in $8000-$BFFF,
# so CPU A0-A13 can pass through while the selector's bit 0 is the natural
# candidate for device A14.  This is strong trace evidence, but remains a
# hypothesis until the board glue is measured/identified.
BANKED_WINDOW_CPU_SEQUENCE = (
    (0x9, 0x9555, 0xAA),
    (0x8, 0xAAAA, 0x55),
    (0x9, 0x9555, 0x80),
    (0x9, 0x9555, 0xAA),
    (0x8, 0xAAAA, 0x55),
    (0x9, 0x9555, 0x20),
)

# DD8822's memory-switch helper clears Port D bit 2 before writable high-memory
# operations and the restore helper sets it again.  Another routine switches,
# writes $FF to $FFF0-$FFF7, waits, reads back, then restores.  That makes PD2
# a strong candidate for EPROM/download-memory selection; the semantic binding
# is still marked trace-derived rather than electrically verified.
PROGRAM_SOURCE_PORT = "PORT_D"
PROGRAM_SOURCE_BIT = 2
PROGRAM_SOURCE_DOWNLOAD_LEVEL = 0
PROGRAM_SOURCE_EPROM_LEVEL = 1
PROGRAM_SOURCE_STATUS = "trace-derived-hypothesis"


def direct_device_address(cpu_address):
    """A0-A14 pass-through candidate used by the direct $D555/$AAAA path."""
    return int(cpu_address) & 0x7FFF


def banked_device_address(selector, cpu_address):
    """Candidate 16 KiB window equation for the $9555/$AAAA path.

    CPU A0-A13 provide the low 14 address bits. Selector bit 0 supplies A14.
    Selector bits 1..3 are intentionally not interpreted here.
    """
    selector = int(selector) & 0x0F
    cpu_address = int(cpu_address) & 0xFFFF
    return ((selector & 0x01) << 14) | (cpu_address & 0x3FFF)


def translate_direct_sequence():
    return tuple((direct_device_address(addr), value)
                 for addr, value in DIRECT_WINDOW_CPU_SEQUENCE)


def translate_banked_sequence():
    return tuple((banked_device_address(selector, addr), value)
                 for selector, addr, value in BANKED_WINDOW_CPU_SEQUENCE)


def decode_evidence():
    direct = translate_direct_sequence()
    banked = translate_banked_sequence()
    return {
        "sdp_disable_exact_match": (
            direct == X28C256_SDP_DISABLE and banked == X28C256_SDP_DISABLE
        ),
        "direct_window": {
            "status": "trace-derived",
            "cpu_addresses": ["%04X" % a for a, _v in DIRECT_WINDOW_CPU_SEQUENCE],
            "device_addresses": ["%04X" % a for a, _v in direct],
            "equation": "device A0-A14 = CPU A0-A14",
        },
        "banked_window": {
            "status": "hypothesis",
            "cpu_window": "8000-BFFF",
            "selector_values": [s for s, _a, _v in BANKED_WINDOW_CPU_SEQUENCE],
            "device_addresses": ["%04X" % a for a, _v in banked],
            "equation": "device A0-A13 = CPU A0-A13; device A14 = selector bit 0",
        },
        "program_source_select": {
            "status": PROGRAM_SOURCE_STATUS,
            "port": PROGRAM_SOURCE_PORT,
            "bit": PROGRAM_SOURCE_BIT,
            "download_level": PROGRAM_SOURCE_DOWNLOAD_LEVEL,
            "eprom_level": PROGRAM_SOURCE_EPROM_LEVEL,
            "evidence": (
                "DD8822 clears PD2 before writable high-memory E2ROM operations "
                "and sets PD2 when restoring the normal program mapping"
            ),
        },
    }
