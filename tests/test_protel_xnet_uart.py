import unittest

from protel_emulator.protel_hw import REG_PORT_B, REG_PORT_D
from protel_emulator.protel_xnet_uart import DD8822XnetUARTObserver, TX_START_PC


class XnetUARTObserverTest(unittest.TestCase):
    @staticmethod
    def event(bit):
        return {"kind": "ctu-write", "address": REG_PORT_B,
                "value": 0xF7 | (bit << 3)}

    def frame(self, observer, value, start=0, stop=1):
        observer.observe_instruction(TX_START_PC, [self.event(start)])
        for bit in [(value >> i) & 1 for i in range(8)] + [stop]:
            observer.observe_instruction(0xB70A if bit else 0xB706, [self.event(bit)])

    def test_known_ack_decodes_without_altering_input_events(self):
        observer = DD8822XnetUARTObserver()
        event = self.event(0)
        before = dict(event)
        observer.observe_instruction(TX_START_PC, [event])
        self.assertEqual(event, before)
        for value in bytes.fromhex("54024762"):
            self.frame(observer, value)
        snap = observer.snapshot()
        self.assertEqual(snap["decoded_hex"], ["54", "02", "47", "62"])
        self.assertEqual(snap["incomplete_frames"], 1)
        self.assertFalse(snap["behavior_changed"])
        self.assertFalse(snap["physical_wiring_verified"])

    def test_bad_stop_and_interrupted_frame_are_not_valid_bytes(self):
        observer = DD8822XnetUARTObserver()
        observer.observe_instruction(TX_START_PC, [self.event(0)])
        self.frame(observer, 0x55, stop=0)
        self.assertEqual(observer.incomplete_frames, 1)
        self.assertEqual(observer.framing_errors, 1)
        self.assertEqual(observer.snapshot()["decoded_hex"], [])

    def test_old_pd0_transport_and_other_port_writes_are_ignored(self):
        observer = DD8822XnetUARTObserver()
        cases = [(0xB9AC, self.event(0)), (TX_START_PC, {
            "kind": "ctu-write", "address": REG_PORT_D, "value": 0}),
            (TX_START_PC, {"kind": "ram-write", "address": REG_PORT_B, "value": 0})]
        for pc, event in cases:
            self.assertEqual(observer.observe_instruction(pc, [event]), 0)
        self.assertEqual(observer.pending, [])
        observer.observe_instruction(0xB706, [self.event(0)])
        self.assertEqual(observer.orphan_bits, 1)

    def test_history_is_bounded_but_counters_include_all_frames(self):
        observer = DD8822XnetUARTObserver(history=2)
        for value in (1, 2, 3):
            self.frame(observer, value)
        self.assertEqual(observer.snapshot()["decoded_hex"], ["02", "03"])
        self.assertEqual(observer.total_frames, 3)
        self.assertEqual(observer.valid_frames, 3)


if __name__ == "__main__":
    unittest.main()
