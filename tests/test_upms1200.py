import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import (
    KNOWN_IMAGES, UPMS1200Bus, UPMS1200Error, UPMS1200Image,
    UPMS1200Machine, UPMSControlObserver, probe_control_writer,
)


def synthetic_rom():
    raw = bytearray(b"\xff" * 0x8000)
    # LDA #$80; STA PORT_B; JMP $E000 -- synthetic, not Protel code.
    raw[0x6000:0x6007] = bytes([0xA9, 0x80, 0x85, 0xF1, 0x4C, 0x00, 0xE0])
    raw[0x7FEE:0x7FF0] = bytes([0x00, 0xE0])
    return bytes(raw)


class ImageTests(unittest.TestCase):
    def test_size_checked(self):
        for size in (0, 8192, 32767, 32769, 262144):
            with self.subTest(size=size), self.assertRaises(UPMS1200Error):
                UPMS1200Image(bytes(size))

    def test_unknown_is_inspection_only(self):
        image = UPMS1200Image(synthetic_rom())
        self.assertEqual(image.report()["external_ctu_vectors"]["reset"], "E000")
        self.assertFalse(image.report()["known_image"])
        with self.assertRaises(UPMS1200Error):
            UPMS1200Machine(image.raw)
        with self.assertRaises(UPMS1200Error):
            probe_control_writer(image.raw)

    def test_report_contains_no_image(self):
        report = json.dumps(UPMS1200Image(synthetic_rom()).report())
        self.assertNotIn("raw", report)
        self.assertNotIn("A98085F1", report)
        self.assertIn('"analog_modem_implemented": false', report)


class BusTests(unittest.TestCase):
    def setUp(self):
        self.bus = UPMS1200Bus(UPMS1200Image(synthetic_rom()))

    def test_rom_is_read_only(self):
        before = self.bus[0xE000]
        self.bus[0xE000] = 0
        self.assertEqual(self.bus[0xE000], before)
        self.assertEqual(self.bus.rom_writes, 1)

    def test_external_ram_is_independent_not_rom_bootstrap(self):
        self.bus[0x0200] = 0x12
        self.bus[0x4200] = 0x34
        self.bus[0x6200] = 0x56
        self.assertEqual([self.bus[a] for a in (0x0200, 0x4200, 0x6200)], [18, 52, 86])
        fresh = UPMS1200Bus(self.bus.image)
        self.assertEqual(fresh[0x0200], 0)

    def test_ctu_ram_alias_and_register_priority(self):
        self.bus[0x01C0] = 0x42
        self.assertEqual(self.bus[0xC0], 0x42)
        self.bus[0x01F0] = 0x33
        self.assertEqual(self.bus[0xF0], 0xFF)
        self.bus[0xF0] = 0xAB
        self.assertEqual(self.bus[0x01F0], 0x33)

    def test_external_low_input_preserves_output_latch(self):
        self.bus.ctu.drive_port(0xF2, 0, 0x40)
        self.assertEqual(self.bus[0xF2], 0xBF)
        self.assertEqual(self.bus.ctu.port_latch[0xF2], 0xFF)


def emit_write(observer, value, address):
    old = 0xFF
    for bit in range(8):
        high = 0xFF if value & (1 << bit) else 0x7F
        observer.write(old, high)
        observer.write(high, high & ~0x10)
        old = high & ~0x10
    high = 0xF8 | address
    observer.write(old, high)
    observer.write(high, high & ~0x40)
    observer.write(high & ~0x40, high, 0xEBC9)


