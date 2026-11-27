import os
from pathlib import Path
import unittest

from protel_emulator.protel_bootstrap import make_boot_bus
from protel_emulator.protel_hw import DD8822Image
from protel_emulator.protel_observed import DD8822ObservedMachine


class BankMapTest(unittest.TestCase):
    def bus(self):
        raw = bytearray(262144)
        for bank in range(8):
            raw[bank * 32768:(bank + 1) * 32768] = bytes([bank + 0x80]) * 32768
        return make_boot_bus(DD8822Image(raw))

    def test_default_keeps_existing_bootstrap_and_unwired_sram(self):
        b = self.bus()
        self.assertIsNone(b.bank_map)
        b[0x22] = 6
        self.assertEqual(b[0x200], 0x81)
        b[0x200] = 0xAA
        self.assertEqual(b[0x200], 0xAA)
        self.assertEqual(b.devices.sram.read(0x200), 0)

    def test_each_rom_selector_reads_its_own_bank_without_changing_fixed_rom(self):
        b = self.bus()
        b.enable_bank_map()
        for bank in range(8):
            b[0x22] = bank << 4
            self.assertEqual(b[0x200], bank + 0x80)
            self.assertEqual(b[0x7FFF], bank + 0x80)
            self.assertEqual(b[0x8000], 0x80)

    def test_four_sram_banks_are_independent_and_sram_is_not_seeded_from_rom(self):
        b = self.bus()
        b.enable_bank_map()
        for bank in range(4):
            b[0x22] = (bank << 4) | 6
            self.assertEqual(b[0x200], 0)
            b[0x200] = bank + 0x10
            b[0x7FFF] = bank + 0x20
        for bank in range(4):
            b[0x22] = (bank << 4) | 6
            self.assertEqual(b[0x200], bank + 0x10)
            self.assertEqual(b[0x7FFF], bank + 0x20)
        b[0x22] = 0x10
        self.assertEqual(b[0x200], 0x81)

    def test_voice_selectors_read_upper_half_without_writing_or_aliasing_unknown_banks(self):
        b = self.bus()
        b.enable_bank_map()
        before = b.image.raw
        for bank in range(4):
            b[0x22] = (bank << 4) | 8
            self.assertEqual(b[0x200], 0x84 + bank)
            self.assertEqual(b[0x7FFF], 0x84 + bank)
            self.assertEqual(b[0x8000], 0x80)
            b[0x200] = 0xAA
        self.assertEqual(b.image.raw, before)
        self.assertEqual(b.bank_map.rom_writes_ignored, 4)
        for selector in (0x48, 0x78):
            b[0x22] = selector
            self.assertEqual(b[0x200], 0xFF)

    def test_bank_switch_copy_preserves_rom_source(self):
        b = self.bus()
        b.enable_bank_map()
        rom_before = b.image.raw
        for address in range(0x1400, 0x1600):
            b[0x22] = 0x10
            value = b[address]
            b[0x22] = 6
            b[address + 0x3200] = value
        self.assertEqual(bytes(b[0x4600:0x4800]), bytes([0x81]) * 512)
        self.assertEqual(b.image.raw, rom_before)
        b[0x22] = 0x10
        self.assertEqual(b[0x4600], 0x81)
        b[0x4600] = 0x44
        self.assertEqual(b[0x4600], 0x81)
        self.assertEqual(b.bank_map.snapshot()["rom_writes_ignored"], 1)

    def test_unresolved_selectors_do_not_alias_rom_or_sram(self):
        b = self.bus()
        b.enable_bank_map()
        for selector in (0x46, 0x80, 0xFF):
            b[0x22] = selector
            self.assertEqual(b[0x200], 0xFF)
            b[0x200] = 0xAA
        snap = b.bank_map.snapshot()
        self.assertEqual(snap["unresolved_reads"], {"46": 1, "80": 1, "FF": 1})
        self.assertEqual(snap["unresolved_writes"], snap["unresolved_reads"])
        b[0x22] = 6
        self.assertEqual(b[0x200], 0)

    def test_x5_reads_the_eprom_like_x0(self):
        # The L handler selects $15 and keeps executing in the window, and
        # reads the version at $7FC0 under $05: both are the EPROM here (no
        # download E2ROM modelled). Writes are ROM writes, ignored.
        b = self.bus()
        b.enable_bank_map()
        for selector in (0x05, 0x15):
            b[0x22] = selector
            want = b.image.raw[(selector >> 4) * 0x8000 + 0x7FC0]
            self.assertEqual(b[0x7FC0], want)
            b[0x7FC0] = want ^ 0xFF
            self.assertEqual(b[0x7FC0], want)
        snap = b.bank_map.snapshot()
        self.assertEqual(snap["unresolved_reads"], {})
        self.assertEqual(snap["rom_writes_ignored"], 2)

    def test_common_stack_gpio_and_status_overlays_do_not_switch_banks(self):
        b = self.bus()
        b.enable_bank_map()
        b[0x40], b[0x1BF], b[0x1EF] = 1, 2, 3
        b[0x2D] = 0xFF
        b.drive_status_input(0x2D, 0, 2, "isolated input")
        b.ctu.drive_port(0xF2, 0, 0x48, source="test")
        for selector in (0, 0x10, 6, 0x36, 0xFF):
            b[0x22] = selector
            self.assertEqual((b[0x40], b[0x1BF], b[0x1EF]), (1, 2, 3))
            self.assertEqual(b[0xEF], 3)  # CTU stack/internal-RAM alias
            self.assertEqual(b[0x2D], 0xFD)
            self.assertEqual(b[0xF2] & 0x48, 0)

    def test_repeated_enable_is_rejected(self):
        b = self.bus()
        b.enable_bank_map()
        with self.assertRaises(ValueError):
            b.enable_bank_map()


