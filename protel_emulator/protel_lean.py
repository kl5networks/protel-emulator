"""The phone profile's bus: the same DD8822 memory map, without the diary.

The trace-first bus (:mod:`protel_hw`, :mod:`protel_modem_bus`,
:mod:`protel_bank_map`) records every access as an event dict. That is what
reverse engineering wants, and it is why the observed machine ran at 0.07x the
real board's speed (measured 2026-10-04 on the reference ROM): three bus reads
an instruction, each building a dict nobody reads, through four layers of
method calls. Py65 on flat memory runs the same firmware at 1.2-1.5x.

This subclass keeps every *effect* of the full bus -- the bytes, the bank-map
counters, SRAM, the $0010 modem-RXD overlay, the CTU's latches -- and drops only
the events that no consumer reads. What still reaches the trace, unchanged:

* every CTU register access ($00F0-$00FF): the machine's timer latch, control
  writes and ``io_touched`` read them, and the beep, TXD and XNet UART
  observers read the port writes;
* $0010 reads and writes (the status-byte observer, the RXD overlay);
* writes to $002A (voice DAC), $0040 and $0011 (download selector shadows),
  $0023 (interrupt mask: it can arm an IRQ or a clock NMI) and $002B (the
  coin relay latch, which the found board map answers);
* every ROM write (the download observer's candidate EEPROM writes);
* the experimental status inputs ($24/$28/$2D) when driven.

Internal-RAM accesses ($00C0-$00EF, $01C0-$01FF) produce no event but still
mark ``io_touched``, and only while an instruction is executing, which is
exactly when the full bus's events would have been counted. Anything that
falls outside these cases is delegated to the full bus, events and all.

``protel_speed.fingerprint`` and the equivalence tests hold this to the full
bus: same CPU, same chips, same observer output, instruction for instruction.
"""

from __future__ import annotations

from .protel_modem_bus import Protel4000DataBus

_LOUD_READS = frozenset((0x0010, *range(0x00F0, 0x0100)))
# $0023 is the firmware's interrupt mask byte. No observer reads its event,
# but a write to it can arm the external IRQ or a clock NMI, so it must take
# the phone loop's slow path -- which an event is what sends it there.
# $002B is the coin relay's latch: with the found board map on, a write to it
# is what makes the relay's feedback lines answer (protel_board_map.py).
_LOUD_WRITES = frozenset((0x0010, 0x0011, 0x0023, 0x002A, 0x002B, 0x0040, *range(0x00F0, 0x0100)))

# _mark before an instruction has made a traced access.
_UNMARKED = object()


class Protel4000LeanBus(Protel4000DataBus):
    """Protel4000DataBus with the per-access events nobody reads left out.

    Entered and left by swapping ``__class__`` (``use_lean_bus``), so one bus
    object -- and every reference the devices and observers hold to it --
    survives a change of profile.
    """

    # Set to the machine's io_touched set only while the CPU executes an
    # instruction; None means "not inside an instruction".
    _touched = None
    # The trace's last row before this instruction's first traced access
    # (None if the trace was empty), or _UNMARKED if it has made none: the
    # phone loop's test for "this instruction emitted events".
    _mark = _UNMARKED
    # The machine's lazy CTU counter catch-up, called before any CTU register
    # access inside an instruction so the firmware reads the counters it
    # would have read had they been advanced after every instruction.
    _sync = None

    def _enter_loud(self, a):
        if self._touched is None:
            return
        if self._mark is _UNMARKED:
            trace = self.trace
            self._mark = trace[-1] if trace else None
        if a >= 0x00F0 and a <= 0x00FF and self._sync is not None:
            self._sync()

    def __getitem__(self, key):
        try:
            a = key & 0xFFFF
        except TypeError:                     # a slice: debugger only
            return Protel4000DataBus.__getitem__(self, key)
        if a >= 0x8000:
            return self.image.high_rom[a - 0x8000]
        if a >= 0x0200:
            bm = self.bank_map
            if bm is None:
                if self.low_image_overlay and not self.low_written[a]:
                    return self.image.low_image[a]
                return self.low_ram[a]
            # DD8822BankMap.read, inline and without its event.
            selector = self.low_ram[0x22]
            family = selector & 15
            bank = selector >> 4
            bm.reads[selector] += 1
            if family in (0, 5) and bank < 8:     # $x5: see DD8822BankMap.decode
                return self.image.raw[bank * 0x8000 + a]
            if family == 8 and bank < 4:
                return self.image.raw[0x20000 + bank * 0x8000 + a]
            if family == 6 and bank < 4:
                return self.devices.sram.data[bank * 0x8000 + a]
            bm.unresolved_reads[selector] += 1
            return 0xFF
        if a in _LOUD_READS or a in self.external_inputs or (0x30 <= a <= 0x36 and self.board_clock is not None):
            self._enter_loud(a)
            return Protel4000DataBus.__getitem__(self, a)
        if a >= 0x01C0 or 0x00C0 <= a <= 0x00EF:
            touched = self._touched
            if touched is not None:
                touched.add(a)
            return self.internal_ram.data[a - 0x01C0 if a >= 0x01C0 else a - 0x00C0]
        if self.low_image_overlay and not self.low_written[a]:
            return self.image.low_image[a]
        return self.low_ram[a]

    def __setitem__(self, key, value):
        a = key & 0xFFFF
        value &= 0xFF
        if 0x0200 <= a < 0x8000:
            bm = self.bank_map
            if bm is None:
                self.low_ram[a] = value
                self.low_written[a] = 1
                return
            # DD8822BankMap.write, inline and without its event.
            selector = self.low_ram[0x22]
            family = selector & 15
            bank = selector >> 4
            bm.writes[selector] += 1
            if family == 6 and bank < 4:
                self.devices.sram.data[bank * 0x8000 + a] = value
            elif (family in (0, 5) and bank < 8) or (family == 8 and bank < 4):
                bm.rom_writes_ignored += 1
            else:
                bm.unresolved_writes[selector] += 1
            return
        if a >= 0x8000 or a in _LOUD_WRITES:
            self._enter_loud(a)
            Protel4000DataBus.__setitem__(self, a, value)
            return
        if a >= 0x01C0 or 0x00C0 <= a <= 0x00EF:
            touched = self._touched
            if touched is not None:
                touched.add(a)
            self.internal_ram.data[a - 0x01C0 if a >= 0x01C0 else a - 0x00C0] = value
            return
        self.low_ram[a] = value
        self.low_written[a] = 1


def use_lean_bus(bus, lean):
    """Switch one bus object between the full and the lean access paths."""
    if lean:
        if type(bus) is Protel4000DataBus:
            bus.__class__ = Protel4000LeanBus
        elif type(bus) is not Protel4000LeanBus:
            raise ValueError('the phone profile needs the DD8822 4000/8000 bus, not %s'
                             % type(bus).__name__)
    elif type(bus) is Protel4000LeanBus:
        bus._touched = None
        bus._mark = _UNMARKED
        bus._sync = None
        bus.__class__ = Protel4000DataBus
