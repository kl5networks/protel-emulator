import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_bootstrap import make_boot_bus  # noqa: E402
from protel_emulator.protel_devices import MODEM_CR0, MODEM_CR1, SSI73K212L  # noqa: E402
from protel_emulator.protel_hw import DD8822Image, EPROM_SIZE, REG_PORT_B  # noqa: E402
from protel_emulator.protel_modem_control import (  # noqa: E402
    PB_DATA,
    PB_EXCLK,
    PB_RD,
    PB_WR,
    Protel4000GPIO,
)


class Protel73K212LControlTest(unittest.TestCase):
    def setUp(self):
        self.trace = []
        self.modem = SSI73K212L(self.trace)
        self.gpio = Protel4000GPIO(self.modem, self.trace)

    def _pb(self, value):
        self.gpio.write(REG_PORT_B, value)

    def _write_register_like_dd8822(self, address, value):
        # DD8822 $B4F8-$B52D: DATA is changed first, then EXCLK is pulsed
        # low/high for each LSB-first data bit. RD and WR remain inactive/high.
        self._pb(0xFF)
        for bit in range(8):
            port = self.gpio.port_latch[REG_PORT_B] | PB_RD | PB_WR | PB_EXCLK
            if value & (1 << bit):
                port |= PB_DATA
            else:
                port &= ~PB_DATA
            self._pb(port)
            self._pb(port & ~PB_EXCLK)
            self._pb(port | PB_EXCLK)

        # Firmware then places A0-A2 on PB0-PB2 and pulses WR low/high.
        port = (self.gpio.port_latch[REG_PORT_B] & 0xF8) | (address & 0x07)
        port |= PB_DATA | PB_RD | PB_WR | PB_EXCLK
        self._pb(port)
        self._pb(port & ~PB_WR)
        self._pb(port | PB_WR)

    def _read_register_like_dd8822(self, address):
        # DD8822 $B52E-$B557 presents the register address with DATA/EXCLK/RD/WR
        # high, then lowers RD. The first LSB is sampled before the first
        # falling EXCLK edge; each falling edge advances to the next bit.
        port = 0xF8 | (address & 0x07)
        self._pb(port)
        port &= ~PB_RD
        self._pb(port)

        bits = []
        for _ in range(8):
            bits.append(1 if (self.gpio.read(REG_PORT_B) & PB_DATA) else 0)
            self._pb(port & ~PB_EXCLK)
            port |= PB_EXCLK
            self._pb(port)

        self._pb(port | PB_RD)
        return sum(bit << i for i, bit in enumerate(bits))

    def test_dd8822_write_shape_reaches_modem_register(self):
        self._write_register_like_dd8822(MODEM_CR0, 0xA5)
        self.assertEqual(self.modem.read_register(MODEM_CR0), 0xA5)
        snap = self.gpio.modem_control.snapshot()
        self.assertEqual(snap["transactions"], 1)
        self.assertEqual(snap["last_address"], MODEM_CR0)
        self.assertEqual(snap["status"], "firmware-protocol-inferred")
        self.assertTrue(any(e.get("kind") == "73k212l-control-write" and
                            e.get("value") == 0xA5 for e in self.trace))

    def test_dd8822_read_shape_gets_lsb_first_data_on_pb7(self):
        self.modem.write_register(MODEM_CR1, 0x92)
        got = self._read_register_like_dd8822(MODEM_CR1)
        self.assertEqual(got, 0x92)
        self.assertFalse(self.gpio.modem_control.read_active)
        # After RD returns high, the modem releases DATA rather than continuing
        # to force PB7. The firmware latch remains high.
        self.assertEqual(self.gpio.external_mask[REG_PORT_B] & PB_DATA, 0)
        self.assertTrue(self.gpio.port_latch[REG_PORT_B] & PB_DATA)

    def test_pb3_remains_unassigned_by_control_adapter(self):
        self._write_register_like_dd8822(MODEM_CR0, 0x33)
        snap = self.gpio.modem_control.snapshot()
        self.assertEqual(snap["pb3"], "unassigned")
        self.assertEqual(snap["address_bits"], [0, 1, 2])
        self.assertEqual(snap["exclk_bit"], 4)
        self.assertEqual(snap["rd_bit"], 5)
        self.assertEqual(snap["wr_bit"], 6)
        self.assertEqual(snap["data_bit"], 7)

    def test_boot_bus_reports_control_wired_but_data_path_unwired(self):
        image = DD8822Image(bytes([0xFF]) * EPROM_SIZE)
        bus = make_boot_bus(image, [])
        snap = bus.devices.snapshot()
        self.assertEqual(snap["wiring_status"], "partial")
        self.assertTrue(snap["modem"]["control_wired"])
        binding = snap["modem"]["control_binding"]
        self.assertEqual(binding["port"], "PORT_B")
        self.assertEqual(binding["data_bit"], 7)
        self.assertIn("TXD/RXD", snap["modem"]["wiring"])
        self.assertIn("analog", snap["modem"]["wiring"])


if __name__ == "__main__":
    unittest.main()
