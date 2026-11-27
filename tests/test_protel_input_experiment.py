import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE  # noqa: E402
from protel_emulator.protel_input_experiment import program_entry_experiment  # noqa: E402
from protel_emulator.protel_pin_probe import PinProbeError  # noqa: E402


class ProgramEntryExperimentTest(unittest.TestCase):
    def make_rom(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        # G65SC151 external reset -> $FE47 -> JMP $8002.
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        # Synthetic loop records PC3/PC4 state in $0200:
        # $8002 LDA $F2 ; AND #$18 ; STA $0200 ; JMP $8002
        raw[0x0002:0x000D] = bytes((
            0xA5, 0xF2,
            0x29, 0x18,
            0x8D, 0x00, 0x02,
            0x4C, 0x02, 0x80,
            0xEA,
        ))
        return bytes(raw)

    def with_sha(self, raw):
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)

    def test_sequence_changes_only_stimulated_machine_and_stays_experimental(self):
        raw = self.make_rom()
        self.with_sha(raw)
        result = program_entry_experiment(
            raw,
            hook_port="C", hook_bit=4,
            program_port="C", program_bit=3,
            pre_steps=20,
            phase_steps=10,
            post_steps=20,
        )
        self.assertTrue(result["baseline"]["equal"])
        self.assertTrue(result["behavior_changed"])
        self.assertEqual(result["status"], "experimental")
        self.assertEqual(result["bindings"]["hook"]["status"], "experimental")
        self.assertEqual(result["bindings"]["program"]["status"], "experimental")
        self.assertEqual(
            result["sequence"],
            [
                {"signal": "program", "asserted": True},
                {"signal": "hook", "asserted": True},
                {"signal": "program", "asserted": False},
            ],
        )
        diffs = {row["address"]: row for row in result["ram_differences"]}
        self.assertIn("0200", diffs)
        self.assertEqual(diffs["0200"]["reference"], "18")
        self.assertEqual(diffs["0200"]["stimulated"], "08")
        self.assertIn("does not identify physical HOOK", result["interpretation"])

    def test_same_pin_for_hook_and_program_is_rejected(self):
        raw = self.make_rom()
        self.with_sha(raw)
        with self.assertRaises(PinProbeError):
            program_entry_experiment(
                raw,
                hook_port="C", hook_bit=4,
                program_port="C", program_bit=4,
                pre_steps=0,
                phase_steps=0,
                post_steps=1,
            )


if __name__ == "__main__":
    unittest.main()
