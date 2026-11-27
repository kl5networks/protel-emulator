"""Electrical GPIO semantics for the G65SC151 ports used by DD8822.

The CTU data sheet makes an important distinction that the first trace-only
model did not: writes load an output latch, while reads always sample the
physical pin.  A written 1 means high/OFF (and, where fitted, the mask-option
pull-up may source current); a written 0 actively drives the pin low.  An
external switch/sensor can therefore pull a pin low even while its output latch
contains 1, without destroying the firmware's latch state.

That is exactly the behavior needed for Virtual Phone hook/program/keypad and
sensor inputs.  This module keeps those electrical semantics separate from any
still-unknown Protel board pin assignments.
"""

from __future__ import annotations

from .protel_hw import (
    G65SC151Peripherals,
    ProtelHardwareError,
    REG_PORT_A,
    REG_PORT_B,
    REG_PORT_C,
    REG_PORT_D,
    REGISTER_NAMES,
)

PORTS = (REG_PORT_A, REG_PORT_B, REG_PORT_C, REG_PORT_D)
PORT_VALID_MASK = {
    REG_PORT_A: 0xFF,
    REG_PORT_B: 0xFF,
    REG_PORT_C: 0xFF,
    REG_PORT_D: 0x07,  # PD0-PD2 only; F3 bits 3-7 read as ones.
}


class G65SC151GPIO(G65SC151Peripherals):
    """G65SC151 telecom block with data-sheet-correct GPIO pin sampling."""

    def reset(self):
        super().reset()
        # External world defaults released/high.  A device asserts an input by
        # pulling selected bits low through drive_port().
        self.external_value = {a: 0xFF for a in PORTS}
        self.external_mask = {a: 0x00 for a in PORTS}
        self._refresh_all_pins()

    def _pins(self, address):
        address = int(address) & 0xFFFF
        if address not in self.port_latch:
            raise ProtelHardwareError("$%04X is not a CTU I/O port" % address)
        valid = PORT_VALID_MASK[address]
        latch = self.port_latch[address] & valid
        mask = self.external_mask[address] & valid
        ext = self.external_value[address] & valid
        # Unmasked inputs are electrically released/high.  A masked external
        # zero can pull a high/OFF latch low.  Nothing external is allowed to
        # force a firmware-driven zero high; that would be output contention.
        external_seen = ext | (~mask & valid)
        pins = latch & external_seen
        # Undefined Port-D upper bits are documented as logic ones.
        return (pins | (~valid & 0xFF)) & 0xFF

    def _refresh_pin(self, address):
        self.port_pins[address] = self._pins(address)
        return self.port_pins[address]

    def _refresh_all_pins(self):
        for address in PORTS:
            self._refresh_pin(address)

    def drive_port(self, address, value, mask=0xFF, source="external"):
        """Drive selected input pins from a virtual external device.

        ``value`` is the external logic level and ``mask`` selects which pins
        are connected to that virtual device.  A value bit of 0 asserts/pulls
        low; a value bit of 1 releases the line high.  Firmware output latch
        bits are preserved.
        """
        address = int(address) & 0xFFFF
        if address not in self.port_latch:
            raise ProtelHardwareError("$%04X is not a CTU I/O port" % address)
        valid = PORT_VALID_MASK[address]
        mask = int(mask) & valid
        value = int(value) & valid
        old_pins = self._pins(address)
        self.external_mask[address] = (
            (self.external_mask[address] & ~mask) | mask
        ) & valid
        self.external_value[address] = (
            (self.external_value[address] & ~mask) | (value & mask)
        ) & valid
        pins = self._refresh_pin(address)
        self.trace.append({
            "kind": "ctu-pin-drive",
            "address": address,
            "register": REGISTER_NAMES[address],
            "source": str(source),
            "mask": mask,
            "external": self.external_value[address],
            "latch": self.port_latch[address],
            "old_pins": old_pins,
            "pins": pins,
        })
        return pins

    def release_port(self, address, mask=0xFF, source="external"):
        address = int(address) & 0xFFFF
        if address not in self.port_latch:
            raise ProtelHardwareError("$%04X is not a CTU I/O port" % address)
        valid = PORT_VALID_MASK[address]
        mask = int(mask) & valid
        old_pins = self._pins(address)
        self.external_mask[address] &= ~mask & valid
        self.external_value[address] |= mask
        pins = self._refresh_pin(address)
        self.trace.append({
            "kind": "ctu-pin-release",
            "address": address,
            "register": REGISTER_NAMES[address],
            "source": str(source),
            "mask": mask,
            "latch": self.port_latch[address],
            "old_pins": old_pins,
            "pins": pins,
        })
        return pins

    # Compatibility with the early debugger API.  Its old implementation
    # replaced pin state directly; now it means "an external device drives
    # these selected pins", which is what a debugger input should mean.
    def set_port_pins(self, address, value, mask=0xFF):
        return self.drive_port(address, value, mask, source="debugger")

    def read(self, address):
        address = int(address) & 0xFFFF
        if address in self.port_latch:
            value = self._refresh_pin(address)
            self.trace.append({
                "kind": "ctu-read",
                "address": address,
                "register": REGISTER_NAMES[address],
                "value": value,
                "latch": self.port_latch[address],
                "external_mask": self.external_mask[address],
                "external": self.external_value[address],
            })
            return value
        return super().read(address)

    def write(self, address, value):
        address = int(address) & 0xFFFF
        if address not in self.port_latch:
            return super().write(address, value)
        value = int(value) & 0xFF
        valid = PORT_VALID_MASK[address]
        # Nonexistent PD3-PD7 remain high; all other ports take all 8 bits.
        value = (value & valid) | (~valid & 0xFF)
        old = self.port_latch[address]
        old_pins = self._pins(address)
        self.port_latch[address] = value
        pins = self._refresh_pin(address)
        self.trace.append({
            "kind": "ctu-write",
            "address": address,
            "register": REGISTER_NAMES[address],
            "old": old,
            "value": value,
            "old_pins": old_pins,
            "pins": pins,
        })

    def snapshot(self):
        out = super().snapshot()
        out["port_latches"] = {
            REGISTER_NAMES[a]: self.port_latch[a] for a in PORTS
        }
        out["port_pins"] = {
            REGISTER_NAMES[a]: self._pins(a) for a in PORTS
        }
        out["external_masks"] = {
            REGISTER_NAMES[a]: self.external_mask[a] for a in PORTS
        }
        out["external_values"] = {
            REGISTER_NAMES[a]: self.external_value[a] for a in PORTS
        }
        # Keep the legacy `ports` field useful to old UI code: it means the
        # sampled physical pin state, not the output latch.
        out["ports"] = dict(out["port_pins"])
        return out
