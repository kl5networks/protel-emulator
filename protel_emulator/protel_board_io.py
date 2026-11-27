"""Protel 4000/8000 board-signal bindings for Virtual Phone.

The G65SC151 GPIO electrical model is known, but the Protel PCB's assignment
of hook/program/sensor signals to individual CTU pins is not yet proven. This
layer keeps those two facts separate:

* Virtual Phone can express a logical board input now (HOOK, PROGRAM, etc.).
* No CTU pin changes until that signal has an explicit, traceable binding.
* A binding is either ``experimental`` or ``verified``; verified requires an
  evidence note, so a useful lab hypothesis cannot silently become hardware
  truth.
* Once a binding exists, the existing console control drives the physical-pin
  model without putting pin masks into UI handlers.

Bindings are intentionally data, not scattered bit masks in web code.
"""

from __future__ import annotations

from dataclasses import dataclass

from .protel_gpio import G65SC151GPIO, PORT_VALID_MASK
from .protel_hw import (
    REG_PORT_A,
    REG_PORT_B,
    REG_PORT_C,
    REG_PORT_D,
    REGISTER_NAMES,
)


PORTS_BY_NAME = {
    "A": REG_PORT_A,
    "B": REG_PORT_B,
    "C": REG_PORT_C,
    "D": REG_PORT_D,
    "PORT_A": REG_PORT_A,
    "PORT_B": REG_PORT_B,
    "PORT_C": REG_PORT_C,
    "PORT_D": REG_PORT_D,
}

BINDING_STATES = frozenset(("experimental", "verified"))

# These are logical events Virtual Phone already knows how to represent. The
# list deliberately does not claim how the real board wires them.
KNOWN_INPUT_SIGNALS = {
    "hook": "handset switch",
    "program": "PROGRAM pushbutton",
    "coin_sensor": "coin/chute sensor input",
    "dtmf_strobe": "external DTMF decoder data-valid/strobe",
    # One logical input per coin the terminal can drop, and the line's ring
    # detector. Which CTU pins (and what pulse shape) the real coin
    # validator and ring opto drive is not known; like HOOK and PROGRAM,
    # these change nothing on the CPU until an operator binds them.
    "coin_nickel": "coin validator: 5 cent coin accepted",
    "coin_dime": "coin validator: 10 cent coin accepted",
    "coin_quarter": "coin validator: 25 cent coin accepted",
    "ring": "ring detector (ringing voltage on the line)",
}


class ProtelBoardIOError(ValueError):
    pass


@dataclass(frozen=True)
class SignalBinding:
    signal: str
    port: int
    bit: int
    active_low: bool = True
    status: str = "experimental"
    evidence: str = ""

    @property
    def mask(self):
        return 1 << self.bit

    def as_dict(self):
        return {
            "signal": self.signal,
            "port": REGISTER_NAMES[self.port],
            "address": "%04X" % self.port,
            "bit": self.bit,
            "mask": "%02X" % self.mask,
            "active_low": self.active_low,
            "status": self.status,
            "evidence": self.evidence,
        }


