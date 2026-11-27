"""DD8822 <-> SSI 73K212L serial control-bus adapter.

This is intentionally narrower than a modem emulator.  It models only the
microprocessor control wiring that DD8822 itself exposes through its Port-B
bit-bang routines.  Telephone-line modulation, TXD/RXD payload and carrier
behavior remain separate layers.

The mapping is an interoperability inference supported by two independent
observations:

* DD8822's routines at $B4F8-$B557 shift eight bits LSB first, pulse a clock,
  expose three address bits, and use separate read/write strobes.
* the SSI 73K212L serial command interface uses A0-A2, DATA, EXCLK, RD and WR
  with LSB-first 8-bit transfers and data committed on WR rising.

Observed DD8822 Port-B mapping:
    PB0..PB2 -> 73K212L A0..A2
    PB4      -> EXCLK
    PB5      -> RD (active low)
    PB6      -> WR (active low; rising edge commits a write)
    PB7      -> DATA

PB3 is deliberately left unassigned.
"""

from __future__ import annotations

from .protel_devices import SSI73K212L
from .protel_gpio import G65SC151GPIO
from .protel_hw import REG_PORT_B


PB_ADDRESS_MASK = 0x07
PB_EXCLK = 0x10
PB_RD = 0x20
PB_WR = 0x40
PB_DATA = 0x80
MODEM_REGISTER_MAX = 3
MAPPING_STATUS = "firmware-protocol-inferred"


class ProtelModemControlError(ValueError):
    pass


