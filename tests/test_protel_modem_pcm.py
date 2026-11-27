import math
import struct
import unittest

from protel_emulator.protel_devices import MODEM_CR0, MODEM_TR
from protel_emulator.protel_hw import REG_PORT_C
from protel_emulator.protel_rxc_pcm import MAX_SAMPLES
from tests import test_protel_rxc_tone


def pcm_tone(hz, samples=1600):
    return struct.pack('<%dh' % samples,
                       *(round(6000 * math.sin(2 * math.pi * hz * n / 8000)) for n in range(samples)))


class ModemPCMTest(unittest.TestCase):
    def machine(self):
        return test_protel_rxc_tone.RXCTestToneTest().machine()

    def test_default_disconnected_and_audio_arrival_never_creates_carrier(self):
        m = self.machine()
        self.assertFalse(m.snapshot()['modem_pcm']['enabled'])
        m.memory.devices.modem.write_register(MODEM_CR0, 0x31)
        m.enable_modem_pcm()
        m.modem_pcm.feed(pcm_tone(2025))
        self.assertEqual(m.instructions, 0)
        self.assertEqual(m.memory.devices.modem.detect, 0)
        self.assertEqual(m.memory.ctu.external_mask[REG_PORT_C], 0)
        m.step(100000)
        self.assertTrue(m.modem_pcm.receiver.carrier)
        self.assertEqual(m.memory.devices.modem.rxd_level, 0)
        self.assertEqual(m.memory.devices.modem.detect & 0x28, 8)
        self.assertEqual(m.memory.ctu.external_mask[REG_PORT_C], 0)
        self.assertEqual(m.memory.ctu.rxc_transitions, 0)

    def test_pc0_reads_sample_a_timed_level_without_draining_bits(self):
        m = self.machine()
        modem = m.memory.devices.modem
        modem.write_register(MODEM_CR0, 0x31)
        m.enable_modem_pcm(True)
        m.modem_pcm.feed(pcm_tone(2025))
        m.step(100000)
        self.assertEqual(m.memory.ctu.read(REG_PORT_C) & 1, 0)
        before = m.modem_pcm.consumed_samples
        for _ in range(10):
            self.assertEqual(m.memory.ctu.read(REG_PORT_C) & 1, 0)
        self.assertEqual(m.modem_pcm.consumed_samples, before)
        self.assertFalse(modem.rxd_bits)
        modem.write_register(MODEM_TR, 0x80)
        m.step(1)
        self.assertEqual(m.memory.ctu.read(REG_PORT_C) & 1, 1)
        self.assertEqual(modem.detect & 0x28, 8, 'tri-state affects pin, not DR data')
        modem.write_register(MODEM_TR, 0)
        m.step(1)
        self.assertEqual(m.memory.ctu.read(REG_PORT_C) & 1, 0)
        modem.write_register(MODEM_CR0, 0)
        m.step(1)
        self.assertEqual(m.memory.ctu.read(REG_PORT_C) & 1, 1)
        self.assertEqual(modem.detect & 8, 0)

    def test_chunk_boundaries_queue_limit_and_underrun_drop_stale_carrier(self):
        a, b = self.machine(), self.machine()
        pcm = pcm_tone(2225, 16000)
        for m in (a, b):
            m.memory.devices.modem.write_register(MODEM_CR0, 0x31)
            m.enable_modem_pcm()
        a.modem_pcm.feed(pcm)
        for offset in range(0, len(pcm), 320):
            b.modem_pcm.feed(pcm[offset:offset + 320])
        self.assertEqual(a.modem_pcm.feed(bytes(320)), 0)
        self.assertEqual(a.modem_pcm.snapshot()['queued_samples'], MAX_SAMPLES)
        self.assertEqual(a.modem_pcm.dropped_samples, 160)
        a.step(100000); b.step(100000)
        self.assertEqual(a.modem_pcm.receiver.snapshot(), b.modem_pcm.receiver.snapshot())
        m = self.machine()
        m.memory.devices.modem.write_register(MODEM_CR0, 0x31)
        m.enable_modem_pcm(True)
        m.modem_pcm.feed(pcm_tone(2225, 400))
        m.step(100000)
        self.assertEqual(m.modem_pcm.underruns, 1)
        self.assertFalse(m.modem_pcm.receiver.carrier)
        self.assertEqual(m.memory.devices.modem.detect & 8, 0)
        self.assertEqual(m.memory.ctu.read(REG_PORT_C) & 1, 1)

    def test_exclusive_pin_ownership_reset_and_idempotent_cleanup(self):
        m = self.machine()
        for option in (1, None, 'yes'):
            with self.assertRaises(ValueError):
                m.enable_modem_pcm(option)
        m.memory.ctu.drive_port(REG_PORT_C, 0x80, 0x81, source='other inputs')
        with self.assertRaises(ValueError):
            m.enable_modem_pcm(True)
        self.assertIsNone(m.modem_pcm)
        m.memory.ctu.release_port(REG_PORT_C, 1)
        m.enable_modem_pcm(True)
        old = m.modem_pcm
        m.disable_modem_pcm()
        self.assertEqual(m.memory.ctu.external_mask[REG_PORT_C], 0x80)
        m.memory.ctu.drive_port(REG_PORT_C, 0, 1, source='new owner')
        old.complete(m, 'again')
        self.assertEqual(m.memory.ctu.external_mask[REG_PORT_C], 0x81)
        m.memory.ctu.release_port(REG_PORT_C, 1)
        m.enable_modem_pcm(True)
        old = m.modem_pcm
        old.feed(pcm_tone(2225))
        m.reset()
        self.assertFalse(old.snapshot()['enabled'])
        self.assertEqual(old.feed(pcm_tone(2225)), 0)
        self.assertFalse(m.snapshot()['modem_pcm']['enabled'])
        self.assertEqual(m.memory.ctu.external_mask[REG_PORT_C], 0)
        m.memory.modem_data.bind_rxd('$0010.3', status='experimental')
        with self.assertRaises(ValueError):
            m.enable_modem_pcm()
