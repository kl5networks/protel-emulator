import hashlib
import unittest

from protel_emulator import protel_machine
from protel_emulator.protel_observed import DD8822ObservedMachine


class ExternalClockTest(unittest.TestCase):
    def machine(self):
        raw = bytearray([0xFF]) * 262144
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        raw[0x7FEC:0x7FEE] = bytes((0x00, 0x90))
        # SEI; LDX #FF; TXS; STZ $0300; enable $23.5; loop NOP/BRA.
        program = bytes((0x78, 0xA2, 0xFF, 0x9A, 0x9C, 0, 3,
                         0xA9, 0x20, 0x85, 0x23, 0xEA, 0x80, 0xFD))
        raw[2:2 + len(program)] = program
        raw[0x1000:0x1004] = bytes((0xEE, 0, 3, 0x40))  # INC $0300; RTI
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)
        return DD8822ObservedMachine(raw)

    def test_default_boot_keeps_clock_and_status_overlay_disconnected(self):
        m = self.machine()
        m.step(1000)
        self.assertEqual(m.memory[0x300], 0)
        self.assertEqual(m.snapshot()["external_clock"], {"enabled": False})
        self.assertEqual(m.snapshot()['voice_clock'], {'enabled': False})
        self.assertEqual(m.memory.status_input_snapshot(), {})

    def test_voice_clock_projects_only_bit_seven_and_reset_disconnects_it(self):
        m = self.machine()
        m.enable_voice_clock(301)
        m.memory.low_ram[0x23] = 0x80
        m.cpu.processorCycles = 151
        self.assertTrue(m.voice_clock.service(m))
        self.assertEqual(m.memory.external_inputs[0x24]['mask'], 0x80)
        self.assertEqual(m.voice_clock.snapshot()['status_input'], '$24.7')
        self.assertEqual(m.external_nmi_return_sp, 0xFF)
        m.reset()
        self.assertIsNone(m.voice_clock)
        self.assertIsNone(m.external_nmi_return_sp)
        self.assertEqual(m.memory.status_input_snapshot(), {})

    def test_serial_and_voice_share_nmi_arbitration_without_nested_stack_pushes(self):
        m = self.machine()
        m.enable_external_clock(300)
        m.enable_voice_clock(300)
        m.memory.low_ram[0x23] = 0xA0
        m.cpu.processorCycles = 151
        self.assertTrue(m.external_clock.service(m))
        sp = m.cpu.sp
        self.assertFalse(m.voice_clock.service(m))
        self.assertTrue(m.voice_clock.pending)
        self.assertEqual(m.cpu.sp, sp)
        # Execute the synthetic handler's INC/RTI instead of restoring SP.
        m.step(2)
        # Interrupt service runs after RTI and delivers the queued voice edge.
        self.assertEqual(m.cpu.sp, 0xFC)
        self.assertEqual((m.external_clock.delivered, m.voice_clock.delivered), (1, 1))
        m.step(2)
        self.assertEqual(m.cpu.sp, 0xFF)

    def test_voice_clock_invalid_period_and_conflict_do_not_change_inputs(self):
        m = self.machine()
        for period in (True, 300.5, 199, 10001):
            with self.assertRaises(ValueError):
                m.enable_voice_clock(period)
        self.assertEqual(m.memory.external_inputs, {})
        m.memory.drive_status_input(0x24, 0x80, 0x80, 'test')
        with self.assertRaises(ValueError):
            m.enable_voice_clock(300)
        self.assertIsNone(m.voice_clock)

    def test_nmi_uses_ffec_despite_sei_and_respects_firmware_mask(self):
        m = self.machine()
        m.enable_external_clock(300)
        m.step(1000)
        while m.external_clock.return_sp is not None:
            m.step(1)
        self.assertGreater(m.memory[0x300], 0)
        self.assertEqual(m.cpu.sp, 0xFF)
        self.assertTrue(m.cpu.p & m.cpu.INTERRUPT)
        count = m.external_clock.delivered
        m.memory[0x23] = 0
        m.step(1000)
        self.assertEqual(m.external_clock.delivered, count)
        self.assertEqual(m.memory[0x300], count)

    def test_clock_result_is_independent_of_debugger_step_chunk_size(self):
        first, second = self.machine(), self.machine()
        first.enable_external_clock(301)
        second.enable_external_clock(301)
        first.step(1000)
        for _ in range(1000):
            second.step(1)
        self.assertEqual(first.cpu.processorCycles, second.cpu.processorCycles)
        self.assertEqual(first.cpu.pc, second.cpu.pc)
        self.assertEqual(first.external_clock.snapshot(), second.external_clock.snapshot())

    def test_status_overlay_preserves_ram_writes_and_releases_cleanly(self):
        m = self.machine()
        m.memory[0x2D] = 0xA7
        m.memory.drive_status_input(0x2D, 0, 2, "isolated boot input experiment")
        self.assertEqual(m.memory[0x2D], 0xA5)
        m.memory[0x2D] = 0xFF
        self.assertEqual(m.memory[0x2D], 0xFD)
        m.memory.release_status_input(0x2D, 2)
        self.assertEqual(m.memory[0x2D], 0xFF)

    def test_reset_clears_experiments_and_invalid_bindings_are_rejected(self):
        m = self.machine()
        for address, mask, evidence in ((0x25, 1, "test"), (0x2D, 0x40, "test"),
                                       (0x28, 0x10, "test"), (0x24, 1, "")):
            with self.assertRaises(ValueError):
                m.memory.drive_status_input(address, 0, mask, evidence)
        m.memory.drive_status_input(0x24, 0, 0x20, "test")
        with self.assertRaises(ValueError):
            m.enable_external_clock()
        m.memory.release_status_input(0x24, 0x20)
        m.enable_external_clock()
        m.disable_external_clock()
        self.assertEqual(m.memory.status_input_snapshot(), {})
        m.enable_external_clock()
        m.reset()
        self.assertIsNone(m.external_clock)
        self.assertEqual(m.memory.status_input_snapshot(), {})


if __name__ == "__main__":
    unittest.main()
