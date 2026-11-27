"""Protel 2000 (DD4318): the 7000's board model, the 7000's code, a 73K modem.

Until 2026-10-06 the 2000 was debugger-only: no ROM in the repo, no board
model, and the generic loader stopped it at its first I/O write. Read with
the 7000 beside it, the DD4318-33-69A program is the 7000 codebase with the
native FSK path taken out:

- the same reset ($FFEE -> $8002), the same first writes ($F2, then the
  `$22` bank selector) and the same fixed-bank layout (file $0000-$7FFF is
  CPU $8000-$FFFF), so the 7000 bench's provisional bank decode runs it
  unchanged to the same `$EFF4` power-down the newer 7000 images reach;
- the same keypad reader (`$29` five bits, `$24.0` strobe, the 7000's scan
  table), configuration window ($1000-$2CFF, seed $AAAA) and reporting
  numbers ($105A ANI, $1060 manager);
- the same call path to the answer wait, and then the 7000's *standard*
  branch only: DD7018-356 `$87BE JMP $A251` is DD4318 `$87D6 JMP $A35F`.
  There is no option-186 test and no native serializer in this image.

The standard branch drives a 73K-family modem through CTU port B with the
DD8822's serial-control wiring (PB0-2 address, PB4 EXCLK, PB5 RD, PB6 WR,
PB7 DATA; `$ADB1` writes, `$ADE7` reads), which protel_modem_control already
models.

The 2000's EPROM is 128 KiB of program and nothing else: its upper half is
erased. The prompts live on a separate chip. John supplied one, labelled
"CDX333 27C010 voice", and it is byte-for-byte the upper (voice) half of the
4000/8000 and 7000 EPROMs. compose_image() puts the two together into the
7000's 256 KiB layout, so the bench's `$x8` prompt-ROM selector reads it.
Which chip a real 2000 board carries is not established; the voice ROM is a
named input, never assumed.

Everything here is emulator evidence. No 2000 board has been measured.
"""

from __future__ import annotations

import hashlib
import math

from . import protel_7000_bench as bench
from .protel_7000_bench import Protel7000BenchError, Protel7000BenchMachine

PROGRAM_SIZE = 0x20000
IMAGE_SIZE = 0x40000

# Exact program images: sha256 -> revision.
KNOWN_PROGRAMS = {
    "93dad6b4dcd3eaa5ea39b3d725d2b8b7e3c157a44ec04c8c334a25cfcf9786f1": "DD4318-33-69A",
}
# Exact voice images: sha256 -> label. The CDX333 chip, and the identical
# voice half every 4000/8000 and 7000 image in the repo carries.
KNOWN_VOICE = {
    "a90c7f232fb8af48c77b3a5f8b4a16d928de3673f794f6d6cb6bb929d33ac34b": "CDX333 27C010 voice",
}

# Landmark PCs, each found by the 7000 routine's own bytes (protel_7000_bench
# keys its observers by revision; the 2000's are registered below).
CONFIGURATION_CHECK_RETURN = 0x8542
CONFIGURATION_BOOT_BRANCHES = (0x8549, 0x854E)
REPORTING_CHECK_RETURN = 0xC538
KEY_READ_RETURN = 0xC642
KEY_WAIT_PCS = (0xC62E, 0xC649, 0xC67A)


class Protel2000Error(Protel7000BenchError):
    pass


def _sha(raw):
    return hashlib.sha256(bytes(raw)).hexdigest()


def compose_image(program, voice=None):
    """The 7000's 256 KiB layout from a 2000 program and an optional voice ROM.

    Program first (fixed bank and `$x0` banks), voice at $20000 (the `$x8`
    selector). Without a voice ROM the upper half is erased ($FF): the
    prompts then read as blank rather than as some other chip's.
    """
    program = bytes(program)
    if len(program) != PROGRAM_SIZE or _sha(program) not in KNOWN_PROGRAMS:
        raise Protel2000Error("2000 program must be one of the exact supplied 128 KiB images")
    if voice is None:
        tail = b"\xff" * (IMAGE_SIZE - PROGRAM_SIZE)
    else:
        tail = bytes(voice)
        if len(tail) != IMAGE_SIZE - PROGRAM_SIZE or _sha(tail) not in KNOWN_VOICE:
            raise Protel2000Error("2000 voice ROM must be the exact supplied 128 KiB CDX333 image")
    return program + tail


