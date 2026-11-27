"""The DTMF dial-out observer (hub/protel_dtmf.py), on synthetic CTU writes.

The tables are the reference ROM's $F766 (rows) and $F776 (columns); the
ROM-gated outgoing-call test checks them against the image and watches the
firmware dial through them."""

from types import SimpleNamespace
import unittest

from protel_emulator.protel_dtmf import COLUMN_PERIODS, KEYS, ROW_PERIODS, DD8822DtmfObserver
from protel_emulator.virtual_audio import CPU_HZ


def write(address, value):
    return {"kind": "ctu-write", "address": address, "value": value}


class DtmfObserverTest(unittest.TestCase):
    def dial(self, observer, cpu, code):
        # what $F735..$F75F writes for one digit, then $F82E 80 ms later
        observer.observe([write(0xF7, 0x60), write(0xF6, COLUMN_PERIODS[code])], cpu)
        observer.observe([write(0xF4, ROW_PERIODS[code]), write(0xF5, 0), write(0xF7, 0x67)], cpu)
        cpu.processorCycles += int(0.08 * CPU_HZ)
        observer.observe([write(0xF7, 0x60)], cpu)
        cpu.processorCycles += int(0.08 * CPU_HZ)

    def test_the_tables_are_standard_dtmf(self):
        # period x frequency is the same constant, within 1.6 % (the A-D
        # column, $29, is the loosest; no number the firmware dials uses it)
        rows = {0x62: 697, 0x58: 770, 0x50: 852, 0x48: 941}
        cols = {0x38: 1209, 0x33: 1336, 0x2E: 1477, 0x29: 1633}
        for period, hz in list(rows.items()) + list(cols.items()):
            self.assertAlmostEqual(period * hz / 68000, 1, delta=0.016)
        self.assertEqual(len(KEYS), 16)
        self.assertEqual(KEYS[(0x58, 0x33)], "5")
        self.assertEqual(KEYS[(0x48, 0x33)], "0")
        self.assertEqual(KEYS[(0x48, 0x38)], "*")
        self.assertEqual(KEYS[(0x48, 0x2E)], "#")

    def test_a_dialled_number_is_read_off_the_bursts(self):
        o = DD8822DtmfObserver()
        cpu = SimpleNamespace(processorCycles=0)
        for code in (5, 5, 5, 1, 2, 3, 4):
            self.dial(o, cpu, code)
        snap = o.snapshot()
        self.assertEqual(snap["digits"], "5551234")
        self.assertEqual([b["ms"] for b in snap["bursts"]], [80] * 7)
        self.assertEqual(snap["bursts"][0]["row"], "58")
        self.assertFalse(snap["in_burst"])
        self.assertFalse(snap["physical_tone_verified"])

    def test_other_modes_and_unknown_pairs(self):
        o = DD8822DtmfObserver()
        cpu = SimpleNamespace(processorCycles=0)
        o.observe([write(0xF4, 0x58), write(0xF6, 0x33), write(0xF7, 0x62)], cpu)   # modem, not DTMF
        o.observe([write(0xF7, 0x60)], cpu)
        self.assertEqual(o.digits, "")
        o.observe([write(0xF4, 0x10), write(0xF7, 0x67)], cpu)
        self.assertTrue(o.snapshot()["in_burst"])
        o.observe([write(0xF7, 0x20)], cpu)
        self.assertEqual((o.digits, o.unknown), ("?", 1))
        o.observe([{"kind": "ram-write", "address": 0xF7, "value": 0x67}], cpu)
        self.assertFalse(o.snapshot()["in_burst"])


if __name__ == "__main__":
    unittest.main()
