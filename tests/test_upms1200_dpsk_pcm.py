import cmath
import math
from pathlib import Path
import random
import struct
import subprocess
import sys
import unittest

from protel_emulator.upms1200_dpsk import DPSKAsync8N2, DPSKScrambler, async_8n2_bits, decode_dpsk_symbols, dpsk_phases
from protel_emulator.upms1200_dpsk_pcm import DPSKPCMReceiver, DPSKPCMTransmitter, probe_dpsk_pcm, rrc_pulse


def decode(symbols):
    bits = DPSKScrambler(descramble=True).feed(decode_dpsk_symbols(symbols))
    return DPSKAsync8N2().feed(bits)


class DPSKPCMTests(unittest.TestCase):
    def test_rrc_poles_symmetry_and_unit_energy(self):
        self.assertAlmostEqual(rrc_pulse(0), 1.204929658551372)
        for t in (1 / 3, .25, 1, 2.125, 4):
            self.assertAlmostEqual(rrc_pulse(t), rrc_pulse(-t))
        self.assertAlmostEqual(rrc_pulse(1 / 3 - 1e-8), rrc_pulse(1 / 3), places=7)
        self.assertAlmostEqual(rrc_pulse(1 / 3 + 1e-8), rrc_pulse(1 / 3), places=7)
        energy = sum(rrc_pulse(n / 1000) ** 2 for n in range(-4000, 4001)) / 1000
        self.assertAlmostEqual(energy, 1, places=3)
        # The pair of RRC filters has a Nyquist zero at integer symbol offsets.
        for shift in (1, 2, 3):
            corr = sum(rrc_pulse(n / 1000) * rrc_pulse(n / 1000 - shift)
                       for n in range(-4000 + 1000 * shift, 4001)) / 1000
            self.assertLess(abs(corr), .001)

    def test_8n1_and_8n2_senders_both_reach_the_uart_receiver(self):
        for stop_bits, payload in ((1, b'hello'), (2, b'hello'), (2, b'odd')):
            with self.subTest(stop_bits=stop_bits, payload=payload):
                r = probe_dpsk_pcm(payload, stop_bits=stop_bits)
                self.assertTrue(r['payload_verified'])
                self.assertEqual(r['framing']['framing_errors'], 0)
        self.assertEqual(probe_dpsk_pcm(b'hello')['leading_idle_bits'], 33)

    def test_shaped_pcm_all_bytes_both_channels_and_all_sample_rates(self):
        for channel in ('originate', 'answer'):
            for rate in (8000, 16000, 48000):
                with self.subTest(channel=channel, rate=rate):
                    r = probe_dpsk_pcm(bytes(range(256)), channel=channel,
                                       sample_rate=rate, carrier_phase=.731, invert_polarity=True)
                    self.assertTrue(r['payload_verified'])
                    self.assertEqual(r['framing']['valid_bytes'], 256)
                    self.assertEqual(r['framing']['framing_errors'], 0)
                    self.assertEqual(r['transmitter']['clipped_samples'], 0)
                    self.assertEqual(r['receiver']['active_symbol_accumulators'], 0)
                    self.assertLessEqual(r['receiver']['accumulator_high_water'], 9)
                    self.assertFalse(r['training_implemented'])
                    self.assertFalse(r['physical_interoperability_verified'])
                    self.assertFalse(r['receiver']['clock_recovery_implemented'])

    def test_one_rational_clock_and_chunk_invariance_including_noninteger_symbols(self):
        baseline = probe_dpsk_pcm(b'hello', chunk_samples=1600)
        for size in (1, 7, 13, 80, 159):
            r = probe_dpsk_pcm(b'hello', chunk_samples=size)
            self.assertTrue(r['payload_verified'])
            self.assertEqual(r['transmitter']['pcm_sha256'], baseline['transmitter']['pcm_sha256'])
            self.assertEqual(r['receiver']['pcm_sha256'], baseline['receiver']['pcm_sha256'])
            self.assertEqual(r['transmitter']['total_samples'], 695)
            self.assertEqual(r['leading_idle_bits'], 33)

    def test_receiver_decodes_independently_constructed_rectangular_phase_carrier(self):
        # This waveform does not use our phase encoder, RRC TX or scrambler.
        # Table-defined symbol phases 0,1,1,0,2, repeated interior sequences.
        phases = (0, 1, 1, 0, 2) * 8
        rate, count = 48000, len(phases)
        rx = DPSKPCMReceiver(count, sample_rate=rate)
        samples = []
        for n in range(rx.total_samples):
            k = (n * 600 + rate // 2) // rate - 4
            phase = phases[max(0, min(count - 1, k))]
            samples.append(round(6000 * math.cos(2 * math.pi * 1200 * n / rate + phase * math.pi / 2)))
        symbols = []
        pcm = struct.pack('<%dh' % len(samples), *samples)
        for i in range(0, len(pcm), 320):
            symbols.extend(rx.feed_pcm(pcm[i:i + 320]))
        rx.finish()
        self.assertEqual(len(symbols), count)
        # The fifth dibit is the +180 transition into the next repeated block.
        expected = ((0, 0, 0, 1, 1, 1, 1, 0, 1, 0) * 7
                    + (0, 0, 0, 1, 1, 1, 1, 0))
        self.assertEqual(decode_dpsk_symbols(symbols), expected)

    def test_simultaneous_two_channel_pcm_recovers_distinct_binary_streams(self):
        for rate in (8000, 48000):
            left, right = bytes(range(128)), bytes(range(255, 127, -1))
            a = dpsk_phases(DPSKScrambler().feed(async_8n2_bits(left)))
            b = dpsk_phases(DPSKScrambler().feed(async_8n2_bits(right)))
            txa = DPSKPCMTransmitter(a, sample_rate=rate, carrier_phase=.42)
            txb = DPSKPCMTransmitter(b, sample_rate=rate, channel='answer', carrier_phase=-1.92)
            rxa = DPSKPCMReceiver(len(a), sample_rate=rate)
            rxb = DPSKPCMReceiver(len(b), sample_rate=rate, channel='answer')
            sa, sb = [], []
            while True:
                pa, pb = txa.read_pcm(159), txb.read_pcm(159)
                if not pa:
                    break
                mixed = b''.join(struct.pack('<h', x + y) for (x,), (y,) in
                                 zip(struct.iter_unpack('<h', pa), struct.iter_unpack('<h', pb)))
                sa.extend(rxa.feed_pcm(mixed))
                sb.extend(rxb.feed_pcm(mixed))
            rxa.finish()
            rxb.finish()
            self.assertEqual(decode(sa), left)
            self.assertEqual(decode(sb), right)

    def test_noise_and_gain_under_declared_timing(self):
        payload = bytes(range(64))
        phases = dpsk_phases(DPSKScrambler().feed(async_8n2_bits(payload)))
        tx = DPSKPCMTransmitter(phases, carrier_phase=2.123)
        rx = DPSKPCMReceiver(len(phases))
        rng = random.Random(212)
        symbols = []
        while True:
            pcm = tx.read_pcm(80)
            if not pcm:
                break
            noisy = b''.join(struct.pack('<h', round(.2 * value + rng.gauss(0, 50)))
                             for (value,) in struct.iter_unpack('<h', pcm))
            symbols.extend(rx.feed_pcm(noisy))
        rx.finish()
        self.assertEqual(decode(symbols), payload)

    def test_matched_filter_waits_for_future_samples_and_cannot_finish_early(self):
        tx = DPSKPCMTransmitter((0, 1, 1, 2))
        rx = DPSKPCMReceiver(4)
        self.assertEqual(rx.feed_pcm(tx.read_pcm(100)), ())
        before = rx.report()
        with self.assertRaises(ValueError):
            rx.finish()
        self.assertEqual(rx.report(), before)
        self.assertEqual(rx.completed_symbols, 0)
        self.assertGreater(rx.report()['pending_samples'], 0)
        symbols = list(rx.feed_pcm(tx.read_pcm(8)))
        self.assertEqual(len(symbols), 1)
        while True:
            pcm = tx.read_pcm(13)
            if not pcm:
                break
            symbols.extend(rx.feed_pcm(pcm))
        rx.finish()
        self.assertEqual(len(symbols), 4)
        self.assertEqual(rx.digest.hexdigest(), tx.digest.hexdigest())

    def test_pcm_bounds_and_late_intake_reject_atomically(self):
        tx = DPSKPCMTransmitter((0, 1))
        rx = DPSKPCMReceiver(2)
        for pcm in (b'', b'\x00', bytearray(b'\x00\x00'), b'\x00\x00' * 1601,
                    b'\x00\x00' * (rx.total_samples + 1)):
            before = rx.report()
            with self.assertRaises(ValueError):
                rx.feed_pcm(pcm)
            self.assertEqual(rx.report(), before)
        for size in (0, True, 1601):
            with self.assertRaises(ValueError):
                tx.read_pcm(size)
            self.assertEqual(tx.samples, 0)
        rx.feed_pcm(tx.read_pcm(1600))
        rx.finish()
        with self.assertRaises(ValueError):
            rx.feed_pcm(b'\x00\x00')

    def test_configuration_preflight(self):
        for opts in ({'channel': 'bell202'}, {'sample_rate': 44100}, {'amplitude': True},
                     {'carrier_phase': float('nan')}, {'carrier_phase': 7}):
            with self.assertRaises(ValueError):
                DPSKPCMTransmitter((0, 1), **opts)
        for count in (True, 1, 8194):
            with self.assertRaises(ValueError):
                DPSKPCMReceiver(count)
        for t in (True, float('nan'), 4.1):
            with self.assertRaises(ValueError):
                rrc_pulse(t)
        for opts in ({'invert_polarity': 1}, {'chunk_samples': 0}):
            with self.assertRaises(ValueError):
                probe_dpsk_pcm(**opts)

    def test_silence_is_an_erasure_even_with_complete_sample_time(self):
        rx = DPSKPCMReceiver(4)
        symbols = rx.feed_pcm(b'\x00\x00' * rx.total_samples)
        rx.finish()
        with self.assertRaises(ValueError):
            decode_dpsk_symbols(symbols)

    def test_pcm_cli_smoke_and_invalid_cross_mode_options(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_dpsk_probe.py'
        import json
        result = subprocess.run([sys.executable, str(cli), '--payload-hex', '00a55aff',
                                 '--channel', 'answer', '--rate', '48000', '--chunk-samples', '7',
                                 '--carrier-phase', '1.234', '--invert-polarity'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)['payload_verified'])
        for args in (('--rom', '/missing/private.bin'), ('--rate', '44100'),
                     ('--payload-hex', ''), ('--payload-hex', 'xx'), ('--chunk-samples', '0'),
                     ('--control', '--rom', '/missing/private.bin', '--rate', '8000'),
                     ('--control', '--rom', '/missing/private.bin', '--steps', '0')):
            result = subprocess.run([sys.executable, str(cli), *args], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn('could not be read', result.stderr)


if __name__ == '__main__':
    unittest.main()
