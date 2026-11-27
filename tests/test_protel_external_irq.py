import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
import unittest

from protel_emulator import protel_machine
from protel_emulator.protel_boot_config import apply_keypad_pulse, configure_boot_experiments
from protel_emulator.protel_observed import DD8822ObservedMachine


class BoardInputTest(unittest.TestCase):
    def machine(self):
        raw = bytearray([0xFF]) * 262144
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 2, 0x80))
        raw[0x7FFA:0x7FFC] = bytes((0, 0x90))
        # CLI; SED; LDX #FF; TXS; enable all three board masks; NOP/BRA.
        program = bytes((0x58, 0xF8, 0xA2, 0xFF, 0x9A, 0xA9, 7, 0x85,
                         0x23, 0xEA, 0x80, 0xFD))
        raw[2:2 + len(program)] = program
        # Capture interrupt P, acknowledge only through firmware mask, RTI.
        handler = bytes((0x08, 0x68, 0x8D, 1, 3, 0xEE, 0, 3,
                         0x64, 0x23, 0x40))
        raw[0x1000:0x1000 + len(handler)] = handler
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, 'DD8822_SHA256', old)
        m = DD8822ObservedMachine(raw)
        m.memory[0x300] = 0
        m.memory[0x23] = 0  # mask starts disconnected in this synthetic fixture
        return m

    def test_default_and_unowned_ram_cannot_request_a_board_irq(self):
        m = self.machine()
        m.memory[0x24] = 0
        m.step(100)
        self.assertEqual(m.memory[0x300], 0)
        self.assertEqual(m.snapshot()['external_irq'], {'enabled': False})
        m.enable_external_irq()
        m.step(100)
        self.assertEqual(m.external_irq.delivered, 0)
        self.assertEqual(m.memory[0x300], 0)

    def test_masked_level_enters_fffa_and_rti_restores_decimal_and_stack(self):
        m = self.machine()
        m.enable_external_irq()
        m.memory.drive_status_input(0x24, 5, 7, 'board source bit 1 low')
        m.step(100)
        self.assertEqual(m.external_irq.delivered, 1)
        self.assertEqual(m.memory[0x300], 1)
        self.assertEqual(m.memory[0x301] & m.cpu.DECIMAL, 0)
        self.assertTrue(m.cpu.p & m.cpu.DECIMAL)
        self.assertEqual(m.cpu.sp, 0xFF)
        row = next(e for e in m.trace if e.get('kind') == 'dd8822-external-irq')
        self.assertEqual((row['vector'], row['pc'], row['sources']), ('FFFA', '9000', '02'))
        # No controller acknowledgement: the held input requests again when
        # the firmware mask is re-enabled.
        m.memory[0x23] = 2
        m.step(100)
        self.assertEqual(m.external_irq.delivered, 2)

    def test_cpu_and_firmware_masks_reject_irq_until_both_allow_it(self):
        m = self.machine()
        m.step(20)
        m.enable_external_irq()
        m.memory.drive_status_input(0x24, 6, 7, 'board source bit 0 low')
        m.cpu.p |= m.cpu.INTERRUPT
        self.assertFalse(m.external_irq.service(m))
        m.cpu.p &= ~m.cpu.INTERRUPT
        m.memory[0x23] = 6
        self.assertFalse(m.external_irq.service(m))
        m.memory[0x23] = 1
        before = m.cpu.processorCycles
        self.assertTrue(m.external_irq.service(m))
        self.assertEqual(m.cpu.processorCycles - before, 7)
        self.assertEqual(m.cpu.pc, 0x9000)

    def test_key_overlay_preserves_backing_ram_and_unrelated_clock_input(self):
        m = self.machine()
        m.memory[0x28] = 0xB8
        m.enable_external_clock()
        m.enable_keypad()
        m.keypad.press(2)
        self.assertEqual(m.memory[0x28], 0xB2)
        self.assertEqual(m.memory[0x24] & 1, 0)
        m.memory[0x28] = 0xC9
        self.assertEqual(m.memory[0x28], 0xC2)
        with self.assertRaises(ValueError):
            m.keypad.press(3)
        m.keypad.release()
        self.assertEqual(m.memory[0x24] & 1, 1)
        m.disable_keypad()
        self.assertEqual(m.memory[0x28], 0xC9)
        self.assertEqual(m.memory.external_inputs[0x24]['mask'], 0x20)
        m.enable_keypad()
        m.enable_external_irq()
        m.reset()
        self.assertIsNone(m.keypad)
        self.assertIsNone(m.external_irq)
        self.assertEqual(m.memory.external_inputs, {})

    def test_conflicts_and_invalid_options_do_not_partially_configure_boot(self):
        for address, mask in ((0x24, 1), (0x28, 1)):
            m = self.machine()
            m.memory.drive_status_input(address, 0, mask, 'conflicting experiment')
            with self.assertRaises(ValueError):
                configure_boot_experiments(SimpleNamespace(machine=m), bank_map=True,
                                           external_irq=True, raw_keypad=True)
            self.assertIsNone(m.memory.bank_map)
            self.assertIsNone(m.external_irq)
            self.assertIsNone(m.keypad)
        m = self.machine()
        for options in ({'external_irq': 1}, {'raw_keypad': 'true'}):
            with self.assertRaises(ValueError):
                configure_boot_experiments(SimpleNamespace(machine=m), **options)
        self.assertEqual(m.memory.external_inputs, {})

    def test_pulse_releases_key_on_breakpoint_and_exception(self):
        m = self.machine()
        m.enable_keypad()
        rt = SimpleNamespace(machine=m)
        m.breakpoints = {m.cpu.pc}
        result = apply_keypad_pulse(rt, 2, 100, 100)
        self.assertEqual(result['instructions_executed'], 0)
        self.assertEqual(result['post_stop_reason'], 'not stepped')
        self.assertIsNone(m.keypad.code)
        self.assertEqual(m.memory[0x24] & 1, 1)
        def fail(count):
            raise RuntimeError('execution failed')
        m.step = fail
        with self.assertRaisesRegex(RuntimeError, 'execution failed'):
            apply_keypad_pulse(rt, 3)
        self.assertIsNone(m.keypad.code)
        self.assertEqual(m.memory[0x24] & 1, 1)

    def test_pulse_refuses_listener_and_invalid_input_without_pressing(self):
        m = self.machine()
        m.enable_keypad()
        rt = SimpleNamespace(machine=m)
        for code, hold, post in ((True, 10, 0), (16, 10, 0), (2, 0, 0),
                                 (2, 100001, 0), (2, 10, -1)):
            with self.assertRaises(ValueError):
                apply_keypad_pulse(rt, code, hold, post)
        rt.softmodem_server = SimpleNamespace(snapshot=lambda: {'client_active': True})
        with self.assertRaises(ValueError):
            apply_keypad_pulse(rt, 2)
        rt.softmodem_server = None
        rt.program_button = True
        with self.assertRaises(ValueError):
            apply_keypad_pulse(rt, 2)
        rt.program_button = False
        m.running = True
        with self.assertRaises(ValueError):
            apply_keypad_pulse(rt, 2)
        self.assertEqual(m.keypad.presses, 0)


