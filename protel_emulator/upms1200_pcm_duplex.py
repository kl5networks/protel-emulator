"""Two continuing original controllers coupled by delayed native PCM.

An independently generated first REL poll bootstraps endpoint A. After
that finite stimulus, both inputs are delayed samples from the other
controller's actual column output. Native firmware owns every subsequent
data, ACK and retry turn. No observer chooses or rewrites a packet.
"""

from hashlib import sha256

from .upms1200_pcm import PCM_RATES, column_pattern_pcm
from .upms1200_pcm_transport import _configure, _run_until
from .protel_hw import REG_PORT_A


def validate_pcm_duplex_options(*, first_host_bytes=b'world', second_host_bytes=b'back',
                                sample_rate=8000, block_samples=80,
                                end_cycle=7_300_000, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error
    if (any(not isinstance(p, (bytes, bytearray)) or not 1 <= len(p) <= 8
            for p in (first_host_bytes, second_host_bytes))
            or type(sample_rate) is not int or sample_rate not in PCM_RATES
            or type(block_samples) is not int or not 1 <= block_samples <= 1600
            or type(end_cycle) is not int or not 6_300_000 <= end_cycle <= 8_500_000
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error('PCM duplex needs two host payloads of 1..8 bytes, rate 8000/16000/48000, block 1..1600 samples, end 6300000..8500000 and budget 1..2000000')


class UPMSDelayedPCMLink:
    """A bounded FIFO delay with complete captured/forwarded digests."""

    def __init__(self, delay_samples):
        if type(delay_samples) is not int or not 1 <= delay_samples <= 1600:
            raise ValueError('PCM link delay needs 1..1600 samples')
        self.delay = delay_samples
        self.data = bytearray(b'\0\0' * delay_samples)
        self.leading = delay_samples
        self.captured = self.forwarded = self.skipped = self.taken = 0
        self.suppressed_nonzero = 0
        self.high_water = delay_samples
        self.capture_digest, self.forward_digest, self.suppressed_digest = sha256(), sha256(), sha256()
        self.accounted_digest = sha256()

    def append(self, pcm):
        if (not isinstance(pcm, (bytes, bytearray)) or not 2 <= len(pcm) <= 3200
                or len(pcm) % 2 or len(self.data) + len(pcm) > 4 * self.delay + 2):
            raise ValueError('PCM link append exceeds complete bounded chunk or FIFO capacity')
        self.data.extend(pcm)
        self.captured += len(pcm) // 2
        self.capture_digest.update(pcm)
        self.high_water = max(self.high_water, len(self.data) // 2)

    def take(self, count, *, suppress=0):
        if (type(count) is not int or not 1 <= count <= self.delay
                or type(suppress) is not int or not 0 <= suppress <= count
                or len(self.data) < 2 * count):
            raise ValueError('PCM link underflow or invalid bounded read')
        chunk = bytes(self.data[:count * 2])
        del self.data[:count * 2]
        leading = min(self.leading, count)
        self.leading -= leading
        self.accounted_digest.update(chunk[leading * 2:])
        # Initial FIFO zeros represent propagation delay, not captured output.
        suppressed_native = chunk[leading * 2:suppress * 2] if suppress > leading else b''
        native = chunk[max(leading, suppress) * 2:]
        self.skipped += len(suppressed_native) // 2
        self.suppressed_nonzero += sum(suppressed_native[n:n + 2] != b'\0\0'
                                      for n in range(0, len(suppressed_native), 2))
        self.suppressed_digest.update(suppressed_native)
        self.forwarded += len(native) // 2
        self.forward_digest.update(native)
        self.taken += count
        return chunk

    def report(self):
        return {'delay_samples': self.delay, 'pending_samples': len(self.data) // 2,
                'queue_capacity_samples': 2 * self.delay + 1, 'queue_high_water_samples': self.high_water,
                'captured_samples': self.captured, 'forwarded_native_samples': self.forwarded,
                'suppressed_bootstrap_samples': self.skipped,
                'suppressed_bootstrap_nonzero_samples': self.suppressed_nonzero,
                'captured_pcm_sha256': self.capture_digest.hexdigest(),
                'accounted_native_pcm_sha256': self.accounted_digest.hexdigest(),
                'forwarded_native_pcm_sha256': self.forward_digest.hexdigest(),
                'suppressed_pcm_sha256': self.suppressed_digest.hexdigest(),
                'downstream_samples': self.taken, 'initial_delay_zero_samples': self.delay}


def probe_native_pcm_duplex(first_raw, second_raw=None, *, first_host_bytes=b'world',
                            second_host_bytes=b'back', sample_rate=8000, block_samples=80,
                            end_cycle=7_300_000, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error, UPMS1200Image
    from .upms1200_rel import encode_rel_frame, decode_rel_frame
    validate_pcm_duplex_options(first_host_bytes=first_host_bytes, second_host_bytes=second_host_bytes,
        sample_rate=sample_rate, block_samples=block_samples, end_cycle=end_cycle, checkpoint_steps=checkpoint_steps)
    second_raw = first_raw if second_raw is None else second_raw
    images = tuple(UPMS1200Image(raw) for raw in (first_raw, second_raw))
    if any(image.revision not in ('3.7', '4.1') for image in images):
        raise UPMS1200Error('PCM duplex requires two exact UPMS 3.7/4.1 images')
    machines = [_configure(first_raw), _configure(second_raw)]
    outputs = [m.attach_column_pcm_stream(1, end_cycle, sample_rate=sample_rate) for m in machines]
    inputs = [m.attach_pcm_stream(sample_rate=sample_rate) for m in machines]
    links = [UPMSDelayedPCMLink(block_samples) for _ in machines]
    payloads = [bytes(first_host_bytes), bytes(second_host_bytes)]
    wire = encode_rel_frame(0x20, b'hello')
    bootstrap_end = 5000000 + len(wire) * 10 * 748
    bootstrap, bootstrap_report = column_pattern_pcm(wire, repeats=1, sample_rate=sample_rate,
                                                    end_cycle=bootstrap_end)
    bootstrap_samples = len(bootstrap) // 2
    expected = outputs[0].expected_samples + block_samples
    queued = [False, False]
    host_events = []
    stop = None
    iterations = 0
    for index in range(0, expected, block_samples):
        count = min(block_samples, expected - index)
        iterations += 1
        for side, machine in enumerate(machines):
            replace = min(count, max(0, bootstrap_samples - index)) if side == 0 else 0
            chunk = links[1 - side].take(count, suppress=replace)
            if replace:
                chunk = bootstrap[2 * index:2 * (index + replace)] + chunk[2 * replace:]
            inputs[side].queue(chunk, start_sample=index)
            if index + count == expected:
                inputs[side].finish()
            ctu, host = machine.bus.ctu, machine.bus.host_serial
            if (not queued[side] and ctu.communication_mode == 'single-tone-column'
                    and not ctu._pins(REG_PORT_A) & 0x40):
                start = machine.cpu.processorCycles + host.bit_cycles
                host.queue(payloads[side], start_cycle=start)
                host_events.append({'endpoint': side, 'bytes_hex': payloads[side].hex().upper(),
                                    'start_cpu_cycle': start, 'pa6_low': True,
                                    'scope': 'one bounded host batch under observed permission; actual acceptance verified'})
                queued[side] = True
            deadline = (inputs[side].drain_cycle if index + count == expected else
                        inputs[side].comparator.sample_cycle(index + count) - 16)
            if not _run_until(machine, deadline, checkpoint_steps):
                stop = 'endpoint-%d-unfinished' % side
                break
        for side, output in enumerate(outputs):
            while output.data:
                links[side].append(output.read_pcm(block_samples))
        if stop:
            break
    reports = [m.report() for m in machines]
    result = {'scope': 'two reset-path controllers coupled by raw native PCM after one explicit bootstrap poll',
        'revisions': [image.revision for image in images], 'sample_rate': sample_rate,
        'block_samples': block_samples, 'capture_end_cpu_cycle': end_cycle, 'pump_iterations': iterations,
        'bootstrap': bootstrap_report, 'bootstrap_samples': bootstrap_samples,
        'host_input_events': host_events, 'host_input_queued': queued,
        'endpoints': reports, 'links': [link.report() for link in links],
        'all_deadlines_reached': False, 'bidirectional_payload_verified': False,
        'native_ack_turns_verified': False, 'generated_carrier_prefix_samples': 0,
        'carrier_fit_used': False, 'packet_reencoded': False,
        'native_bidirectional_pcm_implemented': True, 'wall_clock_audio_pacing_implemented': False,
        'frequency_qualified_carrier_acquisition_implemented': False,
        'physical_interoperability_verified': False, 'stop_reason': stop or 'all-links-drained'}
    complete = stop is None
    for side, report in enumerate(reports):
        out, stream = report['timing']['column_pcm'], report['rxc_edge_stimulus']
        link = result['links'][side]
        complete = complete and (out['window_finished'] and out['pending_samples'] == out['queued_samples'] == 0
            and out['samples'] == out['read_samples'] == link['captured_samples']
            and out['sha256'] == out['read_pcm_sha256'] == link['captured_pcm_sha256']
            and link['captured_pcm_sha256'] == link['accounted_native_pcm_sha256']
            and link['pending_samples'] == 0 and link['captured_samples'] ==
                link['forwarded_native_samples'] + link['suppressed_bootstrap_samples']
            and stream['input_time_finished'] and stream['accepted_samples'] == stream['processed_samples'] == expected
            and stream['accepted_pcm_sha256'] == stream['consumed_pcm_sha256']
            and stream['pending_edges'] == stream['pending_samples'] == stream['underrun_events'] == 0)
    # No actual native output may be replaced by the initial poll.
    complete = complete and result['links'][1]['suppressed_bootstrap_nonzero_samples'] == 0
    result['all_deadlines_reached'] = complete
    host_bytes = []
    native_payloads = []
    frames_valid = True
    for report in reports:
        host_frames = [f for f in report['host_serial']['recent_tx_frames'] if f['start_cpu_cycle'] >= 5200000]
        host_bytes.append(bytes(f['value'] for f in host_frames))
        frames_valid = frames_valid and all(f['valid'] for f in host_frames)
        tx = report['receive_trace']['recent_transmit_frames']
        frames_valid = frames_valid and bool(tx) and all(f['crc_valid'] for f in tx)
        native_payloads.append([decode_rel_frame(bytes.fromhex(f['wire_hex'])).payload for f in tx if f['crc_valid']])
    observed, sent = [p.hex().upper() for p in host_bytes], [b''.join(p) for p in native_payloads]
    result['observed_host_payload_hex'] = observed
    result['actual_transmitted_payload_hex'] = [p.hex().upper() for p in sent]
    result['actual_payload_frames_hex'] = [[p.hex().upper() for p in frames if p] for frames in native_payloads]
    result['bidirectional_payload_verified'] = (complete and frames_valid and all(queued)
        and host_bytes[0] == b'hello' + sent[1] and host_bytes[1] == sent[0]
        and payloads[0] in sent[0] and payloads[1] in sent[1]
        and all(r['receive_trace']['counts'].get('firmware-host-data-store') == len(p)
                and r['receive_trace']['firmware_host_data_sha256'] == sha256(p).hexdigest()
                for r, p in zip(reports, payloads)))
    result['native_ack_turns_verified'] = (result['bidirectional_payload_verified']
        and all(r['receive_trace']['counts'].get('firmware-transmit-ack-advanced', 0) >= 3 for r in reports)
        and all(len(p) >= 4 and not p[-1] for p in native_payloads))
    return result
