"""The 73K212L's 212A DPSK side (hub/protel_modem_dpsk.py), with no ROM.

The ROM-gated proof -- the DD8822 firmware calling KL5-Net at 1200 -- is in
test_protel_firmware_line. These hold the chip model's own contract: which
receiver owns DR in which CR0 mode, RXD on RXCLK, TXD on TXCLK, and a clock
that does not drift from 1200 Hz.
"""

import random
import struct
import types
import unittest

from protel_emulator import dpsk212
from protel_emulator.protel_devices import SSI73K212L
from protel_emulator.protel_external_clock import DD8822ExternalClock, DD8822ModemClock
from protel_emulator.protel_hw import REG_PORT_B
from protel_emulator.protel_modem_dpsk import DPSKLineTX, ModemReceiver, dpsk_mode, fsk_mode, sync_mode
from protel_emulator.protel_pcm_peer import DPSKAnswerPeer
from protel_emulator.upms1200_dpsk import DPSKAsync, async_bits
from protel_emulator.virtual_audio import CPU_HZ, RATE


def fake_machine(cycles=0):
    memory = types.SimpleNamespace(
        external_inputs={}, low_ram=bytearray(256),
        ctu=types.SimpleNamespace(port_pins={REG_PORT_B: 0xFF}),
        devices=types.SimpleNamespace(modem=SSI73K212L()))
    memory.drive_status_input = lambda address, value, mask, evidence: memory.external_inputs.update(
        {address: {"mask": mask, "value": value}})
    return types.SimpleNamespace(memory=memory, cpu=types.SimpleNamespace(processorCycles=cycles, sp=0xFF))


class ModeTest(unittest.TestCase):
    def test_cr0_modes_the_1d_writes(self):
        # $31/$33 Bell 103; $1D/$1F DPSK async 11-bit; $0F slave sync.
        self.assertTrue(fsk_mode(0x31) and fsk_mode(0x33))
        self.assertTrue(dpsk_mode(0x1D) and dpsk_mode(0x1F) and dpsk_mode(0x0F))
        self.assertTrue(sync_mode(0x0F) and not sync_mode(0x1F))
        self.assertFalse(dpsk_mode(0x00) or dpsk_mode(0x31) or fsk_mode(0x1D))


class ModemClockTest(unittest.TestCase):
    def test_the_integer_clock_is_unchanged(self):
        clock = DD8822ExternalClock(fake_machine(100), 1491)
        for now in range(100, 100 + 3 * 1491, 37):
            edge = clock.next_edge(now)
            self.assertNotEqual(clock.level_at(edge), clock.level_at(now))
            self.assertEqual(clock.level_at(edge - 1), clock.level_at(now))

    def test_txclk_is_1200_hz_to_the_cycle_over_a_minute(self):
        # 1,491 cycles would be 0.03% slow: 23 bits slipped in a minute.
        clock = DD8822ModemClock(fake_machine(12345))
        now, falls = 12345, 0
        level = clock.level_at(now)
        while now < 12345 + 60 * CPU_HZ:
            edge = clock.next_edge(now)
            self.assertEqual(clock.level_at(edge - 1), level)
            level = clock.level_at(edge)
            falls += not level
            now = edge
        self.assertIn(falls, (72000, 72001))

    def test_the_listener_sees_each_edge_before_the_nmi(self):
        seen = []
        machine = fake_machine(0)
        machine._dispatch_external_nmi = lambda: seen.append("nmi")
        machine.memory.low_ram[0x23] = 0x20         # the ROM's mask open
        clock = DD8822ModemClock(machine, lambda m, level: seen.append(level))
        for _ in range(3):
            machine.cpu.processorCycles = clock.next_edge(machine.cpu.processorCycles)
            clock.service(machine)
            clock.return_sp = None
        self.assertEqual(seen, [0, "nmi", 1, 0, "nmi"])


