import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from protel_emulator import protel_machine
from protel_emulator.protel_hw import EPROM_SIZE
from protel_emulator.protel_observed import DD8822ObservedMachine
from protel_emulator.protel_call_observer import DD8822CallObserver


class CallObserverTest(unittest.TestCase):
    def test_return_entry_requires_executed_wait_and_matching_firmware_result(self):
        cpu = SimpleNamespace(a=0x01, p=0, pc=0xD6B3, CARRY=1)
        observer = DD8822CallObserver()
        observer.observe_instruction('8677', 1, cpu)
        self.assertFalse(observer.snapshot()['call_progress_tone_accepted'])
        observer.observe_instruction('D706', 2, cpu)
        observer.observe_instruction('D68D', 2, cpu)
        cpu.p = 1
        observer.observe_instruction('8677', 3, cpu)
        self.assertFalse(observer.snapshot()['call_progress_tone_accepted'])
        cpu.p = 0
        cpu.a = 0
        observer.observe_instruction('8677', 4, cpu)
        self.assertFalse(observer.snapshot()['call_progress_tone_accepted'])
        # A successful/disabled return without the executed match branch
        # remains insufficient, even when the caller sees A=$01, C clear.
        cpu.a = 0x01
        observer.observe_instruction('8677', 5, cpu)
        self.assertFalse(observer.snapshot()['call_progress_tone_accepted'])
        observer.observe_instruction('D68D', 6, cpu)
        observer.observe_instruction('8677', 7, cpu)
        state = observer.snapshot()
        self.assertTrue(state['call_progress_tone_accepted'])
        self.assertTrue(state['call_progress_return']['selected_profile_matched'])
        self.assertFalse(state['modem_handshake_reached'])
        self.assertFalse(state['full_firmware_call'])
        self.assertEqual(cpu.a, 0x01)
        self.assertEqual(cpu.p, 0)

    def test_live_machine_observes_executed_entries_and_reset_clears_evidence(self):
        rom = bytearray([0xFF]) * EPROM_SIZE
        rom[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        rom[0x7E47:0x7E4A] = bytes((0x4C, 0x69, 0x9A))
        stages = [0x9A69, 0x98BA, 0x85C1, 0xD706, 0xAB6E, 0xABAC, 0xAB0F, 0xAA97]
        for pc, target in zip(stages, stages[1:] + [0xAA97]):
            rom[pc - 0x8000:pc - 0x8000 + 3] = bytes((0x4C, target & 255, target >> 8))
        with patch.object(protel_machine, 'DD8822_SHA256', hashlib.sha256(rom).hexdigest()):
            m = DD8822ObservedMachine(rom)
            m.set_debug(breakpoints=[0xABAC])
            m.step(8)
            self.assertFalse(m.snapshot()['firmware_call_path']['carrier_gate_passed'])
            m.set_debug(breakpoints=[])
            m.step(3)
            state = m.snapshot()['firmware_call_path']
            self.assertTrue(state['dialing_routine_reached'])
            self.assertTrue(state['modem_handshake_reached'])
            self.assertTrue(state['carrier_gate_passed'])
            self.assertTrue(state['command_dispatch_reached'])
            self.assertFalse(state['full_firmware_call'])
            self.assertFalse(state['physical_wiring_verified'])
            self.assertEqual([e['pc'] for e in state['events']], ['%04X' % x for x in stages])
            self.assertEqual(m.rom, bytes(rom))
            m.reset()
            self.assertEqual(m.snapshot()['firmware_call_path']['events'], [])

    def test_observer_history_is_bounded_and_unknown_entries_do_not_establish_stages(self):
        observer = DD8822CallObserver()
        observer.observe_instruction('1234', 1)
        observer.observe_instruction('BDAB', 2)
        self.assertEqual(observer.snapshot()['events'], [])
        self.assertEqual(observer.snapshot()['voice_wait_iterations'], 1)
        for i in range(100):
            observer.observe_instruction('BDB3', i)
        self.assertEqual(len(observer.snapshot()['events']), 32)
        self.assertEqual(observer.snapshot()['counts']['BDB3'], 100)
        self.assertFalse(observer.snapshot()['dialing_routine_reached'])
