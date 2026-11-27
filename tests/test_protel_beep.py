from types import SimpleNamespace
import unittest

from protel_emulator.protel_beep import DD8822BeepObserver, PROGRAM_EXCLUDED_BEEP_ORIGINS


class BeepObserverTest(unittest.TestCase):
    def observer(self):
        self.cpu = SimpleNamespace(sp=0xFC, processorCycles=3)
        self.memory = bytearray(32768)
        self.memory[0x1FE:0x200] = bytes((0x52, 0x4A))  # JSR at $4A50
        observer = DD8822BeepObserver()
        observer.observe_instruction(0xE23D, [], self.cpu, self.memory)
        return observer

    def write(self, observer, pc, old, value):
        self.cpu.processorCycles += 100
        observer.observe_instruction(pc, [{"kind": "ctu-write", "address": 0xF0,
                                          "old": old, "value": value}], self.cpu, self.memory)

    def test_actual_edges_emit_one_event_and_duplicate_writes_do_not_count(self):
        observer = self.observer()
        for i in range(4):
            old, value = (8, 0) if i % 2 == 0 else (0, 8)
            self.write(observer, 0xE26D, old, value)
            self.write(observer, 0xE26F, value, value)
        self.assertEqual(observer.detected, 1)
        self.assertEqual(observer.pending["edges"], 4)
        self.assertEqual(observer.since(0)["origin_pc"], "4A50")
        self.assertIsNone(observer.since(0, "4A51"))
        self.assertIsNone(observer.since(0, start_after_cycle=3))
        self.assertFalse(observer.snapshot()["program_mode_confirmed"])
        self.write(observer, 0xE279, 8, 8)
        self.assertEqual(observer.completed, 1)
        self.assertIsNone(observer.pending)

    def test_gpio_activity_outside_the_beep_loop_is_ignored(self):
        observer = self.observer()
        for _ in range(10):
            self.write(observer, 0x8002, 8, 0)
        self.assertEqual(observer.detected, 0)

    def test_externally_clamped_pin_does_not_emit_a_beep(self):
        observer = self.observer()
        for i in range(8):
            observer.observe_instruction(0xE26D, [{
                "kind": "ctu-write", "address": 0xF0,
                "old": 8 if i % 2 == 0 else 0, "value": 0 if i % 2 == 0 else 8,
                "old_pins": 0, "pins": 0}], self.cpu, self.memory)
        self.assertEqual(observer.detected, 0)

    def test_normal_boot_baseline_beep_is_reported_but_cannot_release_program(self):
        observer = self.observer()
        # Return from JSR $D139 is $D13B. Restart observation with that caller.
        self.memory[0x1FE:0x200] = bytes((0x3B, 0xD1))
        observer.observe_instruction(0xE23D, [], self.cpu, self.memory)
        for i in range(4):
            old, value = (8, 0) if i % 2 == 0 else (0, 8)
            self.write(observer, 0xE26D, old, value)
        event = observer.since(0)
        self.assertEqual(event['origin_pc'], 'D139')
        self.assertTrue(event['baseline_path'])
        self.assertIsNone(observer.since(0, exclude_origins=PROGRAM_EXCLUDED_BEEP_ORIGINS))
        self.assertFalse(event['program_mode_confirmed'])


if __name__ == "__main__":
    unittest.main()
