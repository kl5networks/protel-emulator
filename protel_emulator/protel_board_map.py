"""The DD8822 board inputs and outputs the emulator has identified, and a model
that drives them for the virtual phone.

Found 2026-10-04 against the reference ROM, by what the firmware DOES with each
signal rather than by where a trace happened to touch it: an input census of a
configured board at rest, a differential sweep of every candidate bit, and the
firmware's own names for what it reports -- every call to the reporting-flag
helpers ($FD6C.. set, $FDD8.. clear, bytes 171-177 of the options record) is
named from xnetopts.FLAGS, and the input that drives each flag is read off the
code around the call. Research note: DD8822_BOARD_MAP.md.

None of this has been checked on a board. Each assignment carries its evidence
and a confidence, and `physical_wiring_verified` stays False until a bench
measurement or the PCB says otherwise.

The model is opt-in per machine (the virtual phone's FOUND BOARD MAP switch):

* HOOK drives $2D bit 1 (1 = on-hook). On-hook makes the firmware dispose of
  the coins and power down ($EFF4): this board runs off the line. Lifting the
  handset on a powered-down board is a power-up -- a fresh CPU with the SRAM,
  both EEPROMs and the bench's experiments carried over (power_up).
* A coin is the two-bit code on $2C bits 5-4 and an active-low strobe on $24
  bit 1, the firmware's board IRQ source 1 ($F110).
* $2C bits 3-0 tell the firmware why it powered up, and the board map holds
  them at 0 -- the handset was lifted -- so a power-up is a call out. Left
  floating they read $F, which the firmware takes as a call in (cost band
  88, keypad off), and no dialled digit ever reached a buffer.
* $30-$36 are a running clock chip: the board map supplies one (BoardClock),
  ticking with emulated CPU time from the host's time or a given one, and
  re-set when the firmware writes it (a manager's P). Without a running
  clock the firmware files no call record.
* The coin vault reads closed ($2D bit 3 high) and the handset present (PC4
  left high), so neither raises an alarm the bench never meant to.
* Loop current is $10 bit 6, active low, and it follows HOOK: present off-hook,
  absent on-hook. answer() reverses the loop -- the far end answering on a B1
  line -- which the single opto sees as the bit going high.
* The coin relay answers its two feedback lines from the firmware's own relay
  outputs: $2B bit 7 follows the energise bit ($2B bit 0), and $10 bit 2 reads
  low while PA2 drives the coil. The firmware then takes its success path, and
  raises no Relay Jam / Collect / Refund failure.
"""

from __future__ import annotations

from datetime import datetime, timedelta

