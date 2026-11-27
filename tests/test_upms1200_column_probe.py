import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_column_probe import column_pattern_edges, probe_column_pattern
from protel_emulator.upms1200_rel import encode_rel_frame, decode_rel_frame
from tests.test_upms1200_timing import timer_rom


class ColumnProbeTests(unittest.TestCase):
    def test_phase_survives_bit_boundary_and_rounding_is_absolute(self):
        for offset, expected in ((2, (377, 754, 1131)), (1, (371, 741, 1112))):
            edges, report = column_pattern_edges(b'\x00', repeats=1, reload_offset=offset)
            first = report['precondition_edges']
            self.assertEqual(edges[first:first + 3], [5000000 + n for n in expected])
            self.assertTrue(all(a < b for a, b in zip(edges, edges[1:])))
            self.assertLessEqual(edges[-1], 6300000)
            self.assertFalse(report['phase_resets_at_bit_boundaries'])
            self.assertEqual(report['requested_pattern_end_cpu_cycle'], 5007480)
            self.assertTrue(report['entire_pattern_within_deadline'])

    def test_large_cell_span_retains_all_edges_and_reports_unfinished_pattern(self):
        edges, r = column_pattern_edges(b'\xFF' * 64, bit_cycles=32768, repeats=256)
        self.assertFalse(r['entire_pattern_within_deadline'])
        self.assertLessEqual(len(edges), 65536)
        self.assertEqual(r['column_edges'], r['final_tone']['zero_crossings'])
        self.assertGreater(r['column_edges'], 128)
        self.assertLessEqual(len(r['final_tone']['recent_zero_crossings']), 128)

    def test_options_rejected_before_image_access(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for fields in ({'wire': b''}, {'wire': b'a' * 65}, {'wire': None},
                           {'bit_cycles': True}, {'bit_cycles': 127}, {'repeats': 0},
                           {'reload_offset': True}, {'reload_offset': 3},
                           {'receive_count_multiplier': True}, {'receive_count_multiplier': 3},
                           {'host_ready_cycle': True}, {'host_ready_cycle': 0},
                           {'online_host_bytes': b'world'}, {'online_host_start_cycle': 5100000},
                           {'online_host_bytes': b'', 'online_host_start_cycle': 5100000},
                           {'online_host_bytes': b'world', 'online_host_start_cycle': True},
                           {'online_host_bytes': b'world', 'online_host_start_cycle': 6299999},
                           {'start_cycle': 5000001}, {'end_cycle': None},
                           {'checkpoint_steps': 0}):
                args = dict(wire=b'\x55')
                args.update(fields)
                with self.subTest(fields=fields), self.assertRaises(UPMS1200Error):
                    probe_column_pattern(b'', **args)
            image.assert_not_called()

    def test_unfinished_cpu_budget_is_retained_with_pending_stimulus(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-column-probe'}):
            machine = UPMS1200Machine(raw, timed=True)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=machine):
            report = probe_column_pattern(b'', b'\x55', checkpoint_steps=1)
        self.assertFalse(report['all_deadlines_reached'])
        self.assertEqual(report['final_stop_reason'], 'instruction-budget')
        self.assertEqual(len(report['checkpoints']), 1)
        self.assertGreater(report['rxc_edge_stimulus']['pending_edges'], 0)
        self.assertFalse(report['physical_waveform_or_packet_verified'])

    def test_cli_preflights_column_parameters_before_opening_rom(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for options in (('--receive-column-repeats', '1'),
                        ('--receive-column-pattern-hex', 'ZZ'),
                        ('--receive-column-pattern-hex', ''),
                        ('--receive-column-pattern-hex', '55', '--receive-column-bit-cycles', '127'),
                        ('--receive-column-pattern-hex', '55', '--receive-column-repeats', '0'),
                        ('--receive-column-pattern-hex', '55', '--receive-column-host-pattern-hex', '776f726c64'),
                        ('--receive-column-pattern-hex', '55', '--receive-column-host-start-cycle', '5100000')):
            run = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *options],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2, run.stderr)
            self.assertNotIn('/missing/private.bin', run.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedColumnProbeTests(unittest.TestCase):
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

    def test_both_counter_interpretations_through_original_receive_path(self):
        wire = encode_rel_frame(0x20, b'hello')
        for revision, raw in self.images.items():
            for offset in (1, 2):
                with self.subTest(revision=revision, offset=offset):
                    report = probe_column_pattern(raw, wire, reload_offset=offset,
                                                  repeats=1, host_ready_cycle=5200000)
                    self.assertTrue(report['all_deadlines_reached'])
                    self.assertEqual(report['rxc_edge_stimulus']['pending_edges'], 0)
                    self.assertGreater(report['receive_trace']['counts'].get('decoder-return', 0), 0)
                    trace = report['receive_trace']
                    self.assertEqual(trace['counts'].get('firmware-crc-gate-passed', 0), 1)
                    self.assertEqual(bytes(r['value'] for r in trace['recent_firmware_accepted_bytes']), b'hello')
                    self.assertEqual(trace['accepted_bytes_outside_history'], 0)
                    host = report['host_serial']
                    self.assertIn('CONNECT 1200/REL\r\n', host['recent_valid_tx_text'])
                    delivered = [r for r in host['recent_tx_frames'] if r['start_cpu_cycle'] >= 5200000]
                    self.assertEqual(bytes(r['value'] for r in delivered), b'hello')
                    self.assertTrue(all(r['valid'] for r in delivered))
                    self.assertFalse(report['physical_waveform_or_packet_verified'])

    def test_corrupt_crc_is_rejected_and_never_delivered_to_host(self):
        wire = bytearray(encode_rel_frame(0x20, b'hello'))
        wire[-5] ^= 1  # CRC low byte, not the payload.
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_column_pattern(raw, wire, repeats=1, host_ready_cycle=5200000)
                self.assertTrue(report['all_deadlines_reached'])
                trace = report['receive_trace']
                self.assertEqual(trace['counts'].get('firmware-crc-gate-passed', 0), 0)
                self.assertGreater(trace['counts'].get('firmware-frame-rejected', 0), 0)
                # A payload-buffer store alone must not be reported as delivery.
                self.assertEqual(bytes(r['value'] for r in trace['recent_firmware_accepted_bytes']), b'hello')
                self.assertIn('CONNECT 1200/REL\r\n', report['host_serial']['recent_valid_tx_text'])
                self.assertEqual([r for r in report['host_serial']['recent_tx_frames']
                                  if r['start_cpu_cycle'] >= 5200000], [])

    def test_escaped_binary_payload_reaches_host(self):
        payload = b'\x00\xA5\x5A\xA5\x5B\xFF'
        wire = encode_rel_frame(0x20, payload)
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_column_pattern(raw, wire, repeats=1, host_ready_cycle=5200000)
                self.assertTrue(report['all_deadlines_reached'])
                trace = report['receive_trace']
                self.assertEqual(trace['counts'].get('firmware-crc-gate-passed', 0), 1)
                self.assertEqual(bytes(r['value'] for r in trace['recent_firmware_accepted_bytes']), payload)
                host = report['host_serial']
                delivered = [r for r in host['recent_tx_frames'] if r['start_cpu_cycle'] >= 5200000]
                self.assertEqual(bytes(r['value'] for r in delivered), payload)
                self.assertTrue(all(r['valid'] for r in delivered))

    def test_online_host_bytes_become_crc_valid_line_frame(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_column_pattern(raw, encode_rel_frame(0x20, b'hello'), repeats=1,
                    host_ready_cycle=5200000, online_host_bytes=b'world', online_host_start_cycle=5100000)
                self.assertTrue(report['all_deadlines_reached'])
                trace = report['receive_trace']
                self.assertEqual(trace['counts'].get('firmware-crc-gate-passed', 0), 1)
                cells = trace['recent_transmit_cells']
                self.assertEqual(trace['transmit_cells_outside_history'], 0)
                self.assertEqual(len(cells), 110)
                wire = bytearray()
                for i in range(0, len(cells), 10):
                    bits = [int(c['column_reload'] == 30) for c in cells[i:i + 10]]
                    self.assertTrue(all(c['column_reload'] in (30, 56) for c in cells[i:i + 10]))
                    self.assertEqual((bits[0], bits[-1]), (0, 1))
                    wire.append(sum(bits[n + 1] << n for n in range(8)))
                frame = decode_rel_frame(wire)  # Independently verifies CRC/trailer/escaping.
                self.assertEqual(frame.control, 0x30)
                self.assertEqual(frame.payload, b'world')
                rx = trace['recent_receive_frames']
                self.assertEqual(len(rx), 1)
                self.assertEqual(rx[0]['control'], 0x20)
                self.assertEqual(rx[0]['provisional_payload_bytes'], 5)
                self.assertTrue(rx[0]['crc_passed'])
                self.assertTrue(rx[0]['payload_committed'])
                self.assertTrue(rx[0]['transmit_ack_advanced'])
                tx = trace['recent_transmit_frames']
                self.assertEqual(len(tx), 1)
                self.assertTrue(tx[0]['crc_valid'])
                self.assertEqual(tx[0]['wire_hex'], wire.hex().upper())
                self.assertEqual(tx[0]['payload_hex'], b'world'.hex().upper())
                delivered = [r for r in report['host_serial']['recent_tx_frames'] if r['start_cpu_cycle'] >= 5200000]
                self.assertEqual(bytes(r['value'] for r in delivered), b'hello')
                self.assertTrue(all(r['valid'] for r in delivered))


if __name__ == '__main__':
    unittest.main()
