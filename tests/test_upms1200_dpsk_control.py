import os
from pathlib import Path
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_dpsk_control import interpret_k212_write, probe_dpsk_control
from tests.test_upms1200_serial import serial_rom


class DPSKControlTests(unittest.TestCase):
    def test_candidate_registers_distinguish_baud_mode_and_direction(self):
        dpsk = interpret_k212_write(0, 0x1A)
        self.assertEqual(dpsk['mode'], 6)
        self.assertEqual(dpsk['candidate_character_format'], '8N1')
        self.assertEqual(dpsk['candidate_bit_rate'], 1200)
        self.assertEqual(dpsk['candidate_symbol_rate'], 600)
        self.assertEqual(dpsk['candidate_tx_carrier_hz'], 2400)
        self.assertEqual(interpret_k212_write(0, 0x1B)['candidate_tx_carrier_hz'], 1200)
        self.assertEqual(interpret_k212_write(0, 0x32)['mode_name'], 'Bell 103 FSK')
        self.assertEqual(interpret_k212_write(0, 0x1E)['candidate_character_format'],
                         '8+parity+1-stop or 8N2')
        self.assertFalse(dpsk['chip_identity_verified'])

    def test_candidate_training_and_data_controls_remain_passive(self):
        self.assertTrue(interpret_k212_write(1, 4)['reset'])
        self.assertEqual(interpret_k212_write(1, 128)['transmit_pattern'], 'mark')
        self.assertEqual(interpret_k212_write(1, 192)['transmit_pattern'], 'space')
        self.assertEqual(interpret_k212_write(1, 0)['transmit_pattern'], 'TXD')
        self.assertFalse(interpret_k212_write(1, 0)['scrambler_bypass'])
        self.assertTrue(interpret_k212_write(3, 32)['answer_tone_enabled'])
        self.assertEqual(interpret_k212_write(2, 8)['register'], 'unassigned-for-this-write-profile')
        for args in ((True, 0), (8, 0), (0, True), (0, 256)):
            with self.assertRaises(ValueError):
                interpret_k212_write(*args)

    def test_invalid_deadlines_fail_before_any_rom_execution(self):
        with patch.object(UPMS1200Machine, 'run', side_effect=AssertionError('must not execute')):
            for opts in ({'transition_cycle': True}, {'transition_cycle': 2299999},
                         {'transition_cycle': 2500001}, {'end_cycle': 4000001},
                         {'checkpoint_steps': 0}):
                with self.assertRaises(UPMS1200Error):
                    probe_dpsk_control(b'', **opts)

    def test_under_budget_cannot_report_retained_dpsk_or_complete_history(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-dpsk-control'}):
            r = probe_dpsk_control(raw, checkpoint_steps=1)
        self.assertEqual(len(r['cases']), 3)
        for c in r['cases']:
            self.assertFalse(c['checkpoint']['deadline_reached'])
            self.assertFalse(c['complete_write_history'])
            self.assertFalse(c['dpsk_request_retained'])
            self.assertFalse(c['returned_to_fsk_after_dpsk_request'])
        self.assertFalse(r['audio_carrier_verified'])
        self.assertFalse(r['dpsk_payload_verified'])


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedDPSKControlTests(unittest.TestCase):
    def test_timely_status_retains_dpsk_request_and_late_status_falls_back_in_both_roms(self):
        images = {}
        for p in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if p.is_file() and p.stat().st_size == 32768:
                raw = p.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision:
                    images[revision] = raw
        self.assertEqual(set(images), {'3.7', '4.1'})
        for revision, raw in images.items():
            report = probe_dpsk_control(raw)
            for c, label in zip(report['cases'], ('CONNECT 1200/REL', 'CONNECT 1200', 'CONNECT')):
                with self.subTest(revision=revision, case=c['case']):
                    r = c['checkpoint']
                    self.assertTrue(r['deadline_reached'])
                    self.assertEqual(c['serial_text'], ('\n' if revision == '3.7' else '\r\n') + label + '\r\n')
                    self.assertEqual(r['host_serial']['framing_errors'], 0)
                    self.assertEqual(r['rxc_experiment']['scheduled_edges'], 0)
                    self.assertEqual(r['ctu']['communication_mode'], 'idle')
                    self.assertEqual(r['ignored_rom_writes'], 0)
                    self.assertTrue(c['complete_write_history'])
                    self.assertEqual(c['dpsk_request_retained'], c['case'] == 'timely-08-to-28')
                    self.assertEqual(c['returned_to_fsk_after_dpsk_request'], c['case'] != 'timely-08-to-28')
                    self.assertEqual(r['control_input_experiment']['pending_changes'], 0)
                    cr0 = [e['value'] for e in r['control_bus']['recent_writes'] if e['address'] == 0]
                    self.assertEqual(cr0, [0x32, 0x1A] if c['case'] == 'timely-08-to-28' else [0x32, 0x1A, 0x32])
            self.assertFalse(report['chip_identity_verified'])
            self.assertFalse(report['dpsk_payload_verified'])


if __name__ == '__main__':
    unittest.main()
