import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_hw import REG_PORT_D  # noqa: E402
from protel_emulator.protel_txd import (  # noqa: E402
    DD8822TxCandidateObserver,
    TX_WRITE_PC,
)


class DD8822TxCandidateObserverTest(unittest.TestCase):
    @staticmethod
    def event(bit, preserved=0x06):
        return {
            "kind": "ctu-write",
            "address": REG_PORT_D,
            "value": preserved | (1 if bit else 0),
        }

    def feed_frame(self, observer, value, start=0, stop=1):
        bits = [start]
        bits.extend((value >> i) & 1 for i in range(8))
        bits.append(stop)
        for bit in bits:
            observer.observe_instruction(TX_WRITE_PC, [self.event(bit)])

    def test_valid_8n1_shaped_frame_decodes_lsb_first(self):
        trace = []
        observer = DD8822TxCandidateObserver(trace)
        self.feed_frame(observer, 0xA5)
        snap = observer.snapshot()
        self.assertEqual(snap["total_bits"], 10)
        self.assertEqual(snap["total_frames"], 1)
        self.assertEqual(snap["valid_frames"], 1)
        self.assertEqual(snap["framing_errors"], 0)
        self.assertEqual(snap["decoded_bytes"], [0xA5])
        self.assertEqual(snap["decoded_hex"], ["A5"])
        self.assertFalse(snap["behavior_changed"])
        self.assertFalse(snap["candidate_sink_attached"])
        self.assertTrue(any(
            event.get("kind") == "dd8822-tx-candidate-frame"
            for event in trace
        ))

    def test_candidate_sink_receives_each_bit_without_changing_frame_decode(self):
        got = []

        def sink(bit, source=None):
            got.append((bit, source))
            return False

        observer = DD8822TxCandidateObserver([], candidate_sink=sink)
        self.feed_frame(observer, 0x31)
        snap = observer.snapshot()
        self.assertEqual([bit for bit, _ in got], [
            0, 1, 0, 0, 0, 1, 1, 0, 0, 1
        ])
        self.assertTrue(all(source == "PORT_D.0@$B9AC" for _, source in got))
        self.assertEqual(snap["decoded_bytes"], [0x31])
        self.assertTrue(snap["candidate_sink_attached"])
        self.assertEqual(snap["sink_events"], 10)

    def test_bad_stop_bit_is_reported_but_not_promoted_to_byte(self):
        observer = DD8822TxCandidateObserver([])
        self.feed_frame(observer, 0x55, stop=0)
        snap = observer.snapshot()
        self.assertEqual(snap["valid_frames"], 0)
        self.assertEqual(snap["framing_errors"], 1)
        self.assertEqual(snap["decoded_bytes"], [])
        self.assertFalse(snap["frames"][0]["stop_ok"])

    def test_unrelated_pc_and_non_port_d_events_are_ignored(self):
        observer = DD8822TxCandidateObserver([])
        self.assertEqual(
            observer.observe_instruction(TX_WRITE_PC - 1, [self.event(1)]), 0
        )
        self.assertEqual(
            observer.observe_instruction(TX_WRITE_PC, [
                {"kind": "ram-write", "address": REG_PORT_D, "value": 1}
            ]),
            0,
        )
        self.assertEqual(observer.snapshot()["total_bits"], 0)


if __name__ == "__main__":
    unittest.main()
