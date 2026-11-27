import cmath
import math
import unittest

from protel_emulator.upms1200_dpsk import (
    DPSKAsync, DPSKAsync8N2, DPSKScrambler, async_bits, async_8n2_bits, decode_dpsk_symbols, dpsk_phases,
)


class DPSKPrimitiveTests(unittest.TestCase):
    def test_published_dibit_table_and_bit_order(self):
        # V.22 Table 1 modes i..iv: 00 +90, 01 0, 11 +270, 10 +180.
        bits = (0, 0, 0, 1, 1, 1, 1, 0)
        self.assertEqual(dpsk_phases(bits), (0, 1, 1, 0, 2))
        self.assertEqual(decode_dpsk_symbols((1, 1j, 1j, 1, -1)), bits)

    def test_differential_decode_has_no_absolute_phase_or_polarity_dependency(self):
        for rotation in (0, 0.123, math.pi / 3, math.pi, -2.8):
            gain = 731 * cmath.exp(1j * rotation)
            # Independent constellation, not produced by the encoder.
            symbols = tuple(gain * z for z in (1j, -1, -1, 1j, -1j))
            self.assertEqual(decode_dpsk_symbols(symbols), (0, 0, 0, 1, 1, 1, 1, 0))

    def test_ambiguous_or_missing_symbol_never_becomes_valid_bits(self):
        for symbols in ((1, 0), (1, complex('nan')), (1, complex('inf')),
                        (1, cmath.exp(1j * math.pi / 4)), (1,), [True, 1]):
            with self.subTest(symbols=symbols), self.assertRaises(ValueError):
                decode_dpsk_symbols(symbols)
        self.assertEqual(decode_dpsk_symbols((1, cmath.exp(1j * math.radians(20)))), (0, 1))
        with self.assertRaises(ValueError):
            decode_dpsk_symbols((1, cmath.exp(1j * math.radians(31))))

    def test_no_odd_bit_is_silently_padded(self):
        for bits in ((0,), (), (True, 1), (0, 2), [0] * 16386):
            with self.assertRaises(ValueError):
                dpsk_phases(bits)
        for phase in (-1, 4, True):
            with self.assertRaises(ValueError):
                dpsk_phases((0, 1), initial_phase=phase)

    def test_polynomial_impulse_has_documented_delays(self):
        # A single line-bit error multiplies by 1+x^-14+x^-17 on RX.
        rx = DPSKScrambler(descramble=True, prevent_lockup=False)
        out = rx.feed((1,) + (0,) * 39)
        self.assertEqual([i for i, b in enumerate(out) if b], [0, 14, 17])
        tx = DPSKScrambler(prevent_lockup=False)
        out = tx.feed((1,) + (0,) * 39)
        self.assertEqual([i for i, b in enumerate(out) if b], [0, 14, 17, 28, 34])

    def test_scrambler_state_continues_across_arbitrary_batches(self):
        bits = async_8n2_bits(bytes(range(256))) + (1,)
        a = DPSKScrambler()
        expected = a.feed(bits)
        b = DPSKScrambler()
        got = []
        for i in range(0, len(bits), 7):
            got.extend(b.feed(bits[i:i + 7]))
        self.assertEqual(tuple(got), expected)
        self.assertEqual(a.report(), b.report())
        self.assertEqual(DPSKScrambler(descramble=True).feed(expected), bits)

    def test_unknown_receiver_history_self_synchronizes_after_seventeen_bits(self):
        bits = async_8n2_bits(bytes(range(256)))
        line = DPSKScrambler(state=0x12345, prevent_lockup=False).feed(bits)
        recovered = DPSKScrambler(descramble=True, state=0x1FFFF,
                                  prevent_lockup=False).feed(line)
        self.assertNotEqual(recovered[:17], bits[:17])
        self.assertEqual(recovered[17:], bits[17:])

    def test_lockup_prevention_and_training_bypass_are_explicit(self):
        tx = DPSKScrambler(state=0x1FFFF)
        line = tx.feed((1,) * 80)
        self.assertEqual(line[:65], (1,) * 64 + (0,))
        rx = DPSKScrambler(descramble=True, state=0x1FFFF)
        self.assertEqual(rx.feed(line), (1,) * 80)
        self.assertEqual((tx.inversions, rx.inversions), (1, 1))
        training = DPSKScrambler(state=0x1FFFF, prevent_lockup=False)
        self.assertEqual(training.feed((1,) * 80), (1,) * 80)
        self.assertEqual(training.inversions, 0)

    def test_malformed_batch_cannot_partially_advance_scrambler_or_framer(self):
        tx = DPSKScrambler()
        rx = DPSKAsync8N2()
        for source in (tx, rx):
            before = source.report()
            for bits in ((0, 1, True), (0, 1, 2), (), '01', [1] * 16385):
                with self.assertRaises(ValueError):
                    source.feed(bits)
                self.assertEqual(source.report(), before)
        for opts in ({'state': True}, {'state': 1 << 17}, {'descramble': 1},
                     {'prevent_lockup': 0}):
            with self.assertRaises(ValueError):
                DPSKScrambler(**opts)

    def test_explicit_8n2_vector_and_all_byte_values_at_every_chunk_boundary(self):
        self.assertEqual(async_8n2_bits(b'\xA5', idle_bits=0),
                         (0, 1, 0, 1, 0, 0, 1, 0, 1, 1, 1))
        payload = bytes(range(256))
        bits = async_8n2_bits(payload)
        for size in (1, 2, 7, 11, 19, len(bits)):
            rx = DPSKAsync8N2()
            got = b''.join(rx.feed(bits[i:i + size]) for i in range(0, len(bits), size))
            self.assertEqual(got, payload)
            self.assertEqual(rx.report()['pending_frame_bits'], 0)
            self.assertEqual(rx.framing_errors, 0)
            self.assertFalse(rx.report()['rate_conversion_implemented'])

    def test_both_stop_bits_required_and_partial_frame_is_visible(self):
        for stops in ((0, 1), (1, 0), (0, 0)):
            rx = DPSKAsync8N2()
            self.assertEqual(rx.feed((0,) + (1,) * 8 + stops), b'')
            self.assertEqual(rx.framing_errors, 1)
        rx = DPSKAsync8N2()
        self.assertEqual(rx.feed((0, 1, 1)), b'')
        self.assertEqual(rx.report()['pending_frame_bits'], 3)

    def test_uart_receiver_reads_8n1_and_8n2_and_strict_8n2_does_not(self):
        # The UPMS's 0x1A is 8N1. Back-to-back 8N1 has no second stop bit,
        # so a strict 8N2 receiver takes each next start bit for one.
        self.assertEqual(async_bits(b'\xA5', idle_bits=0),
                         (0, 1, 0, 1, 0, 0, 1, 0, 1, 1))
        payload = bytes(range(256))
        bits = async_bits(payload)
        rx = DPSKAsync()
        self.assertEqual(rx.feed(bits), payload)
        self.assertEqual((rx.framing_errors, rx.report()['format']), (0, '8N1'))
        self.assertEqual(DPSKAsync().feed(async_8n2_bits(payload)), payload)
        wrong = DPSKAsync8N2()
        self.assertNotEqual(wrong.feed(bits), payload)
        self.assertGreater(wrong.framing_errors, 0)
        for stops in (0, 3, True):
            with self.assertRaises(ValueError):
                DPSKAsync(stops)
            with self.assertRaises(ValueError):
                async_bits(b'a', stop_bits=stops)

    def test_payload_and_numeric_bounds(self):
        for payload in (b'', b'a' * 1025, bytearray(b'a'), 'a'):
            with self.assertRaises(ValueError):
                async_8n2_bits(payload)
        for idle in (-1, 257, True):
            with self.assertRaises(ValueError):
                async_8n2_bits(b'a', idle_bits=idle)
        for tolerance in (0, 45, True, float('nan')):
            with self.assertRaises(ValueError):
                decode_dpsk_symbols((1, 1), max_error_degrees=tolerance)


if __name__ == '__main__':
    unittest.main()