@unittest.skipUnless(os.environ.get("KL5_DD8822_TEST_ROM"),
                     "operator-supplied DD8822 ROM required")
class RealFirmwareBankMapTest(unittest.TestCase):
    def machine(self):
        return DD8822ObservedMachine(Path(os.environ["KL5_DD8822_TEST_ROM"]).read_bytes())

    def test_normal_reset_copies_and_enters_rom_module_in_separate_sram(self):
        m = self.machine()
        m.enable_bank_map()
        # Explicit input experiments, no helper PC/scratch initialization.
        m.memory.drive_status_input(0x2D, 0, 2, "isolated boot input experiment")
        m.memory.ctu.drive_port(0xF2, 0, 0x48, source="experimental C6/C3 released")
        m.set_debug(breakpoints=[0x4689, 0xEFF4])
        for _ in range(20):
            if m.step(100000) != "step limit":
                break
        self.assertEqual(m.cpu.pc, 0x4689)
        self.assertEqual(m.memory[0x22], 6)
        self.assertEqual(m.read(0x4600, 256), m.image.raw[0x9400:0x9500])
        self.assertEqual(m.memory.devices.sram.image()[0x4600:0x5D09],
                         m.image.raw[0x9400:0xAB09])
        self.assertEqual(m.memory.bank_map.snapshot()["unresolved_reads"], {})
        self.assertEqual(m.xnet_uart_observer.valid_frames, 0)
        self.assertFalse(m.beep_observer.snapshot()["program_mode_confirmed"])

    def test_bank_map_requires_reset_and_reset_disconnects_it(self):
        m = self.machine()
        m.step(1)
        with self.assertRaises(ValueError):
            m.enable_bank_map()
        m.reset()
        m.enable_bank_map()
        self.assertTrue(m.snapshot()["bank_map"]["enabled"])
        m.reset()
        self.assertEqual(m.snapshot()["bank_map"], {"enabled": False})


if __name__ == "__main__":
    unittest.main()
