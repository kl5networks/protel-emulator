from hashlib import sha256
import os
from pathlib import Path
import struct
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import UPMS1200Error, UPMS1200Image
from protel_emulator.upms1200_column_probe import capture_column_pattern
from protel_emulator.upms1200_pcm import UPMSColumnPCM, match_column_carrier_prefix
from protel_emulator.upms1200_pcm_relay import probe_native_pcm_relay
from protel_emulator.upms1200_tone import UPMSColumnTone
from protel_emulator.upms1200_rel import decode_rel_frame


def synthetic_carrier_capture(rate=8000, offset=2):
    tone = UPMSColumnTone(offset)
    tone.phase_step = 7
    capture = UPMSColumnPCM(300000, 440000, sample_rate=rate)
    capture.observe_span(0, 301000, tone, 0, 30)
    tone.enable(30)
    capture.observe_span(301000, 39000, tone, 4, 30)
    tone.advance(301000, 39000, 4, 30)
    capture.observe_span(340000, 100000, tone, 4, 56)
    return capture.pcm()


class CarrierJoinTests(unittest.TestCase):
    def test_join_preserves_active_capture_bytes_and_absolute_grid(self):
        for rate in (8000, 48000):
            for offset in (1, 2):
                with self.subTest(rate=rate, offset=offset):
                    pcm = bytearray(synthetic_carrier_capture(rate, offset))
                    before = bytes(pcm)
                    joined, report = match_column_carrier_prefix(pcm, capture_start_cycle=300000,
                        sample_rate=rate, reload_offset=offset)
                    tail = before[report['replaced_initial_zero_samples'] * 2:]
                    self.assertEqual(joined[report['generated_prefix_samples'] * 2:], tail)
                    self.assertEqual(report['preserved_capture_sha256'], sha256(tail).hexdigest())
                    self.assertEqual(bytes(pcm), before)
                    self.assertLess(report['carrier_fit_relative_squared_error'], 0.0001)
                    self.assertEqual(report['carrier_fit_samples'], rate // 125)
                    self.assertFalse(report['packet_reencoded'])
                    self.assertGreaterEqual(report['fixed_retime_cpu_cycles_numerator'], 0)
                    self.assertLess(report['fixed_retime_cpu_cycles_numerator'], 3579545)
                    self.assertEqual(report['fixed_retime_cpu_cycles_denominator'], 4 * rate)
                    self.assertEqual(len(joined) // 2, report['joined_samples'])

    def test_bad_join_changes_only_the_generated_prefix(self):
        pcm = synthetic_carrier_capture()
        good, a = match_column_carrier_prefix(pcm, capture_start_cycle=300000)
        bad, b = match_column_carrier_prefix(pcm, capture_start_cycle=300000, prefix_phase_offset_steps=13)
        n = a['generated_prefix_samples'] * 2
        self.assertNotEqual(good[:n], bad[:n])
        self.assertEqual(good[n:], bad[n:])
        self.assertEqual(a['preserved_capture_sha256'], b['preserved_capture_sha256'])
        self.assertEqual(a['joined_samples'], b['joined_samples'])

    def test_unqualified_short_silent_and_wrong_frequency_inputs_rejected(self):
        tone = UPMSColumnTone()
        capture = UPMSColumnPCM(0, 30000)
        capture.observe_span(0, 30000, tone, 4, 56)
        for pcm in (b'\0\0' * 100, struct.pack('<32h', *([100] * 32)),
                    struct.pack('<100h', *([100] * 100)), capture.pcm()):
            with self.subTest(size=len(pcm)), self.assertRaises(ValueError):
                match_column_carrier_prefix(pcm, capture_start_cycle=300000)

    def test_intake_bounds_and_aliasing_rejected(self):
        pcm = synthetic_carrier_capture()
        for changes in ({'pcm': b''}, {'pcm': b'\0'}, {'pcm': None}, {'pcm': b'\0' * 1280002},
                        {'capture_start_cycle': True}, {'stream_start_cycle': -1},
                        {'stream_start_cycle': 300001}, {'capture_start_cycle': 9999999},
                        {'sample_rate': True}, {'oscillator_hz': 13312000},
                        {'reload_offset': True}, {'reload_offset': 3},
                        {'prefix_phase_offset_steps': True}, {'prefix_phase_offset_steps': 26}):
            args = dict(pcm=pcm, capture_start_cycle=300000)
            args.update(changes)
            with self.subTest(changes=list(changes)), self.assertRaises(ValueError):
                match_column_carrier_prefix(**args)

    def test_capture_requires_pcm_without_image_access(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            with self.assertRaises(UPMS1200Error):
                capture_column_pattern(b'', b'a')
            image.assert_not_called()

    def test_relay_preflights_before_private_images(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for opts in ({'host_bytes': b''}, {'host_bytes': b'a' * 65}, {'sample_rate': True},
                         {'sample_rate': 44100}, {'join_phase': 'unknown'}, {'checkpoint_steps': 0}):
                with self.subTest(opts=opts), self.assertRaises(UPMS1200Error):
                    probe_native_pcm_relay(b'', **opts)
            image.assert_not_called()

    def test_unfinished_source_does_not_create_receiver_or_fit_missing_audio(self):
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200_column_probe.capture_column_pattern',
                   return_value=({'all_deadlines_reached': False}, b'')), \
             patch('protel_emulator.upms1200.UPMS1200Machine') as machine, \
             patch('protel_emulator.upms1200_pcm_relay.match_column_carrier_prefix') as fit:
            r = probe_native_pcm_relay(b'')
        self.assertEqual(r['stop_reason'], 'source-unfinished')
        self.assertFalse(r['all_deadlines_reached'])
        self.assertFalse(r['receiver_payload_verified'])
        self.assertIsNone(r['receiver'])
        self.assertEqual((r['source_revision'], r['receiver_revision']), ('4.1', '4.1'))
        machine.assert_not_called()
        fit.assert_not_called()

    def test_cli_rejects_options_before_rom_intake(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for opts in (('--native-pcm-rate', '8000'), ('--native-pcm-join', 'matched'),
                     ('--native-pcm-host-pattern-hex', '00'),
                     ('--native-pcm-relay', '--native-pcm-host-pattern-hex', 'ZZ'),
                     ('--native-pcm-relay', '--native-pcm-host-pattern-hex', '')):
            run = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *opts],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertNotIn('/missing/private.bin', run.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedPCMRelayTests(unittest.TestCase):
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

    def assert_native_delivery(self, r, payload):
        self.assertTrue(r['all_deadlines_reached'])
        self.assertTrue(r['source_payload_verified'])
        self.assertTrue(r['receiver_payload_verified'])
        self.assertEqual(r['observed_host_payload_hex'], payload.hex().upper())
        source_frame = r['source']['receive_trace']['recent_transmit_frames'][0]
        actual = decode_rel_frame(bytes.fromhex(source_frame['wire_hex']))
        self.assertEqual(actual.payload, payload)
        rx = r['receiver']['receive_trace']
        self.assertEqual(rx['counts'].get('firmware-crc-gate-passed'), 1)
        self.assertEqual(rx['counts'].get('firmware-frame-rejected', 0), 0)
        self.assertEqual(len(rx['recent_receive_frames']), 1)
        self.assertEqual(rx['recent_receive_frames'][0]['control'], actual.control)
        self.assertTrue(rx['recent_receive_frames'][0]['payload_committed'])
        self.assertEqual(r['receiver']['rxc_edge_stimulus']['pending_edges'], 0)
        self.assertTrue(r['receiver']['rxc_edge_stimulus']['input_time_finished'])
        self.assertFalse(r['join']['packet_reencoded'])

    def test_cross_revision_native_pcm_at_8_and_48_khz(self):
        for source, destination in (('3.7', '4.1'), ('4.1', '3.7')):
            for rate in (8000, 48000):
                with self.subTest(source=source, destination=destination, rate=rate):
                    r = probe_native_pcm_relay(self.images[source], self.images[destination], sample_rate=rate)
                    self.assert_native_delivery(r, b'world')
                    self.assertEqual(r['receiver']['image']['revision'], destination)

    def test_cross_revision_escaped_binary_native_pcm(self):
        payload = b'\x00\xa5\x5a\xa5\x5b\xff'
        for source, destination in (('3.7', '4.1'), ('4.1', '3.7')):
            with self.subTest(source=source, destination=destination):
                r = probe_native_pcm_relay(self.images[source], self.images[destination], host_bytes=payload)
                self.assert_native_delivery(r, payload)

    def test_inverted_prefix_rejects_same_native_packet_without_host_delivery(self):
        for source, destination in (('3.7', '4.1'), ('4.1', '3.7')):
            with self.subTest(source=source, destination=destination):
                r = probe_native_pcm_relay(self.images[source], self.images[destination], join_phase='inverted')
                self.assertTrue(r['all_deadlines_reached'])
                self.assertTrue(r['source_payload_verified'])
                self.assertFalse(r['receiver_payload_verified'])
                self.assertEqual(r['observed_host_payload_hex'], '')
                self.assertEqual(r['receiver']['receive_trace']['counts'].get('firmware-crc-gate-passed', 0), 0)
                self.assertFalse(r['join']['packet_reencoded'])


if __name__ == '__main__':
    unittest.main()