ASSIGNMENTS = (
    {"signal": "hook", "kind": "input", "location": "$2D bit 1", "polarity": "1 = on-hook, 0 = off-hook",
     "confidence": "high",
     "evidence": ["$95DA/$F2B0/$8172 clear 'Handset Off-Hook' (174.4) when it is 1",
                  "$95ED starts an off-hook timer when it is 0 and $9625 sets 'Handset Off-Hook' after 15 min",
                  "1 at reset, or raised at runtime, ends at the $EFF4 power-down after coin disposal"]},
    {"signal": "coin strobe", "kind": "input", "location": "$24 bit 1", "polarity": "active low (board IRQ source 1)",
     "confidence": "high",
     "evidence": ["$FFFA -> $F88F dispatches source 1 to $F110",
                  "pulsed with a code on $2C, the deposit at $0300 rises by the coin's value in nickels"]},
    {"signal": "coin denomination", "kind": "input", "location": "$2C bits 5-4",
     "polarity": "01 dime, 10 quarter, 11 nickel (00 none)", "confidence": "high",
     "evidence": ["$F110 indexes $F198 (pulses 2/5/1 = value in nickels, Bell coin-tone counts)",
                  "and $F19C (13/32/26: coin-box volume, the nickel physically bigger than the dime)",
                  "measured: $0300 += 2/5/1, counters $0304/$0306/$0302, total $030A, box volume $030E"]},
    {"signal": "event acknowledge", "kind": "input (read strobe)", "location": "reads of $2C and $26",
     "polarity": "the read itself", "confidence": "medium",
     "evidence": ["$F3DF, $A12F and $D00A read $2C and discard it", "$D309 reads $26 just before RTI"]},
    {"signal": "power-up cause", "kind": "input", "location": "$2C bits 3-0",
     "polarity": "0 = powered up by the handset (a call out); non-zero = by ringing (a call in)",
     "confidence": "high",
     "evidence": ["$80B6 copies them once at power-up into $09B4; no other read uses them",
                  "$819D: $09B4 = 0 goes to $936A, the outgoing path; non-zero to $92D6, which loads"
                  " cost band 88 into $6F (the manual's band for incoming calls) with the keypad off",
                  "$F073 turns key code $13 into $8C only when $09B4 = 0",
                  "left floating they read $F: every lift was an incoming call and dialled digits went"
                  " nowhere; at 0 the first emulated call out dialled its number (2026-10-05)",
                  "$9BF7 compares the value with 2 beside a configured count ($15FA): a ring count,"
                  " medium confidence on that reading"]},
    {"signal": "real-time clock", "kind": "input/output", "location": "$30-$36 (write enable: $2F = $AA)",
     "polarity": "BCD: $30 seconds, $31 minutes, $32 hours, $33 day of week (1 = Sunday), $34 day,"
                 " $35 month, $36 year", "confidence": "high",
     "evidence": ["$C27D (the manager's P) writes them with $2F = $AA and reads them back to verify,"
                  " raising a clock flag if they differ", "$C305 re-reads until the seconds stop moving,"
                  " which is how a running clock chip is read", "the firmware never increments them",
                  "a call's start is copied to $0419 (month, day, hours, minutes, seconds), and module 6"
                  " ($5023) files no call record if that month or day is out of range"]},
    {"signal": "DTMF receiver (MT8870)", "kind": "input", "location": "$28 bits 3-0 + $24 bit 0",
     "polarity": "Q1-Q4 code, StD strobe active low", "confidence": "high",
     "evidence": ["the F08D key table matches MT8870 codes (10 = 0, 11 = *, 12 = #)",
                  "an MT8870 is fitted on the CPU board (owner's photo, 2026-10-04)"]},
    {"signal": "coin vault / lower housing", "kind": "input", "location": "$2D bit 3", "polarity": "1 = closed",
     "confidence": "high",
     "evidence": ["$9598 clears 'Lower Alarm' (174.6) when it is 1",
                  "low for $02B4 ticks: $C10F sets 'Lower Alarm', $C10A 'Cash Box Emptied' (171.0),"
                  " $C150 'Box Removed' (176.1) outside the box-removal window"]},
    {"signal": "handset presence", "kind": "input", "location": "CTU PC4", "polarity": "1 = present",
     "confidence": "medium",
     "evidence": ["checked only off-hook ($C050 skips it on-hook)",
                  "low (debounced at $C06B) stamps now + 2 min; $8D13 sets 'Handset Gone' (174.7) when it passes",
                  "high again clears 'Handset Gone' and 'Handset Off-Hook' ($C0CD/$C0D2)"]},
    {"signal": "coin relay energise", "kind": "output", "location": "$2B bit 0", "polarity": "1 = energise",
     "confidence": "high", "evidence": ["$D095 sets it and waits for $2B bit 7; timeout counts at $097A"]},
    {"signal": "coin relay direction", "kind": "output", "location": "$2B bit 1", "polarity": "1 = collect, 0 = refund",
     "confidence": "high",
     "evidence": ["the manufacturer's diagnostic: *2 (escrow relay test, collect) writes $2B = 02 at"
                  " $D0D0, and *1 ('Refunding') wrote $2B = 00",
                  "$D0C9 copies bit 7 of $49 into it -- but $49 is rewritten by the relay helpers"
                  " called first ($49 = C0 at $D0C9 under *2, which entered at $CFB6 with 04), so the"
                  " entry points $CFAA/$CFAE/$CFB2/$CFB6 do not by themselves say collect or refund"]},
    {"signal": "coin relay operated", "kind": "input", "location": "$2B bit 7", "polarity": "1 = operated",
     "confidence": "high", "evidence": ["$D0A6 waits for it after energising; no answer raises the relay error bit"]},
    {"signal": "coin relay coil drive", "kind": "output", "location": "CTU PA2", "polarity": "1 = drive",
     "confidence": "medium", "evidence": ["$D06A raises it before the $D027 wait, $D074 drops it"]},
    {"signal": "coin relay armature", "kind": "input", "location": "$10 bit 2", "polarity": "0 = moved",
     "confidence": "medium",
     "evidence": ["$D027 waits for it low on 7 samples in a row; timeout counts at $097C",
                  "low, the firmware takes its success path ($D108) instead of $D139"]},
    {"signal": "line relay", "kind": "output", "location": "$2D bit 7", "polarity": "1 = line held",
     "confidence": "medium",
     "evidence": ["hang-up ($8970) clears it", "$D1DA clears it and waits for $10 bit 7"]},
    {"signal": "line released", "kind": "input", "location": "$10 bit 7", "polarity": "1 = released",
     "confidence": "low", "evidence": ["$D1EE waits for it after dropping the line relay"]},
    {"signal": "loop current", "kind": "input", "location": "$10 bit 6",
     "polarity": "0 = loop current in the normal direction; 1 = none, or reversed", "confidence": "high",
     "evidence": ["the manufacturer's diagnostic (9-0-2, then *3 'Loop Polarity') passes with it 0 and fails"
                  " with it 1: two beeps, the warble the manual gives for 'tip and ring reversed or loop"
                  " current not detected' (Express 8000 pocket reference p.22)",
                  "$E05B folds only this bit into $026E; $5844 snapshots that into $4A on entry to the"
                  " diagnostic and $5925 passes *3 when $4A & $C0 == $80",
                  "one opto, one direction: a far-end answer reverses the loop and reads exactly like no"
                  " loop, which is how a B1 line's answer supervision is seen (voice error 23, 'Answer"
                  " Not Detected: the phone didn't detect loop reversal')"]},
    {"signal": "ring", "kind": "input", "location": "$10 bit 6 toggling (+ $24 bit 2, IRQ source 2)",
     "polarity": "unknown", "confidence": "low",
     "evidence": ["$E05B counts transitions of the loop sense in $02CA/$0375: ringing on a single opto"
                  " is that bit toggling at the ring frequency", "source 2 dispatches to $E337",
                  "the power board carries the bell, so the firmware has to sense ringing"]},
    {"signal": "watchdog", "kind": "output", "location": "$2D bit 6",
     "polarity": "pulsed", "confidence": "medium",
     "evidence": ["$FA87/$FA89 and $FA94/$FA96 toggle it on a fixed cadence, on-hook and off",
                  "the voice and delay busy-loops pulse it too ($BD81/$BD85, $BDA1/$BDA5): kicking a"
                  " watchdog inside long loops is what that pattern is for"]},
    {"signal": "tone output", "kind": "output", "location": "CTU PA3", "polarity": "square wave",
     "confidence": "medium",
     "evidence": ["$E266-$E26F toggles it in a timed loop: the warble the diagnostic plays when *3 fails",
                  "driving it externally changes the *3 outcome, as forcing an output would"]},
)

