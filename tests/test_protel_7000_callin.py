"""The emulated Protel 7000 places its native FSK call-in from reset.

Public tests hold the line, the column-write decoder and the REL split to
synthetic inputs. The ROM-gated tests run each original image from reset:
keypad programming, `*#3`, dialling, the manager's mark, the native
handshake and frames -- tens of millions of instructions, minutes an image.

    cd software/kl5
    KL5_PROTEL7000_ROM_DIR=/path/to/your/roms \\
        python3 -m unittest tests.test_protel_7000_callin
"""

import os
from pathlib import Path
import unittest

from protel_emulator.protel_7000_callin import (
    CPU_HZ, NATIVE_ONE_HZ, NATIVE_ONE_RELOAD, NATIVE_ZERO_HZ, NATIVE_ZERO_RELOAD,
    NATIVE_COLUMN_MODE, SERIALIZER_CELL_CYCLES, PCMManager, Protel7000CallInError,
    Protel7000Line, Protel7000Manager, Protel7000PCMLine, decode_column_bytes,
    find_landmarks, program_and_call_in, program_and_call_in_pcm, split_rel_frames,
)
from protel_emulator.protel_hw import REG_COLUMN_TX, REG_CONTROL
from protel_emulator.upms1200_rel import encode_rel_frame

ROM_DIR = os.environ.get("KL5_PROTEL7000_ROM_DIR")


def column_writes(data, start=1000, cell=SERIALIZER_CELL_CYCLES, gap=27):
    """What the 7000 serializer writes for `data`: start, 8 bits, stop."""
    out, at = [], start
    for value in data:
        for bit in [0] + [(value >> n) & 1 for n in range(8)] + [1]:
            out.append((at, NATIVE_ONE_RELOAD if bit else NATIVE_ZERO_RELOAD, 0xABC7))
            at += cell
        at += gap
    return out


class LineTests(unittest.TestCase):
    def test_tone_edges_alternate_at_twice_the_frequency(self):
        line = Protel7000Line(0)
        line.schedule(0, 1000.0)
        levels = []
        for now in range(4, int(CPU_HZ), 4):
            levels += line.advance(now)
        self.assertAlmostEqual(len(levels), 2000, delta=2)
        self.assertTrue(all(a != b for a, b in zip(levels, levels[1:])))

    def test_silence_makes_no_edges_and_phase_carries_across_segments(self):
        line = Protel7000Line(0)
        line.schedule(0, None)
        line.schedule(1000, NATIVE_ONE_HZ)
        line.schedule(1000 + 748, NATIVE_ZERO_HZ)
        self.assertEqual(line.advance(1000), [])
        line.advance(1000 + 748 * 2)
        expected = 2 * 748 * (NATIVE_ONE_HZ + NATIVE_ZERO_HZ) / CPU_HZ
        self.assertAlmostEqual(line.edges, expected, delta=1)

    def test_bounds_and_order(self):
        line = Protel7000Line(0)
        with self.assertRaises(Protel7000CallInError):
            line.schedule(0, 10)
        line.schedule(100, None)
        with self.assertRaises(Protel7000CallInError):
            line.schedule(50, None)

    def test_native_bytes_are_8n1_cells_then_mark(self):
        line = Protel7000Line(0)
        end = line.native_bytes(0, b"\x01", cell_cycles=748)
        self.assertEqual(end, 7480)
        tones = [hz for _, hz in line.segments]
        self.assertEqual(tones, [NATIVE_ZERO_HZ, NATIVE_ONE_HZ] + [NATIVE_ZERO_HZ] * 7
                         + [NATIVE_ONE_HZ, NATIVE_ONE_HZ])


