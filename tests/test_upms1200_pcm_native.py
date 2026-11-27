import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import UPMS1200Error, UPMS1200Image
from protel_emulator.upms1200_pcm_native import probe_raw_native_pcm_relay


class RawPCMTests(unittest.TestCase):
    def test_invalid_options_preflight_before_image(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for opts in ({'delay_samples': True}, {'delay_samples': -1}, {'delay_samples': 1601},
                         {'invert_polarity': 1}, {'sample_rate': 44100}, {'host_bytes': b''}):
                with self.subTest(opts=opts), self.assertRaises(UPMS1200Error):
                    probe_raw_native_pcm_relay(b'', **opts)
            image.assert_not_called()

    def test_cli_raw_options_preflight_before_rom(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for opts in (('--native-pcm-raw',), ('--native-pcm-invert-polarity',),
                     ('--native-pcm-delay-samples', '1'),
                     ('--native-pcm-relay', '--native-pcm-stream', '--native-pcm-raw', '--native-pcm-delay-samples', '-1'),
                     ('--native-pcm-relay', '--native-pcm-stream', '--native-pcm-raw', '--native-pcm-join', 'matched')):
            run = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *opts],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertNotIn('/missing/private.bin', run.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedRawPCMTests(unittest.TestCase):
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

    def assert_raw_delivery(self, r, payload):
        self.assertTrue(r['all_deadlines_reached'])
        self.assertTrue(r['source_payload_verified'])
        self.assertTrue(r['receiver_payload_verified'])
        self.assertFalse(r['carrier_fit_used'])
        self.assertEqual(r['generated_carrier_prefix_samples'], 0)
        self.assertFalse(r['packet_reencoded'])
        self.assertEqual(r['observed_host_payload_hex'], payload.hex().upper())
        out = r['source']['timing']['column_pcm']
        rx = r['receiver']['rxc_edge_stimulus']
        self.assertEqual(out['start_cpu_cycle'], 1)
        self.assertEqual(out['samples'], out['read_samples'])
        self.assertEqual(out['sha256'], out['read_pcm_sha256'])
        self.assertEqual(out['samples'], r['native_samples_forwarded'])
        self.assertEqual(out['samples'] + r['delay_samples'], rx['accepted_samples'])
        if not r['invert_polarity']:
            self.assertEqual(out['sha256'], r['forwarded_native_pcm_sha256'])
        self.assertEqual(rx['accepted_pcm_sha256'], rx['consumed_pcm_sha256'])
        self.assertEqual(rx['underrun_events'], 0)
        self.assertEqual(rx['pending_edges'], rx['pending_samples'])
        self.assertEqual(rx['pending_samples'], 0)
        self.assertTrue(rx['input_time_finished'])
        self.assertEqual(r['receiver']['receive_trace']['counts'].get('firmware-frame-rejected', 0), 0)
        self.assertEqual(len(r['receiver']['receive_trace']['recent_receive_frames']), 1)

    def test_raw_ascii_both_directions_at_8_and_48_khz(self):
        for source, receiver in (('3.7', '4.1'), ('4.1', '3.7')):
            for rate in (8000, 48000):
                with self.subTest(source=source, receiver=receiver, rate=rate):
                    r = probe_raw_native_pcm_relay(self.images[source], self.images[receiver], sample_rate=rate)
                    self.assert_raw_delivery(r, b'world')

    def test_whole_signal_polarity_and_sample_delay_both_directions(self):
        for source, receiver in (('3.7', '4.1'), ('4.1', '3.7')):
            for delay, inverted in ((1, True), (80, False)):
                with self.subTest(source=source, receiver=receiver, delay=delay, inverted=inverted):
                    r = probe_raw_native_pcm_relay(self.images[source], self.images[receiver],
                                                   delay_samples=delay, invert_polarity=inverted)
                    self.assert_raw_delivery(r, b'world')

    def test_raw_binary_both_directions(self):
        payload = b'\x00\xa5\x5a\xa5\x5b\xff'
        for source, receiver in (('3.7', '4.1'), ('4.1', '3.7')):
            with self.subTest(source=source, receiver=receiver):
                r = probe_raw_native_pcm_relay(self.images[source], self.images[receiver], host_bytes=payload)
                self.assert_raw_delivery(r, payload)
