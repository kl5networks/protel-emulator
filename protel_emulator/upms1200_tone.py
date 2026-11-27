"""Bounded column tone model derived from the G65SC150 frequency formula.

GTE's 1987 data book, pp. 1-71..1-74, specifies 26 phase steps and
F=OSC/(K*(N+2)): K=52 outside modem mode, K=26 in modem mode. CPU=OSC/4.
Time is kept in oscillator clocks (quarter CPU cycles), so no rounding
accumulates. This is a frequency/phase model, not the undocumented DAC PLA,
line filter, comparator, or a verified UPMS board oscillator.
"""

from collections import deque
from math import sin, tau


class UPMSColumnTone:
    def __init__(self, reload_offset=2):
        if type(reload_offset) is not int or reload_offset not in (1, 2):
            raise ValueError("column reload offset must be 1 (frequency table) or 2 (formula)")
        self.reload_offset = reload_offset
        self.phase_step = 0
        self.ticks_remaining = None
        self.phase_advances = 0
        self.zero_crossings = 0
        self.history = deque(maxlen=128)

    def enable(self, reload):
        # Startup count/phase are a fixture. Subsequent reloads follow the
        # carry-transfer path in Figure 10; CTR writes never reset phase.
        self.ticks_remaining = reload + self.reload_offset

    def advance(self, start_cycle, cycles, mode, reload):
        if mode not in (4, 5, 6, 7) or not cycles:
            return
        if self.ticks_remaining is None:
            self.enable(reload)
        oscillator_clocks_per_tick = 1 if mode == 5 else 2
        ticks = cycles * (4 // oscillator_clocks_per_tick)
        first = self.ticks_remaining
        if ticks < first:
            self.ticks_remaining -= ticks
            return
        period = reload + self.reload_offset
        carries = 1 + (ticks - first) // period
        self.ticks_remaining = period - (ticks - first) % period
        # Only the last 128 crossings are retained. Advancing a large span
        # costs at most 128 iterations, even with register zero.
        first_crossing = 13 - self.phase_step % 13
        if carries >= first_crossing:
            count = 1 + (carries - first_crossing) // 13
            self.zero_crossings += count
            for i in range(max(0, count - self.history.maxlen), count):
                carry = first_crossing + i * 13
                at = start_cycle * 4 + (first + (carry - 1) * period) * oscillator_clocks_per_tick
                phase = (self.phase_step + carry) % 26
                self.history.append({"oscillator_clock": at, "cpu_cycle_quarters": at,
                                     "phase_step": phase, "level": int(phase < 13)})
        self.phase_step = (self.phase_step + carries) % 26
        self.phase_advances += carries

    def snapshot(self, mode, reload):
        k = 26 if mode == 5 else 52
        return {"enabled": mode in (4, 5, 6, 7),
                "scope": "manufacturer frequency formula and phase; no line audio or DAC transfer function",
                "column_reload": reload, "reload_offset": self.reload_offset,
                "frequency_divisor_of_oscillator": k * (reload + self.reload_offset),
                "phase_step": self.phase_step, "phase_steps_per_wave": 26,
                "normalized_ideal_sine": sin(tau * self.phase_step / 26),
                "polarity": int(self.phase_step < 13),
                "counter_ticks_remaining": self.ticks_remaining,
                "phase_advances": self.phase_advances, "zero_crossings": self.zero_crossings,
                "crossings_outside_history": self.zero_crossings - len(self.history),
                "recent_zero_crossings": list(self.history),
                "startup_phase_and_count_verified": False,
                "reload_policy": "CTR changes take effect at next carry; phase retained while disabled"}
