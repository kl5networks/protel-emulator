"""CTR200 original-ROM bench: synthetic map tests plus optional real-ROM runs.

The synthetic tests always run and pin the decode this bench declares. The
real-ROM tests need KL5_CTR200_ROM_DIR pointing at the folder holding
protel-ctr200-cax203-2v00.bin and protel-ctr200-unknver-firmware.bin, and
are kept to seconds: they stop at the installer menu, not at a call.
"""

import json
import os
import unittest

try:
    import py65  # noqa: F401
    HAVE_PY65 = True
except ImportError:  # pragma: no cover
    HAVE_PY65 = False

if HAVE_PY65:
    from protel_emulator import protel_ctr200_bench as bench

ROM_DIR = os.environ.get("KL5_CTR200_ROM_DIR")


def _half(marker, code=b"", vectors=None):
    """A 32 KiB half: marker at $8000, code at $8002, vectors at the top."""
    data = bytearray(b"\xEA" * 0x8000)
    data[0] = marker
    data[2:2 + len(code)] = code
    for address, target in (vectors or {}).items():
        data[address - 0x8000] = target & 0xFF
        data[address - 0x8000 + 1] = target >> 8
    return bytes(data)


def _image(program_code=b"", extra=None, vectors=None):
    vec = {0xFFEE: 0x8002}
    vec.update(vectors or {})
    program = bytearray(_half(0x50, program_code, vec))
    for address, code in (extra or {}).items():
        program[address - 0x8000:address - 0x8000 + len(code)] = code
    return bench.CTR200Image._unchecked({
        "program": bytes(program),
        "voice-1": _half(0x11), "voice-2": _half(0x22), "voice-3": _half(0x33),
    })


def _machine(program_code=b"", sram_code=b"", **kw):
    m = bench.CTR200BenchMachine(_image(program_code, **kw))
    m.memory.sram[0x0200:0x0200 + len(sram_code)] = sram_code
    return m


JMP_0200 = bytes((0x4C, 0x00, 0x02))


@unittest.skipUnless(HAVE_PY65, "py65 not installed")
class ImageGateTest(unittest.TestCase):
    def test_refuses_anything_but_both_exact_images(self):
        blank = bytes(0x10000)
        with self.assertRaises(bench.ProtelCTR200BenchError):
            bench.CTR200Image(blank, blank)
        with self.assertRaises(bench.ProtelCTR200BenchError):
            bench.CTR200Image(b"", b"")

    def test_rom_test_sum_is_header_plus_body(self):
        half = bytearray(0x8000)
        half[0], half[1], half[5] = 0x10, 0x11, 0x01
        self.assertEqual(bench._sum16(bytes(half)), 0x1111)

    def test_machine_needs_an_image_object(self):
        with self.assertRaises(bench.ProtelCTR200BenchError):
            bench.CTR200BenchMachine(b"\x00" * 0x10000)


@unittest.skipUnless(HAVE_PY65, "py65 not installed")
class BankDecodeTest(unittest.TestCase):
    def test_port_d_bit_two_and_port_b_pick_the_half(self):
        # Runs from SRAM, as the firmware's own bank walker does at $02B4.
        code = bytearray()
        for pb, dest in ((0xC3, 0x10), (0xC1, 0x11), (0xC0, 0x12), (0xC2, 0x13)):
            code += bytes((0xA9, 0xFB, 0x85, 0xF3,      # LDA #$FB / STA $F3
                           0xA9, pb, 0x85, 0xF1,        # LDA #pb  / STA $F1
                           0xAD, 0x00, 0x80,            # LDA $8000
                           0x85, dest))                 # STA dest
        code += bytes((0xA9, 0xFF, 0x85, 0xF3,          # program half back
                       0xAD, 0x00, 0x80, 0x85, 0x14,
                       0x80, 0xFE))                     # BRA *
        m = _machine(JMP_0200, bytes(code))
        r = m.run_bounded(200)
        self.assertEqual([m.memory[a] for a in range(0x10, 0x15)],
                         [0x11, 0x22, 0x33, 0xFF, 0x50])
        self.assertEqual(r["banks"]["unresolved_reads"], 1)
        self.assertEqual(r["banks"]["reads"]["voice-1"], 1)
        self.assertFalse(r["capabilities"]["physical_board_decode_verified"])

    def test_pia_alternative_decode_is_counted_not_used(self):
        # PB says voice-1 while the PIA's PA7/PA6 (reset: DDR clear, so
        # high) also say voice-1: agreement. Then PA7 driven low: disagreement.
        code = bytes((0xA9, 0xFB, 0x85, 0xF3, 0xA9, 0xC3, 0x85, 0xF1,
                      0xAD, 0x00, 0x80,                      # agree
                      0xA9, 0xFF, 0x85, 0x80,                # DDRA = $FF
                      0xA9, 0x04, 0x85, 0x81,                # CRA: data
                      0xA9, 0x40, 0x85, 0x80,                # PA7 low
                      0xAD, 0x00, 0x80,                      # disagree
                      0x80, 0xFE))
        m = _machine(JMP_0200, code)
        r = m.run_bounded(100)
        self.assertEqual(r["banks"]["pa_decode_disagreements"], 1)

    def test_writes_above_8000_are_ignored(self):
        m = _machine(bytes((0xA9, 0x12, 0x8D, 0x00, 0x90, 0x80, 0xFE)))
        r = m.run_bounded(20)
        self.assertEqual(r["banks"]["ignored_rom_writes"], 1)
        self.assertEqual(m.memory[0x9000], 0xEA)


