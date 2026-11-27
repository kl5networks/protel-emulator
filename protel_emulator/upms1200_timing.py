"""Bounded CTU clock and column phase model for the UPMS lab.

The legacy profile preserves the initial diagnostic results. Explicit
datasheet profiles use CPU=CLK/4, optional counter prescaling, and a reload
clock (steady timer period reload+2). UPMS mask options remain unverified.
Low-power CPU clocking, row tone/DAC mixing and physical line audio are absent.
An optional passive capture samples the ideal column phase as PCM.
"""

from collections import Counter, deque

from .protel_hw import (
    CTRL_PHI2_LOW_POWER, CTRL_TIMER_IRQ, REG_CONTROL, REG_TIMER_LO, REG_TIMER_HI,
)
from .protel_receive import PULSE_WIDTH_MODES
from .upms1200_tone import UPMSColumnTone


CLOCK_PROFILES = ("legacy", "datasheet-unprescaled", "datasheet-prescaled")


class UPMSCTUClock:
    def __init__(self, bus, profile="legacy", receive_count_multiplier=1):
        if profile not in CLOCK_PROFILES:
            raise ValueError("unknown UPMS clock profile")
        self.bus = bus
        self.profile = profile
        self.timer_divider = 1 if profile == "datasheet-unprescaled" else 2
        self.timer_reload_phase = False
        self.row_reload_phase = False
        self.cycles = 0
        self.timer_remainder = 0
        self.row_remainder = 0
        self.timer_pending = False
        self.row_pending = False
        self.timer_carries = 0
        self.row_carries = 0
        self.receive_wraps = 0
        self.delivered = Counter()
        self.mode_cycles = Counter()
        self.events = deque(maxlen=128)
        self.column_tone = UPMSColumnTone() if profile != "legacy" else None
        self.column_pcm = None
        self.receive_count_multiplier = receive_count_multiplier

    def event(self, kind, **fields):
        self.events.append({"kind": kind, "cpu_cycle": self.cycles,
                            "pc": "%04X" % self.bus.pc if self.bus.pc is not None else None,
                            **fields})

    def on_read(self, address):
        if address in (REG_TIMER_LO, REG_TIMER_HI):
            if self.timer_pending:
                self.event("timer-ack", address="%04X" % address)
            self.timer_pending = False

    def on_write(self, address, old, new):
        if address != REG_CONTROL:
            return
        if not old & CTRL_TIMER_IRQ and new & CTRL_TIMER_IRQ:
            self.timer_pending = False
            self.timer_remainder = 0
            self.timer_reload_phase = False
        if old & 7 != new & 7:
            self.row_pending = False
            self.row_remainder = 0
            self.row_reload_phase = False
        if self.column_tone and not old & 4 and new & 4:
            self.column_tone.enable(self.bus.ctu.column_reload)
        self.event("control-mode", value=new, mode=self.bus.ctu.communication_mode)

    @staticmethod
    def downcounter(value, reload, ticks):
        """Inclusive reload counter, including reload zero, without a carry loop."""
        if ticks <= value:
            return value - ticks, 0
        remaining = ticks - value - 1
        period = reload + 1
        return reload - remaining % period, 1 + remaining // period

    @staticmethod
    def datasheet_downcounter(value, reload, ticks, reload_phase=False):
        """Keep the reload clock distinct from decrement clocks (N+2 period).

        The live counter stays within 16 bits even at reload 65535. The first
        carry after a direct load needs N+1 clocks; subsequent carries N+2.
        """
        if not ticks:
            return value, 0, reload_phase
        if reload_phase:
            ticks -= 1
        if ticks <= value:
            return value - ticks, 0, False
        remaining = ticks - value - 1
        carries = 1 + remaining // (reload + 2)
        tail = remaining % (reload + 2)
        return (reload if tail == 0 else reload - tail + 1), carries, tail == 0

    def advance(self, cycles):
        ctu = self.bus.ctu
        start_cycle = self.cycles
        self.cycles += cycles
        self.bus.cpu_cycle = self.cycles
        mode = ctu.communication_mode
        self.mode_cycles[mode] += cycles
        # The machine stops on low-power selection. No recursive CPU clock.
        if ctu.control & CTRL_PHI2_LOW_POWER:
            return
        if self.column_tone:
            if self.column_pcm:
                self.column_pcm.observe_span(start_cycle, cycles, self.column_tone,
                                             ctu.control & 7, ctu.column_reload)
            self.column_tone.advance(start_cycle, cycles, ctu.control & 7, ctu.column_reload)
        if ctu.control & CTRL_TIMER_IRQ:
            ticks, self.timer_remainder = divmod(self.timer_remainder + cycles, self.timer_divider)
            if self.profile == "legacy":
                ctu.timer_counter, carries = self.downcounter(ctu.timer_counter, ctu.timer_reload, ticks)
            else:
                ctu.timer_counter, carries, self.timer_reload_phase = self.datasheet_downcounter(
                    ctu.timer_counter, ctu.timer_reload, ticks, self.timer_reload_phase)
            if carries:
                self.timer_carries += carries
                self.timer_pending = True
                self.event("timer-carry", carries=carries, reload=ctu.timer_reload)
        if mode == "interval-timer" or mode in PULSE_WIDTH_MODES:
            multiplier = 2 if self.profile != "legacy" and mode == "modem" else 1
            if mode in PULSE_WIDTH_MODES:
                multiplier *= self.receive_count_multiplier
            ticks, self.row_remainder = divmod(self.row_remainder + cycles * multiplier, self.timer_divider)
            if mode == "interval-timer":
                if self.profile == "legacy":
                    ctu.row_counter, carries = self.downcounter(ctu.row_counter, ctu.row_reload, ticks)
                else:
                    ctu.row_counter, carries, self.row_reload_phase = self.datasheet_downcounter(
                        ctu.row_counter, ctu.row_reload, ticks, self.row_reload_phase)
                if carries:
                    self.row_carries += carries
                    self.row_pending = True
                    self.event("row-carry", carries=carries, reload=ctu.row_reload)
            else:
                old = ctu.row_counter
                wraps = (ticks + 0xFFFF - old) // 0x10000
                ctu.row_counter = (old - ticks) & 0xFFFF
                self.receive_wraps += wraps

    def feed_rxc(self, level, source="external"):
        requested = self.bus.ctu.rxc_transition(level, source=source)
        if requested:
            self.row_pending = True
            self.event("rxc-capture", level=level, capture=self.bus.ctu.row_capture)
        return requested

    def snapshot(self):
        return {
            "enabled": True,
            "clock_profile": self.profile,
            "cpu_cycles": self.cycles,
            "cpu_cycles_per_timer_tick": self.timer_divider,
            "cpu_cycles_per_counter_tick": self.timer_divider,
            "timer_reload_phase": self.timer_reload_phase,
            "row_reload_phase": self.row_reload_phase,
            "steady_interval_ticks": "reload+1" if self.profile == "legacy" else "reload+2",
            "physical_clock_verified": False,
            "timer_pending": self.timer_pending, "row_pending": self.row_pending,
            "timer_carries": self.timer_carries, "row_carries": self.row_carries,
            "receive_counter_wraps": self.receive_wraps,
            "timer_divider_remainder": self.timer_remainder,
            "row_divider_remainder": self.row_remainder,
            "receive_count_multiplier": self.receive_count_multiplier,
            "interrupts_delivered": dict(self.delivered),
            "mode_cycles": dict(self.mode_cycles),
            "recent_events": list(self.events),
            "low_power_clock_implemented": False,
            "tone_transmit_implemented": False,
            "column_frequency_phase_implemented": self.column_tone is not None,
            "column_pcm": self.column_pcm.report() if self.column_pcm else {"enabled": False},
            "column_tone": self.column_tone.snapshot(self.bus.ctu.control & 7, self.bus.ctu.column_reload)
                           if self.column_tone else {"enabled": False, "reason": "legacy profile"},
        }