# $2C bits 5-4 for each coin the terminal drops.
COIN_CODES = {5: 0x30, 10: 0x10, 25: 0x20}
COIN_CODE_MASK = 0x30
POWER_UP_CAUSE = 0x0F                     # $2C bits 3-0; 0 = the handset was lifted
HOOK_BIT, VAULT_BIT = 0x02, 0x08         # in $2D
COIN_STROBE = 0x02                       # in $24
RELAY_ENERGISE, RELAY_OPERATED = 0x01, 0x80   # in $2B
COIL_DRIVE = 0x04                        # PA2, in $F0
ARMATURE = 0x04                          # in $10
LOOP_SENSE = 0x40                        # in $10, active low
LOOP_STATES = ("normal", "reversed", "open")
POWER_DOWN_PC = 0xEFF4
EVIDENCE = "emulator-found board map (DD8822_BOARD_MAP.md)"


class BoardMapError(ValueError):
    pass


def _bcd(n):
    return ((n // 10) << 4) | (n % 10)


def _unbcd(b):
    hi, lo = b >> 4, b & 15
    return None if hi > 9 or lo > 9 else hi * 10 + lo


class BoardClock:
    """$30-$36, the board's real-time clock, ticking with emulated CPU time.

    The firmware sets it ($C27D, the manager's P) by writing the seven BCD
    registers with $2F = $AA; those writes land in RAM, so a change in the RAM
    bytes behind the registers is a set, and the clock restarts from what was
    written. Reads return the running time; the firmware's own read-back
    check sees what it wrote as long as it reads within the second.
    """

    def __init__(self, machine, when=None):
        self.machine = machine
        self.base = (when or datetime.now()).replace(microsecond=0)
        self.base_cycle = machine.cpu.processorCycles
        self.seen = None              # the RAM bytes behind the registers at the last read
        self.sets = 0

    def now(self):
        from .virtual_audio import CPU_HZ
        return self.base + timedelta(seconds=int((self.machine.cpu.processorCycles - self.base_cycle) / CPU_HZ))

    def _set_from(self, raw):
        ss, mi, hh, dd, mo, yy = (_unbcd(raw[i]) for i in (0, 1, 2, 4, 5, 6))
        try:
            when = datetime(2000 + yy, mo, dd, hh, mi, ss)
        except (TypeError, ValueError):
            return
        self.base, self.base_cycle = when, self.machine.cpu.processorCycles
        self.sets += 1

    def read(self, address, ram):
        raw = bytes(ram[0x30:0x37])
        if raw != self.seen:
            if self.seen is not None:
                self._set_from(raw)
            self.seen = raw
        t = self.now()
        fields = (t.second, t.minute, t.hour, t.isoweekday() % 7 + 1, t.day, t.month, t.year % 100)
        return _bcd(fields[address - 0x30])


class DD8822BoardMap:
    """Drives the found assignments on one machine's bus."""

    def __init__(self, offhook=True, clock=None):
        """`clock`: the time the board's clock chip holds at attach (a
        datetime); the host's local time when None."""
        self.offhook = bool(offhook)
        self.clock = clock
        self.coins = 0
        self.relay_operations = 0
        self.power_ups = 0
        self.loop = "normal" if self.offhook else "open"
        self.memory = None

    def attach(self, machine):
        memory = machine.memory
        if getattr(memory, "drive_status_input", None) is None:
            raise BoardMapError("the board map needs the DD8822 hardware machine")
        if machine.external_irq is None:
            # A coin is an interrupt; without the source the strobe is never seen.
            machine.enable_external_irq()
        self.memory = memory
        memory.board_map = self
        memory.board_clock = BoardClock(machine, self.clock)
        memory.drive_status_input(0x2D, (0 if self.offhook else HOOK_BIT) | VAULT_BIT,
                                  HOOK_BIT | VAULT_BIT, EVIDENCE)
        # Read once, at power-up ($80B6): drive it before the firmware runs.
        memory.drive_status_input(0x2C, 0x00, COIN_CODE_MASK | POWER_UP_CAUSE, EVIDENCE)
        self._drive_loop()
        self.relay_written(memory)
        return self.snapshot()

    def detach(self, machine):
        memory = machine.memory
        if getattr(memory, "board_map", None) is self:
            memory.board_map = None
            memory.board_clock = None
            for address, mask in ((0x2D, HOOK_BIT | VAULT_BIT), (0x2C, COIN_CODE_MASK | POWER_UP_CAUSE),
                                  (0x24, COIN_STROBE), (0x2B, RELAY_OPERATED), (0x10, ARMATURE | LOOP_SENSE)):
                memory.release_status_input(address, mask)
        self.memory = None

    # -- the relay feedback, recomputed on every write to $2B or port A ----

    def relay_written(self, memory):
        """Called by the bus after the firmware writes $2B or $F0."""
        energised = memory.low_ram[0x2B] & RELAY_ENERGISE
        driven = memory.ctu.port_latch[0xF0] & COIL_DRIVE
        before = memory.external_inputs.get(0x2B, {}).get("value", 0) & RELAY_OPERATED
        memory.drive_status_input(0x2B, RELAY_OPERATED if energised else 0, RELAY_OPERATED, EVIDENCE)
        memory.drive_status_input(0x10, 0 if driven else ARMATURE, ARMATURE, EVIDENCE)
        if energised and not before:
            self.relay_operations += 1

    # -- the controls ------------------------------------------------------

    def set_hook(self, offhook):
        """Lifting the handset closes the loop; hanging up opens it. A new
        lift is always a new call, so the loop comes back normal."""
        self.offhook = bool(offhook)
        self.loop = "normal" if self.offhook else "open"
        if self.memory is not None:
            self.memory.drive_status_input(0x2D, 0 if self.offhook else HOOK_BIT, HOOK_BIT, EVIDENCE)
            self._drive_loop()

    def set_loop(self, state):
        """normal: loop current flowing (off-hook, not answered); reversed:
        the far end answered on a B1 line; open: no loop current."""
        if state not in LOOP_STATES:
            raise BoardMapError("loop must be one of %s" % ", ".join(LOOP_STATES))
        self.loop = state
        if self.memory is not None:
            self._drive_loop()

    def answer(self, answered=True):
        """The far end answers (a loop reversal) -- or, with False, the loop
        returns to normal. On-hook there is no loop to reverse."""
        if not self.offhook:
            raise BoardMapError("the handset is on-hook: there is no loop to reverse")
        self.set_loop("reversed" if answered else "normal")

    def _drive_loop(self):
        self.memory.drive_status_input(0x10, 0 if self.loop == "normal" else LOOP_SENSE, LOOP_SENSE, EVIDENCE)

    def coin(self, machine, cents, strobe_steps=25000, settle_steps=25000):
        """Drop one coin: its code on $2C, the strobe held, then released."""
        if cents not in COIN_CODES:
            raise BoardMapError("coin must be 5, 10 or 25")
        memory = machine.memory
        memory.drive_status_input(0x2C, COIN_CODES[cents], COIN_CODE_MASK, EVIDENCE)
        memory.drive_status_input(0x24, 0, COIN_STROBE, EVIDENCE)
        try:
            machine.step(strobe_steps)
        finally:
            memory.release_status_input(0x24, COIN_STROBE)
        machine.step(settle_steps)
        memory.drive_status_input(0x2C, 0x00, COIN_CODE_MASK, EVIDENCE)
        self.coins += 1
        return {"cents": cents, "code": "%02X" % COIN_CODES[cents]}

    @staticmethod
    def powered_down(machine):
        return machine is not None and machine.cpu.pc == POWER_DOWN_PC

    def power_up(self, old):
        """The handset lifted on a board that powered itself down on-hook:
        a fresh CPU and peripherals, the same ROM, chips and experiments."""
        from .protel_state import chip_images, restore_chips
        cls = type(old)
        try:
            new = cls(old.rom, old.candidate, profile=old.profile)
        except TypeError:
            new = cls(old.rom, profile=old.profile)
        if old.memory.bank_map is not None:
            new.enable_bank_map()
        if getattr(old, "voice_clock", None) is not None:
            new.enable_voice_clock(old.voice_clock.period_cycles)
        if getattr(old, "external_clock", None) is not None:
            new.enable_external_clock(old.external_clock.period_cycles)
        if old.external_irq is not None:
            new.enable_external_irq()
        if old.keypad is not None:
            new.enable_keypad()
        restore_chips(new, chip_images(old), retain_sram=True)
        # The world outside the CPU did not change: the same pins stay driven.
        ctu_old, ctu_new = old.memory.ctu, new.memory.ctu
        for port in ctu_old.external_mask:
            mask = ctu_old.external_mask[port]
            if mask:
                ctu_new.drive_port(port, ctu_old.external_value[port], mask, source="board map power-up")
        for address, row in old.memory.external_inputs.items():
            if address in (0x24, 0x28) or not row.get("mask"):
                continue                 # the clocks and the keypad re-drive their own bits
            new.memory.drive_status_input(address, row["value"], row["mask"], row.get("evidence") or EVIDENCE)
        self.loop = "normal" if self.offhook else "open"
        if old.memory.board_clock is not None:
            self.clock = old.memory.board_clock.now()      # a clock chip keeps time on its battery
        self.attach(new)
        self.power_ups += 1
        return new

    def snapshot(self):
        clock = getattr(self.memory, "board_clock", None)
        return {"enabled": self.memory is not None, "offhook": self.offhook, "loop": self.loop,
                "clock": clock.now().isoformat(" ") if clock is not None else None,
                "coins": self.coins,
                "relay_operations": self.relay_operations, "power_ups": self.power_ups,
                "status": "experimental: found in the emulator, not measured on a board",
                "physical_wiring_verified": False}


def assignments():
    """JSON-safe copies of the evidence table."""
    return [dict(row, evidence=list(row["evidence"])) for row in ASSIGNMENTS]
