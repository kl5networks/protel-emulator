"""Protel 7000: from a fresh reset to the native 1200 FSK call-in, in the ROM.

The 7000 bench (protel_7000_bench.py) stored the ANI, the manager number and
option 186 through the keypad and reached the `*#3` dispatch, then stopped
before any modem request. The firmware was waiting on the line, twice, and
neither wait looked like a modem question:

1. **Line sense, `$24` bit 2.** The timer routine (`$E414` on DD7018-356)
   reads it on every tick while a call is up. Low, it lets a counter run
   out and jumps to `$F000` -- the BRK vector's handler, which hangs up
   through `$897D`. The bench left the bit at 0, so every call-in was dropped
   before a far end could answer. High, the same routine goes on to read
   `$10` bit 6, the loop current the DD8822 reads there too.
2. **An answer the phone can hear.** After dialling the manager (DTMF, CTU
   mode 7, as on the DD8822), `$DC36` listens in CTU pulse-width mode: the
   Row/Receive interrupt (`$FFF8`) keeps one interval per RXC edge, the edges
   paired by port C bit 7 (the line comparator read back as a level). For the
   call-in's tone class it wants 24 of 32 half-period pairs in the band of
   the native mark, 2151 Hz: the manager's idle carrier. Without it the
   detector loops until its retries run out.

With both, the ROM goes `$876A` -> `$87BB` -> `$AC05` itself: handshake
tones, CTU column mode `$F7 = $64`, and the serializer. Its first frame is an
empty REL frame (control `70`); when the far end answers that with a REL
frame of its own, the phone's reply carries the XNet `!` call-in packet.

This module adds to the bench machine an RXC input (the documented
pulse-width capture of protel_receive.py, the receive counter at two counts
a CPU cycle) and a far end that answers: a mark tone after the phone dials,
then REL frames in native FSK, one per phone turn, from the UPMS's REL rules
(native_rel.Station) or a fixed script. It reads the phone's frames back
from its own column writes and decodes them with the REL codec. Every input
it drives is named in the report; none is measured on a board. No SRAM is
seeded, no PC is set, no firmware byte is patched.

program_and_call_in_pcm() runs the same call with audio on the line: the
column output rendered to 8 kHz PCM for native_modem.Call (the software
UPMS1200 the platform answers with), and Call's PCM back on RXC through a
zero-crossing comparator (Protel7000PCMLine).

A run from reset is about 21 million instructions on the research loop --
some six minutes an image -- so the tests are ROM-gated. Findings, with
what is measured and what inferred: research notes PROTEL_7000_CALLIN.md.
"""

from __future__ import annotations

from collections import deque
import re

from .protel_7000_bench import (KEY_SCAN_CODES, MAX_STEPS, Protel7000BenchError,
                                Protel7000BenchMachine)
from .protel_hw import REG_COLUMN_TX, REG_CONTROL
from .protel_receive import G65SC151ReceiveGPIO, PULSE_WIDTH_MODES

# The 7000 CPU is taken as OSC/4, as the native serializer's 743-cycle cell
# makes 1200 baud only at that clock (native1200.py). Unverified on a board.
OSC_HZ = 3_579_545
CPU_HZ = OSC_HZ / 4
# Receive counter rate in pulse-width mode: two counts per CPU cycle, the
# UPMS bench's doubled receive counter (datasheet-unprescaled profile with
# receive_count_multiplier=2), which is what that ROM's decoder needed. The
# 7000 agrees on its own: at this rate its answer window ($DB5E) and its
# native carrier window ($AF88, Y=2) both hold the native mark, 2151 Hz.
# At one count a cycle both would sit near 1.1 kHz, a tone neither ROM's
# native path sends. Inferred from the firmware, not measured on a board.
RECEIVE_COUNTS_PER_CYCLE = 2

NATIVE_COLUMN_MODE = 0x64
NATIVE_ZERO_RELOAD = 0x38
NATIVE_ONE_RELOAD = 0x1E
# The UPMS column tone at the reference oscillator (native1200.py): reload 56
# is 1186.9 Hz, reload 30 is 2151.2 Hz. K=52, N+2; unverified on a board.
NATIVE_ZERO_HZ = OSC_HZ / (52 * (NATIVE_ZERO_RELOAD + 2))
NATIVE_ONE_HZ = OSC_HZ / (52 * (NATIVE_ONE_RELOAD + 2))
NATIVE_CELL_CYCLES = 748          # the UPMS serializer's cell; the peer sends it
SERIALIZER_CELL_CYCLES = 743      # the 7000's own cell, measured off its writes

