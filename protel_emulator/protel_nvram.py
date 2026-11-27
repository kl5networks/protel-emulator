"""External SRAM fitted to non-flash Protel 4000/8000 boards.

Preserved board inventories identify an HM628128 (128 KiB static RAM). The
non-flash controller also carries a lithium backup supply, while later Flash
8000C material says that battery is no longer required because settings are
preserved in flash.  Taken together, that makes the HM628128 the leading
candidate for battery-backed working/configuration state on the older board.

The chip model itself is straightforward SRAM.  What is *not* known yet is the
Protel address/bank decode that exposes 128 KiB to a 64 KiB CPU.  This module
therefore models contents and persistence without inventing CPU-visible banks.
"""

from __future__ import annotations


HM628128_SIZE = 128 * 1024
HM628128_WINDOW = 0x8000
HM628128_BANKS_OF_32K = HM628128_SIZE // HM628128_WINDOW
NVRAM_ROLE_STATUS = "hypothesis"


class ProtelNvramError(ValueError):
    pass


class HM628128:
    """128 KiB byte-addressable SRAM with export/import for battery retention."""

    def __init__(self, data=None, trace=None):
        self.trace = trace if trace is not None else []
        if data is None:
            # Power-on contents of real SRAM are undefined. Zero is a
            # deterministic emulator default, not a claim about the hardware.
            self.data = bytearray(HM628128_SIZE)
            initial = "deterministic-zero"
        else:
            raw = bytes(data)
            if len(raw) != HM628128_SIZE:
                raise ProtelNvramError(
                    "HM628128 image must be %d bytes" % HM628128_SIZE
                )
            self.data = bytearray(raw)
            initial = "restored-image"
        self.trace.append({
            "kind": "hm628128-init",
            "bytes": HM628128_SIZE,
            "initial": initial,
            "role_status": NVRAM_ROLE_STATUS,
        })

    @staticmethod
    def _address(address):
        address = int(address)
        if not 0 <= address < HM628128_SIZE:
            raise ProtelNvramError("HM628128 address outside 0x00000..0x1FFFF")
        return address

    def read(self, address):
        address = self._address(address)
        value = self.data[address]
        self.trace.append({"kind": "hm628128-read", "address": address,
                           "value": value})
        return value

    def write(self, address, value):
        address = self._address(address)
        value = int(value) & 0xFF
        old = self.data[address]
        self.data[address] = value
        self.trace.append({"kind": "hm628128-write", "address": address,
                           "old": old, "value": value})
        return value

    def image(self):
        return bytes(self.data)

    def window(self, bank):
        """Return a 32 KiB diagnostic view without assigning a CPU bank latch."""
        bank = int(bank)
        if not 0 <= bank < HM628128_BANKS_OF_32K:
            raise ProtelNvramError("HM628128 32K bank must be 0..%d" %
                                   (HM628128_BANKS_OF_32K - 1))
        start = bank * HM628128_WINDOW
        return bytes(self.data[start:start + HM628128_WINDOW])

    def snapshot(self):
        return {
            "part": "HM628128",
            "size": HM628128_SIZE,
            "role": "battery-backed configuration/working-memory candidate",
            "role_status": NVRAM_ROLE_STATUS,
            "wired": False,
            "cpu_decode": "unproven",
            "32k_windows": HM628128_BANKS_OF_32K,
            "persistence": "image export/import supported; optional private virtual-phone checkpoints",
            "power_on_default": "deterministic zero in emulator; physical SRAM undefined",
        }
