import struct
from types import SimpleNamespace
import unittest

from protel_emulator.protel_voice import DD8822VoiceObserver, adpcm_decode, voice_pcm
from protel_emulator.virtual_audio import CPU_HZ


class VoiceMonitorTest(unittest.TestCase):
    def test_codes_are_three_bit_adpcm(self):
        # A three-bit code goes into the four-bit tables shifted left: code 3
        # is nibble 6, +step +step/2 +step/8 (16+8+2 at step 0) and the step
        # index +6 (16 -> 28); code 0 adds step/8 and steps down; code 4 is
        # the sign bit alone, -step/8. As DAC levels these would be a ramp.
        self.assertEqual(adpcm_decode([3, 3, 0, 4, 0]), [26, 71, 77, 72, 77])
        self.assertEqual(adpcm_decode([7] * 2), [-26, -71])
        self.assertEqual(min(adpcm_decode([7] * 200)), -2048)

    def test_integrates_held_decoded_values_and_limits_duration(self):
        samples = [(n * CPU_HZ / 8000, n % 8) for n in range(80)]
        values = struct.unpack('<80h', voice_pcm(samples, CPU_HZ / 100))
        decoded = adpcm_decode(n % 8 for n in range(80))
        self.assertEqual(values[:8], tuple(12 * v for v in decoded[:8]))
        self.assertEqual(voice_pcm([], CPU_HZ), b'')
        self.assertEqual(len(voice_pcm(samples, 100 * CPU_HZ)), 32000)

    def test_only_executed_output_and_rom_completion_produce_audio(self):
        o = DD8822VoiceObserver()
        cpu = SimpleNamespace(processorCycles=0, pc=0x1234, sp=0xFF)
        event = {'kind': 'ram-write', 'address': 0x2A, 'value': 3}
        o.observe_instruction('1234', [event], cpu)
        o.observe_instruction('D2FB', [{'kind': 'ram-read', 'address': 0x2A}], cpu)
        self.assertEqual(o.output_writes, 0)
        o.observe_instruction('D2FB', [event], cpu)
        self.assertFalse(o.samples, 'housekeeping outside the output gate must not play')
        o.observe_instruction('BD90', [], cpu)
        for i in range(80):
            cpu.processorCycles = i * CPU_HZ / 8000
            o.observe_instruction('D2FB', [{**event, 'value': i % 8}], cpu)
        self.assertFalse(o.audio_packets)
        cpu.processorCycles = CPU_HZ / 100
        o.observe_instruction('BDB3', [], cpu)
        self.assertEqual((o.output_writes, o.completed), (81, 1))
        self.assertEqual(len(o.audio_packets[0]), 160)
        self.assertEqual((cpu.pc, cpu.sp), (0x1234, 0xFF))
        self.assertFalse(o.snapshot()['audio_completion_controls_cpu'])
        self.assertFalse(o.snapshot()['physical_dac_verified'])
        o.observe_instruction('BDB3', [], cpu)
        self.assertEqual(o.completed, 1)

    def test_observer_storage_remains_bounded_on_stalled_firmware(self):
        o = DD8822VoiceObserver()
        cpu = SimpleNamespace(processorCycles=0)
        o.observe_instruction('BD90', [], cpu)
        for i in range(20002):
            cpu.processorCycles = i * 300
            o.observe_instruction('D2FB', [{'kind': 'ram-write', 'address': 0x2A, 'value': i & 7}], cpu)
        self.assertEqual((len(o.samples), o.truncated), (20000, 2))
        o.observe_instruction('BDB3', [], cpu)
        self.assertEqual(len(o.audio_packets[0]), 32000)


if __name__ == '__main__':
    unittest.main()
