"""Raw native PCM from reset into a second causal firmware receiver.

There is no carrier fitting, generated warmup or symbol reconstruction on
the source-to-receiver path. Optional whole-signal polarity and sample delay
are explicit line experiments. Board/analog behavior remains unverified.
"""

from hashlib import sha256
import struct

from .upms1200_pcm import column_pattern_pcm
from .upms1200_pcm_transport import _configure, _ReceiverPump, _run_until, validate_streamed_pcm_options


def validate_raw_pcm_options(*, delay_samples=0, invert_polarity=False, **options):
    from .upms1200 import UPMS1200Error
    validate_streamed_pcm_options(**options)
    if (type(delay_samples) is not int or not 0 <= delay_samples <= 1600
            or type(invert_polarity) is not bool):
        raise UPMS1200Error('raw native PCM needs delay 0..1600 samples and boolean whole-signal polarity')


def probe_raw_native_pcm_relay(source_raw, receiver_raw=None, *, host_bytes=b'world',
                               sample_rate=8000, chunk_samples=160, delay_samples=0,
                               invert_polarity=False, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error, UPMS1200Image
    from .upms1200_rel import encode_rel_frame
    validate_raw_pcm_options(host_bytes=host_bytes, sample_rate=sample_rate, chunk_samples=chunk_samples,
        delay_samples=delay_samples, invert_polarity=invert_polarity, checkpoint_steps=checkpoint_steps)
    receiver_raw = source_raw if receiver_raw is None else receiver_raw
    images = tuple(UPMS1200Image(raw) for raw in (source_raw, receiver_raw))
    if any(image.revision not in ('3.7', '4.1') for image in images):
        raise UPMS1200Error('raw native PCM requires two exact UPMS 3.7/4.1 images')
    source, receiver = _configure(source_raw, bytes(host_bytes)), _configure(receiver_raw)
    incoming, incoming_report = column_pattern_pcm(encode_rel_frame(0x20, b'hello'),
                                                   repeats=1, sample_rate=sample_rate)
    source.attach_pcm_rxc(incoming, sample_rate=sample_rate)
    output = source.attach_column_pcm_stream(1, 6300000, sample_rate=sample_rate)
    pump = _ReceiverPump(receiver, sample_rate, chunk_samples, checkpoint_steps)
    result = {'scope': 'actual native PCM from reset into causal receiver; no generated carrier prefix',
        'source_revision': images[0].revision, 'receiver_revision': images[1].revision,
        'sample_rate': sample_rate, 'chunk_samples': chunk_samples, 'delay_samples': delay_samples,
        'invert_polarity': invert_polarity, 'source_input_stimulus': incoming_report,
        'source': None, 'receiver': None, 'all_deadlines_reached': False,
        'source_payload_verified': False, 'receiver_payload_verified': False,
        'expected_host_payload_hex': bytes(host_bytes).hex().upper(), 'observed_host_payload_hex': '',
        'generated_carrier_prefix_samples': 0, 'carrier_fit_used': False, 'packet_reencoded': False,
        'native_samples_forwarded': 0, 'physical_interoperability_verified': False,
        'frequency_qualified_carrier_acquisition_implemented': False, 'live_duplex_implemented': False}
    forwarded = sha256()
    stop = None
    if delay_samples and not pump.feed(b'\0\0' * delay_samples):
        stop = 'receiver-unfinished'
    while stop is None and not output.report()['window_finished']:
        n = output.samples + chunk_samples
        deadline = min(output.end_cycle, output.start_cycle +
            (n * output.oscillator_hz + 4 * sample_rate - 1) // (4 * sample_rate))
        if not _run_until(source, deadline, checkpoint_steps):
            stop = 'source-unfinished'
            break
        while output.data:
            chunk = output.read_pcm(chunk_samples)
            result['native_samples_forwarded'] += len(chunk) // 2
            if invert_polarity:
                # This ideal capture uses amplitude 12000; no -32768 clipping.
                chunk = b''.join(struct.pack('<h', -value) for (value,) in struct.iter_unpack('<h', chunk))
            forwarded.update(chunk)
            if not pump.feed(chunk):
                stop = 'receiver-unfinished'
                break
    if stop is None and not pump.finish():
        stop = 'receiver-unfinished'
    sr, rr = source.report(), receiver.report()
    result.update(source=sr, receiver=rr, stop_reason=stop or 'all-audio-drained',
                  forwarded_native_pcm_sha256=forwarded.hexdigest())
    out, stream = sr['timing']['column_pcm'], rr['rxc_edge_stimulus']
    complete = (stop is None and out['window_finished'] and out['pending_samples'] == out['queued_samples'] == 0
        and out['read_samples'] == out['samples'] == result['native_samples_forwarded']
        and out['read_pcm_sha256'] == out['sha256'] and stream['input_time_finished']
        and stream['accepted_samples'] == out['samples'] + delay_samples
        and stream['accepted_pcm_sha256'] == stream['consumed_pcm_sha256']
        and stream['underrun_events'] == 0 and sr['rxc_edge_stimulus']['input_time_finished'])
    result['all_deadlines_reached'] = complete
    frames = sr['receive_trace']['recent_transmit_frames']
    result['source_payload_verified'] = (len(frames) == 1 and frames[0]['crc_valid']
                                         and frames[0]['payload_hex'] == bytes(host_bytes).hex().upper())
    host = [f for f in rr['host_serial']['recent_tx_frames'] if f['start_cpu_cycle'] >= 5200000]
    delivered = bytes(f['value'] for f in host)
    counts = rr['receive_trace']['counts']
    result['observed_host_payload_hex'] = delivered.hex().upper()
    result['receiver_payload_verified'] = (complete and delivered == bytes(host_bytes)
        and all(f['valid'] for f in host) and counts.get('firmware-crc-gate-passed') == 1
        and counts.get('firmware-receive-payload-committed') == 1)
    return result
