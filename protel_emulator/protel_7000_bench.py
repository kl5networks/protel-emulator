"""Bounded original-ROM 7000 bench; no automatic DD8822 board substitution.

The common CTU execution core is reused. Key sequences and retained SRAM use
explicit experiments; physical board wiring, modem-chip and line inputs remain
unverified. Reports contain counters, digests and addresses, never ROM/SRAM
dumps, entered key sequences or manufactured protocol responses.
"""

from collections import Counter, deque
import hashlib

from .protel_external_clock import DD8822ExternalClock
from .protel_external_irq import DD8822ExternalIRQ
from .protel_gpio import G65SC151GPIO
from .protel_hw import DD8822Bus, REG_PORT_B, REG_CONTROL, CTRL_PHI2_LOW_POWER
from .protel_machine import DD8822FirmwareMachine, DD8822MachineError
from .upms1200 import UPMSControlObserver


KNOWN_7000 = {
    "bdbd25fbc3dd0f4d4489df0457bcbc7b8d69187afa39898fc644cc617b179dc8":
        ("DD7018-00-356", 0x8002),
    "e2ce6cf266d7aaebf7455660252cec65133f709ee74dd127139cf05174815805":
        ("DD7018-00-800", 0x8002),
    "5e8fdd9c9b4743528feebe10a31fa06aca93c01987efa1a5cf37f0bb11b75cee":
        ("DD7019-00-231", 0xFEDD),
}
MAX_STEPS = 2_000_000
HISTORY = 64
CONFIGURATION_START = 0x1000
CONFIGURATION_END = 0x2D00
CONFIGURATION_SEED = 0xAAAA
CONFIGURATION_CHECK_RETURNS = {"DD7018-00-356": 0x8513,
                               "DD7018-00-800": 0x857F,
                               "DD7019-00-231": 0x84B6}
CONFIGURATION_BOOT_BRANCHES = {"DD7018-00-356": (0x851A, 0x851F),
                                "DD7018-00-800": (0x8586, 0x858B),
                                "DD7019-00-231": (0x84BD, 0x84C2)}
REPORTING_CHECK_RETURNS = {"DD7018-00-356": 0xCE14,
                           "DD7018-00-800": 0xD3BE,
                           "DD7019-00-231": 0xD659}
KEY_READ_RETURNS = {"DD7018-00-356": 0xCF1E,
                    "DD7018-00-800": 0xD4C8,
                    "DD7019-00-231": 0xD778}
KEY_WAIT_PCS = {"DD7018-00-356": (0xCF0A, 0xCF25, 0xCF56),
                "DD7018-00-800": (0xD4B4, 0xD4CF, 0xD500),
                "DD7019-00-231": (0xD764, 0xD77F, 0xD7B0)}
ANI_START = 0x105A
MANAGER_START = 0x1060
REPORTING_CHECKSUM = 0x1066

# The executed F03A tables use ten as zero. Their flag bits and the
# distinct star/hash table values are handled by the ROM itself.
KEY_SCAN_CODES = {"1": 0, "4": 1, "7": 2, "*": 3,
                  "2": 4, "5": 5, "8": 6, "0": 7,
                  "3": 8, "6": 9, "9": 10, "#": 11}


class Protel7000BenchError(ValueError):
    pass


def _expected_number(number):
    """Observation only: padded ten-digit wire form, with A for zero."""
    if number is None:
        return None
    if (not isinstance(number, str) or len(number) != 10
            or any(c not in "0123456789" for c in number)):
        raise Protel7000BenchError("expected numbers must contain exactly ten ASCII digits")
    nibbles = [0] + [int(c) if c != "0" else 10 for c in number] + [0]
    return bytes((nibbles[i] << 4) | nibbles[i + 1] for i in range(0, 12, 2))


