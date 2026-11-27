import os
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_column_probe import column_pattern_edges
from protel_emulator.upms1200_rel import encode_rel_frame
from protel_emulator.upms1200_rel_peer import UPMSRELPeer, peer_scenario, peer_scenario_options, probe_rel_peer
from tests.test_upms1200_serial import serial_rom


class RELPeerTests(unittest.TestCase):
    def test_resumed_source_preserves_edge_suffix_and_rejects_wire_replay(self):
        edges = []
        clock = SimpleNamespace(receive_count_multiplier=2)
        clock.feed_rxc = lambda level, source: edges.append(clock.cycles)
        machine = SimpleNamespace(cpu=SimpleNamespace(processorCycles=0), clock=clock,
            bus=SimpleNamespace(ctu=SimpleNamespace(rxc_level=0), host_serial=SimpleNamespace()))
        peer = UPMSRELPeer(machine, [b'\x55\xA5'], end_cycle=5_080_000)
        peer.stop_rxc_at(5_020_000)
        before = peer.report()
        with self.assertRaises(UPMS1200Error):
            peer.resume_rxc_at(5_040_000)
        self.assertEqual(before, peer.report())
        while not peer.rxc_stopped:
            clock.cycles = peer.next_cycle
            peer.process(clock.cycles)
        machine.cpu.processorCycles = clock.cycles
        with self.assertRaises(UPMS1200Error):
            peer.resume_rxc_at(5_040_000)
        peer.instruction(0xE7BE)
        before = peer.report()
        for value in (True, None, 5_020_000, 5_080_000):
            with self.subTest(value=value), self.assertRaises(UPMS1200Error):
                peer.resume_rxc_at(value)
            self.assertEqual(before, peer.report())
        peer.resume_rxc_at(5_040_000)
        scheduled = peer.report()
        with self.assertRaises(UPMS1200Error):
            peer.resume_rxc_at(5_050_000)
        self.assertEqual(scheduled, peer.report())
        with self.assertRaises(UPMS1200Error):
            peer.append_frames([b'a'], start_cycle=5_050_000)
        prefix = list(edges)
        shift = 5_040_000 - edges[-1]
        phase = peer.tone.snapshot(4, peer.reload)
        clock.cycles = peer.next_cycle
        peer.process(clock.cycles)
        self.assertEqual(clock.cycles, 5_040_000)
        self.assertEqual(edges, prefix)
        self.assertEqual(peer.tone.snapshot(4, peer.reload), phase)
        while peer.next_cycle is not None:
            clock.cycles = peer.next_cycle
            peer.process(clock.cycles)
        baseline, _ = column_pattern_edges(b'\x55\xA5', repeats=1, end_cycle=5_080_000)
        suffix = [at + shift for at in baseline if at > prefix[-1] and at + shift <= 5_080_000]
        self.assertEqual(edges, prefix + suffix)
        self.assertTrue(peer.report()['rxc_resumed'])
        self.assertFalse(peer.report()['rxc_stopped'])
        self.assertEqual(peer.report()['rxc_frozen_source_cpu_cycle'], prefix[-1])

    def test_rxc_stop_matches_prefix_and_retains_unfinished_wire(self):
        edges = []
        clock = SimpleNamespace(receive_count_multiplier=2)
        clock.feed_rxc = lambda level, source: edges.append(clock.cycles)
        machine = SimpleNamespace(cpu=SimpleNamespace(processorCycles=0), clock=clock,
                                  bus=SimpleNamespace(ctu=SimpleNamespace(rxc_level=0)))
        peer = UPMSRELPeer(machine, [b'\x55\xA5'], end_cycle=5_050_000)
        before = peer.report()
        for value in (True, None, 0, 4_999_999, 5_050_000):
            with self.subTest(value=value), self.assertRaises(UPMS1200Error):
                peer.stop_rxc_at(value)
            self.assertEqual(before, peer.report())
        peer.stop_rxc_at(5_010_000)
        scheduled = peer.report()
        with self.assertRaises(UPMS1200Error):
            peer.stop_rxc_at(5_020_000)
        self.assertEqual(scheduled, peer.report())
        while peer.next_cycle is not None:
            clock.cycles = peer.next_cycle
            peer.process(clock.cycles)
        expected, _ = column_pattern_edges(b'\x55\xA5', repeats=1, end_cycle=5_050_000)
        self.assertEqual(edges, [at for at in expected if at < 5_010_000])
        report = peer.report()
        self.assertTrue(report['rxc_stopped'])
        self.assertTrue(report['closed_at_deadline'])
        self.assertEqual(report['rxc_stop_cpu_cycle'], 5_010_000)
        self.assertEqual(report['completed_frames'], 0)
        self.assertGreater(report['pending_bit_boundaries'], 0)
        self.assertFalse(report['script_exchange_complete'])

    def test_streamed_edges_equal_complete_phase_model_without_rounding_drift(self):
        for offset in (1, 2):
            edges = []
            clock = SimpleNamespace(receive_count_multiplier=2)
            clock.feed_rxc = lambda level, source: edges.append(clock.cycles)
            machine = SimpleNamespace(cpu=SimpleNamespace(processorCycles=0),
                                      bus=SimpleNamespace(ctu=SimpleNamespace(rxc_level=0)), clock=clock)
            peer = UPMSRELPeer(machine, [b'\x55\xA5'], end_cycle=5050000, reload_offset=offset)
            while peer.next_cycle is not None:
                clock.cycles = peer.next_cycle
                peer.process(clock.cycles)
            expected, _ = column_pattern_edges(b'\x55\xA5', repeats=1, end_cycle=5050000, reload_offset=offset)
            self.assertEqual(edges, expected)
            report = peer.report()
            self.assertEqual(report['completed_frames'], 1)
            self.assertTrue(report['closed_at_deadline'])
            self.assertEqual(report['pending_bit_boundaries'], 0)
            self.assertEqual(report['delivered_edges'], len(expected))

    def test_invalid_options_rejected_before_image_intake(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for fields in ({'frames': []}, {'frames': [None]}, {'frames': [b'a' * 1025]},
                           {'frames': [b'a'] * 33}, {'host_bytes': None}, {'host_bytes': b'a' * 1025},
                           {'start_cycle': True}, {'start_cycle': 5000001}, {'end_cycle': None},
                           {'start_cycle': 9800400}, {'end_cycle': 30000001},
                           {'guard_cycles': True}, {'guard_cycles': 9999}, {'bit_cycles': True},
                           {'reply_delay_cycles': True}, {'reply_delay_cycles': [20000]},
                           {'frames': [b'a', b'b'], 'reply_delay_cycles': [True]},
                           {'frames': [b'a', b'b'], 'reply_delay_cycles': [3000001]},
                           {'bit_cycles': 127}, {'reload_offset': 3}, {'checkpoint_steps': 0}):
                options = dict(frames=[b'a'])
                options.update(fields)
                with self.subTest(fields=fields), self.assertRaises(UPMS1200Error):
                    probe_rel_peer(b'', **options)
            image.assert_not_called()

    def test_unfinished_checkpoint_retains_pending_frames_and_host_bytes(self):
        raw = serial_rom()
        # Synthetic execution only checks scheduler/report construction.
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: '4.1'}):
            machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=machine):
            report = probe_rel_peer(b'', [encode_rel_frame(0x20, b'hello')], host_bytes=b'world', checkpoint_steps=1)
        self.assertFalse(report['all_deadlines_reached'])
        self.assertEqual(report['final_stop_reason'], 'instruction-budget')
        self.assertEqual(len(report['checkpoints']), 1)
        self.assertEqual(report['peer']['completed_frames'], 0)
        self.assertGreater(report['peer']['pending_bit_boundaries'], 0)
        self.assertEqual(report['peer']['host_bytes_not_queued'], 5)
        self.assertEqual(report['peer']['native_reply_count'], 0)
        self.assertFalse(report['physical_waveform_or_packet_verified'])

    def test_cli_preflight_rejects_invalid_peer_before_opening_rom(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for options in (('--rel-peer-scenario', 'unknown'),
                        ('--rel-peer-scenario', 'acknowledged', '--receive-end-cycle', '4999999')):
            run = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *options],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2, run.stderr)
            self.assertNotIn('/missing/private.bin', run.stderr)

    def test_invalid_native_reply_stops_next_frame_without_repairing_state(self):
        machine = SimpleNamespace(cpu=SimpleNamespace(processorCycles=0),
            bus=SimpleNamespace(ctu=SimpleNamespace(rxc_level=0),
                                receive_trace=SimpleNamespace(transmit_frames=[dict(crc_valid=False)])),
            clock=SimpleNamespace(receive_count_multiplier=2))
        peer = UPMSRELPeer(machine, [b'a', b'b'])
        machine.cpu.processorCycles = 5200000
        peer.instruction(0xE7AF)
        self.assertIn('independent CRC', peer.report()['failure'])
        self.assertEqual(peer.report()['scheduled_frames'], 1)
        self.assertEqual(peer.report()['native_reply_count'], 1)
        self.assertEqual(machine.cpu.processorCycles, 5200000)
        self.assertEqual(peer.report()['delivered_edges'], 0)

    def test_autonomous_retry_does_not_replace_future_frame_or_advance_script(self):
        clock = SimpleNamespace(receive_count_multiplier=2, feed_rxc=lambda level, source: None)
        machine = SimpleNamespace(cpu=SimpleNamespace(processorCycles=0), clock=clock,
            bus=SimpleNamespace(ctu=SimpleNamespace(rxc_level=0), host_serial=SimpleNamespace(),
                receive_trace=SimpleNamespace(transmit_frames=[dict(crc_valid=True, payload_hex='')])))
        peer = UPMSRELPeer(machine, [b'a', b'b'], reply_delay_cycles=(3000000,))
        while peer.next_cycle < 5200000:
            peer.process(peer.next_cycle)
        self.assertTrue(peer.report()['awaiting_native_reply'])
        machine.cpu.processorCycles = 5200000
        peer.instruction(0xE7AF)
        self.assertEqual(peer.report()['scheduled_frames'], 2)
        self.assertEqual(peer.report()['peer_frames'][1]['start_cpu_cycle'], 8200000)
        self.assertFalse(peer.report()['awaiting_native_reply'])
        machine.cpu.processorCycles = 7550000
        peer.instruction(0xE7AF)
        self.assertIsNone(peer.report()['failure'])
        self.assertEqual(peer.report()['scheduled_frames'], 2)
        self.assertEqual(peer.report()['peer_frames'][1]['start_cpu_cycle'], 8200000)
        self.assertEqual(peer.report()['native_reply_count'], 2)

    def test_append_after_native_close_preserves_tone_and_validates_atomically(self):
        clock = SimpleNamespace(receive_count_multiplier=2, feed_rxc=lambda level, source: None)
        machine = SimpleNamespace(cpu=SimpleNamespace(processorCycles=0), clock=clock,
            bus=SimpleNamespace(ctu=SimpleNamespace(rxc_level=0), host_serial=SimpleNamespace()))
        peer = UPMSRELPeer(machine, [b'a'])
        while peer.next_cycle < 5100000:
            peer.process(peer.next_cycle)
        machine.cpu.processorCycles = 5100000
        with self.assertRaises(UPMS1200Error):
            peer.append_frames([b'b'], start_cycle=5200000)
        peer.instruction(0xE7BE)
        self.assertTrue(peer.report()['script_exchange_complete'])
        before = peer.report()
        for fields in ({'frames': []}, {'frames': [b'']}, {'host_bytes': None},
                       {'start_cycle': True}, {'start_cycle': 5109999}, {'frames': [b'a'] * 32}):
            options = dict(frames=[b'b'], start_cycle=5200000)
            options.update(fields)
            with self.subTest(fields=fields), self.assertRaises(UPMS1200Error):
                peer.append_frames(**options)
            self.assertEqual(before, peer.report())
        tone = peer.tone.snapshot(4, peer.reload)
        peer.append_frames([b'b', b'c'], host_bytes=b'fresh', start_cycle=5200000)
        self.assertEqual(peer.tone.snapshot(4, peer.reload), tone)
        self.assertEqual(peer.report()['requested_frames'], 3)
        self.assertEqual(peer.report()['scheduled_frames'], 2)
        self.assertEqual(peer.report()['appended_segments'], [dict(first_frame_index=1, start_cpu_cycle=5200000)])
        self.assertFalse(peer.report()['script_exchange_complete'])


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedRELPeerTests(unittest.TestCase):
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

    def delivered(self, report):
        rows = [r for r in report['host_serial']['recent_tx_frames'] if r['start_cpu_cycle'] >= 5200000]
        self.assertTrue(all(r['valid'] for r in rows))
        return bytes(r['value'] for r in rows)

    def run_scenario(self, raw, name):
        frames, host = peer_scenario(name)
        report = probe_rel_peer(raw, frames, host_bytes=host)
        self.assertTrue(report['all_deadlines_reached'])
        self.assertIsNone(report['peer']['failure'])
        self.assertEqual(report['peer']['completed_frames'], len(frames))
        self.assertEqual(report['peer']['native_reply_count'], len(frames))
        self.assertEqual(report['peer']['host_bytes_not_queued'], 0)
        self.assertEqual(report['peer']['pending_bit_boundaries'], 0)
        self.assertTrue(all(r['crc_valid'] for r in report['peer']['recent_native_replies']))
        self.assertEqual(report['receive_trace']['receive_frames_outside_history'], 0)
        self.assertEqual(report['receive_trace']['transmit_frames_outside_history'], 0)
        self.assertEqual(report['host_serial']['pending_host_levels'], 0)
        self.assertEqual(report['host_serial']['pending_host_frame_starts'], 0)
        return report

    def test_repeated_native_turns_acknowledge_and_deliver_exact_data(self):
        frames = [encode_rel_frame(0x20, b'hello'), encode_rel_frame(0x60, b'again'),
                  encode_rel_frame(0x20, b'done')]
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_rel_peer(raw, frames, host_bytes=b'world')
                self.assertTrue(report['all_deadlines_reached'])
                self.assertIsNone(report['peer']['failure'])
                self.assertEqual(report['peer']['completed_frames'], 3)
                self.assertEqual(report['peer']['host_bytes_not_queued'], 0)
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['control'] for r in rx], [0x20, 0x60, 0x20])
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] and r['transmit_ack_advanced'] for r in rx))
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x70, 0x30])
                self.assertEqual([r['payload_hex'] for r in tx], [b'world'.hex().upper(), '', ''])
                delivered = [r for r in report['host_serial']['recent_tx_frames'] if r['start_cpu_cycle'] >= 5200000]
                self.assertEqual(bytes(r['value'] for r in delivered), b'helloagaindone')
                self.assertTrue(all(r['valid'] for r in delivered))

    def test_missed_ack_repeats_native_payload_until_correct_ack(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.run_scenario(raw, 'missed-ack')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['transmit_ack_advanced'] for r in rx], [True, False, True])
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] for r in rx))
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x70, 0x30])
                self.assertEqual([r['payload_hex'] for r in tx], ['776F726C64', '776F726C64', ''])
                self.assertEqual(self.delivered(report), b'helloagaindone')

    def test_exact_data_frame_replay_is_delivered_twice_by_original_firmware(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.run_scenario(raw, 'duplicate')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['control'] for r in rx], [0x20, 0x20, 0x60])
                self.assertEqual([r['transmit_ack_advanced'] for r in rx], [True, False, True])
                self.assertTrue(all(r['payload_committed'] for r in rx))
                self.assertEqual(self.delivered(report), b'hellohellodone')
                self.assertEqual([r['payload_hex'] for r in report['peer']['recent_native_replies']],
                                 ['776F726C64', '776F726C64', ''])

    def test_corrupt_frame_withheld_then_valid_frame_recovers_pending_host_data(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.run_scenario(raw, 'corrupt-recovery')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['crc_passed'] for r in rx], [False, True, True])
                self.assertEqual([r['payload_committed'] for r in rx], [False, True, True])
                self.assertEqual([r['transmit_ack_advanced'] for r in rx], [False, True, True])
                self.assertEqual(rx[0]['provisional_payload_bytes'], 5)
                self.assertEqual(rx[0]['rejection'], 'crc-low')
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x40, 0x30, 0x70])
                self.assertEqual([r['payload_hex'] for r in tx], ['', '776F726C64', ''])
                self.assertEqual(self.delivered(report), b'hellodone')

    def test_continuous_binary_host_stream_obeys_flow_and_arrives_once(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.run_scenario(raw, 'flow-stream')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] and r['transmit_ack_advanced'] for r in rx))
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x70] * 4)
                self.assertEqual(b''.join(bytes.fromhex(r['payload_hex']) for r in tx), bytes(range(64)))
                self.assertGreater(sum(bool(r['payload_hex']) for r in tx), 1)
                self.assertEqual(self.delivered(report), b'ABCDEFGH')
                history = report['peer']['host_input_history']
                self.assertEqual(bytes(r['value'] for r in history), bytes(range(64)))
                self.assertTrue(all(r['pa6_low'] and r['communication_mode'] == 'single-tone-column' for r in history))
                starts = [r['start_cpu_cycle'] for r in history]
                self.assertTrue(all(b - a >= 12 * 746 for a, b in zip(starts, starts[1:])))
                self.assertTrue(any(b - a >= 80000 for a, b in zip(starts, starts[1:])))

    def test_control_only_poll_repeats_identical_reply_without_host_duplication(self):
        frames, host = peer_scenario('ack-poll')
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_rel_peer(raw, frames, host_bytes=host, **peer_scenario_options('ack-poll'))
                self.assertTrue(report['all_deadlines_reached'])
                self.assertTrue(report['peer']['script_exchange_complete'])
                self.assertIsNone(report['peer']['failure'])
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['control'] for r in rx], [0x20, 0x00, 0x60])
                self.assertEqual([r['provisional_payload_bytes'] for r in rx], [5, 0, 4])
                self.assertEqual([r['transmit_ack_advanced'] for r in rx], [True, False, True])
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] for r in rx))
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x30, 0x70])
                self.assertEqual(tx[0]['wire_hex'], tx[1]['wire_hex'])
                self.assertEqual([r['payload_hex'] for r in tx], ['776F726C64', '776F726C64', ''])
                self.assertTrue(all(r['crc_valid'] for r in tx))
                self.assertEqual(self.delivered(report), b'hellodone')

    def test_peer_busy_withholds_pending_host_data_until_busy_clears(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.run_scenario(raw, 'peer-busy')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['control'] for r in rx], [0x28, 0x68, 0x20, 0x60])
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] and r['transmit_ack_advanced'] for r in rx))
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x70, 0x30, 0x70])
                self.assertEqual([r['payload_hex'] for r in tx], ['', '', '776F726C64', ''])
                self.assertEqual(self.delivered(report), b'helloagaindoneexit')

    def test_idle_timeouts_emit_control_only_polls_without_replaying_host_payload(self):
        frames, host = peer_scenario('idle-timeout')
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_rel_peer(raw, frames, host_bytes=host, **peer_scenario_options('idle-timeout'))
                self.assertTrue(report['all_deadlines_reached'])
                self.assertTrue(report['peer']['script_exchange_complete'])
                self.assertIsNone(report['peer']['failure'])
                self.assertEqual(len(report['receive_trace']['recent_receive_frames']), 1)
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x00, 0x00])
                self.assertEqual([r['payload_hex'] for r in tx], ['776F726C64', '', ''])
                self.assertTrue(all(r['crc_valid'] for r in tx))
                cycles = [r['cpu_cycle'] for r in tx]
                self.assertTrue(all(2300000 < b - a < 2400000 for a, b in zip(cycles, cycles[1:])))
                self.assertEqual(self.delivered(report), b'hello')

    def test_delayed_ack_recovers_after_native_timeout_without_rescheduling_peer(self):
        frames, host = peer_scenario('timeout-recovery')
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_rel_peer(raw, frames, host_bytes=host, **peer_scenario_options('timeout-recovery'))
                self.assertTrue(report['all_deadlines_reached'])
                self.assertTrue(report['peer']['script_exchange_complete'])
                self.assertIsNone(report['peer']['failure'])
                self.assertEqual(report['peer']['completed_frames'], 3)
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['control'] for r in rx], [0x20, 0x60, 0x20])
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] and r['transmit_ack_advanced'] for r in rx))
                tx = report['peer']['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x00, 0x70, 0x30])
                self.assertEqual([r['payload_hex'] for r in tx], ['776F726C64', '', '', ''])
                self.assertTrue(all(r['crc_valid'] for r in tx))
                start = report['peer']['peer_frames'][1]['start_cpu_cycle']
                self.assertEqual(start, tx[0]['cpu_cycle'] + 3000000)
                self.assertLess(tx[1]['cpu_cycle'], start)
                self.assertEqual(self.delivered(report), b'helloagaindone')

    def test_plus_sequence_is_actual_rel_payload_with_quiet_host_intervals(self):
        frames, host = peer_scenario('plus-data')
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = probe_rel_peer(raw, frames, host_bytes=host, **peer_scenario_options('plus-data'))
                self.assertTrue(report['all_deadlines_reached'])
                peer = report['peer']
                self.assertTrue(peer['script_exchange_complete'])
                self.assertIsNone(peer['failure'])
                self.assertEqual(peer['host_bytes_not_queued'], 0)
                self.assertEqual(peer['native_close_count'], 0)
                tx = peer['recent_native_replies']
                self.assertEqual([r['control'] for r in tx], [0x30, 0x00, 0x70, 0x30])
                self.assertEqual([r['payload_hex'] for r in tx], ['2B2B2B', '', '', ''])
                self.assertTrue(all(r['crc_valid'] for r in tx))
                rx = report['receive_trace']['recent_receive_frames']
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] and r['transmit_ack_advanced'] for r in rx))
                counts = report['receive_trace']['counts']
                self.assertEqual(counts['firmware-rel-session-started'], 1)
                self.assertEqual(counts.get('firmware-rel-session-cleared', 0), 0)
                self.assertEqual(counts['firmware-host-data-store'], 3)
                history = peer['host_input_history']
                self.assertEqual(bytes(r['value'] for r in history), b'+++')
                self.assertTrue(all(r['pa6_low'] for r in history))
                self.assertGreater(history[0]['start_cpu_cycle'], 5_000_000)
                # Initial command ends before 200K; these are CPU-cycle quiet
                # intervals in the fixture, not measured Hayes guard seconds.
                self.assertGreater(10_000_000 - history[-1]['start_cpu_cycle'] - 12 * 746, 4_000_000)
                self.assertEqual(report['final_communication_mode'], 'pulse-width-timer')
                self.assert_host_capture(report, b'helloagaindone')
                serial = report['host_serial']
                self.assertEqual(serial['framing_errors'], 0)
                self.assertEqual(serial['pending_host_levels'], 0)
                self.assertFalse(serial['tx_frame_pending'])
                self.assertNotIn('NO CARRIER', serial['recent_valid_tx_text'])
                self.assertNotIn('OK', serial['recent_valid_tx_text'])

    def capacity_scenario(self, raw, name):
        frames, host = peer_scenario(name)
        report = probe_rel_peer(raw, frames, host_bytes=host, **peer_scenario_options(name))
        self.assertTrue(report['all_deadlines_reached'])
        self.assertTrue(report['peer']['script_exchange_complete'])
        self.assertIsNone(report['peer']['failure'])
        self.assertEqual(report['peer']['completed_frames'], len(frames))
        self.assertEqual(report['peer']['host_bytes_not_queued'], 0)
        self.assertEqual(report['host_serial']['pending_host_levels'], 0)
        self.assertTrue(all(r['crc_valid'] for r in report['peer']['recent_native_replies']))
        return report

    def assert_host_capture(self, report, payload):
        capture = report['host_serial']['tx_captures'][0]
        self.assertEqual(capture['frames'], len(payload))
        self.assertEqual(capture['valid_bytes'], len(payload))
        self.assertEqual(capture['invalid_frames'], 0)
        self.assertEqual(capture['valid_bytes_sha256'], sha256(payload).hexdigest())

    def test_receive_ring_511_bytes_commit_and_following_packet_wraps(self):
        payload = (bytes(range(256)) * 2)[:511] + b'after-wrap'
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.capacity_scenario(raw, 'receive-wrap')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['provisional_payload_bytes'] for r in rx], [511, 10])
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] and not r['buffer_full'] for r in rx))
                self.assertEqual(report['receive_trace']['counts']['firmware-receive-ring-wrapped'], 1)
                self.assertEqual(report['receive_trace']['firmware_accepted_byte_stores'], 521)
                self.assertGreater(report['host_serial']['tx_frames_outside_history'], 0)
                self.assert_host_capture(report, payload)

    def test_receive_ring_512_bytes_pass_crc_without_commit_then_recovers(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.capacity_scenario(raw, 'receive-full')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual([r['provisional_payload_bytes'] for r in rx], [512, 10])
                self.assertTrue(all(r['crc_passed'] for r in rx))
                self.assertEqual([r['payload_committed'] for r in rx], [False, True])
                self.assertEqual([r['buffer_full'] for r in rx], [True, False])
                self.assertEqual(report['receive_trace']['counts']['firmware-receive-buffer-full'], 1)
                self.assertEqual(report['receive_trace']['counts'].get('firmware-receive-ring-wrapped', 0), 0)
                self.assertEqual([r['control'] for r in report['peer']['recent_native_replies']], [0x70, 0x30])
                self.assert_host_capture(report, b'after-wrap')

    def test_576_host_bytes_cross_both_ring_pointers_and_arrive_once(self):
        payload = bytes(range(256)) * 2 + bytes(range(64))
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                report = self.capacity_scenario(raw, 'host-wrap')
                rx = report['receive_trace']['recent_receive_frames']
                self.assertEqual(len(rx), 32)
                self.assertTrue(all(r['crc_passed'] and r['payload_committed'] and r['transmit_ack_advanced'] for r in rx))
                counts = report['receive_trace']['counts']
                self.assertEqual(counts['firmware-host-data-store'], 576)
                self.assertEqual(counts['firmware-host-data-ring-wrapped'], 1)
                self.assertEqual(counts['firmware-transmit-data-ring-wrapped'], 1)
                self.assertEqual(report['peer']['native_payload_bytes'], len(payload))
                self.assertEqual(report['peer']['native_payload_sha256'], sha256(payload).hexdigest())
                self.assertEqual(report['peer']['host_input_history_outside_history'], 448)
                self.assertEqual(len(report['peer']['host_input_history']), 128)
                self.assert_host_capture(report, bytes(range(65, 97)))
                self.assertEqual([r['requested_cpu_cycle'] for r in report['checkpoints']],
                                 [3600000, 4300000, 8000000, 12000000, 16000000, 20000000])


if __name__ == '__main__':
    unittest.main()