class ColumnDecodeTests(unittest.TestCase):
    def test_serializer_writes_decode_to_a_valid_rel_frame(self):
        wire = encode_rel_frame(0x30, b"T?!\x04\x00*3025550123*")
        events = [(500, 0x35, 0xAC7C)] + column_writes(wire)
        data, errors, tones = decode_column_bytes(events)
        self.assertEqual(data, wire)
        self.assertEqual(errors, 0)
        self.assertEqual(tones, [(500, 0x35)])
        frames, rest = split_rel_frames(data + b"\x40")
        self.assertEqual(rest, b"\x40")
        self.assertEqual(frames[0]["control"], "30")
        self.assertTrue(frames[0]["crc_valid"])
        self.assertEqual(bytes.fromhex(frames[0]["payload_hex"]), b"T?!\x04\x00*3025550123*")

    def test_missing_stop_and_bad_crc_are_reported_not_repaired(self):
        events = column_writes(b"\x55")
        events[-1] = (events[-1][0], NATIVE_ZERO_RELOAD, 0)
        data, errors, _ = decode_column_bytes(events + [(events[-1][0] + 2000, NATIVE_ONE_RELOAD, 0)])
        self.assertEqual((data, errors), (b"\x55", 1))
        wire = bytearray(encode_rel_frame(0x20, b"x"))
        wire[1] ^= 1
        frames, _ = split_rel_frames(bytes(wire))
        self.assertFalse(frames[0]["crc_valid"])

    def test_a_character_still_going_out_is_left_for_later(self):
        events = column_writes(b"\x41\x42")
        second_start = events[10][0]
        data, errors, _ = decode_column_bytes(events, until=second_start + 4 * SERIALIZER_CELL_CYCLES)
        self.assertEqual((data, errors), (b"\x41", 0))
        data, errors, _ = decode_column_bytes(events, until=second_start + 10 * SERIALIZER_CELL_CYCLES)
        self.assertEqual((data, errors), (b"\x41\x42", 0))

    def test_landmarks_refuse_an_image_without_them(self):
        with self.assertRaises(Protel7000CallInError):
            find_landmarks(bytes(0x40000))


class ManagerTests(unittest.TestCase):
    """The far end acts only on the phone's own CTU writes."""

    class Phone:
        def __init__(self):
            self.memory = type("Bus", (), {})()
            self.memory.ctu = type("CTU", (), {"control": 0x60})()
            self.line = Protel7000Line(0)
            self.events = []

        def native_column_events(self):
            return self.events

    def test_answers_with_mark_only_after_the_dtmf_stops(self):
        phone, manager = self.Phone(), Protel7000Manager()
        manager.service(phone, 10_000_000)
        self.assertIsNone(manager.answered_at)          # nothing dialled yet
        phone.memory.ctu.control = 0x67
        manager.on_control(phone, 1000, 0x67)
        manager.service(phone, 1000 + int(CPU_HZ))
        self.assertIsNone(manager.answered_at)          # still in DTMF mode
        phone.memory.ctu.control = 0x60
        manager.service(phone, 1000 + int(0.4 * CPU_HZ))
        self.assertIsNone(manager.answered_at)
        manager.service(phone, 1000 + int(0.6 * CPU_HZ))
        self.assertEqual(list(phone.line.segments)[-1][1], NATIVE_ONE_HZ)

    def test_the_default_far_end_is_the_software_upms_station(self):
        phone, manager = self.Phone(), Protel7000Manager()
        manager.answered_at = 0
        # The 7000's opener: control 70, empty. The UPMS rules commit it
        # (bit 5) and reply 30 with the toggled receive bit.
        phone.events = column_writes(encode_rel_frame(0x70, b""))
        manager.on_control(phone, 50_000, 0x62)
        self.assertEqual([f["wire_hex"] for f in manager.sent], ["308331FFA55A"])
        packet = b"T\x05!abc" + bytes([(~sum(b"T\x05!abc")) & 0xFF])
        phone.events += column_writes(encode_rel_frame(0x30, packet), start=200_000)
        manager.on_control(phone, 400_000, 0x62)
        self.assertEqual(bytes(manager.host), packet)
        self.assertEqual(manager.phone_frames, 2)

    def test_one_scripted_frame_per_complete_phone_frame(self):
        phone, manager = self.Phone(), Protel7000Manager(((0x20, b""), (0x60, b"x")))
        manager.answered_at = 0
        manager.on_control(phone, 5000, 0x62)
        self.assertEqual(manager.sent, [])              # no phone frame yet
        phone.events = column_writes(encode_rel_frame(0x30, b""))
        manager.on_control(phone, 50_000, 0x62)
        manager.on_control(phone, 60_000, 0x62)         # same frame: no second reply
        self.assertEqual([f["wire_hex"] for f in manager.sent],
                         [encode_rel_frame(0x20, b"").hex().upper()])