# Landmarks are found by their bytes, so all three revisions share one list.
# (signature, offset of the landmark from the match, search below this).
_SIGNATURES = {
    # *#3: LDA #$80 / BIT $10 / BPL -- the $10.7 branch to the ANI and call-in.
    "ani_branch": (b"\xa9\x80\x24\x10\x10", 0, 0x10000),
    # LDA #$20 / TSB $037E / JMP <call path>: the call-in command is accepted.
    "call_in_command": (b"\xa9\x20\x0c\x7e\x03\x4c", 0, 0x10000),
    # LDA #$23 / STA $02BC ... JSR <answer wait>: dialled, now listening.
    "answer_wait": (b"\xa9\x23\x8d\xbc\x02", 0x0F, 0x9000),
    # LDA $20C2 / AND #$20 / BEQ / JSR <native>: option 186 tested.
    "option_186_test": (b"\xad\xc2\x20\x29\x20\xf0\x03\x20", 0, 0x10000),
    # CLI / LDA #$11 / CPY #$01: the native modem routine.
    "native_entry": (b"\x58\xa9\x11\xc0\x01", 0, 0x10000),
    # STA $7B / LDA #$07 / TRB $F7: native receive set-up (CTU mode 2).
    "receive_setup": (b"\x85\x7b\xa9\x07\x14\xf7", 0, 0x10000),
    # LDA $0497 / CMP $03B4: trailer seen, CRC low compared; +$10 = CRC passed.
    "receive_trailer": (b"\xad\x97\x04\xcd\xb4\x03", 0, 0x10000),
    "receive_crc_passed": (b"\xad\x97\x04\xcd\xb4\x03", 0x10, 0x10000),
    # STA $02B1 / TSB $026D / TSB $0339 / JMP $F000: line sense timed out.
    "line_lost": (b"\x8d\xb1\x02\x0c\x6d\x02\x0c\x39\x03\x4c\x00\xf0", 9, 0x10000),
}

# Inputs, as (address, mask). See the module docstring and the findings doc.
LINE_SENSE = (0x24, 0x04)        # 1 = line present ($E414)
ANI_BRANCH = (0x10, 0x80)        # 1 = *#3 plays the ANI and calls in ($93AB)
HOOK = (0x2D, 0x02)              # 0 = off-hook (the DD8822's map; the bench's candidate)
PROGRAM = (0xF2, 0x40)           # C6 low: the bench's PROGRAM candidate
COMPARATOR = (0xF2, 0x80)        # C7 follows the RXC level ($D87C pairs edges by it)


class Protel7000CallInError(Protel7000BenchError):
    pass


def find_landmarks(raw):
    """Name -> address of each landmark in the image's fixed bank."""
    bank = bytes(raw[:0x8000])
    out = {}
    for name, (signature, offset, below) in _SIGNATURES.items():
        hits = [0x8000 + m.start() for m in re.finditer(re.escape(signature), bank)
                if 0x8000 + m.start() < below]
        if len(hits) != 1:
            raise Protel7000CallInError("%s: expected one match, found %d" % (name, len(hits)))
        out[name] = hits[0] + offset
    from .protel_7000_native import find_native_serializer
    out["serializer"] = find_native_serializer(raw)[1]
    # The BCS after `JSR <receive_setup>` with Y=2; the next instruction runs
    # only when the native carrier was found.
    call = b"\xa0\x02\x20" + out["receive_setup"].to_bytes(2, "little") + b"\xb0"
    sites = [0x8000 + m.start() for m in re.finditer(re.escape(call), bank)]
    if len(sites) != 1:
        raise Protel7000CallInError("native carrier call site not unique")
    out["receive_carrier_found"] = sites[0] + 7
    return out


class Protel7000Line:
    """A phase-continuous tone on the RXC input, one level per instant.

    Segments are (start_cpu_cycle, hz or None); None is silence, which holds
    the comparator low and makes no edges. Phase carries across segments, as
    a modulator's oscillator would, so an FSK cell boundary is not a glitch.
    The ideal comparator switches on the sign of one sine: no filter, no
    noise, no level. That is all the firmware's interval decoder sees.
    """

    def __init__(self, start_cycle=0):
        self.segments = deque()
        self.at = int(start_cycle)
        self.phase = 0.0            # in half-cycles; the level is floor(phase) & 1
        self.hz = None
        self.edges = 0

    def schedule(self, start_cycle, hz):
        if hz is not None and not 50 <= hz <= 4000:
            raise Protel7000CallInError("line tone must be 50..4000 Hz or None")
        if self.segments and start_cycle < self.segments[-1][0]:
            raise Protel7000CallInError("line segments must be in time order")
        self.segments.append((max(int(start_cycle), self.at), hz))

    def native_bytes(self, start_cycle, data, *, cell_cycles=NATIVE_CELL_CYCLES):
        """Queue 8N1 LSB-first native FSK cells, then idle mark; return the end."""
        at = int(start_cycle)
        for value in bytes(data):
            for bit in [0] + [(value >> n) & 1 for n in range(8)] + [1]:
                self.schedule(at, NATIVE_ONE_HZ if bit else NATIVE_ZERO_HZ)
                at += cell_cycles
        self.schedule(at, NATIVE_ONE_HZ)
        return at

    def advance(self, now):
        """Move to `now`; return the level after each edge passed, in order."""
        out = []
        while self.at < now:
            if self.segments and self.segments[0][0] <= self.at:
                self.hz = self.segments.popleft()[1]
                continue
            end = now
            if self.segments and self.segments[0][0] < end:
                end = self.segments[0][0]
            if self.hz is not None:
                before = int(self.phase)
                self.phase += 2.0 * self.hz * (end - self.at) / CPU_HZ
                crossed = int(self.phase) - before
                # An instruction is at most a few cycles; a tone that crossed
                # more than twice in one would be far above the line's band.
                for k in range(max(0, crossed - 2), crossed):
                    out.append((before + k + 1) & 1)
                self.edges += crossed
            self.at = end
        return out


