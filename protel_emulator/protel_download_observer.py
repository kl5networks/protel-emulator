"""Runtime observer for trace-derived DD8822 download-memory behavior.

Static analysis identifies PD2 as a strong EPROM/download-source candidate and
finds the exact X28C256 SDP command algorithms in two access paths. This
observer turns those facts into runtime diagnostics without changing the bus:

* PD2 latch changes are labelled as candidate program-source transitions;
* writes to the repeated DD8822 selector-shadow bytes $40/$11 expose a
  low-nibble selector candidate without assigning board glue semantics;
* selector 8/9 + CPU $8000-$BFFF is translated through the trace-derived 16 KiB
  banked path;
* selector 0 + CPU $8000-$FFFF is translated through the direct A0-A14 path;
* the manufacturer-defined six-write SDP-disable sequence is recognized
  separately on each path.

Crucially, the observer never writes an X28C256 device and never changes what
the CPU reads. That keeps trace evidence separate from emulation behavior until
the remaining physical-chip ordering / glue logic is proven.
"""

from __future__ import annotations

from collections import deque

from .protel_download_decode import (
    PROGRAM_SOURCE_BIT,
    PROGRAM_SOURCE_DOWNLOAD_LEVEL,
    PROGRAM_SOURCE_EPROM_LEVEL,
    PROGRAM_SOURCE_STATUS,
    X28C256_SDP_DISABLE,
    banked_device_address,
    direct_device_address,
)
from .protel_hw import REG_PORT_D


SELECTOR_SHADOW_ADDRESSES = (0x0040, 0x0011)


