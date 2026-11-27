import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE  # noqa: E402
from protel_emulator.protel_target_probe import (  # noqa: E402
    PinProbeError,
    parse_pc,
    targeted_differential_probe,
)


class TargetedPinProbeTest(unittest.TestCase):
    def make_rom(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        # $8002: NOP ; NOP ; JMP $8010
        raw[0x0002:0x0007] = bytes((0xEA, 0xEA, 0x4C, 0x10, 0x80))
        # $8010 samples PD2 and stores different evidence in RAM.
        #   LDA $F3
        #   AND #$04
        #   BEQ low
        #   LDA #$11
        #   STA $0200
        #   BRA done
        # low:
        #   LDA #$22
        #   STA $0200
        # done: BRA done
        raw[0x0010:0x0024] = bytes((
            0xA5, 0xF3,
            0x29, 0x04,
            0xF0, 0x07,
            0xA9, 0x11,
            0x8D, 0x00, 0x02,
            0x80, 0x05,
            0xA9, 0x22,
            0x8D, 0x00, 0x02,
            0x80, 0xFE,
        ))
        return bytes(raw)

    def with_sha(self, raw):
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)

    def test_parse_pc_accepts_hex_and_rejects_out_of_range(self):
        self.assertEqual(parse_pc("0x1b95"), 0x1B95)
        self.assertEqual(parse_pc(0xC065), 0xC065)
        with self.assertRaises(PinProbeError):
            parse_pc(0x10000)

    def test_stimulus_is_applied_exactly_at_target_pc(self):
        raw = self.make_rom()
        self.with_sha(raw)
        result = targeted_differential_probe(
            raw, "D", 2, "0x8010", level=0,
            max_pre_steps=100, post_steps=20,
        )
        self.assertEqual(result["stimulus_pc"], "8010")
        self.assertGreater(result["baseline_steps"], 0)
        self.assertTrue(result["baseline_equal"])
        self.assertTrue(result["control_flow_diverged"])
        changed = {row["address"]: row for row in result["ram_differences"]}
        self.assertEqual(changed["0200"]["released"], "11")
        self.assertEqual(changed["0200"]["stimulated"], "22")

    def test_unreachable_target_is_reported_not_faked(self):
        raw = self.make_rom()
        self.with_sha(raw)
        with self.assertRaises(PinProbeError) as ctx:
            targeted_differential_probe(
                raw, "D", 2, "0x9000", level=0,
                max_pre_steps=25, post_steps=5,
            )
        self.assertIn("was not reached", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