class Protel7000Bus(DD8822Bus):
    """Common CTU map with a separately declared 7000 bank hypothesis.

    $22/$45 writes execute in all three images. $x6 is provisional SRAM,
    $x0 program ROM and $x8 prompt ROM. Other selectors, including optional
    module $05, read $FF and discard writes with complete visible counts.
    No low SRAM is seeded, no fitted 73K chip is installed, and bank decode
    is not advertised as physically verified.
    """

    def __init__(self, image, trace):
        super().__init__(image, trace)
        self.ctu = G65SC151GPIO(trace)
        self.sram = bytearray(0x20000)
        self.external_inputs = {}
        self.bank_reads = Counter()
        self.bank_writes = Counter()
        self.unresolved_reads = Counter()
        self.unresolved_writes = Counter()
        self.ignored_rom_writes = 0
        self.fixed_rom_writes = 0
        self.status_reads = Counter()
        self.port_reads = Counter()
        self.control = UPMSControlObserver()
        self.machine = None
        self.configuration_writes = 0
        self.configuration_write_digest = hashlib.sha256()
        self.configuration_write_history = deque(maxlen=HISTORY)

    def _decode(self, address):
        selector = self.low_ram[0x22]
        family, bank = selector & 15, selector >> 4
        offset = bank * 0x8000 + address
        if family == 6 and bank < 4:
            return selector, "sram", offset
        if family == 0 and bank < 8:
            return selector, "eprom", offset
        if family == 8 and bank < 4:
            return selector, "eprom", 0x20000 + offset
        return selector, "unresolved", None

    def __getitem__(self, key):
        if isinstance(key, slice):
            return super().__getitem__(key)
        address = int(key) & 0xFFFF
        if 0x0200 <= address < 0x8000:
            selector, device, offset = self._decode(address)
            self.bank_reads[selector] += 1
            if device == "sram":
                return self.sram[offset]
            if device == "eprom":
                return self.image.raw[offset]
            self.unresolved_reads[selector] += 1
            return 0xFF
        value = super().__getitem__(address)
        if address == 0x10 or 0x20 <= address <= 0x2F:
            self.status_reads[address] += 1
        external = self.external_inputs.get(address)
        if external:
            value = (value & ~external["mask"]) | (external["value"] & external["mask"])
        if address == REG_PORT_B:
            self.control.read(value)
        if 0xF0 <= address <= 0xF3:
            self.port_reads[address] += 1
        return value

    def __setitem__(self, key, value):
        address, value = int(key) & 0xFFFF, int(value) & 0xFF
        if 0x0200 <= address < 0x8000:
            selector, device, offset = self._decode(address)
            self.bank_writes[selector] += 1
            if device == "sram":
                self.sram[offset] = value
                if CONFIGURATION_START <= offset < CONFIGURATION_END:
                    self.configuration_writes += 1
                    self.configuration_write_digest.update(offset.to_bytes(2, "little") + bytes((value,)))
                    self.configuration_write_history.append({"address": "%04X" % offset,
                        "pc": "%04X" % self.machine._step_pc if self.machine and self.machine._step_pc is not None else None})
            elif device == "eprom":
                self.ignored_rom_writes += 1
            else:
                self.unresolved_writes[selector] += 1
            return
        if address >= 0x8000:
            self.fixed_rom_writes += 1
        old = self.ctu.port_latch.get(address)
        super().__setitem__(address, value)
        if address == REG_PORT_B:
            machine = self.machine
            self.control.write(old, value,
                               machine._step_pc if machine else None,
                               int(machine.cpu.processorCycles) if machine else None)

    def drive_status_input(self, address, value, mask, evidence):
        if (type(address) is not int or not (address == 0x10 or 0x20 <= address <= 0x2F)
                or type(mask) is not int or not 1 <= mask <= 255
                or type(value) is not int or not 0 <= value <= 255
                or not isinstance(evidence, str) or not evidence.strip()):
            raise Protel7000BenchError("status experiment needs $10 or $20..$2F, byte value/mask and evidence")
        old = self.external_inputs.get(address, {"value": 0, "mask": 0})
        self.external_inputs[address] = {
            "value": (old["value"] & ~mask) | (value & mask),
            "mask": old["mask"] | mask, "evidence": evidence[:300],
        }

    def reporting_number_status(self, *, expected_ani=None, expected_manager=None):
        """Compare declared numbers without exporting digits or changing SRAM.

        The original reporting check adds twelve bytes from $105A to $1065
        to $55, then compares the low byte with $1066. Ten-digit shape and
        exact matches are separate from that check and full service acceptance.
        Other supported manager-number lengths are not inferred here.
        """
        expectations = (_expected_number(expected_ani), _expected_number(expected_manager))
        fields = {}
        for name, start, expected in zip(("ani", "manager"), (ANI_START, MANAGER_START), expectations):
            value = self.sram[start:start + 6]
            nibbles = [n for byte in value for n in (byte >> 4, byte & 15)]
            fields[name] = {"start": "%04X" % start, "length_bytes": 6,
                           "ten_digit_format": nibbles[0] == nibbles[-1] == 0
                               and all(1 <= n <= 10 for n in nibbles[1:-1]),
                           "matches_expected": bytes(value) == expected if expected is not None else None}
        return {"status": "read-only bank-zero field checks; complete service acceptance unverified",
                "bank": 0, **fields, "checksum_address": "%04X" % REPORTING_CHECKSUM,
                "checksum_valid": self.sram[REPORTING_CHECKSUM] ==
                    ((0x55 + sum(self.sram[ANI_START:REPORTING_CHECKSUM])) & 255)}

    def configuration_status(self, *, expected_ani=None, expected_manager=None):
        """Read the bank-zero window checked by each original FCxx routine.

        A starts at AA, X at AA; ADC carries increment X over $1002..$2CFF.
        The resulting little-endian word is compared with $1000/$1001.
        This reports that check only, not a complete installed configuration.
        """
        window = self.sram[CONFIGURATION_START:CONFIGURATION_END]
        return {"status": "original-ROM checksum contract; bank decode provisional",
                "start": "1000", "end_exclusive": "2D00", "bank": 0,
                "checksum_valid": int.from_bytes(window[:2], "little") ==
                    ((CONFIGURATION_SEED + sum(window[2:])) & 0xFFFF),
                "sha256": hashlib.sha256(window).hexdigest(),
                "writes_since_reset": self.configuration_writes,
                "write_sha256": self.configuration_write_digest.hexdigest(),
                "recent_write_sites": list(self.configuration_write_history),
                "write_sites_omitted": self.configuration_writes - len(self.configuration_write_history),
                "options": {"fsk_1200": {"address": "20C2", "mask": 0x20,
                    "enabled": bool(self.sram[0x20C2] & 0x20),
                    "status": "stored option 186; actual negotiated mode unverified"}},
                "reporting_numbers": self.reporting_number_status(
                    expected_ani=expected_ani, expected_manager=expected_manager)}


