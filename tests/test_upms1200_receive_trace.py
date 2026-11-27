import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.protel_hw import REG_CONTROL, REG_ROW_RX_LO, REG_ROW_RX_HI
from protel_emulator.upms1200_receive_trace import UPMSReceiveTrace, probe_interval_candidates, probe_edge_pattern
from protel_emulator.upms1200_session import _checkpoint
from protel_emulator.upms1200_rel import MAX_REL_WIRE, encode_rel_frame
from tests.test_upms1200_serial import serial_rom


class ReceiveTraceTests(unittest.TestCase):
    def machine(self, **kwargs):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-trace'}):
            return UPMS1200Machine(raw, **kwargs)

    def test_long_native_reply_is_reconstructed_not_reported_as_truncated(self):
        # The firmware's transmit ring is 512 bytes. A history shorter than
        # one wire frame made a correct long reply read as a CRC failure.
        m = self.machine(timed=True)
        trace = m.attach_receive_trace()
        trace.sites_enabled = True
        wire = encode_rel_frame(0x30, bytes(range(256)) + b'\xa5\x5a' * 20)
        self.assertGreater(len(wire), 256)
        for value in wire:
            m.cpu.a = value
            trace.instruction(0xE231, 0)
        trace.instruction(0xE7AF, 0)
        frame = trace.transmit_frames[-1]
        self.assertTrue(frame['crc_valid'], frame.get('reconstruction_error'))
        self.assertEqual(frame['observed_bytes'], len(wire))
        self.assertEqual(frame['bytes_outside_history'], 0)
        self.assertEqual(frame['payload_hex'], (bytes(range(256)) + b'\xa5\x5a' * 20).hex().upper())

    def test_capture_observation_is_bounded_and_does_not_acknowledge_or_change_state(self):
        m = self.machine(timed=True)
        trace = m.attach_receive_trace()
        m.bus.ctu.write(REG_CONTROL, 2)
        m.feed_rxc(1)
        before = (m.bus.ctu.snapshot(), m.clock.snapshot())
        for _ in range(100):
            trace.io_read(REG_ROW_RX_LO, 0)
            trace.io_read(REG_ROW_RX_HI, 0)
        self.assertEqual(before, (m.bus.ctu.snapshot(), m.clock.snapshot()))
        out = trace.report()
        self.assertEqual(out['counts']['capture-read'], 200)
        self.assertEqual(len(out['recent_events']), 128)
        self.assertEqual(out['events_outside_history'], 72)
        self.assertFalse(out['exact_image_sites_enabled'])
        trace.instruction(0xE283, 0x6C)
        m.bus.pc = 0xE1B5
        trace.ram_write(0x7F80, 50)
        self.assertEqual(out, trace.report())
        with self.assertRaises(UPMS1200Error):
            m.attach_receive_trace()
        with self.assertRaises(UPMS1200Error):
            self.machine().attach_receive_trace()

    def test_decoder_return_requires_matching_call_stack_and_keeps_carry_separate(self):
        m = self.machine(timed=True)
        trace = UPMSReceiveTrace(m)
        trace.sites_enabled = True  # Isolated observer test, not a synthetic-ROM interpretation.
        m.bus.pc = 0xE283
        trace.instruction(0xE283, 0x6C)
        m.cpu.sp -= 2
        trace.instruction(0xE399, 0x60)
        self.assertEqual(trace.report()['decoder_return_histogram'], [])
        m.cpu.sp += 2
        m.cpu.a = 0xA5
        m.cpu.p |= m.cpu.CARRY
        trace.instruction(0xE399, 0x60)
        trace.instruction(0xE399, 0x60)
        self.assertEqual(trace.report()['decoder_return_histogram'], [dict(value=0xA5, carry=1, count=1)])
        self.assertFalse(trace.report()['decoder_in_progress'])

    def test_shift_and_store_histories_are_bounded_without_losing_totals(self):
        m = self.machine(timed=True)
        trace = UPMSReceiveTrace(m)
        trace.sites_enabled = True
        trace.instruction(0xE283, 0x6C)
        for _ in range(1000):
            trace.instruction(0xE38C, 0x66)
        self.assertEqual(len(trace.shift_carries), 16)
        trace.instruction(0xE399, 0x60)
        m.bus.pc = 0xE52D
        for value in range(300):
            trace.accepted_byte(0x7D00, value % 256)
        out = trace.report()
        self.assertEqual(out['recent_decoder_returns'][0]['shifts_omitted'], 984)
        self.assertEqual(out['firmware_accepted_byte_stores'], 300)
        self.assertEqual(out['accepted_bytes_outside_history'], 172)
        self.assertEqual(sum(row['count'] for row in out['accepted_byte_counts']), 300)
        self.assertEqual(len(out['recent_firmware_accepted_bytes']), 128)

    def test_transmit_observer_reports_column_and_timer_without_changing_ctu(self):
        m = self.machine(timed=True)
        trace = m.attach_receive_trace()
        m.bus.pc = 0xE239
        m.bus[0xF6] = 0x38
        self.assertEqual(trace.report()['transmit_cell_histogram'], [])
        trace.sites_enabled = True
        m.bus.ctu.timer_reload = 185
        before = m.bus.ctu.snapshot()
        for _ in range(1000):
            trace.io_write(0xF6, 0x38)
        self.assertEqual(m.bus.ctu.snapshot(), before)
        out = trace.report()
        self.assertEqual(out['counts']['firmware-transmit-cell'], 1000)
        self.assertEqual(out['transmit_cell_histogram'], [dict(column_reload=0x38, timer_reload=185, count=1000)])
        self.assertEqual(len(out['recent_events']), 128)
        self.assertEqual(len(out['recent_transmit_cells']), 128)
        self.assertEqual(out['transmit_cells_outside_history'], 872)

    def test_crc_gate_observation_uses_executed_site_and_branch_flags(self):
        m = self.machine(timed=True)
        trace = m.attach_receive_trace()
        trace.instruction(0xE578, 0xA5)
        self.assertNotIn('firmware-crc-gate-passed', trace.report()['counts'])
        trace.sites_enabled = True
        before = (m.cpu.a, m.cpu.x, m.cpu.y, m.cpu.p, m.cpu.sp)
        trace.instruction(0xE578, 0xA5)
        self.assertEqual(before, (m.cpu.a, m.cpu.x, m.cpu.y, m.cpu.p, m.cpu.sp))
        m.cpu.p |= m.cpu.ZERO
        trace.instruction(0xE56F, 0xD0)
        self.assertNotIn('firmware-frame-rejected', trace.report()['counts'])
        m.cpu.p &= ~m.cpu.ZERO
        trace.instruction(0xE56F, 0xD0)
        out = trace.report()
        self.assertEqual(out['counts']['firmware-crc-gate-passed'], 1)
        self.assertEqual(out['counts']['firmware-frame-rejected'], 1)
        self.assertEqual(out['recent_events'][-1]['reason'], 'CRC low mismatch')

    def test_invalid_probe_options_precede_image_access(self):
        bad_periods = (True, None, (), ([16],), (True,), (15,), (400, 400))
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for periods in bad_periods:
                with self.subTest(periods=periods), self.assertRaises(UPMS1200Error):
                    probe_interval_candidates(b'', periods)
            for kwargs in ({'end_cycle': '6300000'}, {'transition_cycle': True},
                           {'checkpoint_steps': 0}):
                with self.subTest(kwargs=kwargs), self.assertRaises(UPMS1200Error):
                    probe_interval_candidates(b'', **kwargs)
            for kwargs in ({'payload': b''}, {'payload': None}, {'zero_half_period': 15},
                           {'one_half_period': 240}, {'bit_cycles': 127},
                           {'repeats': 0}, {'start_cycle': 6_300_000}, {'end_cycle': None},
                           {'stop_cells': True}, {'stop_cells': 3}):
                fields = dict(payload=b'\x55', zero_half_period=240,
                              one_half_period=600, bit_cycles=746)
                fields.update(kwargs)
                payload = fields.pop('payload')
                with self.subTest(kwargs=kwargs), self.assertRaises(UPMS1200Error):
                    probe_edge_pattern(b'', payload, **fields)
            image.assert_not_called()
        with self.assertRaisesRegex(UPMS1200Error, 'exact UPMS'):
            probe_edge_pattern(serial_rom(), b'\x55', zero_half_period=240,
                               one_half_period=600, bit_cycles=746)

    def test_frame_observer_separates_provisional_crc_commit_and_ack_without_mutation(self):
        m = self.machine(timed=True)
        trace = m.attach_receive_trace()
        trace.sites_enabled = True
        m.cpu.a = 0x20
        trace.instruction(0xE516, 0x85)
        m.bus.pc = 0xE52D
        trace.accepted_byte(0x7D00, ord('x'))
        before = (m.cpu.a, m.cpu.x, m.cpu.y, m.cpu.p, m.cpu.sp, m.bus.ctu.snapshot())
        trace.instruction(0xE578, 0xA5)
        out = trace.report()['recent_receive_frames'][0]
        self.assertEqual(out['provisional_payload_bytes'], 1)
        self.assertTrue(out['crc_passed'])
        self.assertFalse(out['payload_committed'])
        self.assertFalse(out['transmit_ack_advanced'])
        trace.instruction(0xE58A, 0xA5)
        trace.instruction(0xE5AB, 0x85)  # Skipped acknowledgment branch.
        self.assertFalse(trace.report()['recent_receive_frames'][0]['transmit_ack_advanced'])
        trace.instruction(0xE5A1, 0xA6)
        trace.instruction(0xE5AB, 0x85)
        out = trace.report()['recent_receive_frames'][0]
        self.assertTrue(out['payload_committed'])
        self.assertTrue(out['transmit_ack_advanced'])
        self.assertEqual(before, (m.cpu.a, m.cpu.x, m.cpu.y, m.cpu.p, m.cpu.sp, m.bus.ctu.snapshot()))
        m.cpu.p &= ~m.cpu.ZERO
        trace.instruction(0xE516, 0x85)
        trace.instruction(0xE56F, 0xD0)
        rejected = trace.report()['recent_receive_frames'][-1]
        self.assertFalse(rejected['crc_passed'])
        self.assertFalse(rejected['payload_committed'])
        self.assertFalse(rejected['transmit_ack_advanced'])
        self.assertEqual(rejected['rejection'], 'crc-low')

    def test_raw_transmit_frames_require_complete_history_and_independent_crc(self):
        m = self.machine(timed=True)
        trace = m.attach_receive_trace()
        trace.sites_enabled = True
        wire = encode_rel_frame(0x30, b'world')
        for value in wire:
            m.cpu.a = value
            trace.instruction(0xE231, 0x85)
        trace.instruction(0xE7AF, 0x4C)
        row = trace.report()['recent_transmit_frames'][-1]
        self.assertEqual(row['wire_hex'], wire.hex().upper())
        self.assertEqual(row['payload_hex'], b'world'.hex().upper())
        self.assertEqual(row['control'], 0x30)
        self.assertTrue(row['crc_valid'])
        corrupt = bytearray(wire)
        corrupt[-5] ^= 1
        for value in corrupt:
            m.cpu.a = value
            trace.instruction(0xE231, 0x85)
        trace.instruction(0xE7AF, 0x4C)
        self.assertFalse(trace.report()['recent_transmit_frames'][-1]['crc_valid'])
        # Longer than any REL wire frame: the history still bounds it.
        for _ in range(MAX_REL_WIRE + 44):
            trace.instruction(0xE231, 0x85)
        trace.instruction(0xE7AF, 0x4C)
        row = trace.report()['recent_transmit_frames'][-1]
        self.assertEqual(row['bytes_outside_history'], 44)
        self.assertIsNone(row['wire_hex'])
        self.assertFalse(row['crc_valid'])
        self.assertEqual(trace.report()['transmit_frame_in_progress_bytes'], 0)
        for _ in range(40):
            trace.instruction(0xE7AF, 0x4C)
            trace.instruction(0xE516, 0x85)
            trace.instruction(0xE578, 0xA5)
        out = trace.report()
        self.assertEqual(len(out['recent_transmit_frames']), 32)
        self.assertEqual(out['transmit_frames_outside_history'], 11)
        self.assertEqual(len(out['recent_receive_frames']), 32)
        self.assertEqual(out['receive_frames_outside_history'], 8)

    def test_ring_observation_distinguishes_wrap_from_full_candidate_without_mutation(self):
        m = self.machine(timed=True)
        trace = m.attach_receive_trace()
        trace.sites_enabled = True
        m.cpu.a = 0x20
        trace.instruction(0xE516, 0x85)
        before = (m.cpu.a, m.cpu.x, m.cpu.y, m.cpu.p, m.cpu.sp, m.bus.ctu.snapshot())
        trace.instruction(0xE544, 0xA0)
        trace.instruction(0xE55A, 0x80)  # Candidate equals consumer; no pointer advance.
        trace.instruction(0xE550, 0x85)
        self.assertEqual(trace.report()['counts'].get('firmware-receive-ring-wrapped', 0), 0)
        self.assertTrue(trace.current_receive_frame['buffer_full'])
        trace.instruction(0xE516, 0x85)
        trace.instruction(0xE544, 0xA0)
        trace.instruction(0xE550, 0x85)
        self.assertFalse(trace.current_receive_frame['buffer_full'])
        self.assertEqual(trace.report()['counts']['firmware-receive-ring-wrapped'], 1)
        m.bus.pc = 0xE1EA
        trace.ram_write(0x7B00, 0x55)
        trace.ram_write(0x7D00, 0x55)
        self.assertEqual(trace.report()['counts']['firmware-host-data-store'], 1)
        self.assertEqual(before, (m.cpu.a, m.cpu.x, m.cpu.y, m.cpu.p, m.cpu.sp, m.bus.ctu.snapshot()))
        m.cpu.a = 0x7C
        trace.instruction(0xE1FB, 0x80)
        trace.instruction(0xE72A, 0xAD)
        self.assertNotIn('firmware-host-data-ring-wrapped', trace.report()['counts'])
        m.cpu.a = 0x7B
        trace.instruction(0xE1FB, 0x80)
        trace.instruction(0xE72A, 0xAD)
        self.assertEqual(trace.report()['counts']['firmware-host-data-ring-wrapped'], 1)
        self.assertEqual(trace.report()['counts']['firmware-transmit-data-ring-wrapped'], 1)

    def test_pattern_report_preserves_unfinished_budget_and_truncated_comparison(self):
        # Use a synthetic machine for scheduling/report construction only.
        # The exact-image gate is mocked; no private execution is claimed.
        m = self.machine(timed=True)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='3.7')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=m):
            result = probe_edge_pattern(b'', b'\x55', zero_half_period=240,
                                       one_half_period=600, bit_cycles=746, checkpoint_steps=1)
        self.assertFalse(result['all_deadlines_reached'])
        self.assertEqual(result['final_stop_reason'], 'instruction-budget')
        self.assertEqual(len(result['checkpoints']), 1)
        self.assertGreater(result['rxc_edge_stimulus']['pending_edges'], 0)
        self.assertFalse(result['physical_waveform_or_packet_verified'])
        self.assertFalse(result['recent_stores_equal_submitted_prefix'])
        self.assertTrue(result['entire_pattern_within_deadline'])
        m = self.machine(timed=True)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='3.7')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=m):
            one_stop = probe_edge_pattern(b'', b'\x55', zero_half_period=240,
                                         one_half_period=600, bit_cycles=746,
                                         checkpoint_steps=1, stop_cells=1)
        self.assertEqual(one_stop['requested_bit_cells'], 160)
        self.assertIn('one stop cell', one_stop['candidate_framing'])
        self.assertEqual(one_stop['stop_cell_count'], 1)
        m = self.machine(timed=True)
        m.attach_receive_trace().sites_enabled = True
        m.bus.pc = 0xE52D
        for _ in range(129):
            m.bus.receive_trace.accepted_byte(0x7D00, 0x55)
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='3.7')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=m), \
             patch.object(m, 'attach_receive_trace', return_value=m.bus.receive_trace):
            result = probe_edge_pattern(b'', b'\x55', zero_half_period=240,
                                       one_half_period=600, bit_cycles=746, checkpoint_steps=1)
        self.assertEqual(result['buffer_store_count'], 129)
        self.assertIsNone(result['recent_stores_equal_submitted_prefix'])

    def test_cli_preflights_receive_candidates(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        with tempfile.TemporaryDirectory() as tmp:
            for options in (('--receive-interval-cycles', '15'),
                            ('--receive-edge-zero-half-period', '240'),
                            ('--receive-edge-pattern-hex', '55', '--receive-edge-bit-cycles', '127'),
                            ('--receive-edge-pattern-hex', '55', '--receive-edge-one-half-period', '240'),
                            ('--receive-edge-pattern-hex', '55', '--receive-edge-repeats', '0')):
                run = subprocess.run([sys.executable, str(cli), '--rom', tmp + '/private.bin',
                                      '--receive-entry-matrix', *options], capture_output=True, text=True)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertNotIn(tmp, run.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedReceiveTraceTests(unittest.TestCase):
    def test_reset_rel_recovery_executes_column_requests_with_timer_185(self):
        revisions = set()
        for path in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if not path.is_file() or path.stat().st_size != 32768:
                continue
            raw = path.read_bytes()
            revision = UPMS1200Image(raw).revision
            if revision not in ('3.7', '4.1'):
                continue
            revisions.add(revision)
            m = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', rxc_half_period=400)
            m.attach_receive_trace()
            m.attach_host_serial().queue(b'AT&D0S7=1A\r', start_cycle=100000)
            m.attach_control_inputs({2: 8}).queue([dict(cpu_cycle=3800000, address=2, value=0)])
            m.attach_call_pins().queue([dict(cpu_cycle=3000000, port='C', mask=32, value=0)])
            for deadline in (3600000, 4300000, 6300000, 9500000):
                r = _checkpoint(m, deadline, 2000000)
                self.assertTrue(r['deadline_reached'], revision)
            trace = r['receive_trace']
            self.assertEqual({(x['column_reload'], x['timer_reload']) for x in trace['transmit_cell_histogram']},
                             {(0x1E, 185), (0x38, 185)}, revision)
            self.assertGreaterEqual(trace['counts']['firmware-transmit-cell'], 10)
            self.assertTrue(all(x['communication_mode'] == 'single-tone-column' for x in trace['recent_transmit_cells']))
            self.assertTrue(any(700 <= (x['elapsed_cpu_cycles'] or 0) <= 800 for x in trace['recent_transmit_cells']))
            self.assertEqual(trace['counts'].get('firmware-crc-gate-passed', 0), 0)
            cells = trace['recent_transmit_cells']
            self.assertEqual(len(cells), 120)
            self.assertEqual(trace['transmit_cells_outside_history'], 0)
            bits = [1 if cell['column_reload'] == 0x1E else 0 for cell in cells]
            wire = bytearray()
            for index in range(0, len(bits), 10):
                self.assertEqual((bits[index], bits[index + 9]), (0, 1))
                wire.append(sum(bits[index + 1 + bit] << bit for bit in range(8)))
            self.assertEqual(bytes(wire), encode_rel_frame(0x40) * 2, revision)
            tone = r['timing']['column_tone']
            self.assertTrue(r['timing']['column_frequency_phase_implemented'])
            self.assertGreater(tone['phase_advances'], 0, revision)
            self.assertGreater(tone['zero_crossings'], 0, revision)
            self.assertLessEqual(len(tone['recent_zero_crossings']), 128)
            self.assertFalse(tone['startup_phase_and_count_verified'])
        self.assertEqual(revisions, {'3.7', '4.1'})

    def test_trace_is_passive_and_constant_train_has_intervals_and_failure_return(self):
        images = {}
        for p in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if p.is_file() and p.stat().st_size == 32768:
                raw = p.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision:
                    images[revision] = raw
        self.assertEqual(set(images), {'3.7', '4.1'})
        for revision, raw in images.items():
            outputs = []
            for enabled in (False, True):
                m = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', rxc_half_period=400)
                if enabled:
                    m.attach_receive_trace()
                m.attach_host_serial().queue(b'AT&D0S7=1A\r', start_cycle=100000)
                m.attach_control_inputs({2: 8}).queue([dict(cpu_cycle=3800000, address=2, value=0)])
                m.attach_call_pins().queue([dict(cpu_cycle=3000000, port='C', mask=32, value=0)])
                for deadline in (3600000, 4300000, 6300000):
                    r = _checkpoint(m, deadline, 2000000)
                self.assertTrue(r['deadline_reached'])
                if enabled:
                    trace = r['receive_trace']
                    self.assertGreater(trace['counts']['decoder-entry'], 0)
                    self.assertGreater(trace['counts']['firmware-interval'], 4000)
                    self.assertIn(50, [x['value'] for x in trace['interval_histogram']])
                    self.assertTrue(trace['recent_decoder_returns'])
                    self.assertTrue(all(row['carry'] == 1 for row in trace['decoder_return_histogram']))
                    self.assertFalse(trace['decoder_in_progress'])
                    self.assertGreaterEqual(trace['decoder_returns_outside_history'], 0)
                r.pop('receive_trace')
                outputs.append((r, bytes(m.bus.ram), m.cpu.a, m.cpu.x, m.cpu.y, m.cpu.p, m.cpu.sp))
            self.assertEqual(outputs[0], outputs[1], revision)


    def test_8n2_like_candidate_does_not_deliver_payload_in_either_revision(self):
        images = {}
        for p in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if p.is_file() and p.stat().st_size == 32768:
                raw = p.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision:
                    images[revision] = raw
        self.assertEqual(set(images), {'3.7', '4.1'})
        for revision, raw in images.items():
            result = probe_edge_pattern(raw, b'\x55', zero_half_period=240,
                                        one_half_period=600, bit_cycles=746, repeats=16)
            with self.subTest(revision=revision):
                self.assertTrue(result['all_deadlines_reached'])
                self.assertEqual(result['edge_count'], 12836)
                self.assertEqual(result['buffer_store_count'], 0)
                self.assertEqual(result['buffer_store_histogram'], [])
                self.assertFalse(result['recent_stores_equal_submitted_prefix'])
                self.assertFalse(result['physical_waveform_or_packet_verified'])

    def test_controlled_intervals_reach_firmware_buffer_stores_in_both_revisions(self):
        for p in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if p.is_file() and p.stat().st_size == 32768:
                raw = p.read_bytes()
                if UPMS1200Image(raw).revision:
                    result = probe_interval_candidates(raw, (240, 600))
                    self.assertEqual(len(result['cases']), 2)
                    by_period = {case['post_setup_half_period_cpu_cycles']: case for case in result['cases']}
                    expected = {240: 0x01, 600: 0x22}
                    for period, value in expected.items():
                        case = by_period[period]
                        trace = case['receive_trace']
                        self.assertTrue(case['all_deadlines_reached'])
                        self.assertGreater(trace['firmware_accepted_byte_stores'], 20)
                        self.assertEqual(trace['accepted_byte_counts'], [{'value': value, 'count': trace['firmware_accepted_byte_stores']}])
                        self.assertTrue(any(row['value'] == value and row['carry'] == 0
                                            for row in trace['decoder_return_histogram']))
                        self.assertTrue(trace['recent_decoder_returns'])


if __name__ == '__main__':
    unittest.main()
