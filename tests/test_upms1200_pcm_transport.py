from pathlib import Path
from types import SimpleNamespace
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_pcm_transport import probe_streamed_native_pcm_relay
from protel_emulator.upms1200_rel import decode_rel_frame
from tests.test_upms1200_timing import timer_rom


class PCMTransportTests(unittest.TestCase):
    def test_options_rejected_before_private_image_intake(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for opts in ({'host_bytes': b''}, {'sample_rate': 44100}, {'join_phase': 'unknown'},
                         {'chunk_samples': True}, {'chunk_samples': 0}, {'chunk_samples': 1601},
                         {'checkpoint_steps': 0}):
                with self.subTest(opts=opts), self.assertRaises(UPMS1200Error):
                    probe_streamed_native_pcm_relay(b'', **opts)
            image.assert_not_called()

    def test_source_budget_failure_never_fits_or_executes_receiver(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        machine.attach_receive_trace()
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200_pcm_transport._configure', return_value=machine) as configure, \
             patch('protel_emulator.upms1200_pcm_transport.match_column_carrier_prefix') as fit:
            r = probe_streamed_native_pcm_relay(b'', checkpoint_steps=1)
        self.assertEqual(r['stop_reason'], 'source-unfinished')
        self.assertFalse(r['all_deadlines_reached'])
        self.assertFalse(r['receiver_payload_verified'])
        self.assertIsNone(r['receiver'])
        self.assertGreater(r['source']['timing']['column_pcm']['pending_samples'], 0)
        self.assertEqual(configure.call_count, 1)
        fit.assert_not_called()

    def test_cli_streaming_parameters_preflight_before_rom(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for args in (('--native-pcm-stream',), ('--native-pcm-chunk-samples', '160'),
                     ('--native-pcm-relay', '--native-pcm-chunk-samples', '160'),
                     ('--native-pcm-relay', '--native-pcm-stream', '--native-pcm-chunk-samples', '0')):
            run = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *args],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertNotIn('/missing/private.bin', run.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedPCMTransportTests(unittest.TestCase):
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

    def assert_transport(self, r):
        self.assertTrue(r['all_deadlines_reached'])
        self.assertTrue(r['source_payload_verified'])
        self.assertEqual(r['stop_reason'], 'all-audio-drained')
        out = r['source']['timing']['column_pcm']
        stream = r['receiver']['rxc_edge_stimulus']
        self.assertEqual(out['read_samples'], out['samples'])
        self.assertEqual(out['sha256'], out['read_pcm_sha256'])
        self.assertEqual(out['queued_samples'], 0)
        self.assertLessEqual(out['queue_high_water_samples'], r['chunk_samples'] + 1)
        self.assertLessEqual(stream['queue_high_water_samples'], r['chunk_samples'] + 1)
        self.assertEqual(stream['pending_samples'], stream['pending_edges'])
        self.assertEqual(stream['pending_samples'], 0)
        self.assertEqual(stream['underrun_events'], 0)
        self.assertTrue(stream['input_time_finished'])
        self.assertEqual(stream['accepted_pcm_sha256'], stream['consumed_pcm_sha256'])
        self.assertEqual(stream['processed_samples'], stream['accepted_samples'])
        self.assertEqual(stream['accepted_samples'], r['join']['generated_prefix_samples']
                         + r['preserved_native_tail_samples'])
        self.assertLessEqual(r['startup_observation_samples'], 6400)
        self.assertGreater(r['native_samples_after_training'], 1000)
        self.assertFalse(r['packet_reencoded'])
        self.assertFalse(r['live_duplex_implemented'])

    def assert_delivery(self, r, payload):
        self.assert_transport(r)
        self.assertTrue(r['receiver_payload_verified'])
        self.assertEqual(r['observed_host_payload_hex'], payload.hex().upper())
        actual = decode_rel_frame(bytes.fromhex(r['source']['receive_trace']['recent_transmit_frames'][0]['wire_hex']))
        self.assertEqual(actual.payload, payload)
        frames = r['receiver']['receive_trace']['recent_receive_frames']
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]['control'], actual.control)
        self.assertTrue(frames[0]['crc_passed'])
        self.assertTrue(frames[0]['payload_committed'])

    def test_native_ascii_stream_both_directions_at_all_pcm_rates(self):
        for source, receiver in (('3.7', '4.1'), ('4.1', '3.7')):
            for rate, chunk in ((8000, 160), (16000, 80), (48000, 1600)):
                with self.subTest(source=source, receiver=receiver, rate=rate, chunk=chunk):
                    r = probe_streamed_native_pcm_relay(self.images[source], self.images[receiver],
                                                       sample_rate=rate, chunk_samples=chunk)
                    self.assert_delivery(r, b'world')
                    if source == '3.7' and rate == 8000:
                        self.assertEqual(r['source']['timing']['column_pcm']['sha256'],
                            '109adff98cc550cd6831ed4c6697194e68cd3226dd6473f73110992a56c1a658')
                        self.assertEqual(r['preserved_native_tail_sha256'],
                            '8d29ac85c8d630c6682fa6a10ae500d8eddb8a17a406354651e714afe264cb54')

    def test_streamed_binary_both_directions(self):
        payload = b'\x00\xa5\x5a\xa5\x5b\xff'
        for source, receiver in (('3.7', '4.1'), ('4.1', '3.7')):
            with self.subTest(source=source, receiver=receiver):
                r = probe_streamed_native_pcm_relay(self.images[source], self.images[receiver],
                                                   host_bytes=payload, chunk_samples=80)
                self.assert_delivery(r, payload)

    def test_prefix_only_inversion_still_rejects_native_packet_both_directions(self):
        for source, receiver in (('3.7', '4.1'), ('4.1', '3.7')):
            with self.subTest(source=source, receiver=receiver):
                r = probe_streamed_native_pcm_relay(self.images[source], self.images[receiver], join_phase='inverted')
                self.assert_transport(r)
                self.assertFalse(r['receiver_payload_verified'])
                self.assertEqual(r['observed_host_payload_hex'], '')
                self.assertEqual(r['receiver']['receive_trace']['counts'].get('firmware-crc-gate-passed', 0), 0)
