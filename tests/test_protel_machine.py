import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE  # noqa: E402


class DD8822FirmwareMachineTest(unittest.TestCase):
    def make_rom(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        # LDA #$05 ; STA $F7 ; BRA back to $8002.
        raw[0x0002:0x0008] = bytes((0xA9, 0x05, 0x85, 0xF7, 0x80, 0xFA))
        return bytes(raw)

    def make_timer_rom(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        # CTU timer vector $FFFC -> $9000.
        raw[0x7FFC:0x7FFE] = bytes((0x00, 0x90))
        # $8002:
        #   SEI
        #   LDA #$20 ; STA $F8 ; STZ $F9   reload = 32
        #   LDA #$40 ; STA $F7             timer interrupt enable
        #   CLI
        # loop: NOP ; BRA loop
        raw[0x0002:0x0014] = bytes((
            0x78,
            0xA9, 0x20, 0x85, 0xF8, 0x64, 0xF9,
            0xA9, 0x40, 0x85, 0xF7,
            0x58,
            0xEA, 0x80, 0xFD,
            0xEA, 0xEA, 0xEA,
        ))
        # Handler reads the counter (clears timer latch on real CTU) then RTI.
        raw[0x1000:0x1003] = bytes((0xA5, 0xF8, 0x40))
        return bytes(raw)

    def make_row_timer_rom(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        # CTU Row/Receive vector $FFF8 -> $9000.
        raw[0x7FF8:0x7FFA] = bytes((0x00, 0x90))
        # $8002:
        #   SEI
        #   LDA #$08 ; STA $F4 ; STZ $F5   RRR = 8
        #   LDA #$01 ; STA $F7             CCX=001 interval timer
        #   CLI
        # loop: NOP ; BRA loop
        raw[0x0002:0x0014] = bytes((
            0x78,
            0xA9, 0x08, 0x85, 0xF4, 0x64, 0xF5,
            0xA9, 0x01, 0x85, 0xF7,
            0x58,
            0xEA, 0x80, 0xFD,
            0xEA, 0xEA, 0xEA,
        ))
        raw[0x1000] = 0x40  # RTI; breakpoint catches before it executes.
        return bytes(raw)

    def machine(self, raw=None):
        raw = raw if raw is not None else self.make_rom()
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)
        return protel_machine.DD8822FirmwareMachine(raw)

    def test_reset_uses_ctu_external_vector_and_trampoline(self):
        m = self.machine()
        self.assertEqual(m.cpu.pc, 0xFE47)
        m.step(4)
        self.assertEqual(m.cpu.pc, 0x8002)
        self.assertEqual(m.instructions, 4)
        snap = m.snapshot()
        self.assertEqual(snap["mapping"]["layout"], "g65sc151-dd8822")
        self.assertEqual(snap["mapping"]["reset_vector"], "FFEE")
        self.assertEqual(snap["reset_trampoline"], "8002")
        self.assertEqual(snap["ctu"]["communication_mode"], "modem")
        self.assertIn("00F7", snap["io_touched"])

    def test_stop_on_io_stops_at_real_ctu_access(self):
        m = self.machine()
        m.set_debug(stop_on_io=True)
        reason = m.step(20)
        self.assertIn("ctu-write", reason)
        self.assertIn("$00F7", reason)
        self.assertEqual(m.instructions, 3)

    def test_timer_clock_is_half_the_cpu_phi2_rate(self):
        m = self.machine(self.make_timer_rom())
        ctu = m.memory.ctu
        ctu.timer_reload = 10
        ctu.timer_counter = 10
        ctu.control = protel_machine.CTRL_TIMER_IRQ

        m._advance_timer(1)
        self.assertEqual(ctu.timer_counter, 10)
        self.assertEqual(m.timer_cycle_remainder, 1)

        m._advance_timer(1)
        self.assertEqual(ctu.timer_counter, 9)
        self.assertEqual(m.timer_cycle_remainder, 0)
        self.assertEqual(protel_machine.CTU_CPU_CYCLES_PER_TIMER_TICK, 2)
        self.assertEqual(m.snapshot()["timer"]["cpu_cycles_per_tick"], 2)

    def test_timer_advances_from_cpu_cycles_and_dispatches_its_own_vector(self):
        m = self.machine(self.make_timer_rom())
        m.set_debug(breakpoints=[0x9000])
        reason = m.step(200)
        self.assertEqual(reason, "breakpoint $9000")
        self.assertEqual(m.cpu.pc, 0x9000)
        snap = m.snapshot()
        self.assertGreaterEqual(snap["timer"]["overflows"], 1)
        self.assertEqual(snap["timer"]["interrupts_delivered"], 1)
        self.assertTrue(snap["timer"]["interrupt_latched"])
        self.assertTrue(any(e.get("kind") == "ctu-interrupt" and
                            e.get("source") == "timer" for e in m.trace))

    def test_row_interval_timer_uses_fff8_vector(self):
        m = self.machine(self.make_row_timer_rom())
        m.set_debug(breakpoints=[0x9000])
        reason = m.step(200)
        self.assertEqual(reason, "breakpoint $9000")
        self.assertEqual(m.cpu.pc, 0x9000)
        snap = m.snapshot()
        self.assertEqual(snap["row_receive"]["mode"], "interval-timer")
        self.assertEqual(snap["row_receive"]["cpu_cycles_per_tick"], 2)
        self.assertGreaterEqual(snap["row_receive"]["overflows"], 1)
        self.assertEqual(snap["row_receive"]["interrupts_delivered"], 1)
        self.assertFalse(snap["row_receive"]["interrupt_pending"])
        self.assertTrue(any(e.get("kind") == "ctu-interrupt" and
                            e.get("source") == "row_receive" and
                            e.get("vector") == "FFF8" for e in m.trace))


if __name__ == "__main__":
    unittest.main()