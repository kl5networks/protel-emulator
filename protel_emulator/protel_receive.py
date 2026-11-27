"""Generic G65SC151 RXC capture, shared by phone and UPMS laboratories.

Register/edge semantics come from the existing receive model. Physical
board wiring, tone generation and analog filtering are intentionally separate.
"""

from .protel_gpio import G65SC151GPIO
from .protel_hw import REG_CONTROL, REG_ROW_RX_HI, REG_ROW_RX_LO

PULSE_WIDTH_MODES = frozenset(("pulse-width-timer", "modem", "modem-div2"))


class _ReceiveCaptureMixin:
    """Documented RXC capture behavior layered over any compatible GPIO."""

    def reset(self):
        super().reset()
        self.rxc_level = 0
        self.rxc_transitions = 0
        self.row_capture = 0
        self.row_capture_valid = False

    @property
    def pulse_width_receive_active(self):
        return self.communication_mode in PULSE_WIDTH_MODES

    def write(self, address, value):
        address = int(address) & 0xFFFF
        old_mode = self.communication_mode if address == REG_CONTROL else None
        super().write(address, value)
        if address == REG_CONTROL and self.communication_mode != old_mode:
            # A mode transition reloads RRC from RRR in the base hardware
            # model. Any previous pulse measurement no longer belongs to the
            # newly selected receive mode.
            self.row_capture_valid = False

    def read(self, address):
        address = int(address) & 0xFFFF
        if (address in (REG_ROW_RX_LO, REG_ROW_RX_HI)
                and self.pulse_width_receive_active
                and self.row_capture_valid):
            value = (self.row_capture & 0xFF) if address == REG_ROW_RX_LO else (
                (self.row_capture >> 8) & 0xFF
            )
            self.trace.append({
                "kind": "ctu-rxc-capture-read",
                "address": address,
                "value": value,
                "capture": self.row_capture,
                "mode": self.communication_mode,
            })
            return value
        return super().read(address)

    def rxc_transition(self, level, source="external"):
        """Apply one physical RXC logic level change.

        Returns True when the transition requests the Row/Receive interrupt.
        Re-applying the same level is not an edge and has no receive effect.
        """
        level = 1 if int(level) else 0
        if level == self.rxc_level:
            return False
        old = self.rxc_level
        self.rxc_level = level
        self.rxc_transitions += 1
        event = {
            "kind": "ctu-rxc-edge",
            "old": old,
            "level": level,
            "source": str(source),
            "mode": self.communication_mode,
            "transition": self.rxc_transitions,
        }
        if self.pulse_width_receive_active:
            # The data book states that either RXC edge transfers the counter
            # value to RRR and interrupts, while RRC continues counting.
            self.row_capture = self.row_counter & 0xFFFF
            self.row_capture_valid = True
            event["capture"] = self.row_capture
            event["interrupt"] = True
        else:
            event["interrupt"] = False
        self.trace.append(event)
        return bool(event["interrupt"])

    def snapshot(self):
        out = super().snapshot()
        out["rxc"] = {
            "level": self.rxc_level,
            "transitions": self.rxc_transitions,
            "pulse_width_receive_active": self.pulse_width_receive_active,
            "capture": self.row_capture if self.row_capture_valid else None,
            "capture_valid": self.row_capture_valid,
        }
        return out


class G65SC151ReceiveGPIO(_ReceiveCaptureMixin, G65SC151GPIO):
    """Generic CTU GPIO plus documented RXC capture behavior."""
