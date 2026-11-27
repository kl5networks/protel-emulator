import os
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_host_control import probe_rel_host_control
from tests.test_upms1200_serial import serial_rom


class HostControlTests(unittest.TestCase):
    def test_invalid_policy_fixture_precedes_private_image_intake(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for fields in ({'scenario': None}, {'scenario': []}, {'scenario': 'unknown'},
                           {'policy': True}, {'policy': -1}, {'policy': 3}, {'policy': []},
                           {'checkpoint_steps': True}, {'checkpoint_steps': 0}, {'checkpoint_steps': 2_000_001}):
                options = dict(scenario='connection')
                options.update(fields)
                with self.subTest(fields=fields), self.assertRaises(UPMS1200Error):
                    probe_rel_host_control(b'', **options)
            image.assert_not_called()

    def test_unfinished_policy_fixture_retains_requested_inputs_without_reset(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: '4.1'}):
            machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=machine) as create:
            r = probe_rel_host_control(b'', 'connection', policy=2, checkpoint_steps=1)
        create.assert_called_once()
        self.assertFalse(r['all_deadlines_reached'])
        self.assertEqual(len(r['checkpoints']), 1)
        self.assertEqual(r['pc5_low_cpu_cycle'], 50_000)
        self.assertEqual(r['host_serial']['queued_host_bytes'], len(b'AT&D2S7=1A\r'))
        self.assertEqual(r['call_pin_stimulus']['pending_events'], 2)
        self.assertEqual(r['peer']['completed_frames'], 0)
        self.assertGreater(r['peer']['pending_bit_boundaries'], 0)
        self.assertFalse(r['physical_waveform_or_packet_verified'])

    def test_cli_policy_preflight_does_not_open_missing_rom(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for options in (('--rel-host-control', 'unknown'),
                        ('--rel-host-control', 'connection', '--rel-host-policy', '3'),
                        ('--rel-host-policy', '2')):
            result = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *options],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn('/missing/private.bin', result.stderr)

    def test_unfinished_close_does_not_queue_query_or_change_pending_handoff(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: '4.1'}):
            machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=machine) as create:
            r = probe_rel_host_control(b'', 'pc5-close', checkpoint_steps=1)
        create.assert_called_once()
        self.assertFalse(r['all_deadlines_reached'])
        self.assertEqual(r['host_serial']['queued_host_bytes'], len(b'AT&D2S7=1A\r'))
        self.assertEqual(r['call_pin_stimulus']['pending_events'], 4)
        capture = r['host_serial']['tx_edge_captures'][0]
        self.assertFalse(capture['window_finished'])
        self.assertEqual(capture['edges'], 0)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedHostControlTests(unittest.TestCase):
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

    def test_early_input_connects_under_all_three_native_host_policies(self):
        for revision, raw in self.images.items():
            for policy in (0, 1, 2):
                with self.subTest(revision=revision, policy=policy):
                    r = probe_rel_host_control(raw, 'connection', policy=policy)
                    self.assertTrue(r['all_deadlines_reached'])
                    self.assertTrue(r['same_machine_without_reset'])
                    peer = r['peer']
                    self.assertIsNone(peer['failure'])
                    self.assertTrue(peer['script_exchange_complete'])
                    self.assertEqual(peer['host_bytes_not_queued'], 0)
                    self.assertEqual(peer['native_close_count'], 0)
                    tx = peer['recent_native_replies']
                    self.assertEqual([f['control'] for f in tx], [0x30, 0x70, 0x30])
                    self.assertEqual([f['payload_hex'] for f in tx], ['776F726C64', '', ''])
                    self.assertTrue(all(f['crc_valid'] for f in tx))
                    trace = r['receive_trace']
                    self.assertEqual(trace['counts']['firmware-rel-session-started'], 1)
                    self.assertEqual(trace['counts'].get('firmware-rel-session-cleared', 0), 0)
                    self.assertTrue(all(f['crc_passed'] and f['payload_committed'] and f['transmit_ack_advanced']
                                        for f in trace['recent_receive_frames']))
                    host = r['host_serial']
                    self.assertEqual(host['framing_errors'], 0)
                    self.assertEqual(host['pending_host_levels'], 0)
                    self.assertFalse(host['tx_frame_pending'])
                    prefix = '\n' if revision == '3.7' else '\r\n'
                    self.assertEqual(host['recent_valid_tx_text'], prefix + 'CONNECT 1200/REL\r\nhelloagaindone')
                    capture = host['tx_captures'][0]
                    self.assertEqual(capture['valid_bytes'], 14)
                    self.assertEqual(capture['invalid_frames'], 0)
                    self.assertEqual(capture['valid_bytes_sha256'], sha256(b'helloagaindone').hexdigest())
                    sampled = host['firmware_rx_observation']['recent_bytes']
                    self.assertEqual(bytes(b['value'] & 127 for b in sampled), ('AT&D%dS7=1A\r' % policy).encode())
                    self.assertIn(r['final_communication_mode'], ('pulse-width-timer', 'single-tone-column'))
                    applied = r['call_pin_stimulus']['recent_applied']
                    self.assertEqual(applied[0]['cpu_cycle'], 50_000)
                    self.assertFalse(applied[0]['pins'] & 32)

    def test_late_input_policies_abort_before_call_input_is_asserted(self):
        for revision, raw in self.images.items():
            for policy in (1, 2):
                with self.subTest(revision=revision, policy=policy):
                    r = probe_rel_host_control(raw, 'late-input', policy=policy)
                    self.assertTrue(r['all_deadlines_reached'])
                    self.assertEqual(r['receive_trace']['counts'].get('firmware-rel-session-started', 0), 0)
                    self.assertEqual(r['peer']['native_reply_count'], 0)
                    self.assertEqual(r['peer']['host_bytes_not_queued'], 5)
                    prefix = '\n' if revision == '3.7' else '\r\n'
                    self.assertEqual(r['host_serial']['recent_valid_tx_text'], prefix + 'NO CARRIER\r\n')
                    self.assertEqual(r['host_serial']['framing_errors'], 0)
                    self.assertEqual(r['final_communication_mode'], 'idle')
                    self.assertTrue(all(f['end_cpu_cycle'] < 3_000_000 for f in r['host_serial']['recent_tx_frames']))
                    self.assertFalse(r['physical_waveform_or_packet_verified'])

    def test_native_close_with_flow_handoff_and_matched_controls(self):
        for revision, raw in self.images.items():
            for scenario in ('pc5-close', 'pc5-held', 'pc5-close-ungated'):
                with self.subTest(revision=revision, scenario=scenario):
                    r = probe_rel_host_control(raw, scenario, policy=2)
                    self.assertTrue(r['all_deadlines_reached'])
                    self.assertIsNone(r['control_error'])
                    self.assertTrue(r['same_machine_without_reset'])
                    peer = r['peer']
                    self.assertIsNone(peer['failure'])
                    self.assertTrue(peer['script_exchange_complete'])
                    self.assertEqual(peer['host_bytes_not_queued'], 0)
                    tx = peer['recent_native_replies']
                    self.assertTrue(all(f['crc_valid'] for f in tx))
                    self.assertEqual(b''.join(bytes.fromhex(f['payload_hex']) for f in tx), b'world')
                    rx = r['receive_trace']['recent_receive_frames']
                    self.assertEqual([f['control'] for f in rx], [0x20, 0x60, 0x20])
                    self.assertTrue(all(f['crc_passed'] and f['payload_committed'] for f in rx))
                    host = r['host_serial']
                    self.assertEqual(host['pending_host_levels'], 0)
                    self.assertFalse(host['tx_frame_pending'])
                    capture = host['tx_edge_captures'][0]
                    self.assertTrue(capture['window_finished'])
                    self.assertEqual(capture['edges_outside_history'], 0)
                    text = host['recent_valid_tx_text']
                    prefix = '\n' if revision == '3.7' else '\r\n'
                    sampled = bytes(b['value'] & 127 for b in host['firmware_rx_observation']['recent_bytes'])
                    if scenario == 'pc5-held':
                        self.assertEqual(peer['native_close_count'], 0)
                        self.assertEqual(r['receive_trace']['counts'].get('firmware-rel-session-cleared', 0), 0)
                        self.assertIn(r['final_communication_mode'], ('pulse-width-timer', 'single-tone-column'))
                        self.assertEqual(text, prefix + 'CONNECT 1200/REL\r\nhelloagaindone')
                        self.assertEqual(capture['edges'], 0)
                        self.assertEqual(sampled, b'AT&D2S7=1A\r')
                        expected = b'helloagaindone'
                    else:
                        self.assertEqual(peer['native_close_count'], 1)
                        self.assertEqual(r['receive_trace']['counts']['firmware-rel-session-cleared'], 1)
                        self.assertEqual(r['final_communication_mode'], 'idle')
                        self.assertEqual([f['control'] for f in tx], [0x30, 0x50, 0x10])
                        self.assertEqual(sampled, b'AT&D2S7=1A\rAT\r')
                        close_cycle = peer['recent_native_closes'][0]['cpu_cycle']
                        self.assertGreater(close_cycle, 8_000_000)
                        self.assertLess(close_cycle, 10_000_000)
                        if scenario == 'pc5-close-ungated' and revision == '4.1':
                            # This is a failing output baseline, not a repaired
                            # disconnect. Keep the actual pin error observable.
                            self.assertGreater(host['framing_errors'], 0)
                            self.assertNotIn('NO CARRIER', text)
                            self.assertTrue(text.endswith(prefix + 'OK\r\n'))
                            first, second = capture['recent_edges'][:2]
                            self.assertEqual((first['pc'], first['level']), ('E274', 0))
                            self.assertEqual((second['pc'], second['level']), ('EBAD', 1))
                            self.assertGreater(first['cpu_cycle'], close_cycle)
                            self.assertLess(second['cpu_cycle'] - first['cpu_cycle'], 746)
                            continue
                        self.assertEqual(capture['recent_edges'][0]['pc'], 'E8BC')
                        expected = b'helloagaindoneNO CARRIER\r\n' + prefix.encode() + b'OK\r\n'
                        self.assertEqual(text, prefix + 'CONNECT 1200/REL\r\n' + expected.decode())
                    self.assertEqual(host['framing_errors'], 0)
                    output = host['tx_captures'][0]
                    self.assertEqual(output['valid_bytes'], len(expected))
                    self.assertEqual(output['invalid_frames'], 0)
                    self.assertEqual(output['valid_bytes_sha256'], sha256(expected).hexdigest())


if __name__ == '__main__':
    unittest.main()
