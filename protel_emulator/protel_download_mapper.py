"""Experimental two-X28C256 address mapper derived from DD8822 writes.

This component is deliberately NOT the live instruction-fetch map yet.  It
reproduces the two EEPROM access paths visible in DD8822 so the decode can be
tested against correct X28C256 SDP behavior before the emulator lets a mapping
choice replace EPROM during CPU execution.

Observed paths while DD8822 has driven Port-D bit 2 low:

* selector 8/9 + CPU $8000-$BFFF -> one X28C256 through a 16 KiB window;
  selector bit 0 supplies device A14.
* selector 0 + CPU $8000-$FFFF -> the other X28C256 with CPU A0-A14 passed
  through directly.

Physical chip ordering remains intentionally anonymous as ``banked`` and
``direct``.  The board/schematic can later name which socket is which without
changing the decode model.
"""

from __future__ import annotations

from .protel_download_decode import (
    PROGRAM_SOURCE_DOWNLOAD_LEVEL,
    PROGRAM_SOURCE_EPROM_LEVEL,
    banked_device_address,
    direct_device_address,
)
from .protel_x28_sdp import X28C256SDP


MAPPER_STATUS = "experimental-trace-derived"


class DownloadMapperError(ValueError):
    pass


class ExperimentalDownloadMapper:
    """CPU-write/read adapter for the two trace-derived EEPROM paths."""

    def __init__(self, trace=None, banked_data=None, direct_data=None,
                 software_protected=False):
        self.trace = trace if trace is not None else []
        self.banked = X28C256SDP(
            data=banked_data,
            trace=self.trace,
            software_protected=software_protected,
        )
        self.direct = X28C256SDP(
            data=direct_data,
            trace=self.trace,
            software_protected=software_protected,
        )
        self.selector = 0
        self.pd2_level = PROGRAM_SOURCE_EPROM_LEVEL
        self.trace.append({
            "kind": "download-map-init",
            "status": MAPPER_STATUS,
            "pd2": self.pd2_level,
            "selector": self.selector,
        })

    @property
    def download_selected(self):
        return self.pd2_level == PROGRAM_SOURCE_DOWNLOAD_LEVEL

    def set_pd2(self, level, source="trace-derived"):
        level = 1 if int(level) else 0
        old = self.pd2_level
        self.pd2_level = level
        self.trace.append({
            "kind": "download-map-source",
            "old": old,
            "level": level,
            "download_selected": self.download_selected,
            "source": str(source),
        })
        return self.download_selected

    def set_selector(self, value, source="dd8822-bank-helper"):
        old = self.selector
        self.selector = int(value) & 0x0F
        self.trace.append({
            "kind": "download-map-selector",
            "old": old,
            "value": self.selector,
            "source": str(source),
        })
        return self.selector

    def translate(self, cpu_address):
        """Return ``(path, chip, device_address)`` or None when not decoded."""
        if not self.download_selected:
            return None
        address = int(cpu_address) & 0xFFFF

        # DD8822's selector 8/9 command stream keeps CPU accesses in the lower
        # 16 KiB of the high address half.  Selector bit 0 supplies A14.
        if self.selector in (0x8, 0x9) and 0x8000 <= address <= 0xBFFF:
            return ("banked", self.banked,
                    banked_device_address(self.selector, address))

        # With selector 0 DD8822 sends the second X28C256 command stream through
        # CPU addresses whose low 15 bits are already the device address.
        if self.selector == 0 and 0x8000 <= address <= 0xFFFF:
            return ("direct", self.direct, direct_device_address(address))

        return None

    def write_cpu(self, cpu_address, value):
        translated = self.translate(cpu_address)
        if translated is None:
            self.trace.append({
                "kind": "download-map-unhandled-write",
                "cpu_address": int(cpu_address) & 0xFFFF,
                "value": int(value) & 0xFF,
                "selector": self.selector,
                "pd2": self.pd2_level,
            })
            return None
        path, chip, device_address = translated
        result = chip.bus_write(device_address, value)
        self.trace.append({
            "kind": "download-map-write",
            "path": path,
            "cpu_address": int(cpu_address) & 0xFFFF,
            "device_address": device_address,
            "value": int(value) & 0xFF,
            "result": result,
            "selector": self.selector,
        })
        return result

    def read_cpu(self, cpu_address):
        translated = self.translate(cpu_address)
        if translated is None:
            return None
        path, chip, device_address = translated
        value = chip.read(device_address)
        self.trace.append({
            "kind": "download-map-read",
            "path": path,
            "cpu_address": int(cpu_address) & 0xFFFF,
            "device_address": device_address,
            "value": value,
            "selector": self.selector,
        })
        return value

    def snapshot(self):
        return {
            "status": MAPPER_STATUS,
            "enabled_for_cpu_execution": False,
            "pd2_level": self.pd2_level,
            "download_selected": self.download_selected,
            "selector": self.selector,
            "paths": {
                "banked": self.banked.snapshot(),
                "direct": self.direct.snapshot(),
            },
            "ordering": "physical X28C256 socket identity unproven",
            "selector_decode": (
                "8/9 -> banked 16K path; 0 -> direct A0-A14 path; "
                "other selector values intentionally unresolved"
            ),
        }
