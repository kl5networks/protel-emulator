"""Event-driven G65SC151 Receive Carrier (RXC) model for DD8822.

This is intentionally a small layer on top of the already-tested DD8822
machine.  It implements only behavior stated by the G65SC150/151 data book:

* CCX=010 uses RRC as a pulse-width timer.
* both RXC edges capture the current RRC value into the readable RRR and
  request the dedicated Row/Receive interrupt.
* the counter continues counting after a capture.
* modem modes CCX=101 and CCX=110 include the same receive function.

The known 4000/8000 path must also retain the inferred 73K212L Port-B control
adapter.  Receive support therefore composes with ``Protel4000GPIO`` rather
than replacing it.  The physical 73K212L RXC/TXD/RXD wiring itself is still
unproven and remains disconnected.
"""

from __future__ import annotations

import time

from .protel_board_io import ProtelBoardIO
from .protel_hw import COMM_MODES
from .protel_machine import (
    CTU_CPU_CYCLES_PER_ROW_TICK,
    DD8822FirmwareMachine,
    declare_row_deadline,
    declare_row_modes,
)
from .protel_modem_control import Protel4000GPIO
from .protel_receive import G65SC151ReceiveGPIO, PULSE_WIDTH_MODES, _ReceiveCaptureMixin


class Protel4000ReceiveGPIO(_ReceiveCaptureMixin, Protel4000GPIO):
    """DD8822 GPIO with both RXC capture and 73K212L control-bus behavior."""


class DD8822ReceiveMachine(DD8822FirmwareMachine):
    """DD8822 machine with an event-driven CTU RXC input.

    The parent remains the tested timer/interrupt implementation. This class
    adds continuous RRC counting in pulse-width receive modes while preserving
    the Port-B modem-control adapter installed by the DD8822 bootstrap bus.
    """

    def reset(self):
        super().reset()
        modem = self.memory.devices.modem
        ctu = Protel4000ReceiveGPIO(modem, self.trace)
        self.memory.ctu = ctu
        # Keep every consumer of the bootstrap bus pointed at the composed
        # object; otherwise receive support would silently disconnect the
        # already-inferred modem control bus.
        self.memory.modem_control = ctu.modem_control
        self.memory.board_io = ProtelBoardIO(ctu, self.trace)
        self.rxc_cycle_remainder = 0
        self.rxc_counter_wraps = 0

    def _advance_row_receive(self, cycles):
        ctu = self.memory.ctu
        if ctu.communication_mode == "interval-timer":
            return super()._advance_row_receive(cycles)
        if ctu.communication_mode not in PULSE_WIDTH_MODES:
            return

        cycles = max(0, int(cycles))
        if not cycles:
            return
        total = self.rxc_cycle_remainder + cycles
        ticks, self.rxc_cycle_remainder = divmod(
            total, CTU_CPU_CYCLES_PER_ROW_TICK
        )
        if not ticks:
            return

        # Pulse-width mode is a free-running measurement between RXC edges.
        # The data book explicitly says the counter continues after capture.
        # It does not require a Row/Receive interrupt on counter wrap, so wraps
        # are diagnostic only; RXC edges are the interrupt source here.
        old = ctu.row_counter & 0xFFFF
        total_count = old - ticks
        wraps = 0
        while total_count < 0:
            total_count += 0x10000
            wraps += 1
        ctu.row_counter = total_count & 0xFFFF
        if wraps:
            self.rxc_counter_wraps += wraps
            self.trace.append({
                "kind": "ctu-rxc-counter-wrap",
                "wraps": wraps,
                "total_wraps": self.rxc_counter_wraps,
                "at": time.time(),
            })

    def feed_rxc(self, level, source="external"):
        """Drive an RXC edge into the CTU and service its interrupt boundary."""
        requested = self.memory.ctu.rxc_transition(level, source=source)
        if requested:
            self.row_interrupt_pending = True
            # The edge is asynchronous to the CPU. Treat it as arriving between
            # instructions, which is exactly where the emulator can safely
            # enter the CTU's nonstandard $FFF8 interrupt vector.
            self._service_interrupts()
        return requested

    def snapshot(self):
        out = super().snapshot()
        out["rxc"] = dict(self.memory.ctu.snapshot()["rxc"])
        out["rxc"].update({
            "cpu_cycles_per_counter_tick": CTU_CPU_CYCLES_PER_ROW_TICK,
            "cycle_remainder": self.rxc_cycle_remainder,
            "counter_wraps": self.rxc_counter_wraps,
            "board_wiring": "unproven; no 73K212L RXC/TXD/RXD pin binding assigned",
        })
        out["modem_control"] = self.memory.modem_control.snapshot()
        return out


# The phone loop skips _advance_row_receive in modes where it does nothing.
declare_row_modes(DD8822ReceiveMachine._advance_row_receive,
                  {"interval-timer"} | PULSE_WIDTH_MODES)

_PULSE_WIDTH_CODES = frozenset(code for code, name in COMM_MODES.items()
                               if name in PULSE_WIDTH_MODES)


def _receive_deadline(machine, now, mode):
    """When the phone loop must next run _advance_row_receive itself: the
    interval timer's carry, or the pulse-width counter's next wrap (it is
    traced and counted, so it must land after the same instruction)."""
    if mode in _PULSE_WIDTH_CODES:
        ctu = machine.memory.ctu
        return now + 2 * (ctu.row_counter + 1) - machine.rxc_cycle_remainder
    return machine._row_interval_deadline(now, mode)


declare_row_deadline(DD8822ReceiveMachine._advance_row_receive, _receive_deadline)