@unittest.skipUnless(os.environ.get('KL5_DD8822_TEST_ROM'),
                     'operator-supplied DD8822 ROM required')
class RealBoardInputTest(unittest.TestCase):
    def boot(self):
        m = DD8822ObservedMachine(Path(os.environ['KL5_DD8822_TEST_ROM']).read_bytes())
        m.enable_bank_map()
        m.enable_external_irq()
        m.enable_keypad()
        m.memory.drive_status_input(0x2D, 0, 2, 'isolated boot input experiment')
        m.memory.ctu.drive_port(0xF2, 0, 0x48, source='experimental C6/C3 low')
        m.breakpoints = {0xCBA6, 0xEFF4}
        for _ in range(20):
            if m.step(100000) != 'step limit':
                break
        self.assertEqual(m.cpu.pc, 0xCBA6)
        return m

    def test_normal_reset_polling_decodes_key_without_prepared_call_state(self):
        m = self.boot()
        m.breakpoints = {0xCBB5, 0xEFF4}
        result = apply_keypad_pulse(SimpleNamespace(machine=m), 2)
        self.assertEqual(m.cpu.pc, 0xCBB5)
        self.assertEqual(m.memory[0x75], 2)
        self.assertEqual(m.external_irq.delivered, 0)  # boot mask excludes bit 0
        self.assertIsNone(m.keypad.code)
        self.assertFalse(result['program_mode_confirmed'])
        self.assertEqual(m.xnet_uart_observer.valid_frames, 0)

    def test_real_irq_handler_decodes_key_masks_source_and_restores_bank_stack(self):
        m = self.boot()
        # Separate IRQ experiment: normal boot leaves the key source masked.
        # Explicitly select it, without replacing its ROM handler or key data.
        m.memory[0x23] |= 1
        before_sp = m.cpu.sp
        m.breakpoints = {0xCBB5, 0xEFF4}
        apply_keypad_pulse(SimpleNamespace(machine=m), 2)
        self.assertEqual(m.cpu.pc, 0xCBB5)
        self.assertEqual(m.memory[0x3AF], 2)
        self.assertEqual(m.memory[0x23] & 1, 0)
        self.assertEqual(m.external_irq.delivered, 1)
        self.assertEqual(m.cpu.sp, before_sp)
        self.assertEqual((m.memory[0x22], m.memory[0x45]), (6, 6))


if __name__ == '__main__':
    unittest.main()