class PCMLineTests(unittest.TestCase):
    """The PCM line with a scripted phone: CTU writes in, RXC levels out."""

    @staticmethod
    def play(line, writes, until, step=97):
        """Deliver (cycle, address, value) writes at their cycles; advance
        the line in instruction-sized steps; return (cycle, level) edges."""
        writes = sorted(writes)
        edges, now, i = [], 0, 0
        while now < until:
            now += step
            while i < len(writes) and writes[i][0] <= now:
                line.on_ctu_write(None, *writes[i])
                i += 1
            edges += [(now, level) for level in line.advance(now)]
        return edges

    def dial(self, at=1000):
        # One digit: DTMF on, then off, as $F70A/$F732 write it.
        return [(at, REG_CONTROL, 0x67), (at + 140_000, REG_CONTROL, 0x60)]

    def test_answers_only_when_armed_and_after_the_dtmf(self):
        line = Protel7000PCMLine(answer_delay=0.5)
        self.play(line, self.dial(), int(CPU_HZ))
        self.assertIsNone(line.call, "a programming beep is not a dialled call")
        line.arm()
        edges = self.play(line, self.dial(int(CPU_HZ) + 1000), int(1.8 * CPU_HZ))
        self.assertIsNotNone(line.answered_at)
        tone_end = int(CPU_HZ) + 141_000
        self.assertGreater(line.answered_at - tone_end, 0.5 * CPU_HZ)
        self.assertLess(line.answered_at - tone_end, 0.5 * CPU_HZ + 200)
        # Call's answer mark, one frame late, on RXC: two edges a cycle of 2151 Hz.
        start = line.answered_at + Protel7000PCMLine.sample_cycle(160)
        span = [c for c, _ in edges if start <= c < start + int(0.05 * CPU_HZ)]
        self.assertAlmostEqual(len(span), 2 * 0.05 * NATIVE_ONE_HZ, delta=4)
        self.assertTrue(all(a[1] != b[1] for a, b in zip(edges, edges[1:])))

    def test_no_answer_between_digits(self):
        with self.assertRaises(Protel7000CallInError):
            Protel7000PCMLine(answer_delay=0.1)
        line = Protel7000PCMLine(answer_delay=0.2)
        line.arm()
        gap = int(0.16 * CPU_HZ)
        digits = []
        for n in range(5):
            at = 1000 + n * 2 * gap
            digits += [(at, REG_CONTROL, 0x67), (at + gap, REG_CONTROL, 0x60)]
        self.play(line, digits, 1000 + 10 * gap)
        self.assertIsNone(line.call)
        self.play(line, [], int(0.25 * CPU_HZ) + 1000 + 10 * gap)
        self.assertIsNotNone(line.call)

    def test_a_phone_frame_in_column_pcm_reaches_the_manager_and_is_answered(self):
        manager = PCMManager()
        line = Protel7000PCMLine(manager, answer_delay=0.2)
        line.arm()
        writes = self.dial()
        # After the answer mark: column mode, 50 ms of mark, then the frame.
        begin = int(1.6 * CPU_HZ)
        writes += [(begin, REG_COLUMN_TX, NATIVE_ONE_RELOAD), (begin + 4, REG_CONTROL, NATIVE_COLUMN_MODE)]
        frame = encode_rel_frame(0x30, b"hello")
        cells = column_writes(frame, start=begin + int(0.05 * CPU_HZ))
        writes += [(c, REG_COLUMN_TX, v) for c, v, _pc in cells]
        end = cells[-1][0] + SERIALIZER_CELL_CYCLES
        writes += [(end, REG_COLUMN_TX, NATIVE_ONE_RELOAD), (end + 2 * SERIALIZER_CELL_CYCLES, REG_CONTROL, 0x62)]
        edges = self.play(line, writes, end + int(0.3 * CPU_HZ))
        self.assertEqual(bytes(manager.received), b"hello")
        self.assertEqual(line.call.station.frames_in, 1)
        self.assertEqual(line.call.rx.framing_errors, 0)
        # The station's reply (64 marks, the frame, 2 marks) arrives as edges
        # after the phone turned to receive; then silence makes none.
        reply = [c for c, _ in edges if c > end]
        self.assertGreater(len(reply), 200)
        self.assertLess(reply[-1], end + int(0.2 * CPU_HZ))


