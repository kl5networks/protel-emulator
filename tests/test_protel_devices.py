import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_devices import (  # noqa: E402
    MODEM_CR0,
    MODEM_CR1,
    MODEM_DR,
    MODEM_TR,
    ProtelDeviceError,
    SSI73K212L,
    X28C256,
    X28C256_PAGE_LOAD_US,
    X28C256_WRITE_US,
)


class SSI73K212LTest(unittest.TestCase):
    def test_reset_command_clears_control_data_and_self_clears(self):
        m = SSI73K212L([])
        m.write_register(MODEM_CR0, 0x33)
        m.write_register(MODEM_TR, 0x80)
        m.set_detect(0x28)
        m.feed_rxd([0, 1]); m.txd(0)
        generation = m.reset_generation
        m.serial_control_write(MODEM_CR1, [0, 0, 1, 0, 0, 0, 0, 0])
        self.assertEqual(m.snapshot()['registers'], {'CR0': 0, 'CR1': 0, 'DR': 0, 'TR': 0})
        self.assertEqual(m.reset_generation, generation + 1)
        self.assertFalse(m.rxd_bits)
        self.assertFalse(m.txd_bits)
        self.assertEqual(m.rxd_level, 1)

    def test_primary_registers_and_read_only_detect(self):
        m = SSI73K212L([])
        m.write_register(MODEM_CR0, 0xA5)
        m.write_register(MODEM_TR, 0x33)
        self.assertEqual(m.read_register(MODEM_CR0), 0xA5)
        self.assertEqual(m.read_register(MODEM_TR), 0x33)
        m.set_detect(0x80, 0x80, source="carrier")
        self.assertEqual(m.read_register(MODEM_DR), 0x80)
        with self.assertRaises(ProtelDeviceError):
            m.write_register(MODEM_DR, 0xFF)

    def test_serial_control_transaction_is_lsb_first(self):
        m = SSI73K212L([])
        bits = [1, 0, 1, 0, 0, 1, 0, 1]  # 0xA5, LSB first
        self.assertEqual(m.serial_control_write(MODEM_CR0, bits), 0xA5)
        self.assertEqual(m.serial_control_read(MODEM_CR0), bits)

    def test_txd_rxd_data_plane_is_separate_from_control_registers(self):
        m = SSI73K212L([])
        m.write_register(MODEM_CR0, 0x12)
        m.txd(1)
        m.txd(0)
        self.assertEqual(m.drain_txd(), [1, 0])
        m.feed_rxd([0, 1, 1])
        self.assertEqual([m.rxd(), m.rxd(), m.rxd()], [0, 1, 1])
        self.assertEqual(m.read_register(MODEM_CR0), 0x12)


class X28C256Test(unittest.TestCase):
    def test_page_load_commits_after_window_and_write_cycle(self):
        e = X28C256(trace=[])
        e.write(0x0120, 0x12)
        e.advance_us(50)
        e.write(0x0121, 0x34)
        self.assertEqual(e.read(0x0120), 0xFF)  # not programmed yet
        e.advance_us(X28C256_PAGE_LOAD_US)
        self.assertTrue(e.busy)
        e.advance_us(X28C256_WRITE_US)
        self.assertFalse(e.busy)
        self.assertEqual(e.read(0x0120), 0x12)
        self.assertEqual(e.read(0x0121), 0x34)

    def test_data_polling_and_toggle_bit_during_program(self):
        e = X28C256(trace=[])
        e.write(0x0042, 0x80)
        e.force_program()
        a = e.read(0x0042)
        b = e.read(0x0042)
        # I/O7 is complemented from the last data byte while busy.
        self.assertEqual(a & 0x80, 0x00)
        self.assertEqual(b & 0x80, 0x00)
        # I/O6 toggles on subsequent reads.
        self.assertNotEqual(a & 0x40, b & 0x40)
        e.advance_us(X28C256_WRITE_US)
        self.assertEqual(e.read(0x0042), 0x80)

    def test_page_sequence_must_remain_in_same_64_byte_page(self):
        e = X28C256(trace=[])
        e.write(0x003F, 0xAA)
        with self.assertRaises(ProtelDeviceError):
            e.write(0x0040, 0xBB)

    def test_snapshot_explicitly_says_device_is_unwired(self):
        e = X28C256()
        self.assertFalse(e.snapshot()["wired"])
        self.assertEqual(e.snapshot()["page_size"], 64)
        m = SSI73K212L()
        self.assertFalse(m.snapshot()["wired"])


if __name__ == "__main__":
    unittest.main()
