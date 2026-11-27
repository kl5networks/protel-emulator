from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import os
import struct
import subprocess
import sys
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_pcm_duplex import UPMSDelayedPCMLink, probe_native_pcm_duplex
from protel_emulator.upms1200_receive_trace import UPMSReceiveTrace
from tests.test_upms1200_timing import timer_rom


class PCMNativeDuplexTests(unittest.TestCase):
    def test_link_preserves_native_order_delay_and_complete_accounting(self):
        link = UPMSDelayedPCMLink(2)
        native = struct.pack('<4h', -1, 2, 3, 4)
        link.append(native[:4])
        self.assertEqual(link.take(2), b'\0\0' * 2)
        link.append(native[4:])
        self.assertEqual(link.take(2, suppress=1), native[:4])
        self.assertEqual(link.take(2), native[4:])
        r = link.report()
        self.assertEqual(r['pending_samples'], 0)
        self.assertEqual(r['captured_samples'], 4)
        self.assertEqual(r['forwarded_native_samples'], 3)
        self.assertEqual(r['suppressed_bootstrap_samples'], 1)
        self.assertEqual(r['suppressed_bootstrap_nonzero_samples'], 1)
        self.assertEqual(r['captured_pcm_sha256'], sha256(native).hexdigest())
        self.assertEqual(r['accounted_native_pcm_sha256'], r['captured_pcm_sha256'])
        self.assertEqual(r['forwarded_native_pcm_sha256'], sha256(native[2:]).hexdigest())
        self.assertEqual(r['downstream_samples'], 6)

    def test_partial_reads_distinguish_delay_zeros_from_suppressed_output(self):
        link = UPMSDelayedPCMLink(3)
        native = struct.pack('<3h', 0, 100, -100)
        link.append(native)
        self.assertEqual(link.take(1, suppress=1), b'\0\0')
        self.assertEqual(link.take(3, suppress=3), b'\0\0' * 3)
        self.assertEqual(link.take(2), native[2:])
        r = link.report()
        self.assertEqual(r['suppressed_bootstrap_samples'], 1)
        self.assertEqual(r['suppressed_bootstrap_nonzero_samples'], 0)
        self.assertEqual(r['accounted_native_pcm_sha256'], sha256(native).hexdigest())
        self.assertEqual(r['pending_samples'], 0)

    def test_link_rejects_overflow_and_underflow_atomically(self):
        for delay in (True, 0, 1601):
            with self.assertRaises(ValueError):
                UPMSDelayedPCMLink(delay)
        link = UPMSDelayedPCMLink(1)
        before = link.report()
        for pcm in (None, b'', b'\0', b'\0' * 3202, b'\0\0' * 3):
            with self.assertRaises(ValueError):
                link.append(pcm)
            self.assertEqual(link.report(), before)
        for count, suppress in ((True, 0), (0, 0), (2, 0), (1, 2)):
            with self.assertRaises(ValueError):
                link.take(count, suppress=suppress)
            self.assertEqual(link.report(), before)
        link.take(1)
        with self.assertRaises(ValueError):
            link.take(1)

    def test_host_digest_observes_only_actual_store_site_and_tracks_complete_stream(self):
        machine = SimpleNamespace(image=SimpleNamespace(revision='3.7'),
                                  bus=SimpleNamespace(pc=0xE1EB, cpu_cycle=0))
        trace = UPMSReceiveTrace(machine)
        trace.ram_write(0x7B00, 99)
        machine.bus.pc = 0xE1EA
        trace.ram_write(0x7D00, 99)
        self.assertEqual(trace.host_data_bytes, 0)
        stream = bytes(range(256)) + b'\0\xa5\xff'
        for n, value in enumerate(stream):
            trace.ram_write(0x7B00 + n % 512, value)
        r = trace.report()
        self.assertEqual(r['firmware_host_data_bytes'], len(stream))
        self.assertEqual(r['firmware_host_data_sha256'], sha256(stream).hexdigest())
        self.assertEqual(r['counts']['firmware-host-data-store'], len(stream))
        self.assertLessEqual(len(r['recent_events']), 128)

    def test_duplex_options_preflight_before_images(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for opts in ({'first_host_bytes': b''}, {'second_host_bytes': b'x' * 9},
                         {'sample_rate': True}, {'block_samples': 0}, {'block_samples': 1601},
                         {'end_cycle': 6200000}, {'end_cycle': True}, {'checkpoint_steps': 0}):
                with self.subTest(opts=opts), self.assertRaises(UPMS1200Error):
                    probe_native_pcm_duplex(b'', **opts)
            image.assert_not_called()

    def test_unfinished_execution_keeps_pending_pcm_and_no_payload_claim(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            machines = [UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled') for _ in range(2)]
        for machine in machines:
            machine.attach_receive_trace()
            machine.attach_host_serial()
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200_pcm_duplex._configure', side_effect=machines):
            r = probe_native_pcm_duplex(b'', checkpoint_steps=1)
        self.assertEqual(r['stop_reason'], 'endpoint-0-unfinished')
        self.assertFalse(r['all_deadlines_reached'])
        self.assertFalse(r['bidirectional_payload_verified'])
        self.assertFalse(r['native_ack_turns_verified'])
        self.assertGreater(r['endpoints'][0]['rxc_edge_stimulus']['pending_samples'], 0)
        self.assertGreater(r['endpoints'][0]['timing']['column_pcm']['pending_samples'], 0)

    def test_cli_duplex_options_preflight_before_rom(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for opts in (('--native-pcm-return-pattern-hex', '00'),
                     ('--native-pcm-duplex', '--native-pcm-relay'),
                     ('--native-pcm-duplex', '--native-pcm-raw'),
                     ('--native-pcm-duplex', '--native-pcm-return-pattern-hex', ''),
                     ('--native-pcm-duplex', '--native-pcm-chunk-samples', '0')):
            run = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *opts],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertNotIn('/missing/private.bin', run.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedPCMNativeDuplexTests(unittest.TestCase):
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

    def assert_native_duplex(self, r, first, second):
        self.assertTrue(r['all_deadlines_reached'])
        self.assertTrue(r['bidirectional_payload_verified'])
        self.assertTrue(r['native_ack_turns_verified'])
        self.assertEqual(r['generated_carrier_prefix_samples'], 0)
        self.assertFalse(r['carrier_fit_used'])
        self.assertFalse(r['packet_reencoded'])
        self.assertEqual(r['stop_reason'], 'all-links-drained')
        self.assertEqual(r['observed_host_payload_hex'],
                         [(b'hello' + second).hex().upper(), (first * 2).hex().upper()])
        self.assertEqual(r['actual_payload_frames_hex'],
                         [[first.hex().upper(), first.hex().upper()], [second.hex().upper()]])
        for report, link, payload in zip(r['endpoints'], r['links'], (first, second)):
            out, incoming = report['timing']['column_pcm'], report['rxc_edge_stimulus']
            self.assertEqual(out['samples'], out['read_samples'])
            self.assertEqual(out['sha256'], out['read_pcm_sha256'])
            self.assertEqual(link['captured_pcm_sha256'], link['accounted_native_pcm_sha256'])
            self.assertEqual(link['captured_samples'],
                             link['forwarded_native_samples'] + link['suppressed_bootstrap_samples'])
            self.assertEqual(link['pending_samples'], 0)
            self.assertEqual(link['suppressed_bootstrap_nonzero_samples'], 0)
            self.assertLessEqual(link['queue_high_water_samples'], link['queue_capacity_samples'])
            self.assertTrue(incoming['input_time_finished'])
            self.assertEqual(incoming['pending_samples'], incoming['pending_edges'])
            self.assertEqual(incoming['pending_samples'], 0)
            self.assertEqual(incoming['underrun_events'], 0)
            self.assertEqual(incoming['accepted_pcm_sha256'], incoming['consumed_pcm_sha256'])
            trace = report['receive_trace']
            self.assertEqual(trace['firmware_host_data_sha256'], sha256(payload).hexdigest())
            self.assertEqual(trace['firmware_host_data_bytes'], len(payload))
            self.assertEqual(trace['counts'].get('firmware-frame-rejected', 0), 0)
            frames = trace['recent_transmit_frames']
            self.assertGreaterEqual(len(frames), 4)
            self.assertTrue(all(f['crc_valid'] for f in frames))
            self.assertEqual(frames[-1]['payload_hex'], '')

    def test_ascii_native_turns_both_revision_orders_at_8_and_48_khz(self):
        for first, second in (('3.7', '4.1'), ('4.1', '3.7')):
            for rate, block in ((8000, 80), (48000, 480)):
                with self.subTest(first=first, second=second, rate=rate):
                    r = probe_native_pcm_duplex(self.images[first], self.images[second],
                                                sample_rate=rate, block_samples=block)
                    self.assert_native_duplex(r, b'world', b'back')

    def test_binary_native_turns_both_revision_orders(self):
        first_payload, second_payload = b'\0\xa5\x5a\xa5\x5b\xff', b'\xff\xa5\x5b\0'
        for first, second in (('3.7', '4.1'), ('4.1', '3.7')):
            with self.subTest(first=first, second=second):
                r = probe_native_pcm_duplex(self.images[first], self.images[second],
                    first_host_bytes=first_payload, second_host_bytes=second_payload)
                self.assert_native_duplex(r, first_payload, second_payload)

    def test_one_sample_link_delay_with_actual_native_turns(self):
        r = probe_native_pcm_duplex(self.images['3.7'], self.images['4.1'], block_samples=1)
        self.assert_native_duplex(r, b'world', b'back')
        self.assertLessEqual(r['links'][0]['queue_high_water_samples'], 1)