class _7000SerialClock(DD8822ExternalClock):
    EVIDENCE = "7000 explicit clock fixture; executed $24/$23 NMI mask dispatch"


class _7000VoiceClock(_7000SerialClock):
    MASK = 0x80


class Protel7000RawKeypad:
    """7000 executed F03A contract: active-low $24.0, five bits at $29.

    Raw codes remain explicit; the DD8822 $28 MT8870 mapping is not used.
    """

    def __init__(self, bus):
        if (bus.external_inputs.get(0x24, {}).get("mask", 0) & 1
                or bus.external_inputs.get(0x29, {}).get("mask", 0) & 31):
            raise Protel7000BenchError("7000 keypad input is already owned")
        self.bus = bus
        self.held = None
        self.presses = 0
        bus.drive_status_input(0x29, 0, 31, "7000 raw keypad experiment")
        bus.drive_status_input(0x24, 1, 1, "7000 raw keypad strobe experiment")

    def press(self, code):
        if type(code) is not int or not 0 <= code <= 31 or self.held is not None:
            raise Protel7000BenchError("release the key first and supply a raw code from 0..31")
        self.bus.drive_status_input(0x29, code, 31, "7000 raw keypad experiment")
        self.bus.drive_status_input(0x24, 0, 1, "7000 raw keypad strobe experiment")
        self.held = code
        self.presses += 1

    def code_for(self, key):
        """The raw scan code the ROM's table maps to `key`."""
        if not isinstance(key, str) or key not in KEY_SCAN_CODES:
            raise Protel7000BenchError("7000 key must be one digit, star or hash")
        return KEY_SCAN_CODES[key]

    def press_key(self, key):
        """Supply one standard key through the executed raw scan table."""
        if not isinstance(key, str) or key not in KEY_SCAN_CODES:
            raise Protel7000BenchError("7000 key must be one digit, star or hash")
        self.press(KEY_SCAN_CODES[key])

    def release(self):
        self.bus.drive_status_input(0x24, 1, 1, "7000 raw keypad strobe experiment")
        self.held = None

    def report(self):
        return {"status": "executed firmware input contract; physical wiring unverified",
                "code_address": "0029", "code_bits": 5, "strobe": "$24.0 active low",
                "presses": self.presses, "held_code": self.held,
                "actual_code_reads": self.bus.status_reads[0x29]}

    def snapshot(self):
        # The lab's key pulse (protel_bench_page) reports the keypad by this
        # name, as the DD8822Keypad's.
        return self.report()


