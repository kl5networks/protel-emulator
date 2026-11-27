import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE  # noqa: E402
from protel_emulator.protel_observed import DD8822ObservedMachine  # noqa: E402
from protel_emulator.protel_status_probe import (  # noqa: E402
    StatusByteProbeError,
    probe_status_byte,
)


class StatusByteProbeTest(unittest.TestCase):
    def rom_with_program(self, program):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        raw[0x0002:0x0002 + len(program)] = bytes(program)
        return bytes(raw)

    def use_sha(self, raw):
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)

    def test_probe_reports_exact_bit3_producer_pc(self):
        # Low SRAM starts from the EPROM low image ($FF here). Clear bit 3,
        # set it again, then spin. Both writers must be attributed exactly.
        raw = self.rom_with_program(bytes((
            0x64, 0x10,             # $8002 STZ $10: bit3 1 -> 0
            0xA9, 0x08,             # $8004 LDA #$08
            0x85, 0x10,             # $8006 STA $10: bit3 0 -> 1
            0x4C, 0x08, 0x80,       # $8008 JMP $8008
        )))
        self.use_sha(raw)
        result = probe_status_byte(
            raw, steps=20, machine_factory=DD8822ObservedMachine
        )
        self.assertEqual(result["mode"], "dd8822-status-0010-observer")
        self.assertEqual(result["writes"], 2)
        self.assertEqual(result["bit3_transitions"], 2)
        self.assertEqual(
            result["bit3_producer_pcs"],
            [{"pc": "8002", "count": 1}, {"pc": "8006", "count": 1}],
        )
        self.assertIn("firmware changed", result["conclusion"])
        self.assertFalse(result["behavior_changed"])

    def test_no_writer_is_reported_without_inventing_external_mapping(self):
        raw = self.rom_with_program(bytes((
            0x24, 0x10,             # $8002 BIT $10
            0x4C, 0x02, 0x80,       # $8004 JMP $8002
        )))
        self.use_sha(raw)
        result = probe_status_byte(
            raw, steps=12, machine_factory=DD8822ObservedMachine
        )
        self.assertGreater(result["reads"], 0)
        self.assertEqual(result["writes"], 0)
        self.assertEqual(result["bit3_producer_pcs"], [])
        self.assertIn("strengthens, but does not prove", result["conclusion"])
        self.assertIn("does not by itself prove", result["warning"])

    def test_unverified_image_is_rejected(self):
        raw = self.rom_with_program(bytes((0xEA, 0x4C, 0x02, 0x80)))
        with self.assertRaises(StatusByteProbeError):
            probe_status_byte(raw, steps=10,
                              machine_factory=DD8822ObservedMachine)


if __name__ == "__main__":
    unittest.main()
