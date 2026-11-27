import hashlib
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from protel_emulator.protel_7000_bench import KNOWN_7000
from protel_emulator.protel_7000_native import (
    NATIVE_ONE_RELOAD, NATIVE_ZERO_RELOAD, Protel7000NativeError, find_native_serializer,
    native_column_pcm, probe_7000_to_upms, serialize_native,
)
from protel_emulator.upms1200 import UPMS1200Image
from protel_emulator.upms1200_rel import encode_rel_frame


def synthetic(body, at=0x2BC0):
    """A 256 KB image with ``body`` placed in the fixed bank at ``at``."""
    raw = bytearray(0x40000)
    raw[at:at + len(body)] = body
    return bytes(raw)


# STA $0497 / SEI / SEC / LDX #$38 / STX $F6 / RTS: the signature, then return.
SIGNATURE_ONLY = bytes.fromhex("8d9704" "78" "38" "a238" "86f6" "60")


class NativeSerializerTests(unittest.TestCase):
    def test_unknown_or_wrong_size_image_is_refused(self):
        for raw in (b"", bytes(0x40000), synthetic(SIGNATURE_ONLY)[:-1]):
            with self.assertRaises(Protel7000NativeError):
                find_native_serializer(raw)

    def test_signature_must_be_unique(self):
        raw = bytearray(synthetic(SIGNATURE_ONLY))
        raw[0x3000:0x3000 + len(SIGNATURE_ONLY)] = SIGNATURE_ONLY
        raw = bytes(raw)
        with patch.dict(KNOWN_7000, {hashlib.sha256(raw).hexdigest(): ("synthetic", 0x8000)}):
            with self.assertRaises(Protel7000NativeError):
                find_native_serializer(raw)

    def test_synthetic_serializer_writes_only_native_reloads(self):
        raw = synthetic(SIGNATURE_ONLY)
        with patch.dict(KNOWN_7000, {hashlib.sha256(raw).hexdigest(): ("synthetic", 0x8000)}):
            self.assertEqual(find_native_serializer(raw), ("synthetic", 0xABC0))
            events = serialize_native(raw, b"\x55\xaa")
            self.assertEqual([v for _, v in events], [NATIVE_ZERO_RELOAD] * 2)
            self.assertEqual(events[0][0], 0)
            for wire in (b"", bytearray(), b"x" * 2000, "x"):
                with self.assertRaises(Protel7000NativeError):
                    serialize_native(raw, wire)

    def test_unmodelled_io_write_is_refused_not_ignored(self):
        # STX $F6 then STA $F7: a routine that needs more hardware than modelled.
        body = SIGNATURE_ONLY[:-1] + bytes.fromhex("85f7" "60")
        raw = synthetic(body)
        with patch.dict(KNOWN_7000, {hashlib.sha256(raw).hexdigest(): ("synthetic", 0x8000)}):
            with self.assertRaises(Protel7000NativeError):
                serialize_native(raw, b"\x00")

    def test_writes_past_the_capture_are_refused(self):
        with self.assertRaises(Protel7000NativeError):
            native_column_pcm(((0, NATIVE_ONE_RELOAD), (2_000_000, NATIVE_ZERO_RELOAD)))
        with self.assertRaises(Protel7000NativeError):
            native_column_pcm(())


def _images(variable, size, identify):
    found = {}
    for path in Path(os.environ[variable]).glob("*"):
        if path.is_file() and path.stat().st_size == size:
            raw = path.read_bytes()
            name = identify(raw)
            if name:
                found[name] = raw
    return found


@unittest.skipUnless(os.environ.get("KL5_PROTEL7000_ROM_DIR"), "private 7000 images not supplied")
class Supplied7000SerializerTests(unittest.TestCase):
    def phones(self):
        found = _images("KL5_PROTEL7000_ROM_DIR", 0x40000,
                        lambda raw: KNOWN_7000.get(hashlib.sha256(raw).hexdigest(), (None,))[0])
        self.assertEqual(set(found), {"DD7018-00-356", "DD7018-00-800", "DD7019-00-231"})
        return found

    def test_every_7000_serializes_8n1_lsb_first_in_native_cells(self):
        wire = encode_rel_frame(0x20, b"KL5\xa5\x5a")
        for revision, raw in self.phones().items():
            with self.subTest(revision=revision):
                events = serialize_native(raw, wire)
                self.assertEqual(len(events), 10 * len(wire))
                self.assertEqual(sorted({b[0] - a[0] for a, b in zip(events, events[1:])}), [743, 770])
                bits = [1 if v == NATIVE_ONE_RELOAD else 0 for _, v in events]
                decoded = bytearray()
                for n in range(len(wire)):
                    cell = bits[10 * n:10 * n + 10]
                    self.assertEqual((cell[0], cell[9]), (0, 1))
                    decoded.append(sum(b << i for i, b in enumerate(cell[1:9])))
                self.assertEqual(bytes(decoded), wire)


@unittest.skipUnless(os.environ.get("KL5_PROTEL7000_ROM_DIR") and os.environ.get("KL5_UPMS1200_ROM_DIR"),
                     "private 7000 and UPMS images not supplied")
class Supplied7000ToUPMSTests(unittest.TestCase):
    """The first cross-device native result: a phone's ROM into a modem's ROM."""

    def setUp(self):
        self.phones = Supplied7000SerializerTests.phones(self)
        self.modems = _images("KL5_UPMS1200_ROM_DIR", 32768, lambda raw: UPMS1200Image(raw).revision)
        self.assertEqual(set(self.modems), {"3.7", "4.1"})

    def test_each_7000_native_frame_passes_upms_crc_and_reaches_the_host(self):
        pairs = (("DD7018-00-356", "3.7"), ("DD7018-00-800", "4.1"), ("DD7019-00-231", "3.7"))
        for phone, modem in pairs:
            with self.subTest(phone=phone, modem=modem):
                r = probe_7000_to_upms(self.phones[phone], self.modems[modem], b"hello")
                self.assertTrue(r["all_deadlines_reached"])
                self.assertEqual((r["upms_crc_passed"], r["upms_payload_committed"]), (1, 1))
                self.assertTrue(r["payload_delivered"])
                self.assertTrue(r["host_framing_valid"])

    def test_one_flipped_cell_is_rejected_by_the_upms_crc_gate(self):
        r = probe_7000_to_upms(self.phones["DD7018-00-356"], self.modems["3.7"], b"hello", flip_cell=50)
        self.assertEqual((r["upms_crc_passed"], r["host_bytes_delivered"]), (0, 0))
        self.assertEqual(r["upms_frames_rejected"], 1)


if __name__ == "__main__":
    unittest.main()
