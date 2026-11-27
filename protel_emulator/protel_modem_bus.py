"""4000/8000 bus extension for explicitly bound modem RXD experiments.

DD8822's receive routine polls bit 3 of zero-page $0010.  The physical source
of that bit is not yet proven, so the base :class:`DD8822Bus` must continue to
behave as ordinary RAM there.

This subclass adds one deliberately narrow hook: if a modem data-plane object
is attached and its RX endpoint is explicitly bound to ``$0010.3``, reads of
$0010 project the next modem RXD bit onto bit 3 while preserving every other
RAM bit.  With no binding, reads are identical to the base bus and queued modem
bits are not consumed.

The class is used only by the verified Protel 4000/8000 bootstrap path.  Other
Protel profiles never inherit this experiment automatically.
"""

from __future__ import annotations

from .protel_hw import DD8822Bus


STATUS_ADDRESS = 0x0010


class Protel4000DataBus(DD8822Bus):
    """DD8822 bus with an opt-in $0010.3 modem-RXD read overlay."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.external_inputs = {}
        self.bank_map = None
        # protel_board_map.DD8822BoardMap when the found board map is on: told
        # about writes to $2B and port A so the coin relay can answer.
        self.board_map = None
        # protel_board_map.BoardClock when the board map is on: reads of
        # $30-$36, the board's real-time clock, come from it.
        self.board_clock = None

    def enable_bank_map(self):
        """Connect the explicit low-window ROM/SRAM hypothesis once per reset."""
        from .protel_bank_map import DD8822BankMap
        if self.bank_map is not None:
            raise ValueError("experimental bank map is already enabled")
        self.bank_map = DD8822BankMap(self)
        return self.bank_map.snapshot()

    def __setitem__(self, key, value):
        address, value = int(key) & 0xFFFF, int(value) & 0xFF
        if self.bank_map is not None and self.bank_map.contains(address):
            self.bank_map.write(address, value)
            return
        super().__setitem__(address, value)
        if self.board_map is not None and (address == 0x2B or address == 0xF0):
            self.board_map.relay_written(self)

    def drive_status_input(self, address, value, mask, evidence):
        """Explicit experimental read overlay; retain the underlying RAM writes.

        $24 is used by the external interrupt dispatcher; $28's low nibble
        supplies the key code consumed at F063. $2D's low bits
        affect boot/shutdown decisions. $2C carries the coin code (bits 5-4)
        and the power-up cause (3-0), $2B bit 7 and $10 bit 2 the coin relay's
        feedback, $10 bits 6-7 the line-state inputs (protel_board_map.py).
        $10 bit 3 is never overlaid here: it is the modem's RXD. No address's
        physical decode is established, so these inputs are never assigned
        automatically.
        """
        address, mask, value = int(address), int(mask), int(value)
        allowed = {0x24: 0xFF, 0x28: 0x0F, 0x2D: 0x1F, 0x2C: 0x3F, 0x2B: 0x80, 0x10: 0xC4}
        if address not in allowed or not 0 < mask <= 0xFF or mask & ~allowed[address]:
            raise ValueError("experimental status input must be $24, the low nibble of $28, the low bits"
                             " of $2D, the low six bits of $2C, $2B bit 7, or $10 bits 2, 6 and 7")
        if not str(evidence).strip():
            raise ValueError("experimental status input requires an evidence note")
        old = self.external_inputs.get(address, {"mask": 0, "value": 0})
        row = {"mask": old["mask"] | mask,
               "value": (old["value"] & ~mask) | (value & mask),
               "status": "experimental", "evidence": str(evidence)[:300]}
        if old != row:
            self.external_inputs[address] = row
            self.trace.append({"kind": "dd8822-status-input-drive", "address": address, **row})

    def release_status_input(self, address, mask):
        address, mask = int(address), int(mask) & 0xFF
        row = self.external_inputs.get(address)
        if row is not None:
            row["mask"] &= ~mask
            if not row["mask"]:
                del self.external_inputs[address]
            self.trace.append({"kind": "dd8822-status-input-release", "address": address, "mask": mask})

    def status_input_snapshot(self):
        return {"%04X" % a: dict(row) for a, row in self.external_inputs.items()}

    def __getitem__(self, key):
        if isinstance(key, slice):
            return super().__getitem__(key)

        address = int(key) & 0xFFFF
        if self.bank_map is not None and self.bank_map.contains(address):
            return self.bank_map.read(address)
        clock = self.board_clock
        if clock is not None and 0x30 <= address <= 0x36:
            value = clock.read(address, self.low_ram)
            self.trace.append({"kind": "dd8822-clock-read", "address": address, "value": value,
                               "status": "experimental"})
            return value
        external = self.external_inputs.get(address)
        if external is not None:
            plane = getattr(self, "modem_data", None)
            if address == STATUS_ADDRESS and plane is not None:
                # An overlay on $10 (the coin relay's armature, line state)
                # must not hide the modem's RXD on bit 3 of the same byte.
                if self.low_image_overlay and not self.low_written[address]:
                    raw = plane.overlay_status_0010(self.image.low_image_byte(address))
                else:
                    raw = plane.overlay_status_0010(self.low_ram[address])
            else:
                raw = super().__getitem__(address)
            value = (raw & ~external["mask"]) | (external["value"] & external["mask"])
            self.trace.append({"kind": "dd8822-status-input-read", "address": address,
                               "raw_value": raw, "value": value, "mask": external["mask"],
                               "status": "experimental"})
            return value
        plane = getattr(self, "modem_data", None)
        if address != STATUS_ADDRESS or plane is None:
            return super().__getitem__(address)

        # $0010 is ordinary external low RAM in the current DD8822 model.  Do
        # not call the parent here because it would log an unfiltered ram-read
        # before the firmware-visible RXD overlay is applied.
        if self.low_image_overlay and not self.low_written[address]:
            raw = self.image.low_image_byte(address)
            source_kind = "low-image-read"
        else:
            raw = self.low_ram[address]
            source_kind = "ram-read"

        value = plane.overlay_status_0010(raw)
        event = {
            "kind": source_kind,
            "address": address,
            "value": value,
        }
        if value != raw:
            event["raw_value"] = raw
            event["modem_rxd_overlay"] = True
        self.trace.append(event)
        return value