def identify(raw):
    """(revision, voice label or None) for a composed image, else None."""
    raw = bytes(raw)
    if len(raw) != IMAGE_SIZE:
        return None
    revision = KNOWN_PROGRAMS.get(_sha(raw[:PROGRAM_SIZE]))
    if revision is None:
        return None
    tail = raw[PROGRAM_SIZE:]
    if tail == b"\xff" * len(tail):
        return revision, None
    label = KNOWN_VOICE.get(_sha(tail))
    return (revision, label) if label else None


def _register(revision):
    # The bench's passive observers and key-poll waits look their PCs up by
    # revision. Registering the 2000's here keeps protel_7000_bench.py
    # untouched (another thread owns it) while the 2000 gets the same checks.
    bench.CONFIGURATION_CHECK_RETURNS.setdefault(revision, CONFIGURATION_CHECK_RETURN)
    bench.CONFIGURATION_BOOT_BRANCHES.setdefault(revision, CONFIGURATION_BOOT_BRANCHES)
    bench.REPORTING_CHECK_RETURNS.setdefault(revision, REPORTING_CHECK_RETURN)
    bench.KEY_READ_RETURNS.setdefault(revision, KEY_READ_RETURN)
    bench.KEY_WAIT_PCS.setdefault(revision, KEY_WAIT_PCS)


for _revision in KNOWN_PROGRAMS.values():
    _register(_revision)


class Protel2000BenchMachine(Protel7000BenchMachine):
    """The 7000 bench machine, gated on a composed 2000 image instead."""

    @staticmethod
    def supports(raw):
        return identify(raw) is not None

    def __init__(self, raw):
        found = identify(raw)
        if found is None:
            raise Protel2000Error("2000 bench requires compose_image() of the exact supplied ROMs")
        # Skip the 7000 gate; run the common machine's own init.
        try:
            super(Protel7000BenchMachine, self).__init__(raw, profile="research")
        except bench.DD8822MachineError as exc:
            raise Protel2000Error(str(exc)) from exc
        self.revision, self.voice = found
        if self.image.vector("reset") != 0x8002:
            raise Protel2000Error("2000 reset dispatch does not match the image identity")


# ---------------------------------------------------------------------------
# A 2000 with its modem: the 7000 bench's board plus the DD8822's 73K212L.
#
# The call path after the dial is the DD8822's, routine for routine (found by
# their own bytes): the receive-tone wait ($D706 there, $D2FD here), the
# modem handshake ($AB6E / $A35F), the carrier gate ($ABAC / $A39D), the
# PB3 transmitter and PC0 receiver in the serial NMI ($B6F0.. / $AFA2..),
# the session end ($86DA / $87DB). So the DD8822's modem parts -- the
# 73K212L on port B, PCM in on PC0, PB3 audio out, the serial NMI clock --
# are attached here unchanged, and the DD8822's LineSequencer drives a call.

from .protel_devices import SSI73K212L
from .protel_external_clock import DD8822ExternalClock, DD8822ModemClock
from .protel_modem_data import Protel73K212LDataPlane
from .protel_modem_pcm import DD8822ModemPCM
from .protel_modem_tx import DD8822ModemTX
from .protel_receive import PULSE_WIDTH_MODES
from .protel_rxc import Protel4000ReceiveGPIO
from .protel_rxc_pcm import DD8822RXCPCM
from .protel_7000_bench import Protel7000Bus, _7000VoiceClock
from .protel_hw import REG_PORT_B
from .protel_modem_serial import ProtelAsyncSerialBridge
from .virtual_audio import CPU_HZ, RATE
from collections import deque

# The line parts pace 8 kHz samples by virtual_audio.CPU_HZ, OSC/2, the
# DD8822's clock. The 2000's divider is not established: the 7000's OSC/4
# rests on its native serializer, which the 2000 does not have. What the
# 2000's call path does pin is the receive counter: at one count per CPU
# cycle here (OSC/2 counts a second, the rate the 7000 bench needs) the
# receive-tone wait accepts Bell's 2225 Hz answer tone, the far end's own
# answer modem. If the CPU really runs at OSC/4, the firmware's own delays
# are twice as long in seconds as they are here.
RECEIVE_COUNTS_PER_CYCLE = 1
VOICE_CLOCK_CYCLES = 300
SERIAL_CLOCK_CYCLES = 1491     # 1200 Hz at OSC/2: four samples a bit at 300

