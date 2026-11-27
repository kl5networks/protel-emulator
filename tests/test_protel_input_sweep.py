import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_input_sweep import (  # noqa: E402
    ordered_candidate_pairs,
    sweep_program_entry_candidates,
)


ROWS = [
    {"port": "C", "bit": 4, "observations": ["pc4"]},
    {"port": "C", "bit": 3, "observations": ["pc3"]},
    {"port": "D", "bit": 2, "observations": ["pd2"]},
]


class ProgramEntryCandidateSweepTest(unittest.TestCase):
    def test_ordered_pairs_exclude_same_pin_and_obey_limit(self):
        pairs = ordered_candidate_pairs(ROWS, candidate_limit=3, pair_limit=4)
        self.assertEqual(len(pairs), 4)
        self.assertTrue(all(
            (a["port"], a["bit"]) != (b["port"], b["bit"])
            for a, b in pairs
        ))

    def test_response_priority_prefers_new_tx_then_control_activity(self):
        def fake_experiment(
                _rom, hook_port, hook_bit, program_port, program_bit,
                _hook_active_low, _program_active_low,
                _pre, _phase, _post):
            pair = (hook_port, hook_bit, program_port, program_bit)
            tx = 2 if pair == ("C", 4, "C", 3) else 0
            control = 4 if pair == ("D", 2, "C", 4) else 0
            changed = bool(tx or control)
            return {
                "behavior_changed": changed,
                "cpu_diverged": changed,
                "observer_delta": {
                    "tx_valid_frames": tx,
                    "modem_control_transactions": control,
                },
                "ram_differences": ([{"address": "0200"}] if changed else []),
                "reference": {"cpu": {"pc": "8002"}},
                "stimulated": {"cpu": {"pc": "9000" if changed else "8002"}},
            }

        result = sweep_program_entry_candidates(
            b"synthetic",
            pre_steps=1,
            phase_steps=1,
            post_steps=1,
            candidate_limit=3,
            pair_limit=6,
            rows=ROWS,
            experiment_fn=fake_experiment,
        )
        self.assertEqual(result["pairs_completed"], 6)
        first = result["results"][0]
        self.assertEqual(first["hook"]["id"], "C4")
        self.assertEqual(first["program"]["id"], "C3")
        self.assertEqual(first["response_priority"], 1)
        self.assertEqual(first["response_key"]["new_valid_tx_frames"], 2)
        self.assertIn("not a probability", result["interpretation"])
        self.assertTrue(all(
            row["hook"]["semantic_identity"] == "unknown" and
            row["program"]["semantic_identity"] == "unknown"
            for row in result["results"]
        ))


if __name__ == "__main__":
    unittest.main()
