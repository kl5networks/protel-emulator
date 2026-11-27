"""Low-level Protel 4000/8000 hardware model used by Virtual Phone.

This module deliberately models only hardware we can name from the G65SC150/
151 documentation and the DD8822 image. Unknown behaviour stays visible in
trace output instead of being guessed.

The uploaded reference image used during bring-up is identified by SHA-256
only; ROM bytes are never stored in this repository.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


DD8822_SHA256 = "938348351d6756dd9fc4f89c4068f546721582fd66dcd389a8f8dbdca72ffde4"
EPROM_SIZE = 0x40000
BANK_SIZE = 0x8000
PROGRAM_WINDOW = 0x10000
VOICE_OFFSET = 0x20000

# G65SC150/151 normal-mode firmware convention: the CTU's internal startup /
# interrupt glue can dispatch through this table in external ROM. This is NOT
# the ordinary 65C02 FFFA=NMI / FFFC=RESET table. The exact Protel board
# strapping/bootstrap path (normal mode vs Test/Prototype mode, BE/EXTR and
# external glue) remains deliberately unresolved until proven electrically.
#
# DD8822 itself makes the external table's semantics clear. The reset word at
# $FFEE points to $FE47, which is a JMP $8002 trampoline. $8002 starts the
# canonical reset sequence SEI / CLD / LDX #$FF / TXS.
G65SC151_EXTERNAL_VECTORS = {
    "nmi": 0xFFEC,
    "reset": 0xFFEE,
    "row_receive": 0xFFF8,
    "external": 0xFFFA,
    "timer": 0xFFFC,
    "break": 0xFFFE,
}
# Backwards-compatible name used by early Virtual Phone tests/tools.
G65SC151_VECTORS = G65SC151_EXTERNAL_VECTORS

REFERENCE_DD8822_VECTORS = {
    "nmi": 0xF86A,
    "reset": 0xFE47,
    "row_receive": 0xD345,
    "external": 0xF88F,
    "timer": 0xF297,
    "break": 0xFE4A,
}
REFERENCE_RESET_MAIN = 0x8002

# On-chip telecom/I/O registers documented for G65SC150/151.
REG_PORT_A = 0x00F0
REG_PORT_B = 0x00F1
REG_PORT_C = 0x00F2
REG_PORT_D = 0x00F3
REG_ROW_RX_LO = 0x00F4
REG_ROW_RX_HI = 0x00F5
REG_COLUMN_TX = 0x00F6
REG_CONTROL = 0x00F7
REG_TIMER_LO = 0x00F8
REG_TIMER_HI = 0x00F9
REGISTER_NAMES = {
    REG_PORT_A: "PORT_A",
    REG_PORT_B: "PORT_B",
    REG_PORT_C: "PORT_C",
    REG_PORT_D: "PORT_D",
    REG_ROW_RX_LO: "ROW_RX_LO",
    REG_ROW_RX_HI: "ROW_RX_HI",
    REG_COLUMN_TX: "COLUMN_TX",
    REG_CONTROL: "CONTROL",
    REG_TIMER_LO: "TIMER_LO",
    REG_TIMER_HI: "TIMER_HI",
}

# $FA-$FF are still inside the CTU's reserved telecom-register page. Keep
# them away from external RAM and trace them explicitly until a Protel board
# capture/datasheet names their behaviour.
CTU_RESERVED = tuple(range(0x00FA, 0x0100))

# Control register $F7.
CTRL_CC_MASK = 0x07
CTRL_PHI2_LOW_POWER = 0x08
CTRL_ATG = 0x10
CTRL_TSC = 0x20
CTRL_TIMER_IRQ = 0x40
CTRL_NMI = 0x80
COMM_MODES = {
    0: "idle",
    1: "interval-timer",
    2: "pulse-width-timer",
    3: "single-tone-row",
    4: "single-tone-column",
    5: "modem",
    6: "modem-div2",
    7: "dtmf",
}


class ProtelHardwareError(ValueError):
    pass


@dataclass(frozen=True)
class VectorTable:
    nmi: int
    reset: int
    row_receive: int
    external: int
    timer: int
    break_: int

    def as_dict(self):
        return {
            "nmi": self.nmi,
            "reset": self.reset,
            "row_receive": self.row_receive,
            "external": self.external,
            "timer": self.timer,
            "break": self.break_,
        }


class DD8822Image:
    """Structure and empirically verified facts for a DD8822 EPROM dump.

    The first 32 KiB is the currently verified fixed high-address program
    source for $8000-$FFFF. It contains DD8822's external vector table and the
    literal ASCII signature ``PROTEL`` at $FFF0-$FFF5.

    The second 32 KiB contains substantial program/data used at low CPU
    addresses, but it cannot be blindly mapped over all $0000-$7FFF because
    DD8822 also writes RAM there. We expose it as a *low image* for diagnostic
    overlay/copy experiments only until the board's glue logic is recovered.

    $10000-$1FFFF is erased in the reference dump; $20000-$3FFFF contains the
    voice/prompt data region.
    """

    def __init__(self, raw: bytes):
        self.raw = bytes(raw)
        if len(self.raw) != EPROM_SIZE:
            raise ProtelHardwareError(
                "4000/8000 M27C2001 dump must be 262144 bytes; got %d" % len(self.raw)
            )
        self.sha256 = hashlib.sha256(self.raw).hexdigest()
        self.high_rom = self.raw[:BANK_SIZE]
        self.low_image = self.raw[BANK_SIZE:PROGRAM_WINDOW]
        self.blank_program_area = self.raw[PROGRAM_WINDOW:VOICE_OFFSET]
        self.voice = self.raw[VOICE_OFFSET:]

    @property
    def is_reference_dd8822(self):
        return self.sha256 == DD8822_SHA256

    def vector(self, name: str) -> int:
        try:
            address = G65SC151_EXTERNAL_VECTORS[name]
        except KeyError:
            raise ProtelHardwareError("unknown G65SC151 external vector %r" % name)
        off = address - 0x8000
        lo = self.high_rom[off]
        hi = self.high_rom[off + 1]
        return lo | (hi << 8)

    def vectors(self) -> VectorTable:
        return VectorTable(
            nmi=self.vector("nmi"),
            reset=self.vector("reset"),
            row_receive=self.vector("row_receive"),
            external=self.vector("external"),
            timer=self.vector("timer"),
            break_=self.vector("break"),
        )

    def reference_vectors_match(self):
        return self.vectors().as_dict() == REFERENCE_DD8822_VECTORS

    def high_byte(self, address: int) -> int:
        address = int(address) & 0xFFFF
        if address < 0x8000:
            raise ProtelHardwareError("$%04X is not in the fixed high ROM" % address)
        return self.high_rom[address - 0x8000]

    def low_image_byte(self, address: int) -> int:
        address = int(address) & 0xFFFF
        if address >= 0x8000:
            raise ProtelHardwareError("$%04X is not in the low image" % address)
        return self.low_image[address]

    def reset_trampoline_target(self):
        """Decode DD8822's reset trampoline at the external reset target.

        The known image points RESET to $FE47 and stores an absolute JMP there.
        Returning None rather than guessing keeps alternate firmware revisions
        from being treated as identical automatically.
        """
        reset = self.vector("reset")
        if reset < 0x8000:
            return None
        off = reset - 0x8000
        if off + 2 >= len(self.high_rom) or self.high_rom[off] != 0x4C:
            return None
        return self.high_rom[off + 1] | (self.high_rom[off + 2] << 8)

    def describe(self):
        v = self.vectors().as_dict()
        return {
            "sha256": self.sha256,
            "reference_dd8822": self.is_reference_dd8822,
            "reference_vectors_match": self.reference_vectors_match(),
            "size": len(self.raw),
            "high_rom": [0, BANK_SIZE],
            "low_image": [BANK_SIZE, PROGRAM_WINDOW],
            "blank_program_area": [PROGRAM_WINDOW, VOICE_OFFSET],
            "voice": [VOICE_OFFSET, EPROM_SIZE],
            "vectors": {k: "%04X" % value for k, value in v.items()},
            "reset_trampoline": (
                "%04X" % self.reset_trampoline_target()
                if self.reset_trampoline_target() is not None else None
            ),
        }


class G65SC151RAM:
    """The CTU's 64 bytes of internal RAM and its A8 alias.

    The documented physical RAM is $01C0-$01FF. Because A8 is not decoded,
    its first 48 bytes are also visible at zero-page $00C0-$00EF. $00F0-$00FF
    is occupied by telecom registers, leaving $01F0-$01FF as the only address
    for the final 16 RAM bytes. This matters immediately because the 6502
    stack lives in page one while DD8822 also makes heavy zero-page use.
    """

    def __init__(self, trace=None):
        self.trace = trace if trace is not None else []
        self.data = bytearray(64)

    @staticmethod
    def index(address):
        address = int(address) & 0xFFFF
        if 0x01C0 <= address <= 0x01FF:
            return address - 0x01C0
        if 0x00C0 <= address <= 0x00EF:
            return address - 0x00C0
        return None

    def contains(self, address):
        return self.index(address) is not None

    def read(self, address):
        idx = self.index(address)
        if idx is None:
            raise ProtelHardwareError("$%04X is not CTU internal RAM" % (int(address) & 0xFFFF))
        value = self.data[idx]
        self.trace.append({"kind": "ctu-ram-read", "address": int(address) & 0xFFFF,
                           "physical": idx, "value": value})
        return value

    def write(self, address, value):
        idx = self.index(address)
        if idx is None:
            raise ProtelHardwareError("$%04X is not CTU internal RAM" % (int(address) & 0xFFFF))
        value = int(value) & 0xFF
        old = self.data[idx]
        self.data[idx] = value
        self.trace.append({"kind": "ctu-ram-write", "address": int(address) & 0xFFFF,
                           "physical": idx, "old": old, "value": value})


class G65SC151Peripherals:
    """Trace-first model of the CTU's telecom registers $00F0-$00FF.

    Implemented now:
    * PA-PD reset high and expose overridable pin state.
    * row/receive and timer use separate reload registers and live counters.
    * $F7 communication mode/TSC/timer/NMI bits are decoded.
    * enabling the timer IRQ reloads its counter, per the data sheet.
    * changing communication mode loads the row/receive counter from RRR.

    Actual passage of time, tone generation and modem demodulation are later
    layers; register accesses remain useful and fully traced before then.
    """

    def __init__(self, trace=None):
        self.trace = trace if trace is not None else []
        self.port_latch = {}
        self.port_pins = {}
        self.reserved = {addr: 0 for addr in CTU_RESERVED}
        self.reset()

    def reset(self):
        self.port_latch = {a: 0xFF for a in (REG_PORT_A, REG_PORT_B, REG_PORT_C, REG_PORT_D)}
        self.port_pins = dict(self.port_latch)
        self.row_reload = 0
        self.row_counter = 0
        self.column_reload = 0
        self.control = 0
        self.timer_reload = 0
        self.timer_counter = 0
        for addr in CTU_RESERVED:
            self.reserved[addr] = 0
        self.trace.append({"kind": "ctu-reset"})

    def contains(self, address):
        address = int(address) & 0xFFFF
        return address in REGISTER_NAMES or address in CTU_RESERVED

    def set_port_pins(self, address, value, mask=0xFF):
        address = int(address) & 0xFFFF
        if address not in self.port_pins:
            raise ProtelHardwareError("$%04X is not a CTU I/O port" % address)
        mask = int(mask) & 0xFF
        value = int(value) & 0xFF
        old = self.port_pins[address]
        self.port_pins[address] = (old & ~mask) | (value & mask)
        self.trace.append({"kind": "ctu-pin-input", "address": address,
                           "register": REGISTER_NAMES[address], "mask": mask,
                           "value": self.port_pins[address]})

    @property
    def communication_mode(self):
        return COMM_MODES[self.control & CTRL_CC_MASK]

    def _word_write(self, old, address, value, low_addr):
        if address == low_addr:
            return (old & 0xFF00) | value
        return (old & 0x00FF) | (value << 8)

    def read(self, address):
        address = int(address) & 0xFFFF
        if address in self.port_pins:
            value = self.port_pins[address]
        elif address == REG_ROW_RX_LO:
            value = self.row_counter & 0xFF
        elif address == REG_ROW_RX_HI:
            value = (self.row_counter >> 8) & 0xFF
        elif address == REG_COLUMN_TX:
            value = self.column_reload
        elif address == REG_CONTROL:
            value = self.control
        elif address == REG_TIMER_LO:
            value = self.timer_counter & 0xFF
        elif address == REG_TIMER_HI:
            value = (self.timer_counter >> 8) & 0xFF
        elif address in self.reserved:
            value = self.reserved[address]
            self.trace.append({"kind": "ctu-unmodeled-read", "address": address,
                               "value": value})
            return value
        else:
            raise ProtelHardwareError("$%04X is not a modeled CTU register" % address)
        self.trace.append({"kind": "ctu-read", "address": address,
                           "register": REGISTER_NAMES[address], "value": value})
        return value

    def write(self, address, value):
        address = int(address) & 0xFFFF
        value = int(value) & 0xFF
        if address in self.port_latch:
            old = self.port_latch[address]
            self.port_latch[address] = value
            self.port_pins[address] = value
        elif address in (REG_ROW_RX_LO, REG_ROW_RX_HI):
            old = self.row_reload
            self.row_reload = self._word_write(self.row_reload, address, value, REG_ROW_RX_LO)
        elif address == REG_COLUMN_TX:
            old = self.column_reload
            self.column_reload = value
        elif address == REG_CONTROL:
            old = self.control
            old_mode = old & CTRL_CC_MASK
            self.control = value
            new_mode = value & CTRL_CC_MASK
            if new_mode != old_mode:
                self.row_counter = self.row_reload
            if not (old & CTRL_TIMER_IRQ) and (value & CTRL_TIMER_IRQ):
                self.timer_counter = self.timer_reload
        elif address in (REG_TIMER_LO, REG_TIMER_HI):
            old = self.timer_reload
            self.timer_reload = self._word_write(self.timer_reload, address, value, REG_TIMER_LO)
        elif address in self.reserved:
            old = self.reserved[address]
            self.reserved[address] = value
            self.trace.append({"kind": "ctu-unmodeled-write", "address": address,
                               "old": old, "value": value})
            return
        else:
            raise ProtelHardwareError("$%04X is not a modeled CTU register" % address)
        self.trace.append({"kind": "ctu-write", "address": address,
                           "register": REGISTER_NAMES[address], "old": old,
                           "value": value})

    def snapshot(self):
        return {
            "ports": {REGISTER_NAMES[a]: self.port_pins[a] for a in sorted(self.port_pins)},
            "row_reload": self.row_reload,
            "row_counter": self.row_counter,
            "column_reload": self.column_reload,
            "control": self.control,
            "communication_mode": self.communication_mode,
            "phi2_low_power": bool(self.control & CTRL_PHI2_LOW_POWER),
            "atg": bool(self.control & CTRL_ATG),
            "bus_active": bool(self.control & CTRL_TSC),
            "timer_irq": bool(self.control & CTRL_TIMER_IRQ),
            "nmi_asserted": bool(self.control & CTRL_NMI),
            "timer_reload": self.timer_reload,
            "timer_counter": self.timer_counter,
        }


class DD8822Bus:
    """Bring-up memory bus for DD8822 with an explicit low-memory hypothesis.

    Fixed high ROM ($8000-$FFFF) is verified by executable code and the
    external vector table. CTU internal RAM/registers take priority in low
    memory. Everything else below $8000 is external writable backing RAM by
    default. For diagnostic runs, ``low_image_overlay=True`` lets *unwritten
    external* locations read from the EPROM's second 32 KiB image while writes
    land in RAM. That overlay remains an intentional hypothesis.
    """

    def __init__(self, image: DD8822Image, trace=None, low_image_overlay=False):
        self.image = image
        self.trace = trace if trace is not None else []
        self.low_image_overlay = bool(low_image_overlay)
        self.low_ram = bytearray(0x8000)
        self.low_written = bytearray(0x8000)
        self.internal_ram = G65SC151RAM(self.trace)
        self.ctu = G65SC151Peripherals(self.trace)

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(0x10000)
            return [self[i] for i in range(start, stop, step)]
        address = int(key) & 0xFFFF
        if self.ctu.contains(address):
            return self.ctu.read(address)
        if self.internal_ram.contains(address):
            return self.internal_ram.read(address)
        if address >= 0x8000:
            value = self.image.high_byte(address)
            self.trace.append({"kind": "rom-read", "address": address, "value": value})
            return value
        if self.low_image_overlay and not self.low_written[address]:
            value = self.image.low_image_byte(address)
            self.trace.append({"kind": "low-image-read", "address": address, "value": value})
            return value
        value = self.low_ram[address]
        self.trace.append({"kind": "ram-read", "address": address, "value": value})
        return value

    def __setitem__(self, key, value):
        address = int(key) & 0xFFFF
        value = int(value) & 0xFF
        if self.ctu.contains(address):
            self.ctu.write(address, value)
            return
        if self.internal_ram.contains(address):
            self.internal_ram.write(address, value)
            return
        if address >= 0x8000:
            self.trace.append({"kind": "rom-write", "address": address, "value": value})
            return
        old = self.low_ram[address]
        self.low_ram[address] = value
        self.low_written[address] = 1
        self.trace.append({"kind": "ram-write", "address": address,
                           "old": old, "value": value})

    def reset_vector(self):
        return self.image.vector("reset")

    def force_ctu_reset_on_py65(self, cpu):
        """Enter DD8822 through its external G65SC151 reset dispatch.

        Py65's generic 65C02 reset reads $FFFC, which is DD8822's timer-vector
        slot. For interoperability bring-up we dispatch through the firmware's
        external reset word at $FFEE. The CTU's internal-ROM bootstrap/board
        mode strapping that precedes this remains an explicit hardware TODO.
        """
        cpu.reset()
        cpu.pc = self.reset_vector()
        self.ctu.reset()
        self.trace.append({"kind": "cpu-reset", "pc": cpu.pc, "vector": 0xFFEE})
        return cpu.pc