LANDMARKS = {
    0x93FD: "keypad manager request",       # *#3: the $10.7 ANI branch
    0x94B3: "call-in command",
    0xD2FD: "outgoing receive-tone wait",   # DD8822 $D706, 7000 $DC36
    0x878D: "outgoing receive-tone wait returned",
    0xA35F: "modem handshake",              # DD8822 $AB6E
    0xA39D: "carrier-gated handshake continued",  # DD8822 $ABAC
    0x87DB: "session end",                  # DD8822 $86DA
    0xDBFC: "line lost",                    # the $E414-style line-sense timeout
    0xEFF4: "shutdown",
}
SESSION_END_PC = 0x87DB
SHUTDOWN_PC = 0xEFF4
UART_TX_START_PC = 0xAFA2               # DD8822 $B6F0
UART_TX_DATA_PCS = frozenset((0xAFB8, 0xAFBC))   # DD8822 $B706/$B70A
# Inputs, as (address, mask, value): the 7000 call-in's, unchanged.
LINE_SENSE = (0x24, 0x04, 0x04)        # line present, or the timer hangs up
ANI_BRANCH = (0x10, 0x80, 0x80)        # *#3 plays the ANI and calls in
HOOK = (0x2D, 0x02, 0x00)              # off-hook
PROGRAM_PIN = (0xF2, 0x40)             # C6 low through boot: PROGRAM


class _UARTObserver:
    """PB3 frames from the 2000's serial NMI, as DD8822XnetUARTObserver
    counts them at that board's addresses. Observation only."""

    def __init__(self):
        self.pending = []
        self.total_frames = self.valid_frames = self.framing_errors = 0
        self.data = bytearray()

    def observe(self, pc, events):
        if pc != UART_TX_START_PC and pc not in UART_TX_DATA_PCS:
            return
        writes = [e for e in events if e.get("kind") == "ctu-write"
                  and e.get("address") == REG_PORT_B]
        if not writes:
            return
        bit = (int(writes[-1]["value"]) >> 3) & 1
        if pc == UART_TX_START_PC:
            self.pending = [bit]
        elif self.pending:
            self.pending.append(bit)
        if len(self.pending) == 10:
            row = ProtelAsyncSerialBridge.decode_frame(self.pending)
            self.pending = []
            self.total_frames += 1
            if row["valid"]:
                self.valid_frames += 1
                self.data.append(row["value"])
            else:
                self.framing_errors += 1


_TAPS = 8                       # windowed-sinc support, samples each side


def _sinc_at(window, t):
    """Band-limited value of `window` (2*_TAPS samples) at fractional index t."""
    total = 0.0
    for n, value in enumerate(window):
        x = t - n
        if x == 0:
            total += value
            continue
        w = 0.5 + 0.5 * math.cos(math.pi * x / (_TAPS + 0.5))   # Hann taper
        total += value * w * math.sin(math.pi * x) / (math.pi * x)
    return total


