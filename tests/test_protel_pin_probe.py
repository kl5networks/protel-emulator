import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE, REG_PORT_D  # noqa: E402
from protel_emulator.protel_pin_probe import (  # noqa: E402
    PinProbeError,
    differential_probe,
    drive_pin,
    release_pin,
)


class PinProbeTest(unittest.TestCase):
    def make_rom(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        # $8002:
        #   LDA $F3
        #   AND #$04
        #   BEQ low
        #   LDA #$11
        #   STA $0200
        #   JMP $8002
        # low:
        #   LDA #$22
        #   STA $0200
        #   JMP $8002
        #
        # Use absolute JMPs rather than hand-counted backward BRA offsets. The
        # only relative branch is the short forward BEQ whose target is the
        # first opcode of the low path ($8010), never an operand byte.
        program = bytes((
            0xA5, 0xF3,             # $8002 LDA $F3
            0x29, 0x04,             # $8004 AND #$04
            0xF0, 0x08,             # $8006 BEQ $8010
            0xA9, 0x11,             # $8008 LDA #$11
            0x8D, 0x00, 0x02,       # $800A STA $0200
            0x4C, 0x02, 0x80,       # $800D JMP $8002
            0xA9, 0x22,             # $8010 LDA #$22
            0x8D, 0x00, 0x02,       # $8012 STA $0200
            0x4C, 0x02, 0x80,       # $8015 JMP $8002
        ))
        raw[0x0002:0x0002 + len(program)] = program
        self.assertEqual(len(raw), EPROM_SIZE)
        return bytes(raw)

    def machine(self):
        raw = self.make_rom()
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)
        return protel_machine.DD8822FirmwareMachine(raw)

    def test_raw_pin_drive_and_release_are_electrical_not_semantic(self):
        m = self.machine()
        before = m.memory.ctu.read(REG_PORT_D)
        self.assertEqual(before & 0x04, 0x04)
        got = drive_pin(m, "D", 2, 0)
        self.assertEqual(got["port"], "PORT_D")
        self.assertEqual(got["bit"], 2)
        self.assertEqual(m.memory.ctu.read(REG_PORT_D) & 0x04, 0)
        release_pin(m, "D", 2)
        self.assertEqual(m.memory.ctu.read(REG_PORT_D) & 0x04, 0x04)

    def test_invalid_port_d_upper_bit_is_refused(self):
        m = self.machine()
        with self.assertRaises(PinProbeError):
            drive_pin(m, "D", 7, 0)

    def test_differential_probe_reports_control_flow_and_ram_change(self):
        raw = self.make_rom()
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)

        result = differential_probe(raw, "D", 2, level=0,
                                    pre_steps=0, post_steps=30)
        self.assertTrue(result["diverged"])
        self.assertIsNotNone(result["first_divergence"])
        self.assertEqual(result["pin"]["port"], "PORT_D")
        changed = {row["address"]: row for row in result["ram_differences"]}
        self.assertIn("0200", changed)
        self.assertEqual(changed["0200"]["released"], "11")
        self.assertEqual(changed["0200"]["stimulated"], "22")
        self.assertIn("no physical phone signal identity", result["interpretation"])


if __name__ == "__main__":
    unittest.main()