class DownloadDecodeObserver:
    WINDOW = len(X28C256_SDP_DISABLE)

    def __init__(self, trace=None):
        self.trace = trace if trace is not None else []
        self.recent_writes = {
            "direct": deque(maxlen=self.WINDOW),
            "banked": deque(maxlen=self.WINDOW),
        }
        self.source_level = PROGRAM_SOURCE_EPROM_LEVEL
        self.source = "eprom-candidate"
        self.selector_candidate = None
        self.selector_shadow = {address: None for address in SELECTOR_SHADOW_ADDRESSES}
        self.selector_updates = 0
        self.candidate_writes = 0
        self.path_writes = {"direct": 0, "banked": 0}
        self.sdp_disable_matches = 0
        self.path_matches = {"direct": 0, "banked": 0}
        self.transitions = 0
        self.last_candidate_write = None

    @staticmethod
    def _level(value):
        return 1 if (int(value) & (1 << PROGRAM_SOURCE_BIT)) else 0

    def _set_source_from_port(self, value):
        level = self._level(value)
        if level == PROGRAM_SOURCE_DOWNLOAD_LEVEL:
            source = "download-candidate"
        elif level == PROGRAM_SOURCE_EPROM_LEVEL:
            source = "eprom-candidate"
        else:  # binary today, retained to make the evidence contract explicit
            source = "unknown"
        changed = level != self.source_level or source != self.source
        self.source_level = level
        self.source = source
        if changed:
            self.transitions += 1
            self.trace.append({
                "kind": "program-source-candidate",
                "status": PROGRAM_SOURCE_STATUS,
                "port": "PORT_D",
                "bit": PROGRAM_SOURCE_BIT,
                "level": level,
                "source": source,
                "transitions": self.transitions,
            })

    def _selector_shadow_write(self, address, value):
        address = int(address) & 0xFFFF
        value = int(value) & 0xFF
        self.selector_shadow[address] = value
        # DD8822's helper writes the same bank byte to $40 and $11. Record the
        # low nibble as a *candidate* immediately, but expose whether the two
        # shadows agree so a later hardware binding need not assume either
        # address independently drives the glue logic.
        self.selector_candidate = value & 0x0F
        self.selector_updates += 1
        peer_values = [v for v in self.selector_shadow.values() if v is not None]
        shadows_agree = len(peer_values) == len(self.selector_shadow) and len(set(peer_values)) == 1
        self.trace.append({
            "kind": "download-selector-candidate",
            "address": address,
            "value": value,
            "selector": self.selector_candidate,
            "shadow_agreement": shadows_agree,
            "updates": self.selector_updates,
        })

    def _translate(self, cpu_address):
        cpu_address = int(cpu_address) & 0xFFFF
        if self.source != "download-candidate":
            return None
        selector = self.selector_candidate
        if selector in (0x8, 0x9) and 0x8000 <= cpu_address <= 0xBFFF:
            return "banked", banked_device_address(selector, cpu_address)
        if selector == 0 and 0x8000 <= cpu_address <= 0xFFFF:
            return "direct", direct_device_address(cpu_address)
        return None

    def _candidate_write(self, cpu_address, value):
        translated = self._translate(cpu_address)
        if translated is None:
            self.trace.append({
                "kind": "x28c256-unresolved-write",
                "status": "observed-not-applied",
                "cpu_address": int(cpu_address) & 0xFFFF,
                "value": int(value) & 0xFF,
                "source": self.source,
                "selector": self.selector_candidate,
            })
            return False
        path, device_address = translated
        value = int(value) & 0xFF
        pair = (device_address, value)
        self.recent_writes[path].append(pair)
        self.candidate_writes += 1
        self.path_writes[path] += 1
        self.last_candidate_write = {
            "path": path,
            "cpu_address": int(cpu_address) & 0xFFFF,
            "device_address": device_address,
            "value": value,
            "selector": self.selector_candidate,
        }
        self.trace.append({
            "kind": "x28c256-candidate-write",
            "status": "observed-not-applied",
            "path": path,
            "cpu_address": int(cpu_address) & 0xFFFF,
            "device_address": device_address,
            "value": value,
            "selector": self.selector_candidate,
            "source": self.source,
        })
        if tuple(self.recent_writes[path]) == X28C256_SDP_DISABLE:
            self.sdp_disable_matches += 1
            self.path_matches[path] += 1
            self.trace.append({
                "kind": "x28c256-sdp-disable-match",
                "status": "observed-not-applied",
                "path": path,
                "matches": self.sdp_disable_matches,
                "path_matches": self.path_matches[path],
            })
        return True

    def observe(self, event):
        """Consume one bus/CTU trace event; return True if it was relevant."""
        kind = str(event.get("kind", ""))
        address = int(event.get("address", -1))
        if kind == "ctu-write" and address == REG_PORT_D:
            self._set_source_from_port(event.get("value", 0xFF))
            return True
        if kind == "ram-write" and address in SELECTOR_SHADOW_ADDRESSES:
            self._selector_shadow_write(address, event.get("value", 0))
            return True
        if kind == "rom-write" and self.source == "download-candidate":
            if 0x8000 <= address <= 0xFFFF:
                return self._candidate_write(address, event.get("value", 0))
        return False

    def observe_all(self, events):
        return sum(1 for event in events if self.observe(event))

    def snapshot(self):
        return {
            "status": "observer-only",
            "program_source_status": PROGRAM_SOURCE_STATUS,
            "source": self.source,
            "source_level": self.source_level,
            "source_port": "PORT_D",
            "source_bit": PROGRAM_SOURCE_BIT,
            "transitions": self.transitions,
            "selector_candidate": self.selector_candidate,
            "selector_updates": self.selector_updates,
            "selector_shadow": {"%04X" % a: v for a, v in self.selector_shadow.items()},
            "candidate_writes": self.candidate_writes,
            "path_writes": dict(self.path_writes),
            "sdp_disable_matches": self.sdp_disable_matches,
            "path_matches": dict(self.path_matches),
            "last_candidate_write": dict(self.last_candidate_write)
                if self.last_candidate_write else None,
            "recent_device_writes": {
                path: [{"address": address, "value": value}
                       for address, value in writes]
                for path, writes in self.recent_writes.items()
            },
            "writes_applied_to_eeprom": False,
            "memory_mapping_changed": False,
        }