class Protel7000Manager:
    """The far end of a native call-in: answers, then one reply per turn.

    Answers with the idle mark `answer_delay` seconds after the phone's last
    DTMF digit (the CTU leaving mode 7). Each time the phone finishes a REL
    frame and turns its CTU to pulse-width receive, the reply goes out after
    `guard` seconds of mark. The reply comes from `station`, the UPMS's REL
    rules (native_rel.Station: the software modem the platform answers a
    7000 with), whose host bytes are what KL5-Net would be handed; or, for
    raw experiments, from `script`, one frame per phone frame. Nothing is
    read from the phone's memory: only its column and CTU control writes.
    """

    def __init__(self, script=None, *, station=None, answer_delay=0.5, guard=0.05, host=None):
        from .native_rel import Deframer, Station
        from .upms1200_rel import encode_rel_frame
        if script is not None and station is not None:
            raise Protel7000CallInError("give the manager a script or a station, not both")
        self.script = (deque(encode_rel_frame(c, bytes(p)) for c, p in script)
                       if script is not None else None)
        self.station = station if station is not None or script is not None else Station()
        self.deframer = Deframer()
        self.answer_delay = answer_delay
        self.guard = guard
        self.last_dtmf = None
        self.answered_at = None
        self.bytes_seen = 0
        self.phone_frames = 0
        self.host = bytearray()
        # What the station's host answers with: `host(bytes)` -> bytes, the
        # manager behind the modem (protel_7000_session: KL5-Net's
        # ReplayManager). Queued on the station, so it rides the next reply.
        self.host_reply = host
        self.sent = []

    def service(self, machine, now):
        if self.answered_at is None and self.last_dtmf is not None:
            if machine.memory.ctu.control & 7 != 7 and now - self.last_dtmf > self.answer_delay * CPU_HZ:
                self.answered_at = now
                machine.line.schedule(now, NATIVE_ONE_HZ)

    def on_control(self, machine, cycle, value):
        if value & 7 == 7:
            self.last_dtmf = cycle
        if self.answered_at is None or value & 7 != 2:
            return
        data, _errors, _tones = decode_column_bytes(machine.native_column_events(), until=cycle)
        frames = self.deframer.feed(data[self.bytes_seen:])
        self.bytes_seen = len(data)
        reply = None
        for wire in frames:
            self.phone_frames += 1
            if self.station is not None:
                reply, delivered = self.station.receive(wire)
                self.host.extend(delivered)
                if delivered and self.host_reply is not None:
                    answer = self.host_reply(delivered)
                    if answer:
                        self.station.send(answer)
            elif self.script:
                reply = self.script.popleft()
        if reply is not None:
            start = cycle + int(self.guard * CPU_HZ)
            end = machine.line.native_bytes(start, reply)
            self.sent.append({"wire_hex": reply.hex().upper(), "start_cpu_cycle": start,
                              "end_cpu_cycle": end, "after_phone_frame": self.phone_frames})


class _7000ReceiveGPIO(G65SC151ReceiveGPIO):
    """The bench CTU plus RXC capture; a class swap keeps every latch."""


class Protel7000CallInMachine(Protel7000BenchMachine):
    """The bench machine with an RXC line, a manager and two write logs.

    The CPU, banks, clocks and keypad are the bench's. Added: an input (RXC,
    and its level on port C bit 7), passive logs of $F6 and $F7 writes, and
    first-hit landmarks.
    """

    COLUMN_LOG = 200_000

    def reset(self, *, retain_sram=False):
        super().reset(retain_sram=retain_sram)
        ctu = self.memory.ctu
        ctu.__class__ = _7000ReceiveGPIO
        ctu.rxc_level = 0
        ctu.rxc_transitions = 0
        ctu.row_capture = 0
        ctu.row_capture_valid = False
        self.line = None
        self.manager = None
        self.rxc_captures = 0
        self.column_writes = deque(maxlen=self.COLUMN_LOG)
        self.control_writes = deque(maxlen=4096)
        self.native_mode_cycle = None
        self.landmark_hits = {}
        self.landmark_counts = {}
        self.landmark_pcs = {pc: name for name, pc in self.find_landmarks().items()}

    def find_landmarks(self):
        """Name -> address of the landmarks this image is watched for."""
        return find_landmarks(self.rom)

    def connect_line(self, manager=None, line=None):
        """Attach a silent line (and optionally its far end) from now on.

        `line` replaces the tone line: anything with `advance(now)` returning
        RXC levels, and optionally `on_ctu_write(machine, cycle, address,
        value)` -- the PCM line below.
        """
        if self.line is not None:
            raise Protel7000CallInError("the 7000 line is already connected")
        self.line = line if line is not None else Protel7000Line(int(self.cpu.processorCycles))
        self.manager = manager
        self.memory.ctu.drive_port(COMPARATOR[0], 0, COMPARATOR[1],
                                   source="7000 line comparator (RXC level)")
        return self.line

    def _process_ctu_events(self, events):
        pc = self._step_pc
        name = self.landmark_pcs.get(pc)
        if name is not None:
            self.landmark_counts[name] = self.landmark_counts.get(name, 0) + 1
            if name not in self.landmark_hits:
                self.landmark_hits[name] = {"pc": "%04X" % pc, "instruction": self.instructions,
                                            "cpu_cycle": int(self.cpu.processorCycles)}
        for event in events:
            if event.get("kind") != "ctu-write":
                continue
            cycle = int(self.cpu.processorCycles)
            observer = getattr(self.line, "on_ctu_write", None)
            if observer is not None:
                # Before the logs: a PCM line renders the span up to this
                # write with the column state the write is about to replace.
                observer(self, cycle, event.get("address"), event["value"])
            if event.get("address") == REG_COLUMN_TX:
                self.column_writes.append((cycle, event["value"], pc))
            elif event.get("address") == REG_CONTROL:
                self.control_writes.append((cycle, event["value"], pc))
                if event["value"] == NATIVE_COLUMN_MODE and self.native_mode_cycle is None:
                    self.native_mode_cycle = cycle
                if self.manager is not None:
                    self.manager.on_control(self, cycle, event["value"])
        super()._process_ctu_events(events)

    def _advance_row_receive(self, cycles):
        super()._advance_row_receive(cycles)
        ctu = self.memory.ctu
        if cycles > 0 and ctu.communication_mode in PULSE_WIDTH_MODES:
            # Free-running down-count between RXC edges (data book); the
            # interval-timer mode is the base class's.
            ctu.row_counter = (ctu.row_counter - cycles * RECEIVE_COUNTS_PER_CYCLE) & 0xFFFF
        line = self.line
        if line is None:
            return
        now = int(self.cpu.processorCycles)
        if self.manager is not None:
            self.manager.service(self, now)
        for level in line.advance(now):
            ctu.drive_port(0xF2, level << 7, 0x80, source="7000 line comparator (RXC level)")
            if ctu.rxc_transition(level, source="7000 line"):
                self.rxc_captures += 1
                self.row_interrupt_pending = True

    def native_column_events(self):
        """Column writes from the one just before native mode was selected."""
        start = self.native_mode_cycle
        if start is None:
            return []
        events = list(self.column_writes)
        first = next((i for i, (c, _, _) in enumerate(events) if c >= start), len(events))
        # $AC7C writes the reload, then selects the mode: keep that tone.
        return events[max(0, first - 1):]

    def phone_frames(self):
        data, errors, tones = decode_column_bytes(self.native_column_events(),
                                                  until=int(self.cpu.processorCycles))
        frames, rest = split_rel_frames(data)
        return {"frames": frames, "trailing_hex": rest.hex().upper(),
                "framing_errors": errors,
                "tones": [{"cpu_cycle": c, "reload": "%02X" % v} for c, v in tones]}


