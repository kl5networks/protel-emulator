import os
from pathlib import Path
import unittest

from protel_emulator.upms1200 import UPMS1200Error, UPMS1200Image
from protel_emulator.upms1200_rel import (MAX_REL_PAYLOAD, decode_rel_frame,
                                encode_rel_frame, probe_rel_frame_helpers,
                                probe_rel_transmit_helpers, rel_crc16)
from tests.test_upms1200_serial import serial_rom


class RELFrameTests(unittest.TestCase):
    def test_fixed_crc_and_empty_frame_vectors(self):
        self.assertEqual(rel_crc16(b''), 0)
        self.assertEqual(rel_crc16(b'123456789'), 0x2189)
        self.assertEqual(encode_rel_frame(0x20), bytes.fromhex('200221ffa55a'))
        decoded = decode_rel_frame(bytes.fromhex('200221ffa55a'))
        self.assertEqual((decoded.control, decoded.payload, decoded.checksum), (0x20, b'', 0x2102))

    def test_escape_payload_and_checksum_bytes(self):
        wire = bytes.fromhex('20a55b5aa55b5b7361ffa55a')
        self.assertEqual(encode_rel_frame(0x20, bytes.fromhex('a55aa55b')), wire)
        self.assertEqual(decode_rel_frame(wire).payload, bytes.fromhex('a55aa55b'))
        for payload, checksum in ((bytes.fromhex('d9b6'), 0x5BA5), (bytes.fromhex('51e7'), 0x5AA5)):
            wire = encode_rel_frame(0x20, payload)
            self.assertIn(bytes.fromhex('a55b'), wire[:-3])
            self.assertEqual(decode_rel_frame(wire).checksum, checksum)

    def test_all_bytes_and_maximum_diagnostic_payload(self):
        payload = bytes(range(256)) * 2
        self.assertEqual(len(payload), MAX_REL_PAYLOAD)
        for control in range(0, 0x79, 8):
            decoded = decode_rel_frame(encode_rel_frame(control, payload))
            self.assertEqual((decoded.control, decoded.payload), (control, payload))

    def test_single_leading_ack_and_receiver_noncanonical_quote(self):
        wire = encode_rel_frame(0x20, b'\xa5\x33', leading_ack=True)
        self.assertTrue(decode_rel_frame(wire).leading_ack)
        # Receiver drops a quote marker even before an ordinary byte. This
        # receiver behavior differs from the transmitter's minimal encoding.
        quoted = wire.replace(b'\xa5\x33', b'\xa5\x5b\x33')
        self.assertEqual(decode_rel_frame(quoted).payload, b'\xa5\x33')
        with self.assertRaises(UPMS1200Error):
            decode_rel_frame(b'\x06' + wire)

    def test_corruption_truncation_and_extra_frame_are_rejected(self):
        wire = encode_rel_frame(0x20, b'checks')
        for index in range(len(wire) - 3):
            for bit in range(8):
                corrupt = bytearray(wire)
                corrupt[index] ^= 1 << bit
                with self.subTest(index=index, bit=bit), self.assertRaises(UPMS1200Error):
                    decode_rel_frame(corrupt)
        for invalid in (wire[:-1], wire[:-3] + b'\x00\xa5\x5a', wire + b'\x00',
                        b'\xff\xa5\x5a', b'\xa5\x5b', wire + wire):
            with self.subTest(invalid=invalid), self.assertRaises(UPMS1200Error):
                decode_rel_frame(invalid)

    def test_inputs_are_bounded_and_helpers_require_exact_images(self):
        for control in (True, -1, 6, 0x80, '32'):
            with self.subTest(control=control), self.assertRaises(UPMS1200Error):
                encode_rel_frame(control)
        for payload in (None, [1], b'\x00' * (MAX_REL_PAYLOAD + 1)):
            with self.subTest(payload_type=type(payload)), self.assertRaises(UPMS1200Error):
                encode_rel_frame(0x20, payload)
        with self.assertRaises(UPMS1200Error):
            rel_crc16(b'\x00' * (MAX_REL_PAYLOAD + 2))
        with self.assertRaises(UPMS1200Error):
            decode_rel_frame(b'\x00' * 2000)
        with self.assertRaises(UPMS1200Error):
            encode_rel_frame(0x20, leading_ack=1)
        with self.assertRaisesRegex(UPMS1200Error, 'exact UPMS'):
            probe_rel_frame_helpers(serial_rom())
        with self.assertRaisesRegex(UPMS1200Error, 'exact UPMS'):
            probe_rel_transmit_helpers(serial_rom())


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedRELFrameTests(unittest.TestCase):
    def test_timer_serializer_is_8n1_for_all_bytes_in_both_roms(self):
        revisions = set()
        for path in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if path.is_file() and path.stat().st_size == 32768:
                raw = path.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision not in ('3.7', '4.1'):
                    continue
                revisions.add(revision)
                with self.subTest(revision=revision):
                    report = probe_rel_transmit_helpers(raw)
                    self.assertEqual(report['cases_passed'], 258)
                    self.assertEqual(report['column_requests_checked'], 2700)
                    self.assertEqual(report['timer_entries_per_cell'], 4)
                    self.assertEqual(report['column_reload_by_bit'], {'0': 0x38, '1': 0x1E})
                    self.assertTrue(report['synthetic_timer_entries'])
                    self.assertFalse(report['reset_path_exercised'])
        self.assertEqual(revisions, {'3.7', '4.1'})

    def test_codec_matches_both_rom_helpers_and_rejection_gate(self):
        images = {}
        for path in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if path.is_file() and path.stat().st_size == 32768:
                raw = path.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision in ('3.7', '4.1'):
                    images[revision] = raw
        self.assertEqual(set(images), {'3.7', '4.1'})
        for revision, raw in images.items():
            with self.subTest(revision=revision):
                report = probe_rel_frame_helpers(raw)
                self.assertEqual(report['valid_cases_passed'], 519)
                self.assertEqual(report['receive_only_cases_passed'], 2)
                self.assertEqual(report['corrupt_cases_rejected'], 3)
                self.assertEqual(report['crc_escape_cases'], 2)
                self.assertEqual(report['crc_check_123456789'], '2189')
                self.assertTrue(report['synthetic_raw_transmit_consumer'])
                self.assertFalse(report['reset_path_exercised'])
                self.assertFalse(report['host_delivery_verified'])
                self.assertFalse(report['physical_interoperability_verified'])


if __name__ == '__main__':
    unittest.main()