@unittest.skipUnless(HAVE_PY65, "py65 not installed")
class PeripheralTest(unittest.TestCase):
    def test_pia_init_sequence_lands_in_ddr_then_data(self):
        # The firmware's own $800C..$8026 order.
        code = bytes((0xA9, 0xF2, 0x85, 0x81, 0x85, 0x83,
                      0xA9, 0xFF, 0x85, 0x80, 0xA9, 0x1F, 0x85, 0x82,
                      0xA9, 0xFE, 0x85, 0x81, 0x85, 0x83,
                      0xA9, 0xED, 0x85, 0x80, 0xA9, 0xFF, 0x85, 0x82,
                      0x80, 0xFE))
        m = _machine(code)
        pia = m.run_bounded(40)["pia"]
        self.assertEqual((pia["ddra"], pia["ddrb"], pia["pa_out"]), (0xFF, 0x1F, 0xED))
        m.memory.pia.pb_in = 0x3F                       # PB7 and PB6 low
        self.assertEqual(m.memory[0x82] & 0xE0, 0x20)   # inputs, from the pins

    def test_internal_ram_alias(self):
        m = _machine()
        m.memory[0xC5] = 0x5A
        self.assertEqual(m.memory[0x1C5], 0x5A)
        m.memory[0x1F5] = 0x33                          # top 16: no zp alias
        self.assertEqual(m.memory[0x1F5], 0x33)
        self.assertEqual(m.memory.ctu.row_reload, 0)    # $F5 is the CTU's

    def test_keypad_row_follows_the_column_bit(self):
        m = _machine()
        pad = m.enable_keypad()
        pad.press("5")                                  # column 1, row 1
        m.memory[0xF1] = 0x82                           # column 1 high
        self.assertEqual(m.memory[0xF2] & 0x0F, 0x0D)
        m.memory[0xF1] = 0x81                           # another column
        self.assertEqual(m.memory[0xF2] & 0x0F, 0x0F)
        pad.release()
        m.memory[0xF1] = 0x82
        self.assertEqual(m.memory[0xF2] & 0x0F, 0x0F)
        with self.assertRaises(bench.ProtelCTR200BenchError):
            pad.press("A")

    def test_type_keys_validates_and_reports_no_keys(self):
        m = _machine(bytes((0x80, 0xFE)))
        with self.assertRaises(bench.ProtelCTR200BenchError):
            m.type_keys("12A")
        out = m.type_keys("7", max_wait=2000)
        self.assertEqual(out[0]["sampled"], False)
        self.assertNotIn("7", json.dumps(out))


