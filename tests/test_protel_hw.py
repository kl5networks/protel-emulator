import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_hw import (  # noqa: E402
    CTRL_TIMER_IRQ,
    DD8822Bus,
    DD8822Image,
    EPROM_SIZE,
    G65SC151_VECTORS,
    REG_CONTROL,
    REG_PORT_A,
    REG_PORT_D,
    REG_ROW_RX_HI,
    REG_ROW_RX_LO,
    REG_TIMER_HI,
    REG_TIMER_LO,
)


class DD8822ImageTest(unittest.TestCase):
    def image(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        vectors = {
            "nmi": 0xF86A,
            "reset": 0xFE47,
            "row_receive": 0xD345,
            "external": 0xF88F,
            "timer": 0xF297,
            "break": 0xFE4A,
        }
        for name, target in vectors.items():
            cpu = G65SC151_VECTORS[name]
            off = cpu - 0x8000
            raw[off] = target & 0xFF
            raw[off + 1] = target >> 8
        # DD8822 reset target is a JMP $8002 trampoline.
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        raw[0x8000 + 0x0AB4] = 0xA5
        raw[0x20000] = 0x55
        return DD8822Image(bytes(raw)), vectors

    def test_g65sc151_external_vectors_are_not_standard_65c02_reset(self):
        image, vectors = self.image()
        got = image.vectors().as_dict()
        self.assertEqual(got["reset"], vectors["reset"])
        self.assertEqual(got["timer"], vectors["timer"])
        self.assertEqual(got["break"], vectors["break"])
        self.assertEqual(G65SC151_VECTORS["reset"], 0xFFEE)
        self.assertNotEqual(G65SC151_VECTORS["reset"], 0xFFFC)
        self.assertEqual(image.reset_trampoline_target(), 0x8002)

    def test_image_regions_stay_separate(self):
        image, _ = self.image()
        self.assertEqual(image.low_image_byte(0x0AB4), 0xA5)
        self.assertEqual(image.voice[0], 0x55)
        self.assertEqual(len(image.high_rom), 0x8000)
        self.assertEqual(len(image.low_image), 0x8000)
        self.assertEqual(len(image.voice), 0x20000)


class BusTest(unittest.TestCase):
    def setUp(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        raw[0x8000 + 0x0AB4] = 0xA5
        self.trace = []
        self.bus = DD8822Bus(DD8822Image(bytes(raw)), self.trace,
                             low_image_overlay=True)

    def test_io_ports_reset_high_and_are_traceable(self):
        self.assertEqual(self.bus[REG_PORT_A], 0xFF)
        self.assertEqual(self.bus[REG_PORT_D], 0xFF)
        self.bus[REG_PORT_A] = 0x7F
        self.bus[REG_CONTROL] = 0x20
        self.assertEqual(self.bus[REG_PORT_A], 0x7F)
        self.assertEqual(self.bus.ctu.snapshot()["control"], 0x20)
        self.assertTrue(self.bus.ctu.snapshot()["bus_active"])
        self.assertTrue(any(e.get("kind") == "ctu-write" for e in self.trace))

    def test_internal_ram_zero_page_and_stack_alias_each_other(self):
        self.bus[0x00C0] = 0x42
        self.assertEqual(self.bus[0x01C0], 0x42)
        self.bus[0x01EF] = 0x99
        self.assertEqual(self.bus[0x00EF], 0x99)
        self.bus[0x01F5] = 0x66
        self.assertEqual(self.bus[0x01F5], 0x66)
        self.assertNotEqual(self.bus[0x00F5], 0x66)

    def test_counter_reload_semantics_are_visible(self):
        self.bus[REG_ROW_RX_LO] = 0x34
        self.bus[REG_ROW_RX_HI] = 0x12
        self.bus[REG_CONTROL] = 0x05
        self.assertEqual(self.bus.ctu.row_reload, 0x1234)
        self.assertEqual(self.bus.ctu.row_counter, 0x1234)

        self.bus[REG_TIMER_LO] = 0x78
        self.bus[REG_TIMER_HI] = 0x56
        self.bus[REG_CONTROL] = 0x05 | CTRL_TIMER_IRQ
        self.assertEqual(self.bus.ctu.timer_reload, 0x5678)
        self.assertEqual(self.bus.ctu.timer_counter, 0x5678)
        self.assertEqual(self.bus.ctu.communication_mode, "modem")

    def test_low_overlay_is_explicit_and_writes_override_it(self):
        self.assertEqual(self.bus[0x0AB4], 0xA5)
        self.bus[0x0AB4] = 0x33
        self.assertEqual(self.bus[0x0AB4], 0x33)
        self.assertTrue(any(e.get("kind") == "low-image-read" for e in self.trace))
        self.assertTrue(any(e.get("kind") == "ram-write" for e in self.trace))

    def test_high_rom_is_immutable(self):
        before = self.bus[0xFFEE]
        self.bus[0xFFEE] = 0x00
        self.assertEqual(self.bus[0xFFEE], before)
        self.assertTrue(any(e.get("kind") == "rom-write" for e in self.trace))

    def test_py65_reset_adapter_uses_external_ffee_vector(self):
        class FakeCpu:
            def __init__(self):
                self.pc = None
                self.reset_called = False

            def reset(self):
                self.reset_called = True
                self.pc = 0xDEAD

        cpu = FakeCpu()
        pc = self.bus.force_ctu_reset_on_py65(cpu)
        self.assertTrue(cpu.reset_called)
        self.assertEqual(pc, 0xFE47)
        self.assertEqual(cpu.pc, 0xFE47)
        self.assertEqual(self.trace[-1]["vector"], 0xFFEE)


if __name__ == "__main__":
    unittest.main()