class ControlTests(unittest.TestCase):
    def test_passive_read_samples_lsb_first_and_keeps_start_address(self):
        observer = UPMSControlObserver()
        observer.read(0x80)  # unsolicited read ignored
        observer.write(0xFF, 0xCA)
        for bit in range(8):
            observer.read(0xDA if 0xA5 & 1 << bit else 0x5A)
        observer.write(0xDA, 0xFF, 0xE010, 123)
        self.assertEqual(observer.read_total, 1)
        self.assertEqual(observer.reads[-1]["address"], 2)
        self.assertEqual(observer.reads[-1]["value"], 0xA5)
        self.assertEqual(observer.reads[-1]["cpu_cycle"], 123)

    def test_incomplete_and_overlong_reads_do_not_decode(self):
        for count in (0, 7, 9, 16):
            observer = UPMSControlObserver()
            observer.write(0xFF, 0xCA)
            for _ in range(count):
                observer.read(0xDA)
            observer.write(0xDA, 0xFF)
            self.assertEqual(observer.read_total, 0)
            self.assertEqual(observer.incomplete_reads, 1)

    def test_all_bytes_addresses_and_lsb_order(self):
        observer = UPMSControlObserver()
        for address in range(8):
            for value in range(256):
                emit_write(observer, value, address)
                write = observer.transactions[-1]
                self.assertEqual((write["address"], write["value"]), (address, value))
        self.assertEqual(observer.total, 2048)
        self.assertEqual(len(observer.transactions), 128)

    def test_short_clock_train_never_commits(self):
        observer = UPMSControlObserver()
        observer.write(0xFF, 0xEF)
        observer.write(0xEF, 0xA8)
        observer.write(0xA8, 0xE8)
        self.assertEqual(observer.total, 0)
        self.assertEqual(observer.incomplete, 1)

    def test_read_clocks_never_commit_a_write(self):
        observer = UPMSControlObserver()
        observer.write(0xFF, 0xDF)
        for _ in range(8):
            observer.write(0xDF, 0xCF)
            observer.write(0xCF, 0xDF)
        observer.write(0x9F, 0xDF)
        self.assertEqual(observer.total, 0)
        self.assertEqual(observer.read_strobes, 1)


class MachineTests(unittest.TestCase):
    def setUp(self):
        raw = synthetic_rom()
        self.identity = UPMS1200Image(raw).sha256
        self.known = patch.dict(KNOWN_IMAGES, {self.identity: "synthetic-test"})
        self.known.start()
        self.addCleanup(self.known.stop)
        self.machine = UPMS1200Machine(raw)

    def test_reset_uses_ctu_slot_and_run_is_bounded(self):
        self.assertEqual(self.machine.reset_pc, 0xE000)
        self.assertEqual(self.machine.run(12), "instruction-budget")
        self.assertEqual(self.machine.instructions, 12)
        self.assertEqual(self.machine.bus.ctu.port_latch[0xF1], 0x80)

    def test_invalid_budgets_rejected(self):
        for steps in (0, -1, 1_000_001, 1.5, True):
            with self.subTest(steps=steps), self.assertRaises(UPMS1200Error):
                self.machine.run(steps)

    def test_unmodeled_low_execution_stops(self):
        self.machine.cpu.pc = 0x200
        self.assertEqual(self.machine.run(10), "unmodeled-low-memory-execution")
        self.assertEqual(self.machine.instructions, 0)

    def test_blank_execution_stops(self):
        self.machine.cpu.pc = 0x8000
        self.assertEqual(self.machine.run(10), "brk-blank-or-wait")

    def test_helper_sweep_inputs_validated_before_work(self):
        for values, addresses in (([], [0]), ([256], [0]), ([True], [0]),
                                  ([0], []), ([0], [8]), ([0], [False]),
                                  (range(256), list(range(8)) * 2)):
            with self.subTest(values=values, addresses=addresses), self.assertRaises(UPMS1200Error):
                probe_control_writer(self.machine.image.raw, values, addresses)


class CLITests(unittest.TestCase):
    def test_cli_timing_matrix_refuses_unknown_image_and_invalid_options(self):
        script = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private-test.bin"
            path.write_bytes(synthetic_rom())
            for args in (("--timing-matrix",), ("--timed",),
                         ("--rxc-half-period", "400")):
                run = subprocess.run([sys.executable, str(script), "--rom", str(path), *args],
                                     capture_output=True, text=True)
                self.assertNotEqual(run.returncode, 0)
                self.assertNotIn(tmp, run.stderr)

    def test_inspection_no_py65_execution_or_private_path_output(self):
        script = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "private-input.bin"
            image.write_bytes(synthetic_rom())
            run = subprocess.run([sys.executable, str(script), "--rom", str(image)],
                                 capture_output=True, text=True, check=True)
            report = json.loads(run.stdout)
            self.assertFalse(report["images"][0]["inspection"]["known_image"])
            self.assertNotIn(tmp, run.stdout)
            rejected = subprocess.run([sys.executable, str(script), "--rom", str(image), "--boot"],
                                      capture_output=True, text=True)
            self.assertEqual(rejected.returncode, 1)
            self.assertNotIn(tmp, rejected.stderr)