def decode_column_bytes(events, *, cell_cycles=SERIALIZER_CELL_CYCLES, until=None):
    """UART-decode native column writes ($38 zero, $1E one) by their timing.

    Other reloads (the handshake tones) count as neither level and are
    returned separately. `until` is the cycle the writes are known up to: a
    character whose stop cell ends after it is still on its way out and is
    left for a later call, not read from levels that have not happened yet.
    Returns (bytes, stop-bit errors, tones).
    """
    timeline, tones = [], []
    for cycle, value, _pc in events:
        if value in (NATIVE_ZERO_RELOAD, NATIVE_ONE_RELOAD):
            level = int(value == NATIVE_ONE_RELOAD)
        else:
            tones.append((cycle, value))
            level = None
        if not timeline or timeline[-1][1] != level:
            timeline.append((cycle, level))

    cursor = [0]

    def level_at(t):
        # Monotonic within one byte; reset per start bit by the caller.
        i = cursor[0]
        while i + 1 < len(timeline) and timeline[i + 1][0] <= t:
            i += 1
        return timeline[i][1] if timeline and timeline[i][0] <= t else None

    data, errors, i = bytearray(), 0, 0
    while i < len(timeline):
        cycle, level = timeline[i]
        cursor[0] = i
        if level != 0 or level_at(cycle + cell_cycles // 2) != 0:
            i += 1
            continue
        if until is not None and cycle + int(9.5 * cell_cycles) > until:
            break
        bits = [level_at(cycle + int((n + 1.5) * cell_cycles)) for n in range(9)]
        if None in bits[:8]:
            i += 1
            continue
        data.append(sum(bit << n for n, bit in enumerate(bits[:8])))
        errors += bits[8] != 1
        end = cycle + int(9.5 * cell_cycles)
        while i < len(timeline) and timeline[i][0] < end:
            i += 1
    return bytes(data), errors, tones


def split_rel_frames(wire):
    """Split a byte stream after each FF A5 5A trailer; decode each frame."""
    from .upms1200 import UPMS1200Error
    from .upms1200_rel import decode_rel_frame
    frames, start = [], 0
    while True:
        end = wire.find(b"\xff\xa5\x5a", start)
        if end < 0:
            break
        raw = wire[start:end + 3]
        try:
            frame = decode_rel_frame(raw)
            frames.append({"wire_hex": raw.hex().upper(), "control": "%02X" % frame.control,
                           "payload_hex": frame.payload.hex().upper(), "crc_valid": True})
        except UPMS1200Error as exc:
            frames.append({"wire_hex": raw.hex().upper(), "error": str(exc), "crc_valid": False})
        start = end + 3
    return frames, wire[start:]


def _ten_digits(number, name):
    if not isinstance(number, str) or len(number) != 10 or not number.isdigit():
        raise Protel7000CallInError("%s must be ten ASCII digits" % name)
    return number


def _press_keys(machine, keypad, sequence, *, wait_steps, press_steps, release_steps):
    for key in sequence:
        if key not in KEY_SCAN_CODES:
            raise Protel7000CallInError("keys must be digits, star or hash")
        ready = machine.wait_for_key_input(wait_steps, key=key)["key_input_wait"]["ready"]
        if not ready:
            raise Protel7000CallInError("the ROM never polled for key %r (pc %04X)"
                                        % (key, machine.cpu.pc))
        keypad.press_key(key)
        machine.run_bounded(press_steps)
        keypad.release()
        machine.run_bounded(release_steps)


def program_7000(raw, *, ani="3025550123", manager_number="2125550142", manager=None,
                 line=None, key_press_steps=150_000, key_release_steps=100_000,
                 key_wait_steps=2_000_000, option_186=True, machine_factory=None,
                 extra_keys=""):
    """Reset -> keypad programming, stopping before `*#3`.

    PROGRAM (C6) low through boot and released before the keys, off-hook on
    `$2D.1`, line sense `$24.2` high from reset, the 300-cycle clock fixture,
    then `00<ani>*`, `25<manager>*`, `1861*` (`1860*` with option_186
    False), then `extra_keys` (say `1330*`, register 133: 300 bps; the
    session bench keys its security code here, `291<code>*`). The line (and
    `manager`, if any) is connected from reset. `machine_factory(raw)` makes
    the machine (default this module's Protel7000CallInMachine; the live line
    passes its untraced subclass, the module bench one with more of the board
    fitted). Returns (machine, keypad, programmed).
    """
    _ten_digits(ani, "ani")
    _ten_digits(manager_number, "manager_number")
    machine = (machine_factory or Protel7000CallInMachine)(raw)
    machine.enable_clocks(300)
    keypad = machine.enable_raw_keypad()
    ctu, bus = machine.memory.ctu, machine.memory
    ctu.drive_port(0xF2, 0, PROGRAM[1], source="7000 PROGRAM candidate (C6 low)")
    bus.drive_status_input(HOOK[0], 0, HOOK[1], "7000 off-hook candidate; physical wiring unverified")
    bus.drive_status_input(LINE_SENSE[0], LINE_SENSE[1], LINE_SENSE[1],
                           "7000 line sense: $24.2 high or the timer at $E414 hangs up")
    machine.connect_line(manager, line)
    machine.run_bounded(2_000_000)
    ctu.release_port(0xF2, PROGRAM[1], source="7000 PROGRAM released before keys")
    _press_keys(machine, keypad, "00" + ani + "*" + "25" + manager_number + "*"
                + ("1861*" if option_186 else "1860*") + extra_keys,
                wait_steps=key_wait_steps, press_steps=key_press_steps,
                release_steps=key_release_steps)
    status = machine.memory.configuration_status(expected_ani=ani,
                                                 expected_manager=manager_number)
    numbers = status["reporting_numbers"]
    programmed = {"checksum_valid": status["checksum_valid"],
                  "reporting_checksum_valid": numbers["checksum_valid"],
                  "ani_matches": numbers["ani"]["matches_expected"],
                  "manager_matches": numbers["manager"]["matches_expected"],
                  "option_186": status["options"]["fsk_1200"]["enabled"]}
    return machine, keypad, programmed


def dial_call_in(machine, keypad, *, until, call_steps=20_000_000, key_press_steps=150_000,
                 key_release_steps=100_000, key_wait_steps=2_000_000):
    """`$10.7` high, `*#3`, then run in 2M-instruction slices until `until()`
    is true, the line is lost, or `call_steps` have run."""
    if type(call_steps) is not int or not 1 <= call_steps <= 60_000_000:
        raise Protel7000CallInError("call_steps must be 1..60000000")
    machine.memory.drive_status_input(ANI_BRANCH[0], ANI_BRANCH[1], ANI_BRANCH[1],
                                      "7000 $10.7 high: the *#3 branch that plays the ANI and calls in")
    _press_keys(machine, keypad, "*#3", wait_steps=key_wait_steps, press_steps=key_press_steps,
                release_steps=key_release_steps)
    before = machine.instructions
    while machine.instructions - before < call_steps:
        result = machine.run_bounded(min(MAX_STEPS, call_steps - (machine.instructions - before)))
        if result["stop_reason"] != "instruction-budget":
            break
        if "line_lost" in machine.landmark_hits or until():
            break


def program_and_call_in(raw, *, ani="3025550123", manager_number="2125550142",
                        script=None, station=None, key_press_steps=150_000,
                        key_release_steps=100_000, key_wait_steps=2_000_000,
                        call_steps=20_000_000, stop_after_frames=3):
    """Reset -> keypad programming -> `*#3` -> native call-in, all in the ROM.

    Programming is program_7000's. Then `$10.7` high and `*#3`. The manager
    answers with mark after the DTMF and replies to each phone frame from
    `station` (a fresh native_rel.Station unless one is given) or, for raw
    experiments, from `script`. Stops when the phone has sent
    `stop_after_frames` complete frames, or after `call_steps`. The default
    three are the empty opener, the call-in, and the phone's answer to the
    station's acknowledgement.
    """
    if type(call_steps) is not int or not 1 <= call_steps <= 60_000_000:
        raise Protel7000CallInError("call_steps must be 1..60000000")
    peer = Protel7000Manager(script, station=station)
    keying = dict(key_press_steps=key_press_steps, key_release_steps=key_release_steps,
                  key_wait_steps=key_wait_steps)
    machine, keypad, programmed = program_7000(raw, ani=ani, manager_number=manager_number,
                                               manager=peer, **keying)
    dial_call_in(machine, keypad, call_steps=call_steps,
                 until=lambda: peer.phone_frames >= stop_after_frames, **keying)
    return machine, call_in_report(machine, programmed)


def call_in_report(machine, programmed=None):
    phone = machine.phone_frames()
    from kl5core.xnetproto import decode, parse_callin
    callin = next((f for f in phone["frames"] if f.get("crc_valid") and f["payload_hex"]), None)
    payload = bytes.fromhex(callin["payload_hex"]) if callin else b""
    # The REL payload is an ordinary XNet packet: T, length, type, data,
    # one's-complement checksum -- the same `!` the 4000/8000 sends at 300.
    def xnet_view(data):
        packets, skipped, _ = decode(data)
        if not packets:
            return None
        out = {"type": packets[0].type, "payload_bytes": len(packets[0].payload),
               "skipped_bytes": skipped, "packets": len(packets)}
        if packets[0].type == "!":
            out["call_in"] = parse_callin(packets[0].payload)
        return out

    xnet = xnet_view(payload)
    manager = machine.manager
    host = bytes(manager.host) if manager is not None else b""
    modes = [{"cpu_cycle": c, "value": "%02X" % v, "pc": "%04X" % pc}
             for c, v, pc in machine.control_writes if v in (NATIVE_COLUMN_MODE, 0x62)][:8]
    return {
        "schema": 1, "revision": machine.revision,
        "scope": "original 7000 ROM from reset to its native FSK call-in; emulator only",
        "instructions": machine.instructions, "cpu_cycles": int(machine.cpu.processorCycles),
        "pc": "%04X" % machine.cpu.pc,
        "programmed": programmed,
        "landmarks": {name: machine.landmark_hits.get(name) for name in
                      sorted(set(machine.landmark_pcs.values()))},
        "native_mode_selected": machine.native_mode_cycle is not None,
        "native_mode_cpu_cycle": machine.native_mode_cycle,
        "mode_writes": modes,
        "phone_frames": phone["frames"], "phone_framing_errors": phone["framing_errors"],
        "handshake_tones": phone["tones"],
        "manager_frames": list(machine.manager.sent) if machine.manager else [],
        "manager_answered_cpu_cycle": machine.manager.answered_at if machine.manager else None,
        "call_in_payload_hex": payload.hex().upper(),
        "call_in_payload_ascii": "".join(chr(b) if 32 <= b < 127 else "." for b in payload),
        "xnet": xnet,
        # What the software UPMS (native_rel.Station) hands its host: the
        # bytes KL5-Net would read from a 7000 calling in at native 1200.
        "station_host_hex": host.hex().upper(),
        "station_host_xnet": xnet_view(host),
        "station": manager.station.snapshot() if manager is not None and manager.station else None,
        "rxc_captures": machine.rxc_captures,
        "inputs": {"line_sense": "$24.2 high from reset", "ani_branch": "$10.7 high before *#3",
                   "hook": "$2D.1 low", "program": "C6 low through boot",
                   "comparator": "C7 follows RXC", "receive_counts_per_cpu_cycle": RECEIVE_COUNTS_PER_CYCLE,
                   "answer": "native mark %.1f Hz" % NATIVE_ONE_HZ,
                   "manager_cell_cpu_cycles": NATIVE_CELL_CYCLES},
        "capabilities": {"physical_board_decode_verified": False, "physical_waveform_verified": False,
                         "native_fsk_call_in_emulated": bool(xnet and xnet["type"] == "!")},
    }


# ---------------------------------------------------------------------------
# The same call-in with audio on the line: the 7000's column output rendered
# to 8 kHz PCM, the software UPMS1200 (native_modem.Call) answering it, and
# Call's PCM back into RXC through a zero-crossing comparator.

PCM_RATE = 8000
PCM_CHUNK = 160                    # 20 ms: an AudioSocket/RTP frame
# Sample n after the answer is at answer + n * OSC / (4 * RATE) CPU cycles.
PCM_LIMIT_CYCLES = 30_000_000      # UPMSColumnPCM's window: about 33 s of call


class PCMManager:
    """The manager behind the modem: records what it is handed.

    `reply`, if given, goes to `Call.send` once, as soon as a whole XNet
    packet has arrived -- a short answer, to see it reach the phone as a
    REL frame. Otherwise it sends nothing.
    """

    def __init__(self, reply=None):
        self.received = bytearray()
        self.arrivals = []           # (sample index after answer, bytes hex)
        self.reply = bytes(reply) if reply else None
        self.replied_at = None

    def deliver(self, call, sample, data):
        if not data:
            return
        self.received.extend(data)
        self.arrivals.append((sample, data.hex().upper()))
        if self.reply is not None and self.replied_at is None:
            from kl5core.xnetproto import decode
            packets, _skipped, _rest = decode(bytes(self.received))
            if packets:
                call.send(self.reply)
                self.replied_at = sample


class Protel7000PCMLine:
    """A four-wire audio line between the 7000 and a native_modem.Call.

    Phone to manager: the CTU's column output, sampled by the UPMS column
    model (upms1200_pcm.UPMSColumnPCM over UPMSColumnTone: the data book's
    formula, 26-step phase, ideal sine, column modes only -- DTMF and the
    receive modes are silence). Every 160 samples go to `call.audio()` the
    moment the 7000's cycles have passed the last of them.

    Manager to phone: what `call.audio()` returns for chunk k is played over
    chunk k+1 (one frame of latency, the least a packet line can have),
    through the UPMS's causal zero-crossing comparator
    (upms1200_pcm_stream.UPMSCausalPCMComparator): each crossing becomes an
    RXC edge, and port C bit 7 follows it, at the comparator's own deadline.
    Digital silence makes no edge; the comparator holds its last level.

    The call is answered -- `Call` is created and the PCM starts --
    `answer_delay` seconds after the last DTMF tone ends (the CTU leaving
    mode 7, armed by `arm()` so a programming beep is not a call): the
    switch connecting the dialled call. The 7000 keys each digit for 0.16 s
    with 0.16 s between, so the delay must be longer than that gap. Nothing is echoed: AudioSocket is four-wire
    and the ATA's hybrid is not modelled.
    """

    def __init__(self, manager=None, *, answer_delay=0.5, call_factory=None,
                 keep_pcm_seconds=40):
        if not 0.2 <= answer_delay <= 30:
            raise Protel7000CallInError("answer_delay must be 0.2..30 s: the 7000 pauses "
                                        "0.16 s between digits")
        self.manager = manager if manager is not None else PCMManager()
        self.answer_delay = answer_delay
        self.call_factory = call_factory
        self.keep_samples = int(keep_pcm_seconds * PCM_RATE)
        self.call = None
        self.armed = False
        self.last_dtmf = None
        self.answered_at = None
        self.mode = 0
        self.reload = NATIVE_ONE_RELOAD
        self.at = 0                  # cycles after the answer rendered so far
        self.chunks = 0
        self.edges = deque()
        self.edges_delivered = 0
        self.phone_pcm = bytearray()
        self.manager_pcm = bytearray()
        self.finished = None

    # -- time ----------------------------------------------------------------
    def arm(self):
        """Answer the next call dialled from now on (not a programming beep)."""
        self.armed = True
        self.last_dtmf = None

    @staticmethod
    def sample_cycle(index):
        """Cycles after the answer of sample `index`, rounded up."""
        return -(-index * OSC_HZ // (4 * PCM_RATE))

    def on_ctu_write(self, machine, cycle, address, value):
        if address == REG_CONTROL:
            if self.mode == 7 and value & 7 != 7 and self.armed:
                self.last_dtmf = cycle      # a DTMF tone has just ended
            if self.call is not None:
                self._render(cycle)
            self.mode = value & 7
        elif address == REG_COLUMN_TX:
            if self.call is not None:
                self._render(cycle)
            self.reload = value

    def advance(self, now):
        """The tone line's interface: move to `now`, return RXC levels."""
        if self.finished is not None:
            return []
        if self.call is None:
            if (self.last_dtmf is not None and self.mode != 7
                    and now - self.last_dtmf > self.answer_delay * CPU_HZ):
                self._answer(now)
            return []
        rel = now - self.answered_at
        if rel >= PCM_LIMIT_CYCLES - 1000:
            self.finished = "PCM window full (%d cycles)" % PCM_LIMIT_CYCLES
            return []
        while rel >= self.sample_cycle((self.chunks + 1) * PCM_CHUNK):
            self._chunk()
        out = []
        while self.edges and self.edges[0][0] <= now:
            out.append(self.edges.popleft()[1])
            self.edges_delivered += 1
        return out

    # -- inside --------------------------------------------------------------
    def _answer(self, now):
        from .native_modem import Call
        from .upms1200_pcm_stream import UPMSCausalPCMComparator, UPMSColumnPCMStream
        from .upms1200_tone import UPMSColumnTone
        self.answered_at = int(now)
        self.call = (self.call_factory or Call)()
        self.tone = UPMSColumnTone(2)
        # The startup polarity native_column_pcm uses; a fixture, not measured.
        self.tone.phase_step = 13
        self.column = UPMSColumnPCMStream(0, PCM_LIMIT_CYCLES, sample_rate=PCM_RATE,
                                          queue_samples=6400)
        self.comparator = UPMSCausalPCMComparator(0, sample_rate=PCM_RATE, initial_level=0)
        self.initial_level = None
        # Our audio for chunk k is played over chunk k+1.
        self.comparator.skip(PCM_CHUNK)

    def _render(self, cycle):
        rel = int(cycle) - self.answered_at
        if rel <= self.at:
            return
        mode = self.mode if self.mode in (4, 5, 6) else 0
        self.column.observe_span(self.at, rel - self.at, self.tone, mode, self.reload)
        self.tone.advance(self.at, rel - self.at, mode, self.reload)
        self.at = rel

    def _chunk(self):
        import struct
        end = self.sample_cycle((self.chunks + 1) * PCM_CHUNK)
        self._render(self.answered_at + end)
        pcm = self.column.read_pcm(PCM_CHUNK)
        if len(pcm) != 2 * PCM_CHUNK:
            raise Protel7000CallInError("column PCM short: %d samples" % (len(pcm) // 2))
        samples = struct.unpack("<%dh" % PCM_CHUNK, pcm)
        data, ours = self.call.audio(samples)
        self.manager.deliver(self.call, self.chunks * PCM_CHUNK, data)
        if len(ours) != PCM_CHUNK:
            raise Protel7000CallInError("the modem returned %d samples for %d" % (len(ours), PCM_CHUNK))
        if len(self.phone_pcm) < 2 * self.keep_samples:
            self.phone_pcm.extend(pcm)
            self.manager_pcm.extend(struct.pack("<%dh" % PCM_CHUNK, *ours))
        for value in ours:
            edge = self.comparator.sample(max(-32768, min(32767, int(value))))
            if edge is not None:
                self.edges.append((self.answered_at + edge[0], edge[1]))
        self.chunks += 1

    def report(self):
        call = self.call.snapshot() if self.call is not None else None
        return {"answered_cpu_cycle": self.answered_at, "chunks": self.chunks,
                "seconds": round(self.chunks * PCM_CHUNK / PCM_RATE, 3),
                "rxc_edges_delivered": self.edges_delivered, "finished": self.finished,
                "call": call,
                "column_pcm": self.column.report() if self.call is not None else None,
                "comparator": ({k: v for k, v in self.comparator.report().items()
                                if k != "recent_crossings"} if self.call is not None else None)}


def program_and_call_in_pcm(raw, *, ani="3025550123", manager_number="2125550142",
                            manager=None, answer_delay=0.5, call_factory=None,
                            call_steps=30_000_000, stop_after_frames=3, machine=None,
                            keypad=None, programmed=None):
    """The call-in end to end through the software modem's audio.

    Programming is program_7000's (or pass `machine`, `keypad`, `programmed`
    from an earlier program_7000 to skip it). The line is a
    Protel7000PCMLine; `manager` (a PCMManager unless given) records what
    the modem hands it. `call_factory` makes the answering modem; None is
    native_modem.Call. Anything with Call's audio()/send()/snapshot()
    will do -- protel_automodem.AutoCall, say. Stops once the phone has sent `stop_after_frames`
    frames and the manager has a whole XNet packet, or the line is lost.
    """
    line = Protel7000PCMLine(manager, answer_delay=answer_delay, call_factory=call_factory)
    if machine is None:
        machine, keypad, programmed = program_7000(raw, ani=ani, manager_number=manager_number,
                                                   line=line)
    else:
        # A machine from program_7000 with no manager has a silent tone line.
        if machine.manager is not None or not isinstance(machine.line, Protel7000Line):
            raise Protel7000CallInError("give a machine programmed with a silent line")
        machine.line = line
    line.arm()

    def done():
        if line.finished is not None:
            return True
        return (len(machine.phone_frames()["frames"]) >= stop_after_frames
                and pcm_manager_xnet(line.manager.received) is not None)

    dial_call_in(machine, keypad, call_steps=call_steps, until=done)
    return machine, pcm_call_in_report(machine, programmed)


def pcm_manager_xnet(data):
    from kl5core.xnetproto import decode, parse_callin
    packets, skipped, _ = decode(bytes(data))
    if not packets:
        return None
    out = {"type": packets[0].type, "payload_bytes": len(packets[0].payload),
           "skipped_bytes": skipped, "packets": len(packets)}
    if packets[0].type == "!":
        out["call_in"] = parse_callin(packets[0].payload)
    return out


def pcm_call_in_report(machine, programmed=None):
    line = machine.line
    phone = machine.phone_frames()
    callin = next((f for f in phone["frames"] if f.get("crc_valid") and f["payload_hex"]), None)
    sent = bytes.fromhex(callin["payload_hex"]) if callin else b""
    received = bytes(line.manager.received)
    answered = line.answered_at

    def after_answer(name):
        hit = machine.landmark_hits.get(name)
        if hit is None or answered is None:
            return None
        return round((hit["cpu_cycle"] - answered) / CPU_HZ, 4)

    return {
        "schema": 1, "revision": machine.revision,
        "scope": "original 7000 ROM, its column output as 8 kHz PCM into native_modem.Call "
                 "and Call's PCM back on RXC; emulator only",
        "instructions": machine.instructions, "cpu_cycles": int(machine.cpu.processorCycles),
        "pc": "%04X" % machine.cpu.pc, "programmed": programmed,
        "landmarks": {name: machine.landmark_hits.get(name) for name in
                      sorted(set(machine.landmark_pcs.values()))},
        "landmark_counts": dict(machine.landmark_counts),
        "seconds_after_answer": {name: after_answer(name) for name in
                                 ("answer_wait", "native_entry", "receive_setup",
                                  "receive_carrier_found", "receive_crc_passed", "line_lost")},
        "native_mode_cpu_cycle": machine.native_mode_cycle,
        "phone_frames": phone["frames"], "phone_framing_errors": phone["framing_errors"],
        "handshake_tones": phone["tones"],
        "phone_call_in_payload_hex": sent.hex().upper(),
        "manager_received_hex": received.hex().upper(),
        "manager_arrivals": list(line.manager.arrivals),
        "manager_xnet": pcm_manager_xnet(received),
        "byte_exact": bool(sent) and received == sent,
        "manager_replied_at_sample": line.manager.replied_at,
        "line": line.report(),
        "rxc_captures": machine.rxc_captures,
        "inputs": {"line_sense": "$24.2 high from reset", "ani_branch": "$10.7 high before *#3",
                   "hook": "$2D.1 low", "program": "C6 low through boot",
                   "comparator": "C7 follows RXC; RXC from zero crossings of Call's PCM",
                   "receive_counts_per_cpu_cycle": RECEIVE_COUNTS_PER_CYCLE,
                   "answer": "native_modem.Call created %.2f s after the last DTMF tone ends"
                             % line.answer_delay,
                   "transmit_pcm": "UPMS column model, ideal 26-step sine, column modes only"},
        "capabilities": {"physical_board_decode_verified": False, "physical_waveform_verified": False,
                         "hybrid_echo_modelled": False},
    }
