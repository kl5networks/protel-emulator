"""X28C256 software-data-protection state machine.

DD8822 contains the exact Xicor command algorithms, so SDP is no longer an
optional nicety for the download-firmware-bank emulator.  This layer extends
the existing byte/page/timing model without changing its low-level ``write``
API: board bus adapters use ``bus_write`` when CPU writes should be interpreted
as real X28C256 command/data cycles.
"""

from __future__ import annotations

from .protel_devices import ProtelDeviceError, X28C256


SDP_PREFIX = (
    (0x5555, 0xAA),
    (0x2AAA, 0x55),
)
SDP_ENABLE = SDP_PREFIX + ((0x5555, 0xA0),)
SDP_DISABLE = SDP_PREFIX + (
    (0x5555, 0x80),
    (0x5555, 0xAA),
    (0x2AAA, 0x55),
    (0x5555, 0x20),
)


class X28C256SDP(X28C256):
    """X28C256 with manufacturer-defined SDP command recognition.

    ``write`` remains the raw page-load primitive inherited from X28C256.
    ``bus_write`` is the CPU-facing path and enforces protection/command state.
    This separation keeps existing chip tests deterministic while allowing the
    Protel board mapper to behave like the real EEPROM.
    """

    def __init__(self, data=None, trace=None, write_us=None,
                 software_protected=False):
        kwargs = {}
        if write_us is not None:
            kwargs["write_us"] = write_us
        super().__init__(data=data, trace=trace, **kwargs)
        self.software_protected = bool(software_protected)
        self._command = []
        self._write_gate = not self.software_protected
        self._protect_after_program = False

    @staticmethod
    def _pair(address, value):
        return (int(address) & 0x7FFF, int(value) & 0xFF)

    @staticmethod
    def _is_prefix(candidate, sequence):
        return tuple(sequence[:len(candidate)]) == tuple(candidate)

    def _command_candidates(self, candidate):
        return [seq for seq in (SDP_ENABLE, SDP_DISABLE)
                if self._is_prefix(candidate, seq)]

    def _trace_command(self, pair, state="progress"):
        self.trace.append({
            "kind": "x28c256-sdp-command",
            "address": pair[0],
            "value": pair[1],
            "step": len(self._command),
            "state": state,
            "protected": self.software_protected,
        })

    def bus_write(self, address, value):
        """Apply one CPU-visible write cycle with SDP semantics.

        Return ``command`` for a consumed SDP byte, ``data`` for a page-data
        load and ``protected`` when a write is blocked.  An invalid sequence
        after an SDP prefix is surfaced instead of guessing whether those
        command-looking bytes were intended as ordinary data.
        """
        address = self._address(address)
        value = int(value) & 0xFF
        pair = self._pair(address, value)

        # Once a command prefix has begun, only a documented continuation is
        # accepted.  Surfacing an abort is safer for reverse engineering than
        # silently programming command bytes into the EEPROM.
        if self._command:
            candidate = tuple(self._command) + (pair,)
            possible = self._command_candidates(candidate)
            if not possible:
                prior = tuple(self._command)
                self._command = []
                self.trace.append({
                    "kind": "x28c256-sdp-abort",
                    "sequence": prior,
                    "address": pair[0],
                    "value": pair[1],
                })
                raise ProtelDeviceError("invalid X28C256 software-protection command sequence")
            self._command.append(pair)
            self._trace_command(pair)
            candidate = tuple(self._command)
            if candidate == SDP_ENABLE:
                self._command = []
                self._write_gate = True
                self._protect_after_program = True
                self.trace.append({
                    "kind": "x28c256-sdp-write-enabled",
                    "protected": self.software_protected,
                })
            elif candidate == SDP_DISABLE:
                self._command = []
                self.software_protected = False
                self._write_gate = True
                self._protect_after_program = False
                self.trace.append({"kind": "x28c256-sdp-disabled"})
            return "command"

        # AA@5555 is the shared first byte for both documented algorithms.
        if pair == SDP_PREFIX[0]:
            self._command = [pair]
            self._trace_command(pair)
            return "command"

        if self.software_protected and not self._write_gate:
            self.trace.append({
                "kind": "x28c256-write-protected",
                "address": address,
                "value": value,
            })
            return "protected"

        self.write(address, value)
        return "data"

    def _finish_program(self):
        was_busy = self.busy
        super()._finish_program()
        if was_busy and not self.busy and self._protect_after_program:
            self.software_protected = True
            self._write_gate = False
            self._protect_after_program = False
            self.trace.append({"kind": "x28c256-sdp-protected"})

    def snapshot(self):
        out = super().snapshot()
        out["software_data_protection"] = {
            "modeled": True,
            "protected": self.software_protected,
            "command_step": len(self._command),
            "write_gate": self._write_gate,
            "protect_after_program": self._protect_after_program,
        }
        return out
