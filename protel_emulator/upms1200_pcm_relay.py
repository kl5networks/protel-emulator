"""Actual native column PCM into a second reset-path firmware receiver.

Two separate machines execute normally. A fitted ideal idle prefix is an
explicit startup fixture; captured active samples are never re-encoded.
This finite offline relay does not implement live duplex or analog training.
"""

from .upms1200_pcm import PCM_RATES, match_column_carrier_prefix


def validate_native_pcm_relay_options(*, host_bytes=b'world', sample_rate=8000,
                                      join_phase='matched', checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error
    if (not isinstance(host_bytes, (bytes, bytearray)) or not 1 <= len(host_bytes) <= 64
            or type(sample_rate) is not int or sample_rate not in PCM_RATES
            or join_phase not in ('matched', 'inverted') or type(checkpoint_steps) is not int
            or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error('native PCM relay needs 1..64 host bytes, rate 8000/16000/48000, matched/inverted join and checkpoint budget 1..2000000')


def probe_native_pcm_relay(source_raw, receiver_raw=None, *, host_bytes=b'world',
                           sample_rate=8000, join_phase='matched', checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error, UPMS1200Image, UPMS1200Machine
    from .upms1200_column_probe import capture_column_pattern
    from .upms1200_rel import encode_rel_frame
    from .upms1200_session import DEFAULT_SESSION_COMMAND, _checkpoint
    validate_native_pcm_relay_options(host_bytes=host_bytes, sample_rate=sample_rate,
        join_phase=join_phase, checkpoint_steps=checkpoint_steps)
    receiver_raw = source_raw if receiver_raw is None else receiver_raw
    images = tuple(UPMS1200Image(raw) for raw in (source_raw, receiver_raw))
    if any(image.revision not in ('3.7', '4.1') for image in images):
        raise UPMS1200Error('native PCM relay requires two exact UPMS 3.7/4.1 images')
    source, pcm = capture_column_pattern(source_raw, encode_rel_frame(0x20, b'hello'),
        repeats=1, host_ready_cycle=5_200_000, online_host_bytes=host_bytes,
        online_host_start_cycle=5_100_000, pcm_sample_rate=sample_rate, checkpoint_steps=checkpoint_steps)
    result = {'scope': 'two reset-path firmware instances; offline carrier prefix and actual captured native PCM',
        'source_revision': images[0].revision, 'receiver_revision': images[1].revision,
        'source': source, 'receiver': None, 'join': None, 'all_deadlines_reached': False,
        'expected_host_payload_hex': bytes(host_bytes).hex().upper(),
        'join_phase': join_phase, 'sample_rate': sample_rate,
        'source_payload_verified': False, 'receiver_payload_verified': False,
        'physical_interoperability_verified': False, 'live_duplex_implemented': False}
    if not source['all_deadlines_reached']:
        result['stop_reason'] = 'source-unfinished'
        return result
    frames = source['receive_trace']['recent_transmit_frames']
    result['source_payload_verified'] = (len(frames) == 1 and frames[0]['crc_valid'] and
        frames[0]['payload_hex'] == bytes(host_bytes).hex().upper())
    try:
        joined, result['join'] = match_column_carrier_prefix(pcm,
            capture_start_cycle=source['column_pcm']['start_cpu_cycle'], sample_rate=sample_rate,
            reload_offset=source['column_pcm']['column_reload_offset'],
            prefix_phase_offset_steps=0 if join_phase == 'matched' else 13)
    except ValueError as exc:
        raise UPMS1200Error(str(exc)) from exc
    receiver = UPMS1200Machine(receiver_raw, timed=True,
        clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
    receiver.attach_receive_trace()
    receiver.attach_host_serial().queue(DEFAULT_SESSION_COMMAND.encode('ascii') + b'\r', start_cycle=100_000)
    receiver.attach_control_inputs({2: 8}).queue([dict(cpu_cycle=3_800_000, address=2, value=0)])
    receiver.attach_call_pins().queue([dict(cpu_cycle=3_000_000, port='C', mask=32, value=0),
        dict(cpu_cycle=5_200_000, port='C', mask=4, value=0)])
    receiver.attach_pcm_rxc(joined, sample_rate=sample_rate)
    final_deadline = max(6_300_000, receiver.rxc_stimulus.last_sample_cycle)
    checkpoints = []
    for deadline in (3_600_000, 4_300_000, final_deadline):
        row = _checkpoint(receiver, deadline, checkpoint_steps)
        checkpoints.append({key: row[key] for key in
            ('requested_cpu_cycle', 'deadline_reached', 'cpu_cycles', 'stop_reason')})
        if not row['deadline_reached']:
            break
    final = receiver.report()
    result['receiver'] = {'image': final['image'], 'checkpoints': checkpoints,
        'requested_end_cpu_cycle': final_deadline,
        'host_serial': final['host_serial'], 'receive_trace': final['receive_trace'],
        'rxc_edge_stimulus': final['rxc_edge_stimulus'], 'stop_reason': receiver.stop_reason}
    complete = (checkpoints[-1]['requested_cpu_cycle'] == final_deadline and checkpoints[-1]['deadline_reached']
        and final['rxc_edge_stimulus']['input_time_finished'] and final['rxc_edge_stimulus']['pending_edges'] == 0)
    result['all_deadlines_reached'] = complete
    host = [frame for frame in final['host_serial']['recent_tx_frames'] if frame['start_cpu_cycle'] >= 5_200_000]
    delivered = bytes(frame['value'] for frame in host)
    counts = final['receive_trace']['counts']
    result['receiver_payload_verified'] = (complete and delivered == bytes(host_bytes) and
        all(frame['valid'] for frame in host) and counts.get('firmware-crc-gate-passed') == 1 and
        counts.get('firmware-receive-payload-committed') == 1)
    result['observed_host_payload_hex'] = delivered.hex().upper()
    result['stop_reason'] = receiver.stop_reason
    return result
