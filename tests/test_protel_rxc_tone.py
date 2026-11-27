import hashlib
import unittest
from unittest.mock import patch

from protel_emulator import protel_machine
from protel_emulator.protel_hw import EPROM_SIZE
from protel_emulator.protel_observed import DD8822ObservedMachine
from protel_emulator.protel_rxc_tone import validate_tone


class RXCTestToneTest(unittest.TestCase):
    def test_fixture_completes_only_on_executed_handshake_and_preserves_new_inputs(self):
        m = self.machine()
        m.memory.ctu.control = 2
        m.enable_rxc_test_tone([1200], sample_c7=True)
        m.step(10000)
        tone = m.rxc_test_tone
        self.assertGreater(tone.captures, 0)
        # Merely pointing the debugger at a breakpoint cannot complete it.
        m.cpu.pc = 0xAB6E
        m.set_debug(breakpoints=[0xAB6E])
        m.step(1)
        self.assertTrue(tone.snapshot()['enabled'])
        m.set_debug(breakpoints=[])
        m.step(1)
        self.assertFalse(tone.snapshot()['enabled'])
        self.assertEqual(tone.snapshot()['completion_reason'], 'executed modem handshake entry')
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0)
        captures = tone.captures
        m.memory.ctu.drive_port(0xF2, 0, 0x80, source='new input')
        tone.service(m)
        tone.complete(m, 'second completion')
        m.disable_rxc_test_tone()
        self.assertEqual(tone.captures, captures)
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0x80)

    def machine(self):
        rom = bytearray([0xFF]) * EPROM_SIZE
        rom[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        rom[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        rom[0x0002:0x0005] = bytes((0x58, 0x80, 0xFE))  # CLI; BRA $8003
        rom[0x7FF8:0x7FFA] = bytes((0x00, 0x90))
        rom[0x1000] = 0x40  # ordinary row interrupt RTI
        rom[0x2B6E:0x2B70] = bytes((0x64, 0x23))  # STZ $23 at handshake entry
        with patch.object(protel_machine, 'DD8822_SHA256', hashlib.sha256(rom).hexdigest()):
            return DD8822ObservedMachine(rom)

    def test_default_is_disconnected_and_idle_mode_has_no_capture(self):
        m = self.machine()
        self.assertFalse(m.snapshot()['rxc_test_tone']['enabled'])
        m.enable_rxc_test_tone([400])
        m.step(10000)
        self.assertEqual(m.memory.ctu.rxc_transitions, 0)
        self.assertEqual(m.row_interrupts_delivered, 0)
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0)

    def test_explicit_tone_uses_real_capture_and_interrupt_without_auto_binding_c7(self):
        m = self.machine()
        m.memory.ctu.control = 2
        m.enable_rxc_test_tone([350, 440])
        m.step(20000)
        state = m.snapshot()['rxc_test_tone']
        self.assertGreater(state['captures'], 10)
        self.assertGreater(m.row_interrupts_delivered, 10)
        self.assertTrue(m.memory.ctu.row_capture_valid)
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0)
        self.assertFalse(state['c7_sample_hypothesis'])
        self.assertFalse(state['modem_audio_integrated'])

    def test_c7_is_separate_explicit_binding_and_cleanup_preserves_other_inputs(self):
        m = self.machine()
        ctu = m.memory.ctu
        ctu.drive_port(0xF2, 0, 0x40, source='other input')
        ctu.control = 2
        m.enable_rxc_test_tone([400], sample_c7=True)
        m.step(10000)
        self.assertEqual((ctu.read(0xF2) >> 7) & 1, m.rxc_test_tone.level)
        self.assertEqual(ctu.read(0xF2) & 0x40, 0)
        m.disable_rxc_test_tone()
        self.assertEqual(ctu.external_mask[0xF2], 0x40)
        self.assertFalse(m.snapshot()['rxc_test_tone']['enabled'])
        m.enable_rxc_test_tone([400], sample_c7=True)
        m.reset()
        self.assertFalse(m.snapshot()['rxc_test_tone']['enabled'])
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0)

    def test_invalid_or_conflicting_fixture_does_not_mutate_machine(self):
        m = self.machine()
        for hz in ([], [True], [49], [float('nan')], [float('inf')], [2001], [1, 2, 3]):
            before = len(m.trace)
            with self.assertRaises(ValueError):
                m.enable_rxc_test_tone(hz)
            self.assertEqual(len(m.trace), before)
            self.assertIsNone(m.rxc_test_tone)
        with self.assertRaises(ValueError):
            validate_tone([400], sample_c7=1)
        m.memory.ctu.drive_port(0xF2, 0, 0x80, source='owned input')
        before = m.memory.ctu.external_mask.copy()
        with self.assertRaisesRegex(ValueError, 'already has an external input'):
            m.enable_rxc_test_tone([400], sample_c7=True)
        self.assertEqual(m.memory.ctu.external_mask, before)
        self.assertIsNone(m.rxc_test_tone)
