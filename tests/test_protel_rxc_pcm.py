import math
import struct
import unittest

from protel_emulator.protel_rxc_pcm import MAX_SAMPLES, validate_recording
from protel_emulator.virtual_audio import CPU_HZ
from tests import test_protel_rxc_tone


def tone_pcm(hz=1200, samples=1600):
    return struct.pack('<%dh' % samples,
                       *(round(6000 * math.sin(2 * math.pi * hz * n / 8000))
                         for n in range(samples)))


class RXCPCMTest(unittest.TestCase):
    def machine(self):
        return test_protel_rxc_tone.RXCTestToneTest().machine()

    def test_audio_arrival_never_steps_cpu_and_playback_uses_capture_irq(self):
        m = self.machine()
        self.assertFalse(m.snapshot()['rxc_pcm']['enabled'])
        m.memory.ctu.control = 2
        m.enable_rxc_pcm()
        pcm = tone_pcm(samples=800)
        before = m.instructions
        m.rxc_pcm.feed(pcm)
        self.assertEqual(m.instructions, before)
        self.assertEqual(m.rxc_pcm.captures, 0)
        m.step(100000)
        state = m.rxc_pcm.snapshot()
        self.assertEqual(state['consumed_samples'], 800)
        self.assertTrue(235 <= state['captures'] <= 241, state)
        self.assertGreater(m.row_interrupts_delivered, 230)
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0)
        self.assertEqual(m.memory.devices.modem.detect, 0)
        self.assertFalse(m.memory.devices.modem.rxd_bits)
        self.assertFalse(state['modem_audio_integrated'])

    def test_chunk_boundaries_preserve_waveform_timing(self):
        full, split = self.machine(), self.machine()
        pcm = tone_pcm(samples=1600)
        for m in (full, split):
            m.memory.ctu.control = 2
            m.enable_rxc_pcm(sample_c7=True)
        full.rxc_pcm.feed(pcm)
        for offset in range(0, len(pcm), 320):
            split.rxc_pcm.feed(pcm[offset:offset + 320])
        for m in (full, split):
            for _ in range(3):
                m.step(100000)
        self.assertEqual(full.rxc_pcm.consumed_samples, 1600)
        self.assertEqual(full.rxc_pcm.snapshot(), split.rxc_pcm.snapshot())
        self.assertEqual(full.memory.ctu.row_capture, split.memory.ctu.row_capture)
        self.assertEqual(full.cpu.pc, split.cpu.pc)

    def test_debugger_cycle_jump_does_not_collapse_audio_edges(self):
        m = self.machine()
        m.memory.ctu.control = 2
        m.enable_rxc_pcm()
        m.rxc_pcm.feed(struct.pack('<4h', 1000, -1000, 1000, -1000))
        m.rxc_pcm.service(m)
        m.cpu.processorCycles += round(CPU_HZ)
        m.rxc_pcm.service(m)
        self.assertEqual(m.rxc_pcm.consumed_samples, 1)
        m.cpu.processorCycles += 7
        m.rxc_pcm.service(m)
        self.assertEqual(m.rxc_pcm.consumed_samples, 1)
        m.cpu.processorCycles += round(CPU_HZ / 8000)
        m.rxc_pcm.service(m)
        self.assertEqual(m.rxc_pcm.consumed_samples, 2)

    def test_silence_idle_and_underrun_do_not_create_a_signal(self):
        m = self.machine()
        m.enable_rxc_pcm(sample_c7=True)
        m.rxc_pcm.feed(tone_pcm())
        for _ in range(3):
            m.step(100000)
        self.assertEqual(m.rxc_pcm.consumed_samples, 1600)
        self.assertEqual(m.rxc_pcm.captures, 0)
        m.memory.ctu.control = 2
        m.rxc_pcm.feed(bytes(3200))
        for _ in range(3):
            m.step(100000)
        self.assertEqual(m.rxc_pcm.captures, 0)
        self.assertEqual(m.memory.devices.modem.detect, 0)
        self.assertEqual(m.rxc_pcm.underruns, 2)
        m.step(10000)
        self.assertEqual(m.rxc_pcm.underruns, 2)

    def test_queue_and_validation_are_bounded_and_atomic(self):
        m = self.machine()
        m.enable_rxc_pcm()
        source = m.rxc_pcm
        for pcm in (b'', b'x', bytes(32002), bytearray(2), 'audio'):
            before = source.snapshot()
            with self.assertRaises(ValueError):
                source.feed(pcm)
            self.assertEqual(source.snapshot(), before)
        self.assertEqual(source.feed(bytes(2 * MAX_SAMPLES)), MAX_SAMPLES)
        self.assertEqual(source.feed(bytes(320)), 0)
        self.assertEqual(source.snapshot()['queued_samples'], MAX_SAMPLES)
        self.assertEqual(source.dropped_samples, 160)
        with self.assertRaises(ValueError):
            m.enable_rxc_test_tone([1200])
        m.disable_rxc_pcm()
        self.assertEqual(source.feed(bytes(320)), 0)
        m.enable_rxc_test_tone([1200])
        with self.assertRaises(ValueError):
            m.enable_rxc_pcm()
        with self.assertRaises(ValueError):
            validate_recording(bytes(32002))

    def test_cleanup_on_reset_handshake_and_conflict_preserves_other_inputs(self):
        m = self.machine()
        m.memory.ctu.drive_port(0xF2, 0, 0x40, source='other input')
        for invalid in (1, None):
            with self.assertRaises(ValueError):
                m.enable_rxc_pcm(invalid)
        self.assertIsNone(m.rxc_pcm)
        m.memory.ctu.drive_port(0xF2, 0, 0x80, source='owned C7')
        with self.assertRaises(ValueError):
            m.enable_rxc_pcm(True)
        m.memory.ctu.release_port(0xF2, 0x80)
        m.enable_rxc_pcm(True)
        source = m.rxc_pcm
        source.feed(tone_pcm())
        m.cpu.pc = 0xAB6E
        m.set_debug(breakpoints=[0xAB6E])
        m.step(1)
        self.assertTrue(source.snapshot()['enabled'])
        m.set_debug(breakpoints=[])
        m.step(1)
        self.assertFalse(source.snapshot()['enabled'])
        self.assertEqual(source.snapshot()['queued_samples'], 0)
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0x40)
        m.memory.ctu.drive_port(0xF2, 0, 0x80, source='new owner')
        source.complete(m, 'again')
        m.disable_rxc_pcm()
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0xC0)
        m.memory.ctu.release_port(0xF2, 0x80)
        m.enable_rxc_pcm(True)
        old = m.rxc_pcm
        m.reset()
        self.assertFalse(old.snapshot()['enabled'])
        self.assertEqual(old.feed(bytes(320)), 0)
        self.assertFalse(m.snapshot()['rxc_pcm']['enabled'])
        self.assertEqual(m.memory.ctu.external_mask[0xF2], 0)
