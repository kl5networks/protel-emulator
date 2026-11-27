import os
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_faults import probe_rel_fault
from tests.test_upms1200_serial import serial_rom


class FaultTests(unittest.TestCase):
    def test_preflight_precedes_private_image_intake(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for fields in ({'scenario': None}, {'scenario': []}, {'scenario': 'unknown'},
                           {'checkpoint_steps': True}, {'checkpoint_steps': 0}, {'checkpoint_steps': 2_000_001}):
                options = dict(scenario='host-stall')
                options.update(fields)
                with self.subTest(fields=fields), self.assertRaises(UPMS1200Error):
                    probe_rel_fault(b'', **options)
            image.assert_not_called()

    def test_unfinished_checkpoint_keeps_host_blocked_without_recovery_or_reset(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: '4.1'}):
            machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=machine) as create:
            report = probe_rel_fault(b'', 'host-stall', checkpoint_steps=1)
        create.assert_called_once()
        self.assertFalse(report['all_deadlines_reached'])
        self.assertEqual(report['fault_error'], 'checkpoint-unfinished')
        self.assertEqual(len(report['checkpoints']), 1)
        self.assertEqual(report['peer']['completed_frames'], 0)
        self.assertGreater(report['peer']['pending_bit_boundaries'], 0)
        self.assertEqual(report['call_pin_stimulus']['queued_events'], 1)
        self.assertFalse(report['physical_waveform_or_packet_verified'])

    def test_cli_unknown_fault_is_rejected_before_rom_open(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        result = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin',
                                 '--rel-fault-scenario', 'unknown'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('/missing/private.bin', result.stderr)

    def test_unfinished_loss_or_control_does_not_query_or_reset(self):
        raw = serial_rom()
        for scenario in ('rxc-loss', 'rxc-active-control', 'rxc-transient', 'rxc-reconnect'):
            with self.subTest(scenario=scenario):
                with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: '4.1'}):
                    machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
                with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
                     patch('protel_emulator.upms1200.UPMS1200Machine', return_value=machine) as create:
                    r = probe_rel_fault(b'', scenario, checkpoint_steps=1)
                create.assert_called_once()
                self.assertFalse(r['all_deadlines_reached'])
                self.assertEqual(r['fault_error'], 'checkpoint-unfinished')
                self.assertEqual(len(r['checkpoints']), 1)
                self.assertEqual(r['host_serial']['queued_host_bytes'], len(b'AT&D0S7=1A\r'))
                self.assertEqual(r['peer']['rxc_stop_cpu_cycle'], None if scenario == 'rxc-active-control' else 6_000_000)
                self.assertFalse(r['peer']['rxc_stopped'])
                self.assertIsNone(r['peer']['rxc_resume_cpu_cycle'])
                self.assertGreater(r['peer']['pending_bit_boundaries'], 0)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedFaultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = {}
        for path in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if path.is_file() and path.stat().st_size == 32768:
                raw = path.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision in ('3.7', '4.1'):
                    cls.images[revision] = raw
        if set(cls.images) != {'3.7', '4.1'}:
            raise AssertionError('both exact private ROM revisions are required')

    def verified_line_report(self, raw, scenario):
        r = probe_rel_fault(raw, scenario)
        self.assertTrue(r['all_deadlines_reached'])
        self.assertIsNone(r['fault_error'])
        self.assertIsNone(r['peer']['failure'])
        self.assertTrue(r['same_machine_without_reset'])
        self.assertTrue(r['peer']['script_exchange_complete'])
        self.assertEqual(r['peer']['completed_frames'], 1)
        self.assertEqual(r['receive_trace']['counts']['firmware-rel-session-started'], 1)
        self.assertEqual(r['host_serial']['framing_errors'], 0)
        self.assertEqual(r['host_serial']['pending_host_levels'], 0)
        self.assertFalse(r['host_serial']['tx_frame_pending'])
        self.assertEqual(r['peer']['host_bytes_not_queued'], 0)
        rx = r['receive_trace']['recent_receive_frames']
        self.assertEqual(len(rx), 1)
        self.assertTrue(rx[0]['crc_passed'] and rx[0]['payload_committed'])
        tx = r['peer']['recent_native_replies']
        self.assertGreaterEqual(len(tx), 4)
        self.assertTrue(all(f['crc_valid'] for f in tx))
        self.assertEqual(tx[0]['control'], 0x30)
        self.assertEqual(tx[0]['payload_hex'], '776F726C64')
        self.assertTrue(all(f['control'] == 0 and f['payload_hex'] == '' for f in tx[1:]))
        return r

    def test_rxc_loss_times_out_natively_and_answers_at_after_close(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                r = self.verified_line_report(raw, 'rxc-loss')
                self.assertTrue(r['peer']['rxc_stopped'])
                self.assertEqual(r['peer']['rxc_stop_cpu_cycle'], 6_000_000)
                boundary = next(c for c in r['checkpoints'] if c['label'] == 'input-stop-boundary')
                self.assertEqual(r['peer']['delivered_edges'], boundary['delivered_rxc_edges'])
                self.assertEqual(r['peer']['native_close_count'], 1)
                self.assertEqual(r['receive_trace']['counts']['firmware-rel-session-cleared'], 1)
                self.assertEqual(r['final_communication_mode'], 'idle')
                at = r['peer']['recent_native_closes'][0]['cpu_cycle']
                self.assertGreater(at, 16_000_000)
                self.assertLess(at, 18_000_000)
                text = r['host_serial']['recent_valid_tx_text']
                self.assertEqual(text.count('hello'), 1)
                self.assertEqual(text.count('CONNECT 1200/REL\r\n'), 1)
                self.assertEqual(text.count('NO CARRIER\r\n'), 1)
                self.assertTrue(text.endswith('OK\r\n'))
                sample = r['host_serial']['firmware_rx_observation']['recent_bytes']
                self.assertEqual(bytes(x['value'] & 127 for x in sample), b'AT&D0S7=1A\rAT\r')

    def test_continued_rxc_control_keeps_session_active_over_same_interval(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                r = self.verified_line_report(raw, 'rxc-active-control')
                self.assertFalse(r['peer']['rxc_stopped'])
                self.assertIsNone(r['peer']['rxc_stop_cpu_cycle'])
                self.assertEqual(r['peer']['native_close_count'], 0)
                self.assertEqual(r['receive_trace']['counts'].get('firmware-rel-session-cleared', 0), 0)
                self.assertEqual(r['final_communication_mode'], 'pulse-width-timer')
                text = r['host_serial']['recent_valid_tx_text']
                self.assertTrue(text.endswith('hello'))
                self.assertNotIn('NO CARRIER', text)
                capture = r['host_serial']['tx_captures'][0]
                self.assertEqual(capture['valid_bytes'], 5)
                self.assertEqual(capture['valid_bytes_sha256'], sha256(b'hello').hexdigest())
                boundary = next(c for c in r['checkpoints'] if c['label'] == 'input-stop-boundary')
                self.assertGreater(r['peer']['delivered_edges'], boundary['delivered_rxc_edges'])

    def test_host_stall_reports_busy_and_recovers_exact_data_after_release(self):
        expected = bytes(range(256)) + bytes(range(144)) + b'after-stall'
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                r = probe_rel_fault(raw, 'host-stall')
                self.assertTrue(r['all_deadlines_reached'])
                self.assertIsNone(r['fault_error'])
                self.assertIsNone(r['peer']['failure'])
                self.assertTrue(r['same_machine_without_reset'])
                self.assertTrue(r['peer']['script_exchange_complete'])
                self.assertEqual(r['peer']['completed_frames'], 4)
                stalled = next(c for c in r['checkpoints'] if c['label'] == 'host-stalled')
                self.assertEqual(stalled['host_tx_captures'][0]['frames'], 0)
                self.assertGreater(stalled['native_host_output_blocks'], 0)
                self.assertEqual(stalled['native_reply_controls'], [0x30, 0x38])
                rx = r['receive_trace']['recent_receive_frames']
                self.assertEqual([f['control'] for f in rx], [0x20, 0x60, 0x00, 0x60])
                self.assertEqual([f['provisional_payload_bytes'] for f in rx], [400, 200, 0, 11])
                self.assertTrue(all(f['crc_passed'] for f in rx))
                self.assertEqual([f['payload_committed'] for f in rx], [True, False, False, True])
                self.assertEqual([f['buffer_full'] for f in rx], [False, True, False, False])
                tx = r['peer']['recent_native_replies']
                self.assertTrue(all(f['crc_valid'] and f['payload_hex'] == '' for f in tx))
                self.assertIn(0x08, [f['control'] for f in tx])
                self.assertIn(0x70, [f['control'] for f in tx])
                capture = r['host_serial']['tx_captures'][0]
                self.assertEqual(capture['frames'], len(expected))
                self.assertEqual(capture['valid_bytes'], len(expected))
                self.assertEqual(capture['invalid_frames'], 0)
                self.assertEqual(capture['valid_bytes_sha256'], sha256(expected).hexdigest())
                self.assertEqual(r['host_serial']['framing_errors'], 0)
                self.assertEqual(r['host_serial']['pending_host_levels'], 0)
                self.assertFalse(r['host_serial']['tx_frame_pending'])
                self.assertGreater(r['host_serial']['tx_frames_outside_history'], 0)
                self.assertEqual(r['call_pin_stimulus']['pending_events'], 0)
                self.assertEqual(r['call_pin_stimulus']['recent_applied'][-1]['cpu_cycle'], 11_100_000)
                self.assertEqual(r['receive_trace']['counts'].get('firmware-rel-session-cleared', 0), 0)

    def test_transient_loss_restores_fresh_bidirectional_data_in_original_session(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                r = probe_rel_fault(raw, 'rxc-transient')
                self.assertTrue(r['all_deadlines_reached'])
                self.assertIsNone(r['fault_error'])
                self.assertIsNone(r['peer']['failure'])
                self.assertTrue(r['peer']['script_exchange_complete'])
                self.assertTrue(r['peer']['rxc_resumed'])
                self.assertFalse(r['peer']['rxc_stopped'])
                self.assertEqual(r['peer']['rxc_resume_cpu_cycle'], 9_000_000)
                self.assertEqual(r['peer']['native_close_count'], 0)
                self.assertEqual(r['receive_trace']['counts']['firmware-rel-session-started'], 1)
                self.assertEqual(r['receive_trace']['counts'].get('firmware-rel-session-cleared', 0), 0)
                rx = r['receive_trace']['recent_receive_frames']
                self.assertEqual([f['control'] for f in rx], [0x20, 0x60, 0x20])
                self.assertTrue(all(f['crc_passed'] and f['payload_committed'] for f in rx))
                tx = r['peer']['recent_native_replies']
                self.assertTrue(all(f['crc_valid'] for f in tx))
                self.assertEqual([f['payload_hex'] for f in tx if f['payload_hex']], ['776F726C64', '6672657368'])
                host = r['host_serial']
                self.assertEqual(host['framing_errors'], 0)
                self.assertEqual(host['pending_host_levels'], 0)
                self.assertFalse(host['tx_frame_pending'])
                capture = host['tx_captures'][0]
                self.assertEqual(capture['valid_bytes'], 19)
                self.assertEqual(capture['invalid_frames'], 0)
                self.assertEqual(capture['valid_bytes_sha256'], sha256(b'helloafter-dropdone').hexdigest())
                self.assertNotIn('NO CARRIER', host['recent_valid_tx_text'])
                self.assertEqual(r['final_communication_mode'], 'pulse-width-timer')

    def test_native_timeout_reanswer_fresh_data_second_close_and_at_without_reset(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                r = probe_rel_fault(raw, 'rxc-reconnect')
                self.assertTrue(r['all_deadlines_reached'])
                self.assertIsNone(r['fault_error'])
                self.assertIsNone(r['peer']['failure'])
                self.assertTrue(r['same_machine_without_reset'])
                self.assertTrue(r['peer']['script_exchange_complete'])
                self.assertTrue(r['peer']['rxc_resumed'])
                self.assertEqual(r['peer']['rxc_resume_cpu_cycle'], 18_010_000)
                self.assertEqual(r['peer']['native_close_count'], 2)
                self.assertEqual(r['peer']['completed_frames'], 5)
                self.assertEqual(r['receive_trace']['counts']['firmware-rel-session-started'], 2)
                self.assertEqual(r['receive_trace']['counts']['firmware-rel-session-cleared'], 2)
                self.assertEqual(r['final_communication_mode'], 'idle')
                self.assertTrue(all(f['crc_passed'] and f['payload_committed'] for f in r['receive_trace']['recent_receive_frames']))
                tx = r['peer']['recent_native_replies']
                self.assertTrue(all(f['crc_valid'] for f in tx))
                self.assertEqual([f['payload_hex'] for f in tx if f['payload_hex']], ['776F726C64', '6672657368'])
                host = r['host_serial']
                self.assertEqual(host['framing_errors'], 0)
                self.assertEqual(host['pending_host_levels'], 0)
                self.assertFalse(host['tx_frame_pending'])
                text = host['recent_valid_tx_text']
                self.assertEqual(text.count('CONNECT 1200/REL\r\n'), 2)
                self.assertEqual(text.count('NO CARRIER\r\n'), 2)
                self.assertEqual(text.count('hello'), 1)
                self.assertEqual(text.count('secondfinish'), 1)
                self.assertTrue(text.endswith('OK\r\n'))
                sample = host['firmware_rx_observation']['recent_bytes']
                self.assertEqual(bytes(f['value'] & 127 for f in sample), b'AT&D0S7=1A\rATA\rAT\r')
