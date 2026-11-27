import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_lifecycle import probe_rel_lifecycle
from tests.test_upms1200_serial import serial_rom


class LifecycleTests(unittest.TestCase):
    def test_preflight_precedes_private_image_intake(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for fields in ({'reconnect': 1}, {'reconnect': None}, {'checkpoint_steps': True},
                           {'checkpoint_steps': 0}, {'checkpoint_steps': 2000001}):
                with self.subTest(fields=fields), self.assertRaises(UPMS1200Error):
                    probe_rel_lifecycle(b'', **fields)
            image.assert_not_called()

    def test_unfinished_checkpoint_retains_stimuli_without_attempting_reanswer(self):
        raw = serial_rom()
        # Synthetic execution verifies construction and unfinished reporting only.
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: '4.1'}):
            machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=machine) as create:
            report = probe_rel_lifecycle(b'', reconnect=True, checkpoint_steps=1)
        create.assert_called_once()
        self.assertFalse(report['all_deadlines_reached'])
        self.assertEqual(report['lifecycle_error'], 'checkpoint-unfinished')
        self.assertEqual(report['final_stop_reason'], 'instruction-budget')
        self.assertEqual(len(report['checkpoints']), 1)
        self.assertEqual(report['peer']['requested_frames'], 3)
        self.assertEqual(report['peer']['completed_frames'], 0)
        self.assertGreater(report['peer']['pending_bit_boundaries'], 0)
        self.assertEqual(report['host_serial']['queued_host_bytes'], len(b'AT&D0S7=1A\r'))
        self.assertFalse(report['physical_waveform_or_packet_verified'])

    def test_cli_unknown_lifecycle_is_rejected_before_rom_open(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        result = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin',
                                 '--rel-lifecycle', 'unknown'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('/missing/private.bin', result.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedLifecycleTests(unittest.TestCase):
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

    def verified_report(self, raw, reconnect):
        report = probe_rel_lifecycle(raw, reconnect=reconnect)
        self.assertTrue(report['all_deadlines_reached'])
        self.assertIsNone(report['lifecycle_error'])
        self.assertIsNone(report['peer']['failure'])
        self.assertTrue(report['peer']['script_exchange_complete'])
        self.assertEqual(report['final_communication_mode'], 'idle')
        self.assertEqual(report['host_serial']['framing_errors'], 0)
        self.assertEqual(report['host_serial']['pending_host_levels'], 0)
        self.assertFalse(report['host_serial']['tx_frame_pending'])
        self.assertTrue(all(r['crc_valid'] for r in report['peer']['recent_native_replies']))
        return report

    def test_native_close_clears_session_and_returns_no_carrier(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.verified_report(raw, False)
                self.assertEqual(report['peer']['native_close_count'], 1)
                self.assertEqual(report['receive_trace']['counts']['firmware-rel-session-started'], 1)
                self.assertEqual(report['receive_trace']['counts']['firmware-rel-session-cleared'], 1)
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x50])
                self.assertEqual([r['payload_hex'] for r in tx], ['776F726C64', ''])
                text = report['host_serial']['recent_valid_tx_text']
                self.assertEqual(text.count('CONNECT 1200/REL\r\n'), 1)
                self.assertTrue(text.endswith('helloNO CARRIER\r\n'))

    def test_reanswer_fresh_data_second_close_and_at_query_without_reset(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.verified_report(raw, True)
                self.assertTrue(report['same_machine_without_reset'])
                counts = report['receive_trace']['counts']
                self.assertEqual(counts['firmware-rel-session-started'], 2)
                self.assertEqual(counts['firmware-rel-session-cleared'], 2)
                self.assertEqual(report['peer']['native_close_count'], 2)
                self.assertEqual(report['peer']['completed_frames'], 7)
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['control'] for r in rx], [0x20, 0x50, 0x10, 0x20, 0x60, 0x10, 0x50])
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] for r in rx))
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x50, 0x30, 0x70, 0x10])
                self.assertEqual([r['payload_hex'] for r in tx], ['776F726C64', '', '6672657368', '', ''])
                text = report['host_serial']['recent_valid_tx_text']
                self.assertEqual(text.count('CONNECT 1200/REL\r\n'), 2)
                self.assertEqual(text.count('NO CARRIER\r\n'), 2)
                self.assertEqual(text.count('hello'), 1)
                self.assertEqual(text.count('secondfinish'), 1)
                self.assertTrue(text.endswith('OK\r\n'))
                sample = report['host_serial']['firmware_rx_observation']['recent_bytes']
                self.assertEqual(bytes(r['value'] & 127 for r in sample), b'AT&D0S7=1A\rATA\rAT\r')
