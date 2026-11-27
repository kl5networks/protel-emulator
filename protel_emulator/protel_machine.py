"""DD8822 execution machine for the Protel 4000/8000 Virtual Phone.

This is the bridge between Py65's instruction core and the board-specific
hardware in :mod:`protel_hw`. It intentionally activates only for the exact
reference DD8822 SHA-256. Other Protel models/revisions stay on the generic
firmware debugger until their own board profile has a verified hardware map.

The reference image's lower 32 KiB now enters execution through the explicit
bootstrap model in :mod:`protel_bootstrap`: external SRAM is initialised once
from the EPROM low image before external RESET, then behaves as ordinary RAM.
That matches the observed startup read/write requirements without pretending
an always-on per-address ROM overlay exists in the physical board.
"""

from __future__ import annotations

import hashlib
import time
from collections import deque
from dataclasses import dataclass

from .protel_bootstrap import bootstrap_description, make_boot_bus
from .protel_lean import _UNMARKED, use_lean_bus
from .protel_hw import (
    COMM_MODES,
    CTRL_CC_MASK,
    CTRL_PHI2_LOW_POWER,
    CTRL_TIMER_IRQ,
    DD8822Image,
    DD8822_SHA256,
    REFERENCE_RESET_MAIN,
    REG_CONTROL,
    REG_TIMER_HI,
    REG_TIMER_LO,
)

try:
    from py65.devices.mpu65c02 import MPU as MPU65C02
except ImportError:  # pragma: no cover - old host before dependency refresh
    MPU65C02 = None


def _py65_version():
    try:
        from importlib.metadata import version
        return version("py65")
    except Exception:  # pragma: no cover - metadata missing
        return ""


# The phone loop runs py65's own fetch/dispatch inline -- the opcode table,
# cycle table and excycles bookkeeping of MPU.step, without its two nested
# Python frames. That reads py65 internals, so it is done only on versions
# whose step() it was checked against; any other py65 gets the ordinary
# cpu.step() call, slower and still correct. deploy/requirements.txt allows
# py65 >=1.2,<2.0.
INLINE_PY65_VERSIONS = frozenset(("1.2.0",))
INLINE_PY65 = (MPU65C02 is not None and _py65_version() in INLINE_PY65_VERSIONS)


# G65SC150/151 clock tree, maximum-frequency mode:
#   CLK(IN) 3.579545 MHz -> phi2 = CLK/2 -> CPU cycle ~= 0.55875 us
#   timer/RRC clock = CLK/4 -> counter tick ~= 1.1175 us
# Therefore one timer or interval-RRC decrement is TWO CPU phi2 cycles.
# Keeping the divider explicit matters because a one-cycle-per-tick model runs
# DD8822's counters 2x too fast and changes interrupt timing during startup.
CTU_TIMER_TICK_US = 1.1175
CTU_CPU_CYCLES_PER_TIMER_TICK = 2
CTU_ROW_TICK_US = 1.1175
CTU_CPU_CYCLES_PER_ROW_TICK = 2
# The phone loop's inline timer divides by shifting; it is written for /2.
assert CTU_CPU_CYCLES_PER_TIMER_TICK == 2


class DD8822MachineError(ValueError):
    pass


# Two ways to run the same machine. RESEARCH records every bus access in the
# trace -- the reverse-engineering view, and what the probes are written
# against. PHONE records only what something acts on (protel_lean.py) and
# skips per-instruction work no observer needs; the CPU, the chips and every
# observer end up identical, which tests/test_protel_phone_profile.py holds to the
# instruction. Breaking on I/O needs the full trace, so stop_on_io always runs
# the research path whatever the profile says.
PROFILES = ("research", "phone")


@dataclass(frozen=True)
class DD8822Mapping:
    layout: str = "g65sc151-dd8822"
    bank: int = 0
    offset: int = 0
    reset: int = 0xFE47
    opcode: int = 0x4C
    score: int = 100

    def as_dict(self):
        return {
            "layout": self.layout,
            "bank": self.bank,
            "offset": self.offset,
            "reset": "%04X" % self.reset,
            "opcode": "%02X" % self.opcode,
            "score": self.score,
            "verified": True,
            "reset_vector": "FFEE",
            "reset_main": "%04X" % REFERENCE_RESET_MAIN,
        }


