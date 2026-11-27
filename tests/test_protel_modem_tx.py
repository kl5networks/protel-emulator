import math
import struct
import unittest

from protel_emulator.protel_bell103 import Bell103Receiver
from protel_emulator.protel_devices import SSI73K212L
from protel_emulator.protel_hw import REG_PORT_B
from protel_emulator.virtual_audio import CPU_HZ
from tests.test_protel_bell103 import uart_decode
from tests import test_protel_rxc_tone


class ModemTXTest(unittest.TestCase):
    def machine(self):
        return test_protel_rxc_tone.RXCTestToneTest().machine()

    def test_timed_gpio_transmission_recovers_all_bytes_in_both_bands(self):
        for cr0, receive_mode in ((0x33, 0x30), (0x32, 0x31)):
            m = self.machine()
            m.memory.devices.modem.write_register(0, cr0)
            m.enable_modem_tx()
            tx = m.modem_tx
            rx = Bell103Receiver(SSI73K212L([]))
            rx.modem.write_register(0, receive_mode)
            payload = bytes(range(256))
            bits = [1] * 24
            for value in payload:
                bits += [0] + [(value >> i) & 1 for i in range(8)] + [1]
            bits += [1] * 12
            levels = []
            def drain():
                while (pcm := tx.take_audio()) is not None:
                    for sample in struct.unpack('<%dh' % (len(pcm) // 2), pcm):
                        rx.sample(sample)
                        levels.append(rx.modem.rxd_level)
            for n, bit in enumerate(bits):
                m.cpu.processorCycles = n * CPU_HZ / 300
                m.memory.ctu.write(REG_PORT_B, bit << 3)
                tx.service(m)
                drain()
            m.cpu.processorCycles = len(bits) * CPU_HZ / 300
            tx.service(m)
            m.memory.devices.modem.write_register(0, 0)
            tx.service(m)  # flush the final partial PCM frame
            drain()
            self.assertEqual(uart_decode(levels), payload)
            self.assertEqual(tx.dropped_samples, 0)
            self.assertEqual(m.instructions, 0)
            self.assertEqual(m.memory.ctu.rxc_transitions, 0)
            self.assertEqual(m.memory.devices.modem.detect, 0)

    def test_carrier_frequency_enable_controls_and_cached_pin_contention(self):
        m = self.machine()
        self.assertFalse(m.snapshot()['modem_tx']['enabled'])
        m.enable_modem_tx()
        tx = m.modem_tx
        m.cpu.processorCycles = CPU_HZ / 10
        tx.service(m)
        self.assertIsNone(tx.take_audio())
        m.memory.devices.modem.write_register(0, 0x33)
        tx.service(m)
        m.cpu.processorCycles += CPU_HZ / 10
        tx.service(m)
        samples = []
        while (pcm := tx.take_audio()) is not None:
            samples += struct.unpack('<%dh' % (len(pcm) // 2), pcm)
        # Independent frequency projection distinguishes mark from space.
        def energy(hz):
            return abs(sum(value * complex(math.cos(2 * math.pi * hz * n / 8000),
                                          math.sin(2 * math.pi * hz * n / 8000))
                           for n, value in enumerate(samples)))
        self.assertGreater(energy(1270), 10 * energy(1070))
        m.memory.ctu.drive_port(REG_PORT_B, 0, 8, source='test external pull-down')
        tx.service(m)
        self.assertEqual(tx.level, 0, 'TX observes sampled pins, not only the output latch')
        for register, value in ((1, 0x40), (1, 1), (3, 0x40), (0, 0x19)):
            m.memory.devices.modem.write_register(register, value)
            tx.service(m)
            self.assertFalse(tx.active)
        self.assertFalse(m.memory.devices.modem.txd_bits)

    def test_queue_bounds_cycle_jump_completion_and_reset(self):
        m = self.machine()
        m.memory.devices.modem.write_register(0, 0x33)
        m.enable_modem_tx()
        tx = m.modem_tx
        for _ in range(30):
            m.cpu.processorCycles += CPU_HZ / 10
            tx.service(m)
        self.assertEqual(len(tx.audio_packets), tx.QUEUE_FRAMES)
        self.assertGreater(tx.dropped_samples, 7000)
        before = tx.generated_samples
        m.cpu.processorCycles += 100 * CPU_HZ
        tx.service(m)
        self.assertEqual(tx.generated_samples, before)
        self.assertEqual(tx.cycle_jumps, 1)
        self.assertIsNone(tx.take_audio(), 'old-epoch audio must not survive a clock jump')
        self.assertGreaterEqual(tx.discarded_samples, 16000)
        m.reset()
        self.assertFalse(tx.snapshot()['enabled'])
        self.assertIsNone(tx.take_audio())
        self.assertFalse(m.snapshot()['modem_tx']['enabled'])
        tx.complete('again')
        m.memory.modem_data.bind_txd('older TX candidate', status='experimental')
        with self.assertRaisesRegex(ValueError, 'older modem TX binding'):
            m.enable_modem_tx()

    def test_live_machine_ticks_transmit_without_extra_bus_reads_or_pc_repairs(self):
        m = self.machine()
        m.memory.devices.modem.write_register(0, 0x33)
        m.enable_modem_tx()
        with self.assertRaises(ValueError):
            m.enable_modem_tx()
        m.step(30000)
        self.assertGreater(m.modem_tx.generated_samples, 160)
        before = m.instructions
        m.modem_tx.take_audio()
        m.modem_tx.snapshot()
        self.assertEqual(m.instructions, before)
        m.disable_modem_tx()
        self.assertFalse(m.snapshot()['modem_tx']['enabled'])


class DtmfLineTest(unittest.TestCase):
    """The CTU's DTMF mode on the line: what $F735..$F75F writes, rendered by
    the transmitter, decodes back to the digits by tone energy alone."""

    ROWS, COLS = (697, 770, 852, 941), (1209, 1336, 1477, 1633)
    GRID = ("123A", "456B", "789C", "*0#D")

    def energy(self, samples, hz):
        return abs(sum(v * complex(math.cos(2 * math.pi * hz * n / 8000), math.sin(2 * math.pi * hz * n / 8000))
                       for n, v in enumerate(samples)))

    def decode(self, samples):
        row = max(self.ROWS, key=lambda hz: self.energy(samples, hz))
        col = max(self.COLS, key=lambda hz: self.energy(samples, hz))
        return self.GRID[self.ROWS.index(row)][self.COLS.index(col)]

    def test_dialled_digits_go_out_as_tone_pairs(self):
        from protel_emulator.protel_dtmf import COLUMN_PERIODS, ROW_PERIODS
        m = test_protel_rxc_tone.RXCTestToneTest().machine()
        m.enable_modem_tx()
        tx = m.modem_tx
        ctu = m.memory.ctu
        bursts, gaps = [], []

        def take():
            out = []
            while (pcm := tx.take_audio()) is not None:
                out += struct.unpack('<%dh' % (len(pcm) // 2), pcm)
            return out
        for code in (5, 5, 5, 1):
            ctu.write(0xF7, 0x60)
            ctu.write(0xF6, COLUMN_PERIODS[code])
            ctu.write(0xF4, ROW_PERIODS[code])
            ctu.write(0xF5, 0)
            ctu.write(0xF7, 0x67)                    # the burst starts
            tx.service(m)
            m.cpu.processorCycles += int(0.08 * CPU_HZ)
            ctu.write(0xF7, 0x60)                    # $F82E: 80 ms later it stops
            tx.service(m)
            bursts.append(take())
            m.cpu.processorCycles += int(0.08 * CPU_HZ)
            tx.service(m)
            gaps.append(take())
        self.assertEqual(''.join(self.decode(b[:600]) for b in bursts), '5551')
        # 80 ms of tone at 8 kHz, then the gap rendered as 80 ms of silence:
        # the line drains a frame per 20 ms, so a gap that produced no samples
        # would run 5-5-5 together into one long 5.
        for burst, gap in zip(bursts, gaps):
            self.assertAlmostEqual(len(burst) + len(gap), 1280, delta=1)   # 160 ms, to a sample
            self.assertGreater(min(max(abs(v) for v in burst[k:k + 40]) for k in range(0, 600, 40)), 2000)
            self.assertFalse(any(gap[-560:]))
        self.run_out(m, tx)
        for samples in bursts:
            self.assertLessEqual(max(abs(v) for v in samples), 32767)
            self.assertGreater(max(abs(v) for v in samples), 5000)
        self.assertEqual(tx.snapshot()['dtmf_bursts'], 4)
        self.assertIsNone(tx.snapshot()['dtmf_hz'])
        self.assertEqual(m.instructions, 0)

    def run_out(self, m, tx):
        # The hangover ends: the line falls quiet, and the mic is the caller's again.
        self.assertTrue(tx.snapshot()['dialling'])
        m.cpu.processorCycles += int(CPU_HZ)
        tx.service(m)
        while tx.take_audio() is not None:
            pass
        self.assertFalse(tx.snapshot()['dialling'])
        m.cpu.processorCycles += int(CPU_HZ / 10)
        tx.service(m)
        self.assertIsNone(tx.take_audio())

    def test_a_clock_jump_inside_the_dial_tail_drops_it(self):
        from protel_emulator.protel_dtmf import COLUMN_PERIODS, ROW_PERIODS
        m = test_protel_rxc_tone.RXCTestToneTest().machine()
        m.enable_modem_tx()
        tx = m.modem_tx
        ctu = m.memory.ctu
        ctu.write(0xF6, COLUMN_PERIODS[5])
        ctu.write(0xF4, ROW_PERIODS[5])
        ctu.write(0xF7, 0x67)
        tx.service(m)
        m.cpu.processorCycles += int(0.08 * CPU_HZ)
        ctu.write(0xF7, 0x60)
        tx.service(m)                                 # into the silence tail
        self.assertTrue(tx.snapshot()['dialling'])
        m.cpu.processorCycles += 3 * int(CPU_HZ)      # a machine swap / restore
        tx.service(m)
        tx.service(m)
        self.assertFalse(tx.snapshot()['dialling'])
        self.assertEqual(tx.snapshot()['cycle_jumps'], 1)
        self.assertIsNone(tx.take_audio())