class InterpolatingRXCPCM(DD8822RXCPCM):
    """The PCM comparator with its crossings placed between samples.

    DD8822RXCPCM switches RXC at the sample on the far side of a zero
    crossing, so every interval it times is a whole number of 125 us
    samples. Bell's 2225 Hz answer tone is 1.8 samples a half period, timed
    that way as 1 or 2 -- +/-40% -- and the 2000's receive-tone wait, which
    wants 24 of 32 periods in its band, never accepts it (measured: 8 s of
    ideal 2225 Hz PCM, no match). A straight line between the two samples
    is still 3-4% out at that tone. Here the crossing is found on the
    band-limited signal the samples stand for (a windowed sinc over
    _TAPS samples each side), and RXC switches a fixed _TAPS + 1 samples
    after it, so every interval is kept. The UPMS comparator on the 7000's
    PCM line places its crossings between samples for the same reason.
    """

    SOURCE = 'explicit 8 kHz PCM/RXC comparator, band-limited crossings'
    DELAY_SAMPLES = _TAPS + 1

    def __init__(self, machine, sample_c7=False):
        super().__init__(machine, sample_c7)
        self.window = deque(maxlen=2 * _TAPS)
        self.window_start = None        # cycle of window[0]
        self.pending = deque()

    def service(self, machine):
        with self.lock:
            if self.completion_reason is not None:
                return
            if machine.memory.ctu is not self.ctu:
                self.complete(machine, 'machine replaced or reset')
                return
            now = machine.cpu.processorCycles
            while self.pending and self.pending[0][0] <= now:
                self._edge(machine, self.pending.popleft()[1])
            if self.next_cycle is None:
                if not self.samples:
                    return
                self.next_cycle = now + CPU_HZ / RATE
            if now < self.next_cycle:
                return
            period = CPU_HZ / RATE
            if not self.samples:
                self.underruns += 1
                self.next_cycle = None
                self.active = False
                self.window.clear()
                return
            at = self.next_cycle
            if now - self.next_cycle >= period:
                self.next_cycle = now + period
                self.window.clear()         # a jump: no signal to draw across it
            else:
                self.next_cycle += period
            sample = self.samples.popleft()
            self.consumed_samples += 1
            if not self.ctu.pulse_width_receive_active:
                self.active = False
                self.window.clear()
                return
            self.active = True
            self.window.append(sample)
            if len(self.window) < 2 * _TAPS:
                return
            self.window_start = at - (2 * _TAPS - 1) * period
            a, b = self.window[_TAPS - 1], self.window[_TAPS]
            if a == 0 or b == 0 or (a > 0) == (b > 0):
                return                      # silence holds the level
            window = list(self.window)
            lo, hi = float(_TAPS - 1), float(_TAPS)
            va = _sinc_at(window, lo)
            for _ in range(12):
                mid = (lo + hi) / 2
                vm = _sinc_at(window, mid)
                if (vm > 0) == (va > 0):
                    lo, va = mid, vm
                else:
                    hi = mid
            crossing = self.window_start + (lo + hi) / 2 * period
            self.pending.append((crossing + self.DELAY_SAMPLES * period, int(b > 0)))

    def _edge(self, machine, level):
        if level == self.level:
            return
        self.level = level
        if self.sample_c7:
            self.ctu.drive_port(0xF2, level * 0x80, 0x80, source=self.SOURCE)
        previous = self.ctu.rxc_transitions
        if self.ctu.rxc_transition(level, source=self.SOURCE):
            machine.row_interrupt_pending = True
            self.captures += 1
        self.edges += self.ctu.rxc_transitions - previous

    def quiet_until(self, machine, now):
        due = super().quiet_until(machine, now)
        return min(due, self.pending[0][0]) if self.pending else due

    def complete(self, machine, reason):
        with self.lock:
            self.pending.clear()
        super().complete(machine, reason)


class Protel2000Bus(Protel7000Bus):
    """The 7000 bench bus with a 73K212L behind port B, as on the DD8822."""

    def __init__(self, image, trace):
        super().__init__(image, trace)
        self.devices = type("Devices", (), {})()
        self.devices.modem = SSI73K212L(trace)
        self.modem_data = Protel73K212LDataPlane(self.devices.modem, trace)
        self.ctu = Protel4000ReceiveGPIO(self.devices.modem, trace)
        self.modem_control = self.ctu.modem_control

    def release_status_input(self, address, mask):
        row = self.external_inputs.get(int(address))
        if row is not None:
            row["mask"] &= ~int(mask) & 0xFF
            if not row["mask"]:
                del self.external_inputs[int(address)]