def _original(revision):
    for path in Path(ROM_DIR).glob("Protel_7000-*.BIN"):
        if revision in path.name:
            return path.read_bytes()
    raise unittest.SkipTest("%s not supplied" % revision)


@unittest.skipUnless(ROM_DIR, "private 7000 images not supplied")
class OriginalCallInTests(unittest.TestCase):
    """Each original image, reset to native call-in. Slow: about six
    minutes an image on py65's research loop."""

    def _call_in(self, revision):
        machine, report = program_and_call_in(_original(revision))
        self.assertEqual(report["revision"], revision)
        self.assertEqual(report["programmed"], {
            "checksum_valid": True, "reporting_checksum_valid": True, "ani_matches": True,
            "manager_matches": True, "option_186": True})
        hits = report["landmarks"]
        for name in ("ani_branch", "call_in_command", "answer_wait", "option_186_test",
                     "native_entry", "serializer", "receive_setup", "receive_carrier_found",
                     "receive_trailer", "receive_crc_passed"):
            self.assertIsNotNone(hits[name], name)
        self.assertIsNone(hits["line_lost"])
        self.assertTrue(report["native_mode_selected"])
        self.assertEqual(report["phone_framing_errors"], 0)
        # Handshake: column reloads $3F then $35 before any data cell.
        self.assertEqual([t["reload"] for t in report["handshake_tones"][:2]], ["3F", "35"])
        first, second, third = report["phone_frames"][:3]
        # The opener is empty; the station's reply draws the packet; the
        # station's acknowledgement is answered with the opener's control.
        self.assertEqual((first["control"], first["payload_hex"], first["crc_valid"]),
                         ("70", "", True))
        self.assertEqual((second["control"], second["crc_valid"]), ("30", True))
        self.assertEqual((third["control"], third["payload_hex"], third["crc_valid"]),
                         ("70", "", True))
        self.assertEqual([f["wire_hex"][:2] for f in report["manager_frames"][:2]], ["30", "70"])
        self.assertEqual(report["call_in_payload_hex"], second["payload_hex"])
        xnet = report["xnet"]
        self.assertEqual((xnet["type"], xnet["packets"], xnet["skipped_bytes"]), ("!", 1, 0))
        call_in = xnet["call_in"]
        self.assertEqual(call_in["ani"], "3025550123")
        self.assertEqual(call_in["firmware"], revision[:6])
        # The software UPMS hands its host exactly the phone's packet.
        self.assertEqual(report["station_host_hex"], second["payload_hex"])
        self.assertEqual(report["station_host_xnet"]["call_in"], call_in)
        self.assertEqual(report["station"]["frames_rejected"], 0)
        self.assertTrue(report["capabilities"]["native_fsk_call_in_emulated"])
        self.assertFalse(report["capabilities"]["physical_board_decode_verified"])
        return report

    def test_dd7018_356(self):
        self._call_in("DD7018-00-356")

    def test_dd7018_800(self):
        self._call_in("DD7018-00-800")

    def test_dd7019_231(self):
        self._call_in("DD7019-00-231")