class DD8822FirmwareMachine:
    """Run the known DD8822 image against the trace-first G65SC151 bus."""

    TRACE_MAX = 50000
    # Present on every machine so the phone loop can test it without getattr;
    # the observed machine sets it when modem transmit audio is enabled.
    modem_tx = None
    # PCs whose observers must run even when an instruction emitted no event.
    LEAN_WATCH_PCS = frozenset()
    # Set by _fast_deadline: a stack pointer value at which the fast path must
    # stop (an NMI handler's return), or None.
    _fast_watch_sp = None

    @staticmethod
    def supports(raw):
        return hashlib.sha256(bytes(raw)).hexdigest() == DD8822_SHA256

    def __init__(self, rom: bytes, candidate=None, profile="research"):
        if profile not in PROFILES:
            raise DD8822MachineError("profile must be one of %s" % ", ".join(PROFILES))
        if MPU65C02 is None:
            raise DD8822MachineError("Py65 is not installed on this KL5 host")
        if not self.supports(rom):
            raise DD8822MachineError("DD8822 hardware machine only accepts the verified reference image")
        self.rom = bytes(rom)
        self.image = DD8822Image(self.rom)
        self.candidate = DD8822Mapping()
        self.candidates = [self.candidate]
        self.trace = deque(maxlen=self.TRACE_MAX)
        self.breakpoints = set()
        self.stop_on_io = False
        self.stop_reason = ""
        self.running = False
        self.instructions = 0
        self.io_touched = set()
        self.memory = None
        self.cpu = None
        self.timer_interrupt_latched = False
        self.timer_overflows = 0
        self.interrupts_delivered = 0
        self.timer_cycle_remainder = 0
        self.row_interrupt_pending = False
        self.row_overflows = 0
        self.row_interrupts_delivered = 0
        self.row_cycle_remainder = 0
        self.profile = profile
        self._step_pc = None
        self.reset()
        if profile == "phone" and not self._lean_safe():
            raise DD8822MachineError(
                "%s watches instructions the phone profile would skip; it runs research only"
                % type(self).__name__)

    def reset(self):
        self.trace.clear()
        # Bring-up traces show that the low address space needs the EPROM low
        # image's initial contents, then must immediately behave as writable
        # SRAM. make_boot_bus() keeps that bootstrap hypothesis explicit and
        # separate from the verified fixed high ROM / CTU map.
        self.memory = make_boot_bus(self.image, self.trace)
        use_lean_bus(self.memory, self.profile == "phone")
        self._step_pc = None
        self.cpu = MPU65C02(memory=self.memory)
        self._bind_cpu_reads()
        self.memory.force_ctu_reset_on_py65(self.cpu)
        self.instructions = 0
        self.running = False
        self.stop_reason = ""
        self.io_touched.clear()
        self.timer_interrupt_latched = False
        self.timer_overflows = 0
        self.interrupts_delivered = 0
        self.timer_cycle_remainder = 0
        self.row_interrupt_pending = False
        self.row_overflows = 0
        self.row_interrupts_delivered = 0
        self.row_cycle_remainder = 0
        self.trace.append({
            "kind": "reset",
            "pc": "%04X" % self.cpu.pc,
            "layout": self.candidate.layout,
            "vector": "FFEE",
            "main": "%04X" % (self.image.reset_trampoline_target() or 0),
            "at": time.time(),
        })

    def set_debug(self, stop_on_io=None, breakpoints=None):
        if stop_on_io is not None:
            self.stop_on_io = bool(stop_on_io)
            self.stop_reason = ""
        if breakpoints is not None:
            parsed = set()
            for value in breakpoints:
                if isinstance(value, str):
                    text = value.strip().lower()
                    value = int(text, 16 if text.startswith("0x") else 10)
                parsed.add(int(value) & 0xFFFF)
            self.breakpoints = parsed

    def set_profile(self, profile):
        """Switch between the research and phone paths at any instruction
        boundary. The bus object is kept (only its class changes), so every
        device and observer reference to it stays valid."""
        if profile not in PROFILES:
            raise DD8822MachineError("profile must be one of %s" % ", ".join(PROFILES))
        if self.running:
            raise DD8822MachineError("pause the CPU before changing its profile")
        if profile == "phone" and not self._lean_safe():
            raise DD8822MachineError(
                "%s watches instructions the phone profile would skip; it runs research only"
                % type(self).__name__)
        use_lean_bus(self.memory, profile == "phone")
        self._bind_cpu_reads()
        self.profile = profile
        return profile

    def _bind_cpu_reads(self):
        # py65's ByteAt is `return self.memory[addr]`: a whole Python frame on
        # nearly every operand read, to make one call. Binding the bus's own
        # __getitem__ on the instance does the same read in one frame. It is
        # bound to the bus's *current* class, so it is re-bound whenever the
        # profile swaps that class.
        if INLINE_PY65:
            self.cpu.ByteAt = self.memory.__getitem__

    def _lean_safe(self):
        # The phone loop calls _process_ctu_events only for instructions that
        # emitted an event or sit at LEAN_WATCH_PCS. A subclass that overrides
        # it to watch anything else (the probes' path machines do) would miss
        # those instructions silently, so only the hooks that declared their
        # PCs are allowed.
        return type(self)._process_ctu_events in _LEAN_HOOKS

    @staticmethod
    def _is_ctu_event(event):
        return str(event.get("kind", "")).startswith("ctu-")

    def _events_after(self, marker):
        out = []
        for event in reversed(self.trace):
            if event is marker:
                break
            out.append(event)
        out.reverse()
        return out

    def _process_ctu_events(self, events):
        """Update debugger/latch state after one executed instruction."""
        for event in events:
            if not self._is_ctu_event(event) or "address" not in event:
                continue
            address = int(event["address"]) & 0xFFFF
            self.io_touched.add(address)

            # The CTU data sheet specifies that reading the timer counter also
            # resets its interrupt latch. Either byte is a counter read.
            if event.get("kind") == "ctu-read" and address in (REG_TIMER_LO, REG_TIMER_HI):
                if self.timer_interrupt_latched:
                    self.trace.append({"kind": "ctu-interrupt-clear",
                                       "source": "timer", "address": address,
                                       "at": time.time()})
                self.timer_interrupt_latched = False

            if event.get("kind") == "ctu-write" and address == REG_CONTROL:
                old = int(event.get("old", 0)) & 0xFF
                new = int(event.get("value", 0)) & 0xFF
                old_mode = old & 0x07
                new_mode = new & 0x07

                # Enabling TI loads the timer counter from the reload register.
                # The bus models that load. Restart the /2 clock divider too.
                if not (old & CTRL_TIMER_IRQ) and (new & CTRL_TIMER_IRQ):
                    self.timer_interrupt_latched = False
                    self.timer_cycle_remainder = 0

                # Any CCX mode transition initializes RRC from RRR in the
                # hardware bus. Keep our interval-timer divider/pending state
                # synchronized with that documented transition. We only
                # generate autonomous RRC interrupts in CCX=001 for now.
                if old_mode != new_mode:
                    self.row_cycle_remainder = 0
                    self.row_interrupt_pending = False

            if self.stop_on_io and not self.stop_reason:
                self.stop_reason = "%s $%04X" % (event["kind"], address)

    @staticmethod
    def _advance_reload_counter(value, reload, ticks):
        """Return (new_value, carries) for an inclusive down-counter."""
        value = int(value) & 0xFFFF
        reload = int(reload) & 0xFFFF
        remaining = max(0, int(ticks))
        carries = 0
        while remaining:
            until_carry = value + 1
            if remaining < until_carry:
                return (value - remaining) & 0xFFFF, carries
            remaining -= until_carry
            value = reload
            carries += 1
        return value, carries

    def _advance_timer_ticks(self, ticks):
        """Advance the visible 16-bit timer by already-divided timer ticks."""
        ctu = self.memory.ctu
        new_value, carries = self._advance_reload_counter(
            ctu.timer_counter, ctu.timer_reload, ticks
        )
        ctu.timer_counter = new_value
        for _ in range(carries):
            self.timer_overflows += 1
            self.timer_interrupt_latched = True
            self.trace.append({
                "kind": "ctu-timer-carry",
                "reload": ctu.timer_reload & 0xFFFF,
                "overflows": self.timer_overflows,
                "at": time.time(),
            })

    def _advance_timer(self, cycles):
        """Advance the normal-mode CTU timer from elapsed CPU phi2 cycles.

        At the standard 3.579545 MHz input clock, maximum-frequency phi2 is
        CLK/2 while the timer clock is CLK/4. Two CPU cycles therefore make
        one timer tick. Odd CPU-cycle counts are carried in a divider remainder.

        In low-power phi2 mode the timer carry *becomes* the CPU clock; that
        relationship is recursive and cannot be represented by subtracting
        ordinary Py65 cycles. We leave the counter untouched in that mode and
        surface the limitation in diagnostics instead of inventing timing.
        """
        cycles = max(0, int(cycles))
        ctu = self.memory.ctu
        if not cycles or not (ctu.control & CTRL_TIMER_IRQ):
            return
        if ctu.control & CTRL_PHI2_LOW_POWER:
            return

        total = self.timer_cycle_remainder + cycles
        ticks, self.timer_cycle_remainder = divmod(
            total, CTU_CPU_CYCLES_PER_TIMER_TICK
        )
        if ticks:
            self._advance_timer_ticks(ticks)

    def _advance_row_receive(self, cycles):
        """Advance RRC only where the data book gives autonomous semantics.

        CCX=001 is an additional interval timer: RRC decrements at the same
        1.1175 us resolution, reloads from RRR on carry, and requests the
        dedicated Row/Receive interrupt at $FFF8.

        Other CCX modes depend on RXC transitions or generate tones/modem
        waveforms. Those modes deliberately remain event/device driven; simply
        subtracting CPU cycles from them would invent behavior we have not yet
        wired to the Protel board.
        """
        cycles = max(0, int(cycles))
        ctu = self.memory.ctu
        if not cycles or ctu.communication_mode != "interval-timer":
            return

        total = self.row_cycle_remainder + cycles
        ticks, self.row_cycle_remainder = divmod(
            total, CTU_CPU_CYCLES_PER_ROW_TICK
        )
        if not ticks:
            return

        new_value, carries = self._advance_reload_counter(
            ctu.row_counter, ctu.row_reload, ticks
        )
        ctu.row_counter = new_value
        for _ in range(carries):
            self.row_overflows += 1
            self.row_interrupt_pending = True
            self.trace.append({
                "kind": "ctu-row-carry",
                "mode": "interval-timer",
                "reload": ctu.row_reload & 0xFFFF,
                "overflows": self.row_overflows,
                "at": time.time(),
            })

    def _dispatch_maskable(self, vector_name):
        """Enter a CTU maskable interrupt using its nonstandard vector slot."""
        c = self.cpu
        if c.p & c.INTERRUPT:
            return False
        if hasattr(c, "waiting"):
            c.waiting = False
        c.stPushWord(c.pc)
        c.p &= ~c.BREAK
        c.stPush(c.p | c.UNUSED)
        c.p |= c.INTERRUPT
        target = self.image.vector(vector_name)
        c.pc = target
        c.processorCycles += 7
        self.interrupts_delivered += 1
        if vector_name == "row_receive":
            self.row_interrupts_delivered += 1
        vector = {"row_receive": 0xFFF8, "timer": 0xFFFC}[vector_name]
        self.trace.append({
            "kind": "ctu-interrupt",
            "source": vector_name,
            "pc": "%04X" % target,
            "vector": "%04X" % vector,
            "at": time.time(),
        })
        # CTU counters continue during interrupt entry in maximum-frequency
        # mode. Feed those seven phi2 cycles through both /2 dividers.
        self._advance_timer(7)
        self._advance_row_receive(7)
        return True

    def _service_interrupts(self):
        # Row/Receive asserts both IRQ0 and IRQ1, which is the unique condition
        # decoded to $FFF8. Service it before the timer's IRQ0-only source if
        # both become pending at the same instruction boundary.
        if self.row_interrupt_pending:
            if self._dispatch_maskable("row_receive"):
                self.row_interrupt_pending = False
                return True
        if self.timer_interrupt_latched:
            return self._dispatch_maskable("timer")
        return False

    def step(self, count=1, until_cycle=None):
        """Execute up to `count` instructions. With `until_cycle`, also stop
        (reason "cycle target") after the first instruction that brings the
        CPU's cycle count to it -- how a live line runs exactly one audio
        frame's worth of time."""
        count = max(1, min(int(count), 100000))
        if self.profile == "phone":
            if not self.stop_on_io:
                return self._step_phone(count, until_cycle)
            # Breaking on I/O needs every access in the trace, internal RAM
            # included, which only the full bus records: lend it for this step.
            use_lean_bus(self.memory, False)
            self._bind_cpu_reads()
            try:
                return self._step_research(count, until_cycle)
            finally:
                use_lean_bus(self.memory, True)
                self._bind_cpu_reads()
        return self._step_research(count, until_cycle)

    def _step_research(self, count, until_cycle=None):
        self.running = True
        reason = "step limit"
        self.stop_reason = ""
        for _ in range(count):
            if self.cpu.pc in self.breakpoints:
                reason = "breakpoint $%04X" % self.cpu.pc
                break
            pc = self.cpu.pc
            opcode = self.memory[pc]
            self._step_pc = pc
            marker = {"kind": "cpu", "pc": "%04X" % pc,
                      "opcode": "%02X" % opcode, "at": time.time()}
            self.trace.append(marker)
            cycles_before = int(self.cpu.processorCycles)
            self.cpu.step()
            cycles_after = int(self.cpu.processorCycles)
            self.instructions += 1
            events = self._events_after(marker)
            self._process_ctu_events(events)
            elapsed = cycles_after - cycles_before
            self._advance_timer(elapsed)
            self._advance_row_receive(elapsed)

            if self.stop_reason:
                reason = self.stop_reason
                break

            self._service_interrupts()
            if until_cycle is not None and self.cpu.processorCycles >= until_cycle:
                reason = "cycle target"
                break
        self.running = False
        return reason

    def _step_phone(self, count, until_cycle=None):
        """step() without the per-access trace: same state, a fraction of the
        work. The research loop (_step_research) is the definition; this is
        an optimisation of it, and the profile tests compare the two.

        Most instructions need nothing done after them: no event, no observer
        PC, no counter carry, no interrupt source live. Those run on the fast
        path -- execute, check two conditions, go on. Everything else, and
        any instruction while something per-instruction is active, runs the
        slow path, which is the research loop's own post-instruction work.

        The CTU counters are therefore advanced lazily: `_synced` is the cycle
        count they are current to. They are brought up to date before any CTU
        register access (protel_lean calls _sync), before every slow
        instruction's own work, and on the way out. `deadline` is the first
        cycle count at which one of them would carry (or a clock would edge);
        an instruction that reaches it runs the slow path, so every carry and
        latch lands after the same instruction as in research.
        """
        cpu = self.cpu
        mem = self.memory
        trace = self.trace
        breakpoints = self.breakpoints
        stops = breakpoints | self.LEAN_WATCH_PCS
        touched = self.io_touched
        unmarked = _UNMARKED
        inline_cpu = INLINE_PY65 and type(cpu) is MPU65C02 and cpu.addrMask == 0xFFFF
        if inline_cpu:
            instruct, cycletime, extracycles = cpu.instruct, cpu.cycletime, cpu.extracycles
            high_rom = mem.image.high_rom
        self.running = True
        self.stop_reason = ""
        reason = "step limit"
        start = self.instructions
        done = 0
        last_fast = False
        self._synced = cpu.processorCycles
        mem._sync = self._sync_now
        interrupt_flag = cpu.INTERRUPT
        self._fast_watch_sp = None
        deadline = self._fast_deadline()
        watch_sp = self._fast_watch_sp
        irq_wait = self._maskable_pending()
        if irq_wait and not cpu.p & interrupt_flag:
            deadline = None
        # A cycle target is one more deadline: the instruction that reaches
        # it takes the slow path, which is where the loop checks for it.
        if until_cycle is not None and deadline is not None and until_cycle < deadline:
            deadline = until_cycle
        try:
            while done < count:
                pc = cpu.pc
                if pc in stops and pc in breakpoints:
                    reason = "breakpoint $%04X" % pc
                    break
                if pc < 0x8000:
                    # The research loop reads the opcode through the bus to
                    # label its marker; in the bank window that read bumps the
                    # bank map's counters, so it is kept. Above $8000 it is a
                    # plain ROM byte with no effect.
                    mem[pc]
                before = cpu.processorCycles
                mem._mark = unmarked
                mem._touched = touched
                if not inline_cpu:
                    cpu.step()
                elif cpu.waiting:               # mpu65c02.MPU.step
                    cpu.processorCycles = before + 1
                else:                           # mpu6502.MPU.step
                    code = high_rom[pc - 0x8000] if pc >= 0x8000 else mem[pc]
                    cpu.pc = (pc + 1) & 0xFFFF
                    cpu.excycles = 0
                    cpu.addcycles = extracycles[code]
                    instruct[code](cpu)
                    cpu.pc &= 0xFFFF
                    cpu.processorCycles += cycletime[code] + cpu.excycles
                mem._touched = None
                done += 1
                mark = mem._mark
                if (mark is unmarked and deadline is not None
                        and cpu.processorCycles < deadline and pc not in stops
                        and cpu.sp != watch_sp
                        and not (irq_wait and not cpu.p & interrupt_flag)):
                    last_fast = True
                    continue
                # Slow path: exactly the research loop's post-instruction work.
                last_fast = False
                self.instructions = start + done
                self._sync_to(before)
                events = ()
                if mark is not unmarked:
                    events = []
                    for event in reversed(trace):
                        if event is mark:
                            break
                        events.append(event)
                    events.reverse()
                if self._post_instruction(pc, before, events):
                    reason = self.stop_reason
                    break
                if until_cycle is not None and cpu.processorCycles >= until_cycle:
                    reason = "cycle target"
                    break
                self._synced = cpu.processorCycles
                self._fast_watch_sp = None
                deadline = self._fast_deadline()
                watch_sp = self._fast_watch_sp
                irq_wait = self._maskable_pending()
                if irq_wait and not cpu.p & interrupt_flag:
                    deadline = None
                if until_cycle is not None and deadline is not None and until_cycle < deadline:
                    deadline = until_cycle
        finally:
            mem._touched = None
            mem._mark = unmarked
            self.instructions = start + done
            self._sync_to(cpu.processorCycles)
            if last_fast:
                # Research ran every source after this last instruction; a lazy
                # one renders up to here now, so what a caller takes between
                # steps is what research would have handed it.
                for source in self._lazy_sources():
                    source.service(self)
            mem._sync = None
            self.running = False
        return reason

    def _lazy_sources(self):
        """Sources the phone loop does not wake per sample (their quiet_until
        says so) and so must bring up to date when a step ends."""
        return ()

    def _sync_now(self):
        self._sync_to(self.cpu.processorCycles)

    def _sync_to(self, cycles):
        """Advance the CTU counters by the cycles since _synced. Never carries:
        _fast_deadline stops the fast path before any carry is due."""
        pending = cycles - self._synced
        if pending > 0:
            self._synced = cycles
            self._advance_timer(pending)
            self._advance_row_receive(pending)

    def _fast_deadline(self):
        """The cycle count up to which instructions need no per-instruction
        work, or None if every instruction needs it now. Overridden to add the
        observed machine's own sources; any doubt answers None."""
        if self.modem_tx is not None:
            return None             # only the observed machine knows its timing
        return self._ctu_deadline()

    def _maskable_pending(self):
        """A maskable interrupt is waiting. Research tries to dispatch it after
        every instruction, which changes nothing while the CPU's I flag is
        set -- so the phone loop may run such stretches fast, provided it goes
        slow on the instruction that clears I (CLI, PLP, RTI), where research
        dispatches it."""
        return self.timer_interrupt_latched or self.row_interrupt_pending

    def _ctu_deadline(self):
        """The CTU's part of _fast_deadline: its two counters' next carry
        (counting goes on whether or not an interrupt is already pending)."""
        if self.stop_on_io:
            return None
        if type(self)._advance_timer is not DD8822FirmwareMachine._advance_timer:
            return None
        now = self._synced
        deadline = _NEVER
        ctu = self.memory.ctu
        control = ctu.control
        if control & CTRL_TIMER_IRQ and not control & CTRL_PHI2_LOW_POWER:
            # A carry is due once (remainder + cycles) // 2 > counter.
            deadline = now + 2 * (ctu.timer_counter + 1) - self.timer_cycle_remainder
        row = _ROW_DEADLINES.get(type(self)._advance_row_receive)
        if row is None:
            return None
        due = row(self, now, control & CTRL_CC_MASK)
        if due is not None and due < deadline:
            deadline = due
        return deadline

    def _row_interval_deadline(self, now, mode):
        if mode != 1:                   # only CCX=001 counts on its own here
            return None
        ctu = self.memory.ctu
        return now + 2 * (ctu.row_counter + 1) - self.row_cycle_remainder

    def _post_instruction(self, pc, before, events):
        """The research loop's work after one instruction, phone flavour.
        Returns True when the step must stop (stop_reason is set)."""
        cpu = self.cpu
        if events:
            self._step_pc = pc
            self._process_ctu_events(events)
        elif pc in self.LEAN_WATCH_PCS:
            self._step_pc = pc
            self._process_ctu_events(())
        elif self.modem_tx is not None:
            self.modem_tx.service(self)
        elapsed = cpu.processorCycles - before
        self._synced = cpu.processorCycles
        ctu = self.memory.ctu
        control = ctu.control
        if type(self)._advance_timer is not DD8822FirmwareMachine._advance_timer:
            self._advance_timer(elapsed)
        elif control & (CTRL_TIMER_IRQ | CTRL_PHI2_LOW_POWER) == CTRL_TIMER_IRQ and elapsed > 0:
            # _advance_timer's no-carry case, inline; carries go the long way.
            total = self.timer_cycle_remainder + elapsed
            ticks = total >> 1
            self.timer_cycle_remainder = total & 1
            if ticks:
                value = ctu.timer_counter
                if ticks <= value:
                    ctu.timer_counter = value - ticks
                else:
                    self._advance_timer_ticks(ticks)
        row_modes = _ROW_MODES.get(type(self)._advance_row_receive)
        if row_modes is None or (control & CTRL_CC_MASK) in row_modes:
            self._advance_row_receive(elapsed)
        if self.stop_reason:
            return True
        self._service_interrupts()
        # An interrupt entry advances the counters for its own seven cycles
        # (_dispatch_maskable / _dispatch_external_nmi). Record that here, not
        # in the caller: a caller that stops on this instruction (a cycle
        # target) would otherwise leave _synced behind them, and the exit
        # sync would count those seven cycles a second time.
        self._synced = cpu.processorCycles
        return False

    def read(self, address, length=16):
        address = int(address) & 0xFFFF
        length = max(1, min(int(length), 256))
        data = bytes(self.memory[(address + i) & 0xFFFF] for i in range(length))
        if any(((address + i) & 0xFFFF) in (REG_TIMER_LO, REG_TIMER_HI)
               for i in range(length)):
            self.timer_interrupt_latched = False
        return data

    def snapshot(self):
        c = self.cpu
        ctu = self.memory.ctu
        return {
            "available": True,
            "hardware_model": "G65SC151 / Protel 4000-8000 DD8822",
            "running": self.running,
            "pc": "%04X" % c.pc,
            "a": "%02X" % c.a,
            "x": "%02X" % c.x,
            "y": "%02X" % c.y,
            "sp": "%02X" % c.sp,
            "p": "%02X" % c.p,
            "processor_cycles": int(c.processorCycles),
            "instructions": self.instructions,
            "mapping": self.candidate.as_dict(),
            "vectors": {k: "%04X" % v for k, v in self.image.vectors().as_dict().items()},
            "reset_trampoline": (
                "%04X" % self.image.reset_trampoline_target()
                if self.image.reset_trampoline_target() is not None else None
            ),
            "io_touched": ["%04X" % n for n in sorted(self.io_touched)],
            "ctu": ctu.snapshot(),
            "timer": {
                "tick_us": CTU_TIMER_TICK_US,
                "cpu_cycles_per_tick": CTU_CPU_CYCLES_PER_TIMER_TICK,
                "cycle_remainder": self.timer_cycle_remainder,
                "reload": ctu.timer_reload,
                "counter": ctu.timer_counter,
                "interrupt_latched": self.timer_interrupt_latched,
                "overflows": self.timer_overflows,
                "interrupts_delivered": self.interrupts_delivered,
                "low_power_timing_modeled": not bool(ctu.control & CTRL_PHI2_LOW_POWER),
            },
            "row_receive": {
                "tick_us": CTU_ROW_TICK_US,
                "cpu_cycles_per_tick": CTU_CPU_CYCLES_PER_ROW_TICK,
                "cycle_remainder": self.row_cycle_remainder,
                "mode": ctu.communication_mode,
                "reload": ctu.row_reload,
                "counter": ctu.row_counter,
                "interrupt_pending": self.row_interrupt_pending,
                "overflows": self.row_overflows,
                "interrupts_delivered": self.row_interrupts_delivered,
                "autonomous_timing_modeled": ctu.communication_mode == "interval-timer",
            },
            "stop_on_io": self.stop_on_io,
            "profile": self.profile,
            "breakpoints": ["%04X" % n for n in sorted(self.breakpoints)],
            "stop_reason": self.stop_reason,
            "candidates": [self.candidate.as_dict()],
            "low_image_overlay": False,
            "low_sram_bootstrap": bootstrap_description(self.image),
            "rom_sha256": self.image.sha256,
        }