class Protel2000LineMachine(Protel2000BenchMachine):
    """A 2000 that can make a call: the line-machine interface LineSequencer
    drives (protel_firmware_line), on the 2000's board."""

    SESSION_END_PC = SESSION_END_PC

    def reset(self, *, retain_sram=False):
        for name in ("modem_tx", "rxc_pcm", "modem_pcm"):
            source = getattr(self, name, None)
            if source is not None:
                (source.complete("machine reset") if name == "modem_tx"
                 else source.complete(self, "machine reset"))
        old_sram = self.memory.sram if retain_sram and self.memory is not None else None
        super().reset(retain_sram=retain_sram)
        bus = Protel2000Bus(self.image, self.trace)
        if old_sram is not None:
            bus.sram = old_sram
        bus.machine = self
        self.memory = bus
        self.cpu.memory = bus
        self.external_clock = None
        self.rxc_pcm = self.modem_pcm = self.modem_tx = None
        self.rxc_captures = 0
        self.landmark_hits = {}
        self.landmark_counts = {}
        self.xnet_uart_observer = _UARTObserver()

    # -- the inputs the line switches on -------------------------------------
    def enable_voice_clock(self, period_cycles=VOICE_CLOCK_CYCLES):
        if self.voice_clock is not None:
            raise Protel2000Error("2000 voice clock is already connected")
        self.voice_clock = _7000VoiceClock(self, period_cycles)

    def enable_external_clock(self, period_cycles=SERIAL_CLOCK_CYCLES):
        if self.external_clock is not None:
            raise ValueError("external clock is already enabled")
        self.external_clock = DD8822ExternalClock(self, period_cycles)
        return self.external_clock.snapshot() if hasattr(self.external_clock, "snapshot") else {}

    def disable_external_clock(self):
        if self.external_clock is not None:
            self.memory.release_status_input(0x24, 0x20)
            self.external_clock = None

    def enable_rxc_pcm(self, sample_c7=False):
        if self.rxc_pcm is not None and self.rxc_pcm.snapshot()["enabled"]:
            raise ValueError("RXC PCM input is already enabled")
        self.rxc_pcm = InterpolatingRXCPCM(self, sample_c7)
        return self.rxc_pcm.snapshot()

    def disable_rxc_pcm(self):
        if self.rxc_pcm is not None:
            self.rxc_pcm.complete(self, "PCM input disabled")
            self.rxc_pcm = None

    def enable_modem_pcm(self, bind_pc0=False):
        if self.modem_pcm is not None and self.modem_pcm.snapshot()["enabled"]:
            raise ValueError("modem PCM input is already enabled")
        self.modem_pcm = DD8822ModemPCM(self, bind_pc0)
        return self.modem_pcm.snapshot()

    def disable_modem_pcm(self):
        if self.modem_pcm is not None:
            self.modem_pcm.complete(self, "modem PCM input disabled")
            self.modem_pcm = None

    def enable_modem_tx(self):
        if self.modem_tx is not None and self.modem_tx.snapshot()["enabled"]:
            raise ValueError("modem transmit audio is already enabled")
        self.modem_tx = DD8822ModemTX(self)
        return self.modem_tx.snapshot()

    def disable_modem_tx(self):
        if self.modem_tx is not None:
            self.modem_tx.complete("modem transmit audio disabled")
            self.modem_tx = None

    # -- the machine ---------------------------------------------------------
    def _service_interrupts(self):
        for source in (self.modem_tx, self.rxc_pcm, self.modem_pcm):
            if source is not None:
                source.service(self)
        clock = self.external_clock
        if clock is not None and clock.service(self):
            return True
        return super()._service_interrupts()

    def _advance_row_receive(self, cycles):
        super()._advance_row_receive(cycles)
        ctu = self.memory.ctu
        if cycles > 0 and ctu.communication_mode in PULSE_WIDTH_MODES:
            # Free-running down-count between RXC edges (data book).
            ctu.row_counter = (ctu.row_counter - cycles * RECEIVE_COUNTS_PER_CYCLE) & 0xFFFF

    def _process_ctu_events(self, events):
        pc = self._step_pc
        name = LANDMARKS.get(pc)
        if name is not None:
            self.landmark_counts[name] = self.landmark_counts.get(name, 0) + 1
            if name not in self.landmark_hits:
                self.landmark_hits[name] = {"pc": "%04X" % pc, "instruction": self.instructions,
                                            "cpu_cycle": int(self.cpu.processorCycles)}
        self.xnet_uart_observer.observe(pc, events)
        super()._process_ctu_events(events)

    def call_path_snapshot(self):
        """The LineSequencer's milestones, from the 2000's own addresses."""
        hit = self.landmark_hits
        returned = hit.get("outgoing receive-tone wait returned")
        return {"dialing_routine_reached": "outgoing receive-tone wait" in hit,
                "dialing_routine_returned": returned is not None,
                # The handshake runs only after the wait matched its tone.
                "call_progress_tone_accepted": "modem handshake" in hit,
                "modem_handshake_reached": "modem handshake" in hit,
                "carrier_gate_passed": "carrier-gated handshake continued" in hit,
                "call_in_builder_reached": self.xnet_uart_observer.total_frames > 0,
                "command_dispatch_reached": False,
                "session_ended": "session end" in hit,
                "modem_registers": self.memory.devices.modem.snapshot()["registers"],
                "xnet_uart_frames": self.xnet_uart_observer.total_frames}