@unittest.skipUnless(os.environ.get("KL5_UPMS1200_ROM_DIR"), "private UPMS ROM directory not supplied")
class SuppliedROMTests(unittest.TestCase):
    def test_timed_real_reset_enters_timer_and_control_read_loop(self):
        for revision, raw in self.images().items():
            with self.subTest(revision=revision):
                m = UPMS1200Machine(raw, timed=True)
                m.run(100_000)
                self.assertEqual(m.stop_reason, "instruction-budget")
                self.assertGreater(m.clock.delivered["timer"], 300)
                self.assertEqual(m.clock.delivered["row_receive"], 0)
                self.assertEqual(m.clock.cycles, m.cpu.processorCycles)
                self.assertEqual(m.bus.ctu.timer_reload, 357)
                self.assertEqual(m.bus.ctu.communication_mode, "idle")
                self.assertGreater(m.bus.control.read_total, 0)
                self.assertEqual(set((r["address"], r["value"]) for r in m.bus.control.reads), {(2, 255)})
                self.assertEqual(m.bus[0x7AE6] | m.bus[0x7AE7] << 8, 0xEBA6)
                self.assertEqual(m.bus.rom_writes, 0)

    def images(self):
        found = {}
        for path in Path(os.environ["KL5_UPMS1200_ROM_DIR"]).glob("*"):
            if path.is_file() and path.stat().st_size == 32768:
                raw = path.read_bytes()
                image = UPMS1200Image(raw)
                if image.revision:
                    found[image.revision] = raw
        self.assertEqual(set(found), {"3.7", "4.1"}, "supply both exact reference revisions")
        return found

    def test_actual_reset_initializes_ram_dispatch_and_control_writes(self):
        for revision, raw in self.images().items():
            with self.subTest(revision=revision):
                machine = UPMS1200Machine(raw)
                machine.run(100_000)
                self.assertEqual(machine.reset_pc, {"3.7": 0xF0F9, "4.1": 0xF0E3}[revision])
                self.assertEqual(machine.stop_reason, "instruction-budget")
                # ROM populates its RAM dispatch for the actual control writer.
                self.assertEqual(machine.bus[0x7AE6] | machine.bus[0x7AE7] << 8, 0xEBA6)
                self.assertEqual(machine.bus.control.total, 2)
                self.assertEqual([(w["address"], w["value"]) for w in machine.bus.control.transactions],
                                 [(1, 4), (1, 4)])
                self.assertEqual(machine.bus.rom_writes, 0)

    def test_every_hooked_firmware_site_has_identical_code_in_both_revisions(self):
        # The observers hook one PC per site for both revisions, while the
        # images differ at 3325 bytes. That is sound only while the code at
        # each hooked PC is the same; a new revision must fail here, not
        # silently record nothing at a shifted address.
        import re
        hub = Path(__file__).resolve().parents[1] / "protel_emulator"
        sites = set()
        for module in sorted(hub.glob("upms1200*.py")):
            for group in re.findall(r"pc (?:==|in) \(?((?:0x[0-9A-F]{4}(?:, )?)+)", module.read_text()):
                sites.update(int(a, 16) for a in re.findall(r"0x([0-9A-F]{4})", group))
        sites = sorted(a for a in sites if a >= 0xE000)
        self.assertGreaterEqual(len(sites), 25)
        images = self.images()
        for site in sites:
            offset = site - 0x8000
            with self.subTest(site="%04X" % site):
                self.assertEqual(images["3.7"][offset - 2:offset + 3],
                                 images["4.1"][offset - 2:offset + 3])

    def test_actual_rom_all_byte_control_writer(self):
        for revision, raw in self.images().items():
            with self.subTest(revision=revision):
                self.assertEqual(probe_control_writer(raw)["cases_passed"], 2048)


if __name__ == "__main__":
    unittest.main()