class ReceiverTest(unittest.TestCase):
    def _receiver(self, cr0):
        modem = SSI73K212L()
        modem.write_register(0, cr0)
        return modem, ModemReceiver(modem)

    def test_carrier_survives_the_firmwares_mode_changes_and_rxclk_delivers_the_bytes(self):
        modem, rx = self._receiver(0x1D)
        peer = DPSKAnswerPeer()
        payload = bytes(range(256))
        for _ in range(10):                          # 200 ms of marks: carrier
            for v in struct.unpack("<160h", peer.render(160)):
                rx.sample(v)
        self.assertEqual(modem.detect & 0x08, 0x08)
        modem.write_register(0, 0x1F)
        modem.write_register(0, 0x0F)
        peer.queue(payload)
        clock = 0.0
        bits = []
        for _ in range(250):
            for v in struct.unpack("<160h", peer.render(160)):
                rx.sample(v)
                clock += 1
                while clock >= RATE / 1200:          # RXCLK falling edges
                    clock -= RATE / 1200
                    rx.clock_fall()
                    bits.append(modem.rxd_level)
            self.assertEqual(modem.detect & 0x08, 0x08)
        snap = rx.snapshot()
        self.assertEqual(snap["mode"], "Bell 212A DPSK synchronous")
        self.assertEqual((snap["acquisitions"], snap["losses"]), (1, 0))
        self.assertEqual(snap["rx_clock_underruns"] + snap["rx_clock_overruns"], 0)
        self.assertIn(payload, DPSKAsync().feed(tuple(bits)))

    def test_bell_103_is_the_receiver_it_always_was(self):
        modem, rx = self._receiver(0x31)
        self.assertEqual(rx.snapshot()["mode"], "Bell 103 FSK")
        modem.write_register(0, 0x00)
        rx.sync()
        self.assertEqual(rx.snapshot()["mode"], "unsupported or powered down")
        self.assertIs(rx.active, rx.bell103)
        self.assertIsNone(rx.dpsk)                  # never built on a 300 call

    def test_leaving_dpsk_clears_carrier_and_rxd(self):
        modem, rx = self._receiver(0x1D)
        peer = DPSKAnswerPeer()
        for v in struct.unpack("<1600h", peer.render(1600)):
            rx.sample(v)
        self.assertTrue(rx.carrier)
        modem.write_register(1, 0x04)               # reset: CR0 = 0
        rx.sync()
        self.assertEqual((modem.detect & 0x28, modem.rxd_level), (0, 1))

    def test_no_carrier_is_constant_mark(self):
        modem, rx = self._receiver(0x0F)
        for _ in range(4000):
            rx.sample(0)
        rx.clock_fall()
        self.assertEqual((modem.rxd_level, modem.detect & 0x28), (1, 0))


class TransmitTest(unittest.TestCase):
    def _send(self, bits, cr0=0x0F, cr1=0):
        machine = fake_machine()
        modem = machine.memory.devices.modem
        modem.write_register(0, cr0)
        modem.cr1 = cr1
        tx = DPSKLineTX(machine, 0)
        bit_cycles = CPU_HZ / 1200
        pcm = b""
        for n, bit in enumerate(bits):
            machine.memory.ctu.port_pins[REG_PORT_B] = 0xF7 | (bit << 3)
            tx.clock_rise(machine)
            pcm += tx.render((n + 1) * bit_cycles)
        return pcm, tx

    def test_pb3_on_txclk_reaches_a_212a_answerer(self):
        rng = random.Random(4)
        payload = bytes(rng.randrange(256) for _ in range(300))
        bits = [1] * 120 + list(async_bits(payload, stop_bits=2, idle_bits=40)) + [1] * 60
        pcm, tx = self._send(bits)
        self.assertEqual(len(pcm) // 2, int(len(bits) * RATE / 1200))
        self.assertEqual(tx.snapshot()["short_samples"], 0)
        peer = DPSKAnswerPeer()
        got = b"".join(peer.receive(pcm[n:n + 3200]) for n in range(0, len(pcm), 3200))
        self.assertIn(payload, got)

    def test_tx_disabled_is_silence(self):
        pcm, _ = self._send([1, 0] * 600, cr0=0x0D)
        self.assertEqual(set(pcm[200:]), {0})

    def test_constant_space_test_pattern_ignores_pb3(self):
        pcm, _ = self._send([1] * 1200, cr1=0xC0)
        rx = dpsk212.Demodulator(dpsk212.ORIGINATE_HZ)
        got = [b for _, b in rx.feed(struct.unpack("<%dh" % (len(pcm) // 2), pcm))]
        self.assertGreater(len(got), 600)
        self.assertEqual(set(got[100:]), {0})


class DeframerTest(unittest.TestCase):
    def test_reads_what_the_batch_uart_reads(self):
        rng = random.Random(2)
        bits = [rng.randrange(2) for _ in range(16000)]
        uart = dpsk212.AsyncDeframer()
        got = bytes(v for v in (uart.bit(b) for b in bits) if v is not None)
        self.assertEqual(got, DPSKAsync().feed(tuple(bits)))


if __name__ == "__main__":
    unittest.main()