@unittest.skipUnless(HAVE_PY65, "py65 not installed")
class TimingTest(unittest.TestCase):
    ISR = bytes((0xE6, 0x20, 0xA5, 0xF9, 0x40))         # INC $20 / LDA $F9 / RTI
    NMI = bytes((0xE6, 0x21, 0x40))                     # INC $21 / RTI

    def test_timer_counts_once_per_cycle_and_enters_through_fffc(self):
        code = bytes((0xA9, 0x63, 0x85, 0xF8, 0xA9, 0x00, 0x85, 0xF9,
                      0xA9, 0x60, 0x85, 0xF7, 0x58, 0x80, 0xFE))
        m = _machine(code, extra={0x9000: self.ISR}, vectors={0xFFFC: 0x9000})
        r = m.run_bounded(3000)
        self.assertGreater(r["interrupts"]["timer"], 0)
        self.assertEqual(m.memory[0x20], r["interrupts"]["timer"])
        # A 100-count reload at one count per CPU cycle.
        self.assertAlmostEqual(r["processor_cycles"] / r["timer_carries"], 100, delta=8)

    def test_voice_clock_runs_only_while_pb7_is_low(self):
        m = _machine(bytes((0x80, 0xFE)), extra={0x9100: self.NMI},
                     vectors={0xFFEC: 0x9100})
        m.connect_voice_clock(112)
        self.assertNotIn("nmi", m.run_bounded(1000)["interrupts"])
        m.memory[0xF1] = 0x40
        self.assertGreater(m.run_bounded(1000)["interrupts"]["nmi"], 0)
        with self.assertRaises(bench.ProtelCTR200BenchError):
            m.connect_voice_clock(5)

    def test_budget_is_bounded(self):
        m = _machine(bytes((0x80, 0xFE)))
        for bad in (0, -1, bench.MAX_STEPS + 1, 1.5):
            with self.assertRaises(bench.ProtelCTR200BenchError):
                m.run_bounded(bad)

    def test_report_holds_no_payloads(self):
        m = _machine(bytes((0x80, 0xFE)))
        text = json.dumps(m.run_bounded(10))
        self.assertLess(len(text), 8000)
        for word in ("sram\"", "raw", "halves"):
            self.assertNotIn(word, text)


@unittest.skipUnless(HAVE_PY65 and ROM_DIR, "set KL5_CTR200_ROM_DIR to run the original CTR200 images")
class RealRomTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = bench.load_images(ROM_DIR)

    def test_layout_is_one_program_and_three_voice_halves(self):
        sums = self.image.layout()["rom_test_sums"]
        self.assertEqual((sums["voice-1"], sums["voice-2"], sums["voice-3"]),
                         ("1111", "2222", "3333"))
        self.assertEqual(self.image.word("program", 0xFFEE), 0x8002)

    def test_cold_boot_reaches_the_unconfigured_install_wait(self):
        m = bench.CTR200BenchMachine(self.image)
        r = m.run_bounded(400000)
        self.assertEqual(r["stop_reason"], "instruction-budget")
        self.assertEqual(r["ctu"]["timer_reload"], 0x45E9)       # 20.0 ms
        self.assertEqual((r["pia"]["ddra"], r["pia"]["ddrb"]), (0xFF, 0x1F))
        self.assertGreater(r["landmarks"]["unconfigured_install_wait"], 0)
        self.assertGreater(r["key_scan_calls"], 0)
        self.assertGreater(r["interrupts"]["timer"], 0)
        # The install beep: PD0 square wave, two pitches an octave apart.
        periods = {int(k) for k in r["pd0_tone"]["half_period_cycles"]}
        self.assertTrue({374, 747} <= periods, periods)
        self.assertEqual(r["banks"]["reads"].keys(), {"program"})

    def test_install_code_runs_the_rom_test_and_opens_the_menu(self):
        m = bench.CTR200BenchMachine(self.image)
        m.connect_voice_clock(112)
        m.run_bounded(250000)
        typed = m.type_keys("1000011234")
        self.assertTrue(all(row["sampled"] for row in typed))
        m.breakpoints = {0xAE5E}
        r = m.run_bounded(3000000)
        self.assertEqual(r["stop_reason"], "breakpoint $AE5E")
        self.assertEqual(r["rom_test"]["results"], {"pass": 1})
        self.assertEqual({k: r["banks"]["reads"][k] for k in ("voice-1", "voice-2", "voice-3")},
                         {"voice-1": 32768, "voice-2": 32768, "voice-3": 32768})
        self.assertEqual(r["banks"]["pa_decode_disagreements"], 0)
        self.assertEqual(r["landmarks"]["install_entry"], 1)
        self.assertEqual(r["landmarks"]["external_modem_probe"], 1)
        self.assertNotIn("1000011234", json.dumps(r))


if __name__ == "__main__":
    unittest.main()
