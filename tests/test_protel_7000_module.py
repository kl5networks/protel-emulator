"""The 7000's untried paths: the modem module, the 300 call-ins, the poll.

Public tests hold the 1-Wire part, its CRC and the software-FSK decoder to
synthetic inputs. The ROM-gated tests run original images from reset, as
test_protel_7000_callin does -- minutes an image, emulator evidence only:

    cd software/kl5
    KL5_PROTEL7000_ROM_DIR=/path/to/your/roms \\
        python3 -m unittest tests.test_protel_7000_module
"""

import datetime
import os
from pathlib import Path
import pickle
import unittest

from protel_emulator.protel_7000_callin import Protel7000CallInError
from protel_emulator.protel_7000_module import (
    DS2502, MODEM_ENTRY, Bell103CallerPeer, crc8, decode_software_fsk, module_memory,
    protel_rom_id,
)

ROM_DIR = os.environ.get("KL5_PROTEL7000_ROM_DIR")
CLOCK = datetime.datetime(2026, 10, 6, 14, 30)


class Master:
    """The ROM's side of the wire, at the cycle counts its routines use."""

    def __init__(self, chip):
        self.chip, self.now = chip, 0

    def _low(self, cycles):
        self.chip.master_edge(0, self.now)
        self.now += cycles
        self.chip.master_edge(1, self.now)

    def reset(self):
        self._low(500)
        present = any(self.chip.pulled_low(self.now + t) for t in range(0, 300, 10))
        self.now += 500
        return present

    def write(self, data):
        for byte in bytes(data):
            for n in range(8):
                self._low(5 if (byte >> n) & 1 else 62)
                self.now += 10

    def read(self, count):
        out = bytearray()
        for _ in range(count):
            value = 0
            for n in range(8):
                self.chip.master_edge(0, self.now)
                self.now += 5
                self.chip.master_edge(1, self.now)
                value |= (not self.chip.pulled_low(self.now + 8)) << n
                self.now += 60
            out.append(value)
        return bytes(out)


class OneWireTests(unittest.TestCase):
    def test_crc8_is_dallas(self):
        # The DS18B20 datasheet's worked example: 02 1C B8 01 00 00 00 -> A2.
        self.assertEqual(crc8(bytes.fromhex("021CB801000000")), 0xA2)

    def test_protel_id_is_the_shape_the_rom_accepts(self):
        rom = protel_rom_id()
        self.assertEqual(rom.hex().upper(), "89010203102000EC")
        self.assertEqual((rom[0], rom[4] >> 4, rom[5], rom[6]), (0x89, 1, 0x20, 0x00))

    def test_memory_layout(self):
        self.assertEqual(module_memory(MODEM_ENTRY)[:6], bytes.fromhex("00010102FFFF"))
        self.assertEqual(module_memory((1, 2), header=b"AB")[:6], bytes.fromhex("024142010102"))
        with self.assertRaises(Protel7000CallInError):
            module_memory()
        with self.assertRaises(Protel7000CallInError):
            module_memory((1, 2), header=bytes(16))

    def test_a_bad_rom_crc_is_refused(self):
        with self.assertRaises(Protel7000CallInError):
            DS2502(rom=bytes.fromhex("8901020310200000"))

    def test_presence_read_rom_and_read_memory(self):
        chip = DS2502()
        wire = Master(chip)
        self.assertTrue(wire.reset())
        wire.write(b"\x33")
        self.assertEqual(wire.read(8), chip.rom)
        self.assertTrue(wire.reset())
        wire.write(b"\x55" + chip.rom + b"\xF0\x00\x00")
        crc, data = wire.read(1)[0], wire.read(4)
        self.assertEqual(crc, crc8(b"\xF0\x00\x00"))
        self.assertEqual(data, bytes.fromhex("00010102"))
        self.assertEqual(chip.memory_reads, 1)

    def test_match_rom_for_another_part_is_ignored(self):
        chip = DS2502()
        wire = Master(chip)
        wire.reset()
        other = protel_rom_id((9, 9, 9, 0x10))
        wire.write(b"\x55" + other + b"\xF0\x00\x00")
        self.assertEqual(wire.read(2), b"\xff\xff")
        self.assertEqual(chip.memory_reads, 0)

    def test_search_rom_walks_the_id(self):
        chip = DS2502()
        wire = Master(chip)
        wire.reset()
        wire.write(b"\xF0")
        found = 0
        for n in range(64):
            # Each step: the bit, its complement, then the master's choice.
            pair = []
            for _ in range(2):
                chip.master_edge(0, wire.now)
                wire.now += 5
                chip.master_edge(1, wire.now)
                pair.append(int(not chip.pulled_low(wire.now + 8)))
                wire.now += 60
            self.assertEqual(pair[0] ^ pair[1], 1, "one part: never a conflict")
            found |= pair[0] << n
            wire._low(5 if pair[0] else 62)
            wire.now += 10
        self.assertEqual(found.to_bytes(8, "little"), chip.rom)
        self.assertEqual(chip.state, "function")


def fsk_cells(data, mark=0x35, space=0x3F, cell=2978, start=100):
    out, at = [], start
    for value in data:
        for bit in [0] + [(value >> n) & 1 for n in range(8)] + [1, 1]:
            out.append((at, mark if bit else space, 0xB1D5))
            at += cell
    return out


