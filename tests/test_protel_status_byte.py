import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_status_byte import (  # noqa: E402
    DD8822StatusByteObserver,
    RECEIVE_CANDIDATE_MASK,
    STATUS_ADDRESS,
)


class DD8822StatusByteObserverTest(unittest.TestCase):
    def test_reads_and_writes_are_attributed_to_instruction_pc(self):
        trace = []
        observer = DD8822StatusByteObserver(trace)
        got = observer.observe_instruction(0xB8F7, [
            {"kind": "ram-read", "address": STATUS_ADDRESS, "value": 0x08},
            {"kind": "ram-read", "address": 0x0011, "value": 0x22},
        ])
        self.assertEqual(got, 1)
        snap = observer.snapshot()
        self.assertEqual(snap["reads"], 1)
        self.assertEqual(snap["writes"], 0)
        self.assertEqual(snap["read_pcs"], [{"pc": "B8F7", "count": 1}])
        self.assertTrue(snap["last_bit3"])
        self.assertFalse(snap["behavior_changed"])

    def test_only_real_bit3_change_marks_a_producer(self):
        trace = []
        observer = DD8822StatusByteObserver(trace)
        observer.observe_instruction(0x9000, [
            {"kind": "ram-write", "address": STATUS_ADDRESS,
             "old": 0x01, "value": 0x05},
        ])
        observer.observe_instruction(0x9123, [
            {"kind": "ram-write", "address": STATUS_ADDRESS,
             "old": 0x05, "value": 0x0D},
        ])
        observer.observe_instruction(0x9123, [
            {"kind": "ram-write", "address": STATUS_ADDRESS,
             "old": 0x0D, "value": 0x05},
        ])

        snap = observer.snapshot()
        self.assertEqual(snap["writes"], 3)
        self.assertEqual(snap["bit3_transitions"], 2)
        self.assertEqual(
            snap["bit3_producer_pcs"], [{"pc": "9123", "count": 2}]
        )
        transitions = [
            event for event in trace
            if event.get("kind") == "dd8822-status-bit3-transition"
        ]
        self.assertEqual(len(transitions), 2)
        self.assertEqual(transitions[0]["pc"], "9123")
        self.assertEqual(transitions[0]["old"] & RECEIVE_CANDIDATE_MASK, 0)
        self.assertNotEqual(transitions[0]["value"] & RECEIVE_CANDIDATE_MASK, 0)

    def test_unrelated_memory_events_are_ignored(self):
        observer = DD8822StatusByteObserver([])
        got = observer.observe_instruction("0x1234", [
            {"kind": "rom-read", "address": 0x9000, "value": 0xEA},
            {"kind": "ram-write", "address": 0x0011, "old": 0, "value": 8},
        ])
        self.assertEqual(got, 0)
        snap = observer.snapshot()
        self.assertEqual(snap["reads"], 0)
        self.assertEqual(snap["writes"], 0)
        self.assertEqual(snap["bit3_producer_pcs"], [])


if __name__ == "__main__":
    unittest.main()
