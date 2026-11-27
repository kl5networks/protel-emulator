"""Incremental native column output into an independent streaming receiver.

A bounded initial carrier observation still supplies an explicit fitted
startup prefix. Subsequent PCM is drained from the executing source and
consumed by the second firmware instance without a full packet recording.
This is virtual-cycle pacing, not wall-clock audio or bidirectional turns.
"""

from hashlib import sha256
import struct

from .upms1200_pcm import column_pattern_pcm, match_column_carrier_prefix
from .upms1200_pcm_relay import validate_native_pcm_relay_options


def validate_streamed_pcm_options(*, chunk_samples=160, **options):
    from .upms1200 import UPMS1200Error
    validate_native_pcm_relay_options(**options)
    if type(chunk_samples) is not int or not 1 <= chunk_samples <= 1600:
        raise UPMS1200Error('streamed native PCM chunks need 1..1600 samples')


def _run_until(machine, deadline, steps):
    from .upms1200 import MAX_STEPS
    remaining = steps
    while machine.cpu.processorCycles < deadline and remaining:
        before = machine.instructions
        machine.run(min(remaining, MAX_STEPS), stop_cycle=deadline)
        remaining -= machine.instructions - before
        if machine.stop_reason != 'instruction-budget':
            break
    return machine.cpu.processorCycles >= deadline


def _configure(raw, host_bytes=None):
    from .upms1200 import UPMS1200Machine
    from .upms1200_session import DEFAULT_SESSION_COMMAND
    machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled',
                             receive_count_multiplier=2)
    machine.attach_receive_trace()
    host = machine.attach_host_serial()
    host.queue(DEFAULT_SESSION_COMMAND.encode('ascii') + b'\r', start_cycle=100000)
    if host_bytes is not None:
        host.queue(host_bytes, start_cycle=5100000)
    machine.attach_control_inputs({2: 8}).queue([dict(cpu_cycle=3800000, address=2, value=0)])
    machine.attach_call_pins().queue([dict(cpu_cycle=3000000, port='C', mask=32, value=0),
                                    dict(cpu_cycle=5200000, port='C', mask=4, value=0)])
    return machine


class _ReceiverPump:
    def __init__(self, machine, sample_rate, chunk_samples, steps):
        self.machine, self.chunk_samples, self.steps = machine, chunk_samples, steps
        self.source = machine.attach_pcm_stream(sample_rate=sample_rate)
        self.complete = True

    def feed(self, pcm):
        for offset in range(0, len(pcm), self.chunk_samples * 2):
            self.source.queue(pcm[offset:offset + self.chunk_samples * 2])
            # A 65C02 instruction plus IRQ entry may cross the requested stop.
            # Leave 16 cycles before the next unqueued sample; even 48 kHz
            # has >18 CPU cycles per sample under the reference clock.
            deadline = self.source.comparator.sample_cycle(self.source.accepted) - 16
            self.complete = _run_until(self.machine, deadline, self.steps)
            if not self.complete:
                return False
        return True

    def finish(self):
        self.source.finish()
        self.complete = _run_until(self.machine, self.source.drain_cycle, self.steps)
        return self.complete and self.source.report()['input_time_finished']