class Protel7000BenchMachine(DD8822FirmwareMachine):
    """Separate exact-image gate, reset bus and passive evidence report.

    Inherits the latest emulator's common CPU/timer core, using research
    execution only. The production DD8822 supports() gate remains unchanged.
    """

    # The memory map. A downloaded-firmware board (protel_downloaded_board)
    # keeps this machine's CTU, clocks and keypad and swaps the decode.
    bus_class = Protel7000Bus
    # Where the ROM keeps the last scan code until it sees the key released.
    key_latch = 0x75

    @staticmethod
    def supports(raw):
        return len(raw) == 0x40000 and hashlib.sha256(raw).hexdigest() in KNOWN_7000

    def __init__(self, raw):
        if not self.supports(raw):
            raise Protel7000BenchError("7000 bench requires one of the three exact supplied images")
        try:
            super().__init__(raw, profile="research")
        except DD8822MachineError as exc:
            raise Protel7000BenchError(str(exc)) from exc
        self.revision, expected = KNOWN_7000[self.image.sha256]
        if self.image.vector("reset") != expected:
            raise Protel7000BenchError("7000 reset dispatch does not match the image identity")

    def reset(self, *, retain_sram=False):
        if type(retain_sram) is not bool:
            raise Protel7000BenchError("retain_sram must be a boolean")
        old_sram = self.memory.sram if retain_sram and self.memory is not None else None
        if retain_sram and old_sram is None:
            raise Protel7000BenchError("no existing 7000 SRAM to retain")
        self.trace.clear()
        self.memory = self.bus_class(self.image, self.trace)
        self._step_pc = None
        if old_sram is not None:
            self.memory.sram = old_sram
        self.retained_reset_count = getattr(self, "retained_reset_count", 0) + 1 if retain_sram else 0
        self.retained_sram_sha256 = hashlib.sha256(old_sram).hexdigest() if old_sram is not None else None
        from py65.devices.mpu65c02 import MPU
        self.cpu = MPU(memory=self.memory, pc=self.image.vector("reset"))
        self.memory.machine = self
        self.instructions = 0
        self.running = False
        self.stop_reason = "not-run"
        self.io_touched.clear()
        self.timer_interrupt_latched = False
        self.timer_overflows = self.interrupts_delivered = 0
        self.timer_cycle_remainder = 0
        self.row_interrupt_pending = False
        self.row_overflows = self.row_interrupts_delivered = 0
        self.row_cycle_remainder = 0
        self.external_nmi_return_sp = None
        self.serial_clock = self.voice_clock = None
        self.keypad = self.external_irq = None
        self.pc_counts = Counter()
        self.pc_counts_omitted = 0
        self.pc_digest = hashlib.sha256()
        self.recent_pcs = deque(maxlen=HISTORY)
        self.mode_writes = deque(maxlen=HISTORY)
        self.mode_write_count = 0
        self.native_mode_request_count = 0
        self.configuration_checks = Counter()
        self.reporting_checks = Counter()
        self.key_returns = Counter()
        self._last_cycle = 0

    def enable_clocks(self, period_cycles):
        if self.serial_clock is not None:
            raise Protel7000BenchError("7000 clocks are already connected")
        if self.memory.external_inputs.get(0x24, {}).get("mask", 0) & 0xA0:
            raise Protel7000BenchError("7000 clock status input is already owned")
        self.serial_clock = _7000SerialClock(self, period_cycles)
        self.voice_clock = _7000VoiceClock(self, period_cycles)

    def _dispatch_external_nmi(self):
        c = self.cpu
        self.external_nmi_return_sp = c.sp
        c.stPushWord(c.pc)
        c.stPush((c.p & ~c.BREAK) | c.UNUSED)
        c.p = (c.p | c.INTERRUPT) & ~c.DECIMAL
        c.pc = self.image.vector("nmi")
        c.processorCycles += 7
        self._advance_timer(7)
        self._advance_row_receive(7)

    def _service_interrupts(self):
        for clock in (self.voice_clock, self.serial_clock):
            if clock is not None and clock.service(self):
                return True
        if super()._service_interrupts():
            return True
        return self.external_irq.service(self) if self.external_irq else False

    def enable_raw_keypad(self):
        if self.keypad is not None:
            raise Protel7000BenchError("7000 keypad is already connected")
        self.keypad = Protel7000RawKeypad(self.memory)
        self.external_irq = DD8822ExternalIRQ()
        return self.keypad

    def _process_ctu_events(self, events):
        pc = self._step_pc
        if pc == CONFIGURATION_CHECK_RETURNS.get(self.revision):
            # The actual RTS preserves the Z flag from CMP/CPX, including
            # the short path after a failed low-byte comparison.
            self.configuration_checks["callable_accepted" if self.cpu.p & self.cpu.ZERO else "callable_rejected"] += 1
        boot_low, boot_high = CONFIGURATION_BOOT_BRANCHES.get(self.revision, (None, None))
        if pc == boot_high or (pc == boot_low and not self.cpu.p & self.cpu.ZERO):
            # Count once per boot check: failed CMP, or the final CPX branch.
            self.configuration_checks["boot_accepted" if self.cpu.p & self.cpu.ZERO else "boot_rejected"] += 1
        if pc == REPORTING_CHECK_RETURNS.get(self.revision):
            self.reporting_checks["matching" if self.cpu.p & self.cpu.ZERO else "mismatching"] += 1
        if pc == KEY_READ_RETURNS.get(self.revision):
            # Timed readers share this RTS; a timeout keeps V set. A
            # completed CF03-family read clears V before returning the key.
            self.key_returns["timed_out" if self.cpu.p & self.cpu.OVERFLOW else "completed"] += 1
        self.pc_digest.update(pc.to_bytes(2, "little"))
        self.recent_pcs.append(pc)
        if pc in self.pc_counts or len(self.pc_counts) < 4096:
            self.pc_counts[pc] += 1
        else:
            self.pc_counts_omitted += 1
        for event in events:
            if event.get("kind") == "ctu-write" and event.get("address") == REG_CONTROL:
                value = event["value"]
                self.mode_write_count += 1
                self.native_mode_request_count += int((value & 7) in (5, 6))
                self.mode_writes.append({"pc": "%04X" % pc, "value": value,
                                         "cpu_cycle": int(self.cpu.processorCycles)})
        super()._process_ctu_events(events)
        if int(self.cpu.processorCycles) == self._last_cycle:
            self.stop_reason = "unimplemented-opcode"
        if self.memory.ctu.control & CTRL_PHI2_LOW_POWER:
            self.stop_reason = "unimplemented-low-power-clock"
        self._last_cycle = int(self.cpu.processorCycles)

    def run_bounded(self, steps):
        if type(steps) is not int or not 1 <= steps <= MAX_STEPS:
            raise Protel7000BenchError("7000 steps must be 1..2000000")
        if self.stop_reason in ("unimplemented-opcode", "unimplemented-low-power-clock"):
            raise Protel7000BenchError("reset the bench before resuming an unsupported execution state")
        remaining = steps
        while remaining:
            before = self.instructions
            reason = self.step(min(remaining, 100000))
            remaining -= self.instructions - before
            if reason != "step limit":
                self.stop_reason = reason
                break
        else:
            self.stop_reason = "instruction-budget"
        return self.report()

    def key_poll_sites(self):
        """The ROM's blocking key polls, the one that accepts star and hash
        first (the others filter BIT #$B0)."""
        return KEY_WAIT_PCS.get(self.revision)

    def wait_for_key_input(self, steps, *, key=None):
        """Execute until an original blocking/timed key poll or a finite budget.

        Uses ordinary debugger breakpoints, restoring the caller's set even
        on failure. It advances no PC, skips no delay and completes no audio.
        Readiness means the input routine can poll, not service acceptance.
        """
        if type(steps) is not int or not 1 <= steps <= MAX_STEPS:
            raise Protel7000BenchError("7000 wait steps must be 1..2000000")
        if key is not None and (not isinstance(key, str) or key not in KEY_SCAN_CODES):
            raise Protel7000BenchError("7000 wait key must be one digit, star or hash")
        targets = self.key_poll_sites()
        if not targets:
            raise Protel7000BenchError("no original key-poll sites for this image")
        if key in ("*", "#"):
            # The other two readers filter BIT #$B0 and discard star/hash.
            targets = targets[:1]
        original = set(self.breakpoints)
        before = self.instructions
        try:
            while self.instructions - before < steps:
                self.breakpoints.update(targets)
                result = self.run_bounded(steps - (self.instructions - before))
                if self.cpu.pc not in targets or self.memory[self.key_latch] == 0:
                    break
                if self.cpu.pc in original or self.instructions - before == steps:
                    break
                # The last key is still latched. Execute the real poll with
                # the external key released, so the ROM can observe release.
                self.breakpoints.clear()
                self.breakpoints.update(original)
                reason = self.step(1)
                self.stop_reason = "instruction-budget" if reason == "step limit" else reason
                result = self.report()
                if reason != "step limit":
                    break
        finally:
            self.breakpoints.clear()
            self.breakpoints.update(original)
        normal_stop = self.stop_reason == "instruction-budget" or self.stop_reason.startswith("breakpoint $")
        result["key_input_wait"] = {"ready": normal_stop and self.cpu.pc in targets and self.memory[self.key_latch] == 0,
            "instructions_run": self.instructions - before, "instruction_budget": steps,
            "release_observed": self.memory[self.key_latch] == 0,
            "status": "original key poll and released-key latch; command acceptance unverified"}
        return result

    def _external_inputs_report(self):
        # Release leaves the last scan code on $29, so exporting its value
        # would print the final digit typed (an ANI or manager number's last
        # digit) despite the promise that key sequences never leave the bench.
        out = {}
        for address, row in self.memory.external_inputs.items():
            row = dict(row)
            if address == 0x29 and self.keypad is not None:
                row["value"] = None
                row["value_redacted"] = "keypad scan code"
            out["%04X" % address] = row
        return out

    def report(self, *, expected_ani=None, expected_manager=None):
        bus = self.memory
        def counts(counter):
            return {"%02X" % key: value for key, value in sorted(counter.items())}
        return {
            "schema": 1, "revision": self.revision, "rom_sha256": self.image.sha256,
            "scope": "original 7000 reset/peripheral bench; full modem connection unverified",
            "reset_vector": "FFEE", "reset_target": "%04X" % self.image.vector("reset"),
            "pc": "%04X" % self.cpu.pc, "instructions": self.instructions,
            "processor_cycles": int(self.cpu.processorCycles), "stop_reason": self.stop_reason,
            "execution_pc_sha256": self.pc_digest.hexdigest(),
            "recent_pcs": ["%04X" % pc for pc in self.recent_pcs],
            "hotspots": [{"pc": "%04X" % pc, "count": count}
                         for pc, count in self.pc_counts.most_common(16)],
            "hotspot_steps_omitted": self.pc_counts_omitted,
            "banks": {"status": "7000 experimental decode; no SRAM seed",
                      "reads": counts(bus.bank_reads), "writes": counts(bus.bank_writes),
                      "unresolved_reads": counts(bus.unresolved_reads),
                      "unresolved_writes": counts(bus.unresolved_writes),
                      "ignored_rom_writes": bus.ignored_rom_writes + bus.fixed_rom_writes},
            "configuration": bus.configuration_status(expected_ani=expected_ani,
                                                         expected_manager=expected_manager),
            "native_reporting_checks": {
                "return_pc": "%04X" % REPORTING_CHECK_RETURNS[self.revision]
                    if self.revision in REPORTING_CHECK_RETURNS else None,
                "matching": self.reporting_checks["matching"],
                "mismatching": self.reporting_checks["mismatching"],
                "status": "passive original CMP result; also runs during checksum replacement"},
            "native_configuration_checks": {
                "return_pc": "%04X" % CONFIGURATION_CHECK_RETURNS[self.revision]
                    if self.revision in CONFIGURATION_CHECK_RETURNS else None,
                "accepted": self.configuration_checks["callable_accepted"] + self.configuration_checks["boot_accepted"],
                "rejected": self.configuration_checks["callable_rejected"] + self.configuration_checks["boot_rejected"],
                "by_path": dict(self.configuration_checks),
                "boot_branch_pcs": ["%04X" % pc for pc in CONFIGURATION_BOOT_BRANCHES.get(self.revision, ())],
                "status": "passive original CMP/CPX result; physical decode unverified"},
            "retained_reset": {"count": self.retained_reset_count,
                               "sram_sha256_at_reset": self.retained_sram_sha256,
                               "scope": "SRAM only; CPU, clocks and external input adapters reset"},
            "status_read_counts": counts(bus.status_reads), "port_read_counts": counts(bus.port_reads),
            "ctu_control": bus.ctu.control, "ctu_mode": bus.ctu.communication_mode,
            "ctu_mode_writes": list(self.mode_writes), "ctu_mode_write_count": self.mode_write_count,
            "ctu_mode_writes_omitted": self.mode_write_count - len(self.mode_writes),
            "native_mode_request_count": self.native_mode_request_count,
            "passive_serial_control": bus.control.report(),
            "timer_interrupts": self.interrupts_delivered,
            "external_irq_delivered": self.external_irq.delivered if self.external_irq else 0,
            "raw_keypad": self.keypad.report() if self.keypad else None,
            "native_key_returns": {"completed": self.key_returns["completed"],
                "timed_out": self.key_returns["timed_out"],
                "return_pc": "%04X" % KEY_READ_RETURNS[self.revision]
                    if self.revision in KEY_READ_RETURNS else None,
                "status": "original input routine returned; command acceptance unverified"},
            "clocks": {"serial": self.serial_clock.snapshot() if self.serial_clock else None,
                       "voice": self.voice_clock.snapshot() if self.voice_clock else None},
            "external_inputs": self._external_inputs_report(),
            "capabilities": {"original_reset_executed": self.instructions > 0,
                             "physical_board_decode_verified": False,
                             "configuration_initialized": False, "modem_data_bound": False,
                             "dpsk_exchange_verified": False, "native_fsk_exchange_verified": False,
                             "full_phone_emulation": False},
        }