class ProtelBoardIO:
    """Translate logical phone inputs into explicitly bound CTU pin levels."""

    def __init__(self, gpio: G65SC151GPIO, trace=None):
        if not isinstance(gpio, G65SC151GPIO):
            raise ProtelBoardIOError("board I/O requires the G65SC151 GPIO model")
        self.gpio = gpio
        self.trace = trace if trace is not None else []
        self.bindings = {}
        self.logical = {name: False for name in KNOWN_INPUT_SIGNALS}

    @staticmethod
    def _signal(name):
        name = str(name or "").strip().lower()
        if name not in KNOWN_INPUT_SIGNALS:
            raise ProtelBoardIOError(
                "unknown board input %r; expected %s" %
                (name, ", ".join(sorted(KNOWN_INPUT_SIGNALS)))
            )
        return name

    @staticmethod
    def _port(port):
        if isinstance(port, str):
            key = port.strip().upper()
            if key not in PORTS_BY_NAME:
                raise ProtelBoardIOError("port must be A, B, C or D")
            return PORTS_BY_NAME[key]
        port = int(port) & 0xFFFF
        if port not in PORT_VALID_MASK:
            raise ProtelBoardIOError("address $%04X is not a CTU GPIO port" % port)
        return port

    @staticmethod
    def _status(status, evidence):
        status = str(status or "experimental").strip().lower()
        if status not in BINDING_STATES:
            raise ProtelBoardIOError(
                "binding status must be experimental or verified"
            )
        evidence = str(evidence or "").strip()[:300]
        if status == "verified" and not evidence:
            raise ProtelBoardIOError(
                "verified board-input bindings require an evidence note"
            )
        return status, evidence

    def bind_input(self, signal, port, bit, active_low=True, evidence="",
                   status="experimental"):
        signal = self._signal(signal)
        port = self._port(port)
        bit = int(bit)
        valid = PORT_VALID_MASK[port]
        if not 0 <= bit <= 7 or not (valid & (1 << bit)):
            raise ProtelBoardIOError(
                "%s does not have GPIO bit %d" % (REGISTER_NAMES[port], bit)
            )
        status, evidence = self._status(status, evidence)

        # Do not silently let two logical devices fight over the same unknown
        # board wire. A deliberate rebind of the same signal is allowed.
        for other_name, other in self.bindings.items():
            if other_name != signal and other.port == port and other.bit == bit:
                raise ProtelBoardIOError(
                    "%s bit %d is already bound to %s" %
                    (REGISTER_NAMES[port], bit, other_name)
                )

        old = self.bindings.get(signal)
        if old is not None:
            self.gpio.release_port(old.port, old.mask, source="unbind:%s" % signal)

        binding = SignalBinding(
            signal=signal,
            port=port,
            bit=bit,
            active_low=bool(active_low),
            status=status,
            evidence=evidence,
        )
        self.bindings[signal] = binding
        self.trace.append({
            "kind": "protel-signal-bind",
            **binding.as_dict(),
        })
        # Immediately apply the current logical state so a binding made while
        # the handset is already off-hook has deterministic electrical state.
        self._apply(binding, self.logical[signal])
        return binding

    def unbind_input(self, signal):
        signal = self._signal(signal)
        binding = self.bindings.pop(signal, None)
        if binding is not None:
            self.gpio.release_port(binding.port, binding.mask,
                                   source="unbind:%s" % signal)
            self.trace.append({"kind": "protel-signal-unbind", "signal": signal})
        return binding

    def _apply(self, binding, asserted):
        asserted = bool(asserted)
        # Active-low switch: asserted => physical zero. Active-high: asserted
        # => one. drive_port keeps the external source separate from the CTU's
        # output latch and makes contention visible in diagnostics.
        level = 0 if (asserted == binding.active_low) else 1
        value = binding.mask if level else 0
        pins = self.gpio.drive_port(
            binding.port, value, binding.mask, source="signal:%s" % binding.signal
        )
        self.trace.append({
            "kind": "protel-signal-drive",
            "signal": binding.signal,
            "asserted": asserted,
            "level": level,
            "port": REGISTER_NAMES[binding.port],
            "bit": binding.bit,
            "status": binding.status,
            "pins": pins,
        })
        return pins

    def set_input(self, signal, asserted):
        signal = self._signal(signal)
        asserted = bool(asserted)
        self.logical[signal] = asserted
        binding = self.bindings.get(signal)
        if binding is None:
            self.trace.append({
                "kind": "protel-signal-unmapped",
                "signal": signal,
                "asserted": asserted,
            })
            return False
        self._apply(binding, asserted)
        return True

    def snapshot(self):
        states = {binding.status for binding in self.bindings.values()}
        if not states:
            mapping_status = "unmapped"
        elif states == {"verified"}:
            mapping_status = "verified"
        else:
            mapping_status = "partial"
        return {
            "mapping_status": mapping_status,
            "logical_inputs": dict(self.logical),
            "bindings": {
                name: binding.as_dict()
                for name, binding in sorted(self.bindings.items())
            },
            "known_inputs": dict(KNOWN_INPUT_SIGNALS),
        }