def probe_streamed_native_pcm_relay(source_raw, receiver_raw=None, *, host_bytes=b'world',
                                   sample_rate=8000, join_phase='matched', chunk_samples=160,
                                   checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error, UPMS1200Image
    from .upms1200_rel import encode_rel_frame
    validate_streamed_pcm_options(host_bytes=host_bytes, sample_rate=sample_rate,
        join_phase=join_phase, chunk_samples=chunk_samples, checkpoint_steps=checkpoint_steps)
    receiver_raw = source_raw if receiver_raw is None else receiver_raw
    images = tuple(UPMS1200Image(raw) for raw in (source_raw, receiver_raw))
    if any(image.revision not in ('3.7', '4.1') for image in images):
        raise UPMS1200Error('streamed PCM relay requires two exact UPMS 3.7/4.1 images')
    source = _configure(source_raw, bytes(host_bytes))
    stimulus, stimulus_report = column_pattern_pcm(encode_rel_frame(0x20, b'hello'),
                                                  repeats=1, sample_rate=sample_rate)
    source.attach_pcm_rxc(stimulus, sample_rate=sample_rate)
    output = source.attach_column_pcm_stream(5000000, 6300000, sample_rate=sample_rate)
    result = {'scope': 'incremental native PCM into independently paced firmware; explicit fitted startup prefix',
        'source_revision': images[0].revision, 'receiver_revision': images[1].revision,
        'source': None, 'receiver': None, 'join': None, 'sample_rate': sample_rate,
        'chunk_samples': chunk_samples, 'join_phase': join_phase,
        'expected_host_payload_hex': bytes(host_bytes).hex().upper(),
        'observed_host_payload_hex': '', 'all_deadlines_reached': False,
        'source_payload_verified': False, 'receiver_payload_verified': False,
        'source_input_stimulus': stimulus_report, 'native_samples_after_training': 0,
        'packet_reencoded': False, 'frequency_qualified_carrier_acquisition_implemented': False,
        'live_duplex_implemented': False, 'wall_clock_audio_pacing_implemented': False,
        'physical_interoperability_verified': False}
    receiver, pump, joined = None, None, None
    training = bytearray()
    first = None
    captured_tail_digest = sha256()
    stop = None
    source_complete = _run_until(source, 5000000, checkpoint_steps)
    while source_complete:
        while output.data:
            if pump is None and len(training) // 2 == 6400:
                stop = 'startup-observation-limit'
                break
            chunk = output.read_pcm(min(chunk_samples, 6400 - len(training) // 2)
                                    if pump is None else chunk_samples)
            if pump is None:
                old_count = len(training) // 2
                training.extend(chunk)
                if first is None:
                    first = next((old_count + i for i, (v,) in enumerate(struct.iter_unpack('<h', chunk)) if v), None)
                if len(training) // 2 > 6400:
                    stop = 'startup-observation-limit'
                    break
                if first is None or len(training) // 2 < first + sample_rate // 125:
                    continue
                try:
                    joined, result['join'] = match_column_carrier_prefix(training,
                        capture_start_cycle=output.start_cycle, sample_rate=sample_rate,
                        reload_offset=output.reload_offset,
                        prefix_phase_offset_steps=0 if join_phase == 'matched' else 13)
                except ValueError as exc:
                    stop = 'carrier-fit-rejected: ' + str(exc)
                    break
                captured_tail_digest.update(training[first * 2:])
                result['startup_observation_samples'] = len(training) // 2
                result['source_cpu_cycle_at_receiver_start'] = source.cpu.processorCycles
                receiver = _configure(receiver_raw)
                pump = _ReceiverPump(receiver, sample_rate, chunk_samples, checkpoint_steps)
                if not pump.feed(joined):
                    stop = 'receiver-unfinished'
                    break
                training.clear()
                joined = None
            else:
                captured_tail_digest.update(chunk)
                result['native_samples_after_training'] += len(chunk) // 2
                if not pump.feed(chunk):
                    stop = 'receiver-unfinished'
                    break
        if stop or output.report()['window_finished']:
            break
        # Advance by one bounded output chunk on the capture's original grid.
        next_n = output.samples + chunk_samples
        deadline = min(output.end_cycle,
            output.start_cycle + (next_n * output.oscillator_hz + 4 * sample_rate - 1) // (4 * sample_rate))
        source_complete = _run_until(source, deadline, checkpoint_steps)
    if not source_complete:
        stop = 'source-unfinished'
    elif stop is None and pump is None:
        stop = 'carrier-not-observed'
    elif stop is None and not pump.finish():
        stop = 'receiver-unfinished'
    result['source'] = source.report()
    if receiver is not None:
        result['receiver'] = receiver.report()
    result['stop_reason'] = stop or 'all-audio-drained'
    result['preserved_native_tail_sha256'] = captured_tail_digest.hexdigest()
    if result['join'] is not None:
        result['preserved_native_tail_samples'] = (result['join']['preserved_capture_samples']
                                                   + result['native_samples_after_training'])
    sr = result['source']
    output_report = sr['timing']['column_pcm']
    frames = sr['receive_trace']['recent_transmit_frames']
    result['source_payload_verified'] = (len(frames) == 1 and frames[0]['crc_valid']
                                         and frames[0]['payload_hex'] == bytes(host_bytes).hex().upper())
    complete = (stop is None and output_report['window_finished']
        and output_report['pending_samples'] == output_report['queued_samples'] == 0
        and output_report['sha256'] == output_report['read_pcm_sha256']
        and sr['rxc_edge_stimulus']['input_time_finished']
        and result['receiver']['rxc_edge_stimulus']['input_time_finished']
        and result['receiver']['rxc_edge_stimulus']['underrun_events'] == 0)
    result['all_deadlines_reached'] = complete
    if receiver is not None:
        rr = result['receiver']
        host = [frame for frame in rr['host_serial']['recent_tx_frames'] if frame['start_cpu_cycle'] >= 5200000]
        delivered = bytes(frame['value'] for frame in host)
        result['observed_host_payload_hex'] = delivered.hex().upper()
        counts = rr['receive_trace']['counts']
        result['receiver_payload_verified'] = (complete and delivered == bytes(host_bytes)
            and all(frame['valid'] for frame in host) and counts.get('firmware-crc-gate-passed') == 1
            and counts.get('firmware-receive-payload-committed') == 1)
    return result