@unittest.skipUnless(ROM_DIR, "private 7000 images not supplied")
class OriginalPCMCallInTests(unittest.TestCase):
    """Each original image, reset to call-in, with PCM on the line: the
    7000's column output into native_modem.Call, Call's audio back on RXC.
    Slow: about six minutes an image."""

    def _pcm(self, revision):
        machine, report = program_and_call_in_pcm(_original(revision))
        self.assertEqual(report["revision"], revision)
        self.assertTrue(all(report["programmed"].values()), report["programmed"])
        self.assertIsNone(report["landmarks"]["line_lost"])
        self.assertIsNone(report["line"]["finished"])
        self.assertEqual(report["phone_framing_errors"], 0)
        # The manager is handed exactly the phone's packet, once, whole.
        self.assertTrue(report["byte_exact"])
        self.assertEqual(report["manager_received_hex"], report["phone_call_in_payload_hex"])
        xnet = report["manager_xnet"]
        self.assertEqual((xnet["type"], xnet["packets"], xnet["skipped_bytes"]), ("!", 1, 0))
        self.assertEqual(xnet["call_in"]["ani"], "3025550123")
        self.assertEqual(xnet["call_in"]["firmware"], revision[:6])
        call = report["line"]["call"]
        self.assertEqual(call["link"]["frames_rejected"], 0)
        self.assertEqual(call["frames_dropped"], 0)
        # Call's replies, through the comparator, pass the 7000's own CRC
        # gate every time it finds a carrier; keyed silence between them
        # breaks nothing.
        counts = report["landmark_counts"]
        self.assertGreaterEqual(counts["receive_crc_passed"], 2)
        self.assertEqual(counts["receive_crc_passed"], counts["receive_trailer"])
        self.assertGreaterEqual(counts["receive_trailer"], counts["receive_carrier_found"] - 1)
        self.assertGreaterEqual(counts["receive_carrier_found"], counts["receive_setup"] - 1)
        self.assertEqual(report["phone_frames"][1]["control"], "30")
        self.assertFalse(report["capabilities"]["physical_waveform_verified"])
        return report

    def test_dd7018_356(self):
        self._pcm("DD7018-00-356")

    def test_dd7018_800(self):
        self._pcm("DD7018-00-800")

    def test_dd7019_231(self):
        self._pcm("DD7019-00-231")


    def test_dd7018_356_auto_modem(self):
        # protel_automodem.AutoCall answers without knowing the phone: 2 s
        # of 212A answer carrier, then 2225 Hz, then native_modem.Call once
        # it hears the 7000's 1059 Hz handshake. $DC36 takes the 2225 Hz
        # (it starts listening 2.7 s after a 0.5 s answer) as the mark.
        from protel_emulator.protel_automodem import AutoCall
        machine, report = program_and_call_in_pcm(_original("DD7018-00-356"), call_factory=AutoCall)
        self.assertIsNone(report["landmarks"]["line_lost"])
        self.assertEqual(report["phone_framing_errors"], 0)
        self.assertTrue(report["byte_exact"])
        self.assertEqual(report["manager_xnet"]["call_in"]["firmware"], "DD7018")
        auto = report["line"]["call"]
        self.assertEqual(auto["mode"], "native")
        self.assertGreater(auto["decided_at_seconds"], 2.0)    # after the 212A probe
        self.assertEqual(auto["modem"]["link"]["frames_rejected"], 0)
        after = report["seconds_after_answer"]
        self.assertLess(after["native_entry"] - after["answer_wait"], 0.05)
        counts = report["landmark_counts"]
        self.assertEqual(counts["receive_crc_passed"], counts["receive_trailer"])


if __name__ == "__main__":
    unittest.main()
