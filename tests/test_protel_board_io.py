import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_board_io import ProtelBoardIO, ProtelBoardIOError  # noqa: E402
from protel_emulator.protel_gpio import G65SC151GPIO  # noqa: E402
from protel_emulator.protel_hw import REG_PORT_A, REG_PORT_D  # noqa: E402


class ProtelBoardIOTest(unittest.TestCase):
    def setUp(self):
        self.trace = []
        self.gpio = G65SC151GPIO(self.trace)
        self.board = ProtelBoardIO(self.gpio, self.trace)

    def test_unmapped_input_records_intent_without_touching_gpio(self):
        before_latch = self.gpio.port_latch[REG_PORT_A]
        before_pins = self.gpio.read(REG_PORT_A)
        self.assertFalse(self.board.set_input("hook", True))
        self.assertEqual(self.gpio.port_latch[REG_PORT_A], before_latch)
        self.assertEqual(self.gpio.read(REG_PORT_A), before_pins)
        snap = self.board.snapshot()
        self.assertEqual(snap["mapping_status"], "unmapped")
        self.assertTrue(snap["logical_inputs"]["hook"])
        self.assertTrue(any(e.get("kind") == "protel-signal-unmapped" and
                            e.get("signal") == "hook" for e in self.trace))

    def test_active_low_binding_pulls_only_the_bound_pin_low(self):
        binding = self.board.bind_input(
            "hook", "A", 3, active_low=True,
            evidence="synthetic test binding; not a Protel wiring claim",
        )
        self.assertEqual(binding.mask, 0x08)
        self.assertEqual(binding.status, "experimental")
        self.assertEqual(self.gpio.port_latch[REG_PORT_A], 0xFF)

        self.assertTrue(self.board.set_input("hook", True))
        self.assertEqual(self.gpio.port_latch[REG_PORT_A], 0xFF)
        self.assertEqual(self.gpio.read(REG_PORT_A), 0xF7)

        self.assertTrue(self.board.set_input("hook", False))
        self.assertEqual(self.gpio.read(REG_PORT_A), 0xFF)
        self.assertEqual(self.board.snapshot()["mapping_status"], "partial")

    def test_verified_binding_requires_evidence_and_reports_verified(self):
        with self.assertRaises(ProtelBoardIOError):
            self.board.bind_input("hook", "A", 3, status="verified")
        binding = self.board.bind_input(
            "hook", "A", 3,
            status="verified",
            evidence="independent PCB continuity measurement",
        )
        self.assertEqual(binding.status, "verified")
        self.assertEqual(self.board.snapshot()["mapping_status"], "verified")

    def test_mixed_verified_and_experimental_map_remains_partial(self):
        self.board.bind_input(
            "hook", "A", 3,
            status="verified",
            evidence="independent evidence",
        )
        self.board.bind_input("program", "A", 4, status="experimental")
        self.assertEqual(self.board.snapshot()["mapping_status"], "partial")

    def test_binding_applies_existing_logical_state_immediately(self):
        self.board.set_input("program", True)
        self.board.bind_input("program", "A", 5, active_low=True,
                              evidence="synthetic")
        self.assertEqual(self.gpio.read(REG_PORT_A) & 0x20, 0)

    def test_port_d_rejects_nonexistent_upper_bits(self):
        with self.assertRaises(ProtelBoardIOError):
            self.board.bind_input("hook", "D", 7)
        self.board.bind_input("hook", REG_PORT_D, 2)
        self.assertIn("hook", self.board.snapshot()["bindings"])

    def test_two_signals_cannot_silently_share_a_pin(self):
        self.board.bind_input("hook", "B", 1)
        with self.assertRaises(ProtelBoardIOError):
            self.board.bind_input("program", "B", 1)

    def test_rebinding_releases_the_old_pin(self):
        self.board.bind_input("hook", "A", 1)
        self.board.set_input("hook", True)
        self.assertEqual(self.gpio.read(REG_PORT_A) & 0x02, 0)
        self.board.bind_input("hook", "A", 2)
        self.assertNotEqual(self.gpio.read(REG_PORT_A) & 0x02, 0)
        self.assertEqual(self.gpio.read(REG_PORT_A) & 0x04, 0)


if __name__ == "__main__":
    unittest.main()
