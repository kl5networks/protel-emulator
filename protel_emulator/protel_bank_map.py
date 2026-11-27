"""Explicit DD8822 low-window ROM/SRAM bank experiment.

$F965 alternates $22=$10 while reading a ROM module and $22=$06 while
writing its executable SRAM copy. The module table at EPROM offset $09300
supports the $10 -> second 32 KiB ROM interpretation. $FA50 and $FA99
support four SRAM selectors $06/$16/$26/$36. Complete board glue, the common
prefix boundary, and keyed $20/$21 commands remain unverified.

This model never seeds SRAM from ROM. Unresolved selectors read open-bus $FF
and ignore writes; their counts stay visible instead of aliasing a device.
"""

from collections import Counter


class DD8822BankMap:
    START = 0x0200
    STOP = 0x8000
    STRIDE = 0x8000

    def __init__(self, bus):
        self.bus = bus
        self.reads = Counter()
        self.writes = Counter()
        self.unresolved_reads = Counter()
        self.unresolved_writes = Counter()
        self.rom_writes_ignored = 0
        bus.devices.bindings["low_window_banks"] = {
            "status": "experimental", "selector": "$22",
            "window": "$0200-$7FFF", "rom_family": "$x0",
            "voice_rom_family": "$x8", "voice_rom_offset": 0x20000,
            "sram_selectors": ["06", "16", "26", "36"],
            "physical_decode_verified": False,
        }
        bus.trace.append({"kind": "dd8822-bank-map-enable", **self.snapshot()})

    def contains(self, address):
        return self.START <= address < self.STOP

    def decode(self, address):
        selector = self.bus.low_ram[0x22]
        family, bank = selector & 15, selector >> 4
        offset = bank * self.STRIDE + address
        if family == 0 and bank < 8:
            return selector, "eprom", offset
        # $x5 (2026-10-06): the L handler selects $15 through the stub at
        # $0060 (STA $F3 / STX $22 / RTS) and goes on executing at $10D9 in
        # this window, and $B2A6 reads the version string at $7FC0 under $05.
        # Code that keeps running after the switch means the window still
        # shows EPROM bank 1, so $x5 is read as the EPROM -- a board with no
        # download E2ROM in the window. Unmapped, the CPU fell through open
        # bus to a reset and every KL5-Net download stalled at L. The real
        # board's L said `02 02` and "2653E" where this one says `00 00` and
        # the EPROM's "0000R" twice (RESEARCH.md): its E2ROM pair, which is
        # not modelled. Hypothesis, like the rest of this table.
        if family == 5 and bank < 8:
            return selector, "eprom", offset
        # Voice metadata/ROM playback selects $08/$18/$28/$38. The image's
        # upper 128 KiB contains packed voice data; this remains an explicit
        # decode hypothesis, like the module-copy mapping above.
        if family == 8 and bank < 4:
            return selector, "eprom", 0x20000 + offset
        if family == 6 and bank < 4:
            return selector, "sram", offset
        return selector, "unresolved", None

    def read(self, address):
        selector, device, offset = self.decode(address)
        self.reads[selector] += 1
        if device == "eprom":
            value = self.bus.image.raw[offset]
        elif device == "sram":
            value = self.bus.devices.sram.read(offset)
        else:
            self.unresolved_reads[selector] += 1
            value = 0xFF
        self.bus.trace.append({"kind": "dd8822-bank-read", "address": address,
                               "selector": selector, "device": device,
                               "device_address": offset, "value": value,
                               "status": "experimental"})
        return value

    def write(self, address, value):
        selector, device, offset = self.decode(address)
        self.writes[selector] += 1
        if device == "sram":
            self.bus.devices.sram.write(offset, value)
        elif device == "eprom":
            self.rom_writes_ignored += 1
        else:
            self.unresolved_writes[selector] += 1
        self.bus.trace.append({"kind": "dd8822-bank-write", "address": address,
                               "selector": selector, "device": device,
                               "device_address": offset, "value": value,
                               "applied": device == "sram", "status": "experimental"})

    @staticmethod
    def counts(counter):
        return {"%02X" % k: v for k, v in sorted(counter.items())}

    def snapshot(self):
        return {"enabled": True, "status": "experimental",
                "selector_address": "$22", "selector": "%02X" % self.bus.low_ram[0x22],
                "window": "$0200-$7FFF", "common_prefix": "$0000-$01FF",
                "rom_banks": 8, "sram_banks": 4, "bank_bytes": self.STRIDE,
                "voice_rom_family": "$x8", "voice_rom_offset": 0x20000,
                "reads_by_selector": self.counts(self.reads),
                "writes_by_selector": self.counts(self.writes),
                "unresolved_reads": self.counts(self.unresolved_reads),
                "unresolved_writes": self.counts(self.unresolved_writes),
                "rom_writes_ignored": self.rom_writes_ignored,
                "physical_decode_verified": False, "write_gate_modeled": False,
                "limitations": "common prefix and upper ROM selectors inferred; $20/$21 gates and other devices unresolved"}