def _press(machine, keypad, keys, *, wait_steps=2_000_000, press_steps=150_000,
           release_steps=100_000):
    from .protel_7000_bench import KEY_SCAN_CODES
    for key in keys:
        if key not in KEY_SCAN_CODES:
            raise Protel2000Error("keys are digits, star or hash")
        if not machine.wait_for_key_input(wait_steps, key=key)["key_input_wait"]["ready"]:
            raise Protel2000Error("the ROM never polled for key %r (pc %04X)" % (key, machine.cpu.pc))
        keypad.press_key(key)
        machine.run_bounded(press_steps)
        keypad.release()
        machine.run_bounded(release_steps)


def _ten(number, name):
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise Protel2000Error("%s is ten digits" % name)
    return digits


def prepare_call(raw, number, *, manager_number="2125550142", baud=300, extra_keys=""):
    """A fresh 2000 programmed by its own keypad, dialled with `*#3`, stopped
    at the entry of its receive-tone wait -- the point the line takes over.

    PROGRAM (C6) low through boot, released before the keys; off-hook and
    line present from reset; then `00<number>*` (the ANI the call-in
    reports), `25<manager>*`, and register 133 (`1330*` for 300, `1331*` for
    1200; one value digit, as on the DD8822). `extra_keys` go after them.
    Nothing in SRAM is seeded and no PC is set.
    """
    if baud not in (300, 1200):
        raise Protel2000Error("a 2000 calls in at 300 or 1200")
    ani, manager = _ten(number, "the phone's number"), _ten(manager_number, "the manager's number")
    machine = Protel2000LineMachine(raw)
    machine.enable_voice_clock()
    keypad = machine.enable_raw_keypad()
    ctu, bus = machine.memory.ctu, machine.memory
    ctu.drive_port(0xF2, 0, PROGRAM_PIN[1], source="2000 PROGRAM candidate (C6 low), as the 7000's")
    for address, mask, value in (HOOK, LINE_SENSE):
        bus.drive_status_input(address, value, mask, "2000 input, the 7000 call-in's; unverified")
    machine.run_bounded(2_000_000)
    ctu.release_port(0xF2, PROGRAM_PIN[1], source="2000 PROGRAM released before keys")
    _press(machine, keypad, "00" + ani + "*25" + manager + "*133" + ("1" if baud == 1200 else "0")
           + "*" + extra_keys)
    status = bus.configuration_status(expected_ani=ani, expected_manager=manager)
    if not (status["checksum_valid"] and status["reporting_numbers"]["ani"]["matches_expected"]):
        raise Protel2000Error("the keypad programming was not stored")
    address, mask, value = ANI_BRANCH
    bus.drive_status_input(address, value, mask, "2000 $10.7 high: *#3 calls in, as on the 7000")
    _press(machine, keypad, "*#3")
    machine.set_debug(breakpoints=[0xD2FD, SHUTDOWN_PC])
    for _ in range(20):
        result = machine.run_bounded(2_000_000)
        if result["stop_reason"] != "instruction-budget":
            break
    if machine.cpu.pc != 0xD2FD:
        raise Protel2000Error("the 2000 never reached its receive-tone wait (pc %04X)" % machine.cpu.pc)
    # Into the wait by one instruction, so its entry is on record.
    machine.set_debug(breakpoints=[SESSION_END_PC, SHUTDOWN_PC])
    machine.step(1)
    machine.stop_reason = "instruction-budget"
    return machine, {"ani": ani, "baud": baud, "instructions": machine.instructions,
                     "configuration_checksum_valid": status["checksum_valid"]}


# Register 291 is the security code on the 2000 too, at the DD8822's own
# address: typing 2911234* changed bank-zero $1958/$1959 to 12 34 (and 293
# wrote $195D/$195E, the coin-box code beside it). Emulator only.
SECURITY_CODE_REGISTER = "291"
SECURITY_CODE_ADDRESS = 0x1958


def code_keys(code):
    """`291<code>*`: make the firmware's login code the phone's own."""
    code = str(code or "")
    if len(code) != 4 or not code.isdigit():
        raise Protel2000Error("the security code is four digits")
    return SECURITY_CODE_REGISTER + code + "*"


def firmware_code(machine):
    """The four BCD digits the firmware will authenticate with."""
    raw = bytes(machine.memory.sram[SECURITY_CODE_ADDRESS:SECURITY_CODE_ADDRESS + 2]).hex()
    if not raw.isdigit():
        raise Protel2000Error("the firmware's security record is not four digits")
    return raw
