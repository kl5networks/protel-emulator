import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_pin_sweep import (  # noqa: E402
    candidate_pins,
    rank_probe_results,
    sweep_gpio,
)


class PinSweepTest(unittest.TestCase):
    def test_candidate_set_is_8_8_8_3_physical_gpio_bits(self):
        pins = candidate_pins()
        self.assertEqual(len(pins), 27)
        counts = {}
        for pin in pins:
            counts[pin["port"]] = counts.get(pin["port"], 0) + 1
        self.assertEqual(counts["PORT_A"], 8)
        self.assertEqual(counts["PORT_B"], 8)
        self.assertEqual(counts["PORT_C"], 8)
        self.assertEqual(counts["PORT_D"], 3)

    def test_ranking_prefers_earlier_control_flow_divergence(self):
        rows = [
            {"pin": {"port": "PORT_A", "bit": 0}, "diverged": False,
             "first_divergence": None, "ram_differences": []},
            {"pin": {"port": "PORT_C", "bit": 4}, "diverged": True,
             "first_divergence": {"index": 12}, "ram_differences": []},
            {"pin": {"port": "PORT_C", "bit": 3}, "diverged": True,
             "first_divergence": {"index": 3}, "ram_differences": [{}]},
        ]
        ranked = rank_probe_results(rows)
        self.assertEqual(ranked[0]["pin"]["bit"], 3)
        self.assertEqual(ranked[1]["pin"]["bit"], 4)
        self.assertFalse(ranked[2]["diverged"])

    def test_sweep_keeps_every_pin_and_does_not_assign_semantics(self):
        calls = []

        def fake_probe(rom, port, bit, **kwargs):
            calls.append((port, bit, kwargs))
            diverged = bit == 0
            return {
                "pin": {"port": "raw", "bit": bit},
                "diverged": diverged,
                "first_divergence": {"index": 2} if diverged else None,
                "ram_differences": [],
            }

        out = sweep_gpio(
            b"synthetic",
            pre_steps=10,
            post_steps=20,
            level=0,
            machine_factory=object,
            probe_func=fake_probe,
        )
        self.assertEqual(out["pins_tested"], 27)
        self.assertEqual(len(calls), 27)
        self.assertEqual(len(out["results"]), 27)
        self.assertIn("no result identifies", out["interpretation"])
        self.assertTrue(all("candidate" in row for row in out["results"]))


if __name__ == "__main__":
    unittest.main()
