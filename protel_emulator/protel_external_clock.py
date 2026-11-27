"""Opt-in DD8822 serial and voice clock experiments, driven by CPU cycles.

The ROM dispatches active-low $24.5, masked by $23.5, through its external
NMI table. This controller models that observed contract, not the unknown
PCB oscillator/decode. It changes no program counter outside interrupt entry,
does not initialize firmware scratch state, and starts disconnected.
"""


class DD8822ExternalClock:
    MASK = 0x20
    EVIDENCE = "synthetic external clock; DD8822 $24.5 / $23.5 NMI dispatch"

    def __init__(self, machine, period_cycles):
        if type(period_cycles) is not int or not 200 <= period_cycles <= 10000:
            raise ValueError("experimental clock period must be 200..10000 CPU cycles")
        self.period_cycles = period_cycles
        if machine.memory.external_inputs.get(0x24, {}).get("mask", 0) & self.MASK:
            raise ValueError("clock status bit already has an experimental input")
        self.start_cycle = machine.cpu.processorCycles
        self.level = 1
        self.active = False
        self.pending = False
        self.return_sp = None
        self.edges = 0
        self.delivered = 0
        self.coalesced = 0
        machine.memory.drive_status_input(0x24, self.MASK, self.MASK, self.EVIDENCE)

    def service(self, machine):
        cpu = machine.cpu
        if getattr(machine, 'external_nmi_return_sp', None) == cpu.sp:
            machine.external_nmi_return_sp = None
        # The ROM returns with RTI after restoring its saved bank/A/X state.
        if self.return_sp is not None and cpu.sp == self.return_sp:
            self.return_sp = None
        level = self.level_at(cpu.processorCycles)
        if level != self.level:
            self.level = level
            self.edges += 1
            machine.memory.drive_status_input(0x24, level * self.MASK, self.MASK, self.EVIDENCE)
        # Clock edges while the ROM's mask is clear cannot request an NMI.
        active = not self.level and bool(machine.memory.low_ram[0x23] & self.MASK)
        if active and not self.active:
            if self.pending:
                self.coalesced += 1
            self.pending = True
        self.active = active
        if (not self.pending or self.return_sp is not None
                or getattr(machine, 'external_nmi_return_sp', None) is not None):
            return False
        self.pending = False
        self.return_sp = cpu.sp
        machine._dispatch_external_nmi()
        self.delivered += 1
        return True

    def level_at(self, cycles):
        phase = (cycles - self.start_cycle) % self.period_cycles
        return int(phase < (self.period_cycles + 1) // 2)

    def quiet_until(self, machine, now):
        """For the phone loop: the cycle count of this clock's next edge if
        service() would do nothing on every instruction before it -- apart
        from the stack-pointer test, which the loop makes itself (watch_sp)
        -- else None.

        Not quiet: an NMI pending that nothing blocks (service() dispatches
        it now), or level and `active` not already what service() would
        compute. `active` only changes with the level (an edge) or $23 (a
        write the loop always services). Inside a handler, service() waits
        for the stack pointer to come back; that is watch_sp's business.
        """
        blocked = (self.return_sp is not None
                   or getattr(machine, 'external_nmi_return_sp', None) is not None)
        if self.pending and not blocked:
            return None
        if self.level != self.level_at(now):
            return None
        if self.active != (not self.level and bool(machine.memory.low_ram[0x23] & self.MASK)):
            return None
        return self.next_edge(now)

    def next_edge(self, now):
        phase = (now - self.start_cycle) % self.period_cycles
        half = (self.period_cycles + 1) // 2
        return now + (half - phase if phase < half else self.period_cycles - phase)

    def watch_sp(self, machine):
        """The stack pointer at which service() acts inside a handler (its
        RTI, normally), or None outside one. Both clocks and the machine's
        own record hold the same value, the SP at dispatch; if they ever
        disagree the phone loop takes the slow path instead."""
        values = {self.return_sp, getattr(machine, 'external_nmi_return_sp', None)} - {None}
        if len(values) > 1:
            return False
        return values.pop() if values else None

    def snapshot(self):
        bit = self.MASK.bit_length() - 1
        return {"enabled": True, "status": "experimental",
                "period_cycles": self.period_cycles, "status_input": "$24.%d" % bit,
                "mask_byte": "$23.%d" % bit, "level": self.level,
                "edges": self.edges, "nmis_delivered": self.delivered,
                "pending": self.pending, "handler_active": self.return_sp is not None,
                "coalesced_requests": self.coalesced,
                "physical_clock_verified": False}


class DD8822VoiceClock(DD8822ExternalClock):
    """Explicit $24.7 clock for ROM D2D5 prompt playback, not a verified DAC."""

    MASK = 0x80
    EVIDENCE = 'synthetic voice clock; DD8822 $24.7/$23.7 NMI dispatch to D2D5'


class DD8822ModemClock(DD8822ExternalClock):
    """The serial NMI clock as the 73K212L's own 1200 Hz TXCLK, for DPSK.

    The research clock is 1,491 cycles, which is 1200 Hz to the integer
    cycle -- and 1,200 Hz is TXCLK, which the 73K212L's datasheet says is
    "always active". At 300 the firmware samples four ticks a bit; in 212A
    slave-synchronous mode (CR0 $0F) it clocks one bit a tick, so INFERRED:
    the board's serial NMI is the modem's TXCLK. At 1200 bit/s 1,491 is
    0.03% slow, which slips a bit every 2.8 s against a far end on the true
    rate, so this one runs at exactly CPU_HZ / 1200 (3,579,545 / 2,400
    cycles) in integer arithmetic.

    `listener(machine, level)` is called at every edge before the NMI it
    raises: RXD is clocked out on the falling edge (the firmware reads it
    in the NMI) and TXD is latched on the rising one (data valid on the
    rising edge of TXCLK; the firmware wrote it half a period earlier).
    """

    EVIDENCE = "synthetic 73K212L TXCLK; DD8822 $24.5 / $23.5 NMI dispatch"
    NUM, DEN = 3579545, 2400           # CPU_HZ / 1200, as a fraction
    HALF = (NUM + 1) // 2

    def __init__(self, machine, listener=None):
        if machine.memory.external_inputs.get(0x24, {}).get("mask", 0) & self.MASK:
            raise ValueError("clock status bit already has an experimental input")
        self.period_cycles = self.NUM / self.DEN
        self.listener = listener
        self.start_cycle = machine.cpu.processorCycles
        self.level = 1
        self.active = False
        self.pending = False
        self.return_sp = None
        self.edges = self.delivered = self.coalesced = 0
        machine.memory.drive_status_input(0x24, self.MASK, self.MASK, self.EVIDENCE)

    def _units(self, cycles):
        return ((cycles - self.start_cycle) * self.DEN) % self.NUM

    def level_at(self, cycles):
        return int(self._units(cycles) < self.HALF)

    def next_edge(self, now):
        units = self._units(now)
        need = self.HALF - units if units < self.HALF else self.NUM - units
        return now + -(-need // self.DEN)

    def service(self, machine):
        if self.listener is not None:
            level = self.level_at(machine.cpu.processorCycles)
            if level != self.level:
                self.listener(machine, level)
        return super().service(machine)

    def snapshot(self):
        return super().snapshot() | {"period_cycles": round(self.NUM / self.DEN, 4),
                                     "source": "73K212L TXCLK hypothesis, 1200 Hz"}