class SoftwareFSKTests(unittest.TestCase):
    def test_eleven_cell_characters_decode(self):
        data, errors, gaps = decode_software_fsk(fsk_cells(b"T?!"))
        self.assertEqual((data, errors), (b"T?!", 0))
        self.assertEqual(set(gaps), {2978})

    def test_a_missing_stop_bit_is_counted(self):
        events = fsk_cells(b"A")
        events[9] = (events[9][0], 0x3F, 0xB1D5)
        self.assertEqual(decode_software_fsk(events)[1], 1)

    def test_idle_mark_before_the_start_bit_is_skipped(self):
        idle = [(10 + i, 0x35, 0xB1D5) for i in range(5)]
        self.assertEqual(decode_software_fsk(idle + fsk_cells(b"Z", start=50))[0], b"Z")


class CallerPeerTests(unittest.TestCase):
    def test_the_caller_sends_the_originate_band_and_pickles(self):
        peer = Bell103CallerPeer()
        peer.queue(b"U")
        pcm = peer.render(800)
        self.assertEqual(len(pcm), 1600)
        self.assertTrue(any(pcm))
        pickle.loads(pickle.dumps(peer))


@unittest.skipUnless(ROM_DIR, "private 7000 images not supplied")
class OriginalPathTests(unittest.TestCase):
    """Each original image, from reset, on the paths no capture has shown."""

    def image(self, revision):
        for path in Path(ROM_DIR).glob("Protel_7000-*%s*.BIN" % revision):
            return path.read_bytes()
        self.skipTest("%s not supplied" % revision)

    def check_call_in(self, report, revision):
        xnet = report["xnet"]
        self.assertEqual((xnet["type"], xnet["packets"]), ("!", 1))
        call_in = xnet["call_in"]
        self.assertEqual(call_in["ani"], "3025550123")
        self.assertEqual(call_in["firmware"], revision.split("-")[0])
        # The clock chip: set to 14:30 before the keys, read back in the
        # call-in about a minute of emulated time later. The hour is one
        # ahead: the ROM adds a summer hour from the month ($C742, inferred).
        self.assertTrue(call_in["clock"].startswith("2026-10-06 15:3"), call_in["clock"])

    def software_300(self, revision):
        from protel_emulator.protel_7000_module import program_and_call_in_software_300
        _machine, report = program_and_call_in_software_300(self.image(revision), clock=CLOCK)
        self.assertFalse(report["module"]["modem_module"])
        self.assertEqual(report["stop_bit_errors"], 0)
        self.assertAlmostEqual(report["bits_per_second"], 300, delta=2)
        self.check_call_in(report, revision)

    def module_300(self, revision):
        from protel_emulator.protel_7000_module import program_and_call_in_300
        _machine, report = program_and_call_in_300(self.image(revision), clock=CLOCK)
        self.assertTrue(report["module"]["modem_module"])
        self.assertFalse(report["native_mode_selected"])
        writes = [(w["register"], w["value"]) for w in report["modem_register_writes"]]
        self.assertIn(("CR0", "33"), writes)       # Bell 103 originate, transmit on
        self.check_call_in(report, revision)

    def native_poll(self, revision):
        from protel_emulator.protel_7000_module import program_and_poll_native
        _machine, report = program_and_poll_native(self.image(revision), clock=CLOCK)
        self.assertGreaterEqual(len(report["answer_tone_writes"]), 3)      # $AC64's tones
        self.assertEqual(report["station"]["frames_rejected"], 0)
        self.assertGreaterEqual(report["phone_frames"], 4)
        self.assertEqual(report["xnet"]["type"], "!")
        self.assertEqual(report["xnet"]["call_in"]["ani"], "3025550123")

    def module_poll(self, revision):
        from protel_emulator.protel_7000_module import program_and_poll_300
        _machine, report = program_and_poll_300(self.image(revision), clock=CLOCK)
        writes = [(w["register"], w["value"]) for w in report["poll_modem_register_writes"]]
        # Answers as 212A with the answer tone, then follows the 300 caller.
        self.assertLess(writes.index(("TR", "A0")), writes.index(("CR0", "32")))
        self.assertEqual(report["xnet"]["call_in"]["ani"], "3025550123")

    def test_dd7018_356_module_poll(self):
        self.module_poll("DD7018-00-356")

    def test_dd7018_800_module_poll(self):
        self.module_poll("DD7018-00-800")

    def test_dd7019_231_module_poll(self):
        self.module_poll("DD7019-00-231")

    def test_dd7018_356_software_300(self):
        self.software_300("DD7018-00-356")

    def test_dd7018_800_software_300(self):
        self.software_300("DD7018-00-800")

    def test_dd7019_231_software_300(self):
        self.software_300("DD7019-00-231")

    def test_dd7018_356_module_300(self):
        self.module_300("DD7018-00-356")

    def test_dd7018_800_module_300(self):
        self.module_300("DD7018-00-800")

    def test_dd7019_231_module_300(self):
        self.module_300("DD7019-00-231")

    def test_dd7018_356_native_poll(self):
        self.native_poll("DD7018-00-356")

    def test_dd7018_800_native_poll(self):
        self.native_poll("DD7018-00-800")

    def test_dd7019_231_native_poll(self):
        self.native_poll("DD7019-00-231")


if __name__ == "__main__":
    unittest.main()