class Protel73K212LSerialControl:
    """Translate Port-B edges into 73K212L serial register transactions."""

    def __init__(self, gpio: G65SC151GPIO, modem: SSI73K212L, trace=None):
        self.gpio = gpio
        self.modem = modem
        self.trace = trace if trace is not None else []
        self.write_bits = []
        self.read_bits = []
        self.read_index = 0
        self.read_active = False
        self.last_address = None
        self.transactions = 0
        self.reset()

    def reset(self):
        self.write_bits = []
        self.read_bits = []
        self.read_index = 0
        self.read_active = False
        self.last_address = None
        # DATA is bidirectional only while a modem read is active.
        self.gpio.release_port(REG_PORT_B, PB_DATA, source="73k212l-control-reset")
        self.trace.append({"kind": "73k212l-control-reset"})

    @staticmethod
    def _address(port_value):
        return int(port_value) & PB_ADDRESS_MASK

    def _drive_data(self, bit):
        value = PB_DATA if bit else 0
        self.gpio.drive_port(
            REG_PORT_B, value, PB_DATA, source="73k212l-control-data"
        )

    def _release_data(self):
        self.gpio.release_port(
            REG_PORT_B, PB_DATA, source="73k212l-control-data"
        )

    def _begin_read(self, address):
        self.write_bits = []
        self.last_address = address
        if not 0 <= address <= MODEM_REGISTER_MAX:
            self.read_active = False
            self.read_bits = []
            self._release_data()
            self.trace.append({
                "kind": "73k212l-control-unmapped-address",
                "direction": "read",
                "address": address,
            })
            return
        value = self.modem.read_register(address)
        self.read_bits = [(value >> bit) & 1 for bit in range(8)]
        self.read_index = 0
        self.read_active = True
        # The first LSB is available after RD falls; DD8822 samples PB7 before
        # producing the first falling EXCLK edge.
        self._drive_data(self.read_bits[0])
        self.trace.append({
            "kind": "73k212l-control-read-start",
            "address": address,
            "value": value,
        })

    def _end_read(self):
        if self.read_active:
            self.trace.append({
                "kind": "73k212l-control-read-complete",
                "address": self.last_address,
                "bits": min(self.read_index + 1, 8),
            })
        self.read_active = False
        self.read_bits = []
        self.read_index = 0
        self._release_data()

    def _read_clock_falling(self):
        if not self.read_active:
            return
        self.read_index += 1
        if self.read_index < len(self.read_bits):
            self._drive_data(self.read_bits[self.read_index])
        else:
            # DD8822 has sampled all eight bits by this point.
            self._release_data()

    def _write_clock_falling(self, port_value):
        if self.read_active:
            return
        bit = 1 if (int(port_value) & PB_DATA) else 0
        if len(self.write_bits) >= 8:
            # A new clock train without a WR commit starts a fresh byte rather
            # than silently creating a 9+ bit modem transaction.
            self.trace.append({
                "kind": "73k212l-control-write-restart",
                "discarded_bits": len(self.write_bits),
            })
            self.write_bits = []
        self.write_bits.append(bit)
        self.trace.append({
            "kind": "73k212l-control-write-bit",
            "index": len(self.write_bits) - 1,
            "bit": bit,
        })

    def _commit_write(self, address):
        self.last_address = address
        if len(self.write_bits) != 8:
            self.trace.append({
                "kind": "73k212l-control-incomplete-write",
                "address": address,
                "bits": len(self.write_bits),
            })
            self.write_bits = []
            return
        if not 0 <= address <= MODEM_REGISTER_MAX:
            self.trace.append({
                "kind": "73k212l-control-unmapped-address",
                "direction": "write",
                "address": address,
                "bits": list(self.write_bits),
            })
            self.write_bits = []
            return
        value = sum((bit & 1) << i for i, bit in enumerate(self.write_bits))
        self.modem.serial_control_write(address, self.write_bits)
        self.transactions += 1
        self.trace.append({
            "kind": "73k212l-control-write",
            "address": address,
            "value": value,
            "transactions": self.transactions,
        })
        self.write_bits = []

    def port_b_written(self, old_value, new_value):
        """Observe one DD8822 write to the Port-B output latch."""
        old_value = int(old_value) & 0xFF
        new_value = int(new_value) & 0xFF
        address = self._address(new_value)

        rd_fell = bool(old_value & PB_RD) and not bool(new_value & PB_RD)
        rd_rose = not bool(old_value & PB_RD) and bool(new_value & PB_RD)
        clk_fell = bool(old_value & PB_EXCLK) and not bool(new_value & PB_EXCLK)
        wr_rose = not bool(old_value & PB_WR) and bool(new_value & PB_WR)

        if rd_fell:
            self._begin_read(address)
        if clk_fell:
            if self.read_active:
                self._read_clock_falling()
            else:
                self._write_clock_falling(new_value)
        if wr_rose and not self.read_active:
            self._commit_write(address)
        if rd_rose:
            self._end_read()

    def snapshot(self):
        return {
            "status": MAPPING_STATUS,
            "port": "PORT_B",
            "address_bits": [0, 1, 2],
            "exclk_bit": 4,
            "rd_bit": 5,
            "wr_bit": 6,
            "data_bit": 7,
            "pb3": "unassigned",
            "read_active": self.read_active,
            "read_index": self.read_index,
            "write_bits": list(self.write_bits),
            "last_address": self.last_address,
            "transactions": self.transactions,
            "scope": "73K212L control registers only; TXD/RXD and analog path not wired",
        }


class Protel4000GPIO(G65SC151GPIO):
    """G65SC151 GPIO plus the inferred DD8822 modem-control wiring."""

    def __init__(self, modem: SSI73K212L, trace=None):
        self.modem = modem
        self.modem_control = None
        super().__init__(trace)
        self.modem_control = Protel73K212LSerialControl(self, modem, self.trace)

    def reset(self):
        super().reset()
        if self.modem_control is not None:
            self.modem_control.reset()

    def write(self, address, value):
        address = int(address) & 0xFFFF
        if address != REG_PORT_B:
            return super().write(address, value)
        old = self.port_latch[REG_PORT_B]
        super().write(address, value)
        self.modem_control.port_b_written(old, self.port_latch[REG_PORT_B])