_LEAN_HOOKS = {DD8822FirmwareMachine._process_ctu_events}

# Larger than any cycle count a run reaches: "no carry due".
_NEVER = float("inf")

# _advance_row_receive implementations -> how to find the cycle count at which
# each next does something (a carry, a wrap). A method not listed here sends
# every instruction down the slow path.
_ROW_DEADLINES = {
    DD8822FirmwareMachine._advance_row_receive: DD8822FirmwareMachine._row_interval_deadline,
}


def declare_row_deadline(method, deadline):
    _ROW_DEADLINES[method] = deadline
    return method

# _advance_row_receive implementations -> the CCX mode codes in which each one
# does anything at all. In every other mode it returns untouched, so the phone
# loop need not call it. A method not listed here is always called.
_ROW_MODES = {DD8822FirmwareMachine._advance_row_receive: frozenset(
    code for code, name in COMM_MODES.items() if name == "interval-timer")}


def declare_row_modes(method, mode_names):
    _ROW_MODES[method] = frozenset(
        code for code, name in COMM_MODES.items() if name in mode_names)
    return method


def allow_lean_hook(hook):
    """Declare that ``hook`` (a _process_ctu_events) acts only on events and
    on its class's LEAN_WATCH_PCS, so the phone profile may skip the rest."""
    _LEAN_HOOKS.add(hook)
    return hook
