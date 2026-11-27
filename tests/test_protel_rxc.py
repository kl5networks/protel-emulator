import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_hw import (  # noqa: E402
    EPROM_SIZE,
    REG_ROW_RX_HI,
    REG_ROW_RX_LO,
)
from protel_emulator.protel_rxc import DD8822ReceiveMachine  # noqa: E402


class DD8822ReceiveMachineTest(unittest.TestCase):
    def make_rom(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        raw[0x7FF8:0x7FFA] = bytes((0x00, 0x90))  # Row/Receive -> $9000
        raw[0x0002:0x0005] = bytes((0x58, 0xEA, 0x80))  # CLI ; NOP ; BRA ...
        raw[0x1000] = 0x40  # RTI
        return bytes(raw)

    def machine(self):
        raw = self.make_rom()
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)
        return DD8822ReceiveMachine(raw)

    def pulse_mode(self, m, value=0x1234):
        ctu = m.memory.ctu
        ctu.row_reload = value
        ctu.row_counter = value
        ctu.control = 0x02  # CCX=010 pulse-width receive timer
        return ctu

    def test_receive_machine_preserves_modem_control_composition(self):
        m = self.machine()
        self.assertIs(m.memory.modem_control, m.memory.ctu.modem_control)
        self.assertIs(m.memory.ctu.modem, m.memory.devices.modem)
        self.assertEqual(
            m.memory.modem_control.snapshot()["status"],
            "firmware-protocol-inferred",
        )
        self.assertEqual(
            m.memory.devices.bindings["modem_serial_control"]["status"],
            "firmware-protocol-inferred",
        )
        self.assertIn("rxc", m.memory.ctu.snapshot())
        self.assertIn("modem_control", m.snapshot())

    def test_pulse_width_counter_runs_at_the_row_counter_rate(self):
        m = self.machine()
        ctu = self.pulse_mode(m, 0x0100)
        m._advance_row_receive(1)
        self.assertEqual(ctu.row_counter, 0x0100)
        m._advance_row_receive(1)
        self.assertEqual(ctu.row_counter, 0x00FF)
        self.assertEqual(m.rxc_cycle_remainder, 0)

    def test_rxc_edge_captures_counter_but_counter_keeps_running(self):
        m = self.machine()
        ctu = self.pulse_mode(m, 0x1234)
        # Keep the interrupt pending so this test observes capture semantics
        # without entering the synthetic handler.
        m.cpu.p |= m.cpu.INTERRUPT
        m._advance_row_receive(20)  # ten CTU ticks
        self.assertEqual(ctu.row_counter, 0x122A)

        self.assertTrue(m.feed_rxc(1, source="synthetic-test"))
        self.assertEqual(ctu.row_capture, 0x122A)
        self.assertTrue(ctu.row_capture_valid)
        self.assertTrue(m.row_interrupt_pending)

        m._advance_row_receive(10)  # five more ticks
        self.assertEqual(ctu.row_counter, 0x1225)
        # F4/F5 expose the captured measurement, not the still-running RRC.
        captured = m.memory[REG_ROW_RX_LO] | (m.memory[REG_ROW_RX_HI] << 8)
        self.assertEqual(captured, 0x122A)

    def test_positive_and_negative_edges_both_capture(self):
        m = self.machine()
        ctu = self.pulse_mode(m, 0x0200)
        m.cpu.p |= m.cpu.INTERRUPT

        self.assertTrue(m.feed_rxc(1))
        first = ctu.row_capture
        m.row_interrupt_pending = False
        m._advance_row_receive(8)
        self.assertTrue(m.feed_rxc(0))
        second = ctu.row_capture

        self.assertEqual(first, 0x0200)
        self.assertEqual(second, 0x01FC)
        self.assertEqual(ctu.rxc_transitions, 2)
        self.assertFalse(m.feed_rxc(0))  # repeated level is not an edge
        self.assertEqual(ctu.rxc_transitions, 2)

    def test_modem_modes_reuse_pulse_width_receiver(self):
        for mode in (0x05, 0x06):
            with self.subTest(mode=mode):
                m = self.machine()
                ctu = m.memory.ctu
                ctu.row_counter = 0x3456
                ctu.control = mode
                m.cpu.p |= m.cpu.INTERRUPT
                self.assertTrue(m.feed_rxc(1))
                self.assertEqual(ctu.row_capture, 0x3456)
                self.assertTrue(ctu.pulse_width_receive_active)

    def test_edge_enters_dedicated_row_receive_vector_when_irq_is_open(self):
        m = self.machine()
        self.pulse_mode(m, 0x0100)
        m.cpu.p &= ~m.cpu.INTERRUPT
        self.assertTrue(m.feed_rxc(1))
        self.assertEqual(m.cpu.pc, 0x9000)
        self.assertFalse(m.row_interrupt_pending)
        self.assertEqual(m.row_interrupts_delivered, 1)
        self.assertTrue(any(
            e.get("kind") == "ctu-interrupt"
            and e.get("source") == "row_receive"
            and e.get("vector") == "FFF8"
            for e in m.trace
        ))


if __name__ == "__main__":
    unittest.main()