def probe_7000(raw, *, steps=500000, clock_period=None, c6_low=False,
               keys="", key_press_steps=80000, key_release_steps=160000,
               release_c6=False, off_hook=False, retained_reset_steps=0,
               post_key_steps=0, expected_ani=None, expected_manager=None,
               key_wait_steps=0):
    """Fresh reset with optional raw-pin/clock fixtures; no helper PC or RAM repair."""
    if type(steps) is not int or not 1 <= steps <= MAX_STEPS:
        raise Protel7000BenchError("7000 steps must be 1..2000000")
    if type(c6_low) is not bool:
        raise Protel7000BenchError("c6_low must be a boolean")
    if clock_period is not None and (type(clock_period) is not int or not 200 <= clock_period <= 10000):
        raise Protel7000BenchError("clock period must be 200..10000 CPU cycles")
    if not isinstance(keys, str) or len(keys) > 64 or any(k not in KEY_SCAN_CODES for k in keys):
        raise Protel7000BenchError("keys must be at most 64 digits, stars or hashes")
    for value in (key_press_steps, key_release_steps):
        if type(value) is not int or not 1 <= value <= 500000:
            raise Protel7000BenchError("key budgets must be 1..500000 instructions")
    if type(release_c6) is not bool or type(off_hook) is not bool:
        raise Protel7000BenchError("release_c6 and off_hook must be booleans")
    if release_c6 and not c6_low:
        raise Protel7000BenchError("release_c6 requires the initial C6-low experiment")
    if type(retained_reset_steps) is not int or not 0 <= retained_reset_steps <= MAX_STEPS:
        raise Protel7000BenchError("retained reset steps must be 0..2000000")
    if type(post_key_steps) is not int or not 0 <= post_key_steps <= MAX_STEPS:
        raise Protel7000BenchError("post-key steps must be 0..2000000")
    if type(key_wait_steps) is not int or not 0 <= key_wait_steps <= MAX_STEPS:
        raise Protel7000BenchError("shared key-wait steps must be 0..2000000")
    total = steps + len(keys) * (key_press_steps + key_release_steps) + retained_reset_steps + post_key_steps + key_wait_steps
    if total > 30_000_000:
        raise Protel7000BenchError("combined 7000 instruction budget exceeds 30000000")
    _expected_number(expected_ani)
    _expected_number(expected_manager)
    machine = Protel7000BenchMachine(raw)
    if keys:
        machine.enable_raw_keypad()
    if c6_low:
        machine.memory.ctu.drive_port(0xF2, 0, 0x40, source="7000 operator C6-low experiment")
    if off_hook:
        machine.memory.drive_status_input(0x2D, 0, 2, "7000 explicit off-hook candidate; physical wiring unverified")
    if clock_period is not None:
        machine.enable_clocks(clock_period)
    result = machine.run_bounded(steps)
    startup = {"instructions": result["instructions"], "pc": result["pc"],
               "configuration": machine.memory.configuration_status(
                   expected_ani=expected_ani, expected_manager=expected_manager)}
    observations = []
    wait_instructions = 0
    if result["stop_reason"] == "instruction-budget":
        if release_c6:
            machine.memory.ctu.release_port(0xF2, 0x40, source="7000 explicit C6 release before keys")
        for index, key in enumerate(keys):
            waited = 0
            if key_wait_steps:
                remaining = key_wait_steps - wait_instructions
                if remaining == 0:
                    machine.stop_reason = "key-input-wait-budget"
                    result = machine.report()
                    break
                result = machine.wait_for_key_input(remaining, key=key)
                waited = result["key_input_wait"]["instructions_run"]
                wait_instructions += waited
                if not result["key_input_wait"]["ready"]:
                    if result["stop_reason"] == "instruction-budget":
                        machine.stop_reason = "key-input-wait-budget"
                    break
            reads = machine.memory.status_reads[0x29]
            returned = machine.key_returns["completed"]
            timed_out = machine.key_returns["timed_out"]
            machine.keypad.press_key(key)
            try:
                result = machine.run_bounded(key_press_steps)
            finally:
                machine.keypad.release()
            if result["stop_reason"] == "instruction-budget":
                result = machine.run_bounded(key_release_steps)
            observations.append({"index": index,
                "key_poll_wait_instructions": waited,
                "actual_code_reads": machine.memory.status_reads[0x29] - reads,
                "native_key_returns": machine.key_returns["completed"] - returned,
                "native_key_timeouts": machine.key_returns["timed_out"] - timed_out,
                "configuration_checksum_valid": result["configuration"]["checksum_valid"]})
            if result["stop_reason"] != "instruction-budget":
                break
    if post_key_steps and len(observations) == len(keys) and result["stop_reason"] == "instruction-budget":
        result = machine.run_bounded(post_key_steps)
    retained = None
    completed_instructions = machine.instructions
    if retained_reset_steps and len(observations) == len(keys) and result["stop_reason"] == "instruction-budget":
        before = machine.memory.configuration_status(expected_ani=expected_ani,
                                                     expected_manager=expected_manager)
        before_execution = {"instructions": machine.instructions, "pc": result["pc"],
                            "native_mode_request_count": machine.native_mode_request_count,
                            "native_configuration_checks": result["native_configuration_checks"],
                            "native_reporting_checks": result["native_reporting_checks"],
                            "native_key_returns": result["native_key_returns"],
                            "serial_control_writes": machine.memory.control.report()}
        machine.reset(retain_sram=True)
        retained = {"before": before, "at_reset": machine.memory.configuration_status(
                        expected_ani=expected_ani, expected_manager=expected_manager),
                    "before_execution": before_execution}
        if keys:
            machine.enable_raw_keypad()
        if c6_low and not release_c6:
            machine.memory.ctu.drive_port(0xF2, 0, 0x40, source="7000 retained-reset C6-low experiment")
        if off_hook:
            machine.memory.drive_status_input(0x2D, 0, 2, "7000 retained-reset off-hook candidate")
        if clock_period is not None:
            machine.enable_clocks(clock_period)
        result = machine.run_bounded(retained_reset_steps)
        retained["after_execution"] = machine.memory.configuration_status(
            expected_ani=expected_ani, expected_manager=expected_manager)
        retained["instructions"] = result["instructions"]
    else:
        completed_instructions = 0
    result = machine.report(expected_ani=expected_ani, expected_manager=expected_manager)
    result["sequence"] = {"key_count": len(keys), "keys_run": len(observations),
                          "keys_pending": len(keys) - len(observations), "observations": observations,
                          "startup": startup, "retained_reset": retained,
                          "total_instructions": completed_instructions + machine.instructions,
                          "instruction_budget": total,
                          "key_input_wait": {"instruction_budget": key_wait_steps,
                                             "instructions_run": wait_instructions},
                          "complete": len(observations) == len(keys) and result["stop_reason"] == "instruction-budget",
                          "status": "raw input experiment; sampled keys do not prove service acceptance"}
    result["fixtures"] = {"c6_low": c6_low, "clock_period_cycles": clock_period,
                          "c6_released_before_keys": release_c6, "off_hook_candidate": off_hook,
                          "key_press_steps": key_press_steps, "key_release_steps": key_release_steps,
                          "post_key_steps": post_key_steps,
                          "shared_key_wait_steps": key_wait_steps,
                          "initial_sram": "zero-filled; no configuration image", "carrier_pcm": "none"}
    return result
