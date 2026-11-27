"""Phase-continuous, counter-driven column candidates into the ROM RXC path.

Only electrical polarity edges are supplied. The ROM still performs capture,
interval measurement, decoding and validation. This fixture does not supply
decoded bits, patch receiver state or implement an analog receive filter.
"""

from .upms1200_tone import UPMSColumnTone


def validate_column_options(wire, *, bit_cycles=748, repeats=8, reload_offset=2, receive_count_multiplier=2,
                            start_cycle=5_000_000, end_cycle=6_300_000,
                            checkpoint_steps=2_000_000, host_ready_cycle=None,
                            online_host_bytes=None, online_host_start_cycle=None):
    from .upms1200 import UPMS1200Error
    if (not isinstance(wire, (bytes, bytearray)) or not 1 <= len(wire) <= 64
            or type(bit_cycles) is not int or not 128 <= bit_cycles <= 32768
            or type(repeats) is not int or not 1 <= repeats <= 256
            or type(reload_offset) is not int or reload_offset not in (1, 2)
            or type(receive_count_multiplier) is not int or receive_count_multiplier not in (1, 2)
            or type(start_cycle) is not int or type(end_cycle) is not int
            or not 4_300_000 <= start_cycle < end_cycle <= 10_000_000
            or start_cycle % 400
            or host_ready_cycle is not None and (type(host_ready_cycle) is not int or not 1 <= host_ready_cycle <= end_cycle)
            or (online_host_bytes is None) != (online_host_start_cycle is None)
            or online_host_bytes is not None and (
                not isinstance(online_host_bytes, (bytes, bytearray)) or not 1 <= len(online_host_bytes) <= 64
                or type(online_host_start_cycle) is not int or online_host_start_cycle < start_cycle
                or online_host_start_cycle + len(online_host_bytes) * 12 * 746 > end_cycle)
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error("column probe needs 1..64 wire bytes, 128..32768 bit cycles, 1..256 repeats, reload offset and receive multiplier 1 or 2, a 400-aligned start after 4300000, ordered deadlines through 10000000 and 1..2000000 checkpoint steps; optional online host bytes (1..64) and start must be supplied together and fit before the end")


def column_pattern_edges(wire, *, bit_cycles=748, repeats=8, reload_offset=2, receive_count_multiplier=2,
                         start_cycle=5_000_000, end_cycle=6_300_000):
    validate_column_options(wire, bit_cycles=bit_cycles, repeats=repeats,
                            reload_offset=reload_offset, receive_count_multiplier=receive_count_multiplier,
                            start_cycle=start_cycle, end_cycle=end_cycle)
    tone = UPMSColumnTone(reload_offset)
    precondition_period = 400 // receive_count_multiplier
    edges = list(range(precondition_period, start_cycle + 1, precondition_period))
    precondition_edges = len(edges)
    last_crossings = 0
    at = start_cycle
    last_reload = 30

    def span(end, reload):
        nonlocal at, last_crossings, last_reload
        while at < end:
            # At most 80 crossings per chunk for N=30, including partial
            # counts. Never read a truncated history as a complete waveform.
            count = min(16384, end - at)
            tone.advance(at, count, 4, reload)
            last_reload = reload
            new = tone.zero_crossings - last_crossings
            if new:
                if new > len(tone.history):
                    # An assert here vanished under python -O and left silent
                    # gaps in the RXC edge list.
                    from .upms1200 import UPMS1200Error
                    raise UPMS1200Error('column history lost %d crossings in one span'
                                        % (new - len(tone.history)))
                for row in list(tone.history)[-new:]:
                    # The existing RXC scheduler has integer CPU deadlines.
                    # Round each absolute edge upward; never sum rounded periods.
                    cycle = (row['cpu_cycle_quarters'] + 3) // 4
                    if cycle <= end_cycle:
                        edges.append(cycle)
                last_crossings = tone.zero_crossings
            at += count

    for byte in bytes(wire) * repeats:
        for bit in (0, *((byte >> n) & 1 for n in range(8)), 1):
            span(min(at + bit_cycles, end_cycle), 30 if bit else 56)
            if at == end_cycle:
                break
        if at == end_cycle:
            break
    span(end_cycle, 30)  # Hold the stop/idle tone, retaining phase.
    pattern_end = start_cycle + len(wire) * repeats * 10 * bit_cycles
    return edges, {"source": "26-step column formula; ideal polarity into RXC, no analog filter",
                   "wire_hex": bytes(wire).hex().upper(), "repeats": repeats,
                   "framing": "8N1, least-significant data bit first",
                   "bit_cpu_cycles": bit_cycles, "zero_column_reload": 56, "one_column_reload": 30,
                   "reload_offset": reload_offset, "phase_resets_at_bit_boundaries": False,
                   "rxc_rounding": "ceil each absolute quarter-CPU deadline, less than one CPU cycle",
                   "receive_count_multiplier": receive_count_multiplier,
                   "precondition_half_period_cpu_cycles": precondition_period,
                   "precondition_edges": precondition_edges,
                   "column_edges": len(edges) - precondition_edges,
                   "requested_pattern_end_cpu_cycle": pattern_end,
                   "entire_pattern_within_deadline": pattern_end <= end_cycle,
                   "final_tone": tone.snapshot(4, last_reload)}


def _run_column_pattern(raw, wire, *, bit_cycles=748, repeats=8, reload_offset=2, receive_count_multiplier=2,
                         start_cycle=5_000_000, end_cycle=6_300_000,
                         checkpoint_steps=2_000_000, host_ready_cycle=None,
                         online_host_bytes=None, online_host_start_cycle=None, pcm_sample_rate=None,
                         pcm_source=None):
    from .upms1200 import UPMS1200Image, UPMS1200Machine, UPMS1200Error
    from .upms1200_session import DEFAULT_SESSION_COMMAND, _checkpoint
    validate_column_options(wire, bit_cycles=bit_cycles, repeats=repeats, reload_offset=reload_offset,
                            receive_count_multiplier=receive_count_multiplier,
                            start_cycle=start_cycle, end_cycle=end_cycle, checkpoint_steps=checkpoint_steps,
                            host_ready_cycle=host_ready_cycle, online_host_bytes=online_host_bytes,
                            online_host_start_cycle=online_host_start_cycle)
    if pcm_sample_rate is not None:
        from .upms1200_pcm import PCM_RATES
        if type(pcm_sample_rate) is not int or pcm_sample_rate not in PCM_RATES:
            raise UPMS1200Error('column PCM sample rate must be 8000, 16000 or 48000')
        # pcm_source replaces the generated fixture with another sender's
        # audio (a 7000 ROM's own serializer) on the same reset-path bench.
        from .upms1200_pcm import column_pattern_pcm
        try:
            pcm, stimulus = (pcm_source or column_pattern_pcm)(wire, sample_rate=pcm_sample_rate,
                bit_cycles=bit_cycles, repeats=repeats, reload_offset=reload_offset,
                receive_count_multiplier=receive_count_multiplier,
                start_cycle=start_cycle, end_cycle=end_cycle)
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
    if UPMS1200Image(raw).revision not in ('3.7', '4.1'):
        raise UPMS1200Error("column probe requires an exact UPMS 3.7 or 4.1 image")
    if pcm_sample_rate is None:
        edges, stimulus = column_pattern_edges(wire, bit_cycles=bit_cycles, repeats=repeats,
            reload_offset=reload_offset, receive_count_multiplier=receive_count_multiplier,
            start_cycle=start_cycle, end_cycle=end_cycle)
    machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled',
                             receive_count_multiplier=receive_count_multiplier)
    machine.attach_receive_trace()
    host = machine.attach_host_serial()
    host.queue(DEFAULT_SESSION_COMMAND.encode('ascii') + b'\r', start_cycle=100000)
    if online_host_bytes is not None:
        host.queue(online_host_bytes, start_cycle=online_host_start_cycle)
    machine.attach_control_inputs({2: 8}).queue([dict(cpu_cycle=3800000, address=2, value=0)])
    pin_events = [dict(cpu_cycle=3000000, port='C', mask=32, value=0)]
    if host_ready_cycle is not None:
        pin_events.append(dict(cpu_cycle=host_ready_cycle, port='C', mask=4, value=0))
        pin_events.sort(key=lambda event: event['cpu_cycle'])
    machine.attach_call_pins().queue(pin_events)
    if pcm_sample_rate is None:
        machine.attach_rxc_edges(edges)
    else:
        machine.attach_pcm_rxc(pcm, sample_rate=pcm_sample_rate)
        machine.attach_column_pcm(start_cycle, end_cycle, sample_rate=pcm_sample_rate)
    checkpoints = []
    for deadline in (3600000, 4300000, end_cycle):
        row = _checkpoint(machine, deadline, checkpoint_steps)
        checkpoints.append({k: row[k] for k in ('requested_cpu_cycle', 'deadline_reached', 'cpu_cycles', 'stop_reason')})
        if not row['deadline_reached']:
            break
    final = machine.report()
    report = {"scope": "counter/phase receive candidate from reset; physical waveform and interoperability unverified",
            "stimulus": stimulus, "checkpoints": checkpoints,
            "pin_events": pin_events,
            "host_ready_scope": "explicit PC2-low fixture; board handshake pin identity unverified",
            "online_host_stimulus": {"enabled": online_host_bytes is not None,
                "bytes_hex": bytes(online_host_bytes).hex().upper() if online_host_bytes is not None else None,
                "start_cpu_cycle": online_host_start_cycle, "bit_cpu_cycles": 746,
                "scope": "scheduled host-pin input; firmware/flow-control acceptance is observed, not supplied"},
            "all_deadlines_reached": checkpoints[-1]['requested_cpu_cycle'] == end_cycle and checkpoints[-1]['deadline_reached'],
            "final_stop_reason": machine.stop_reason,
            "rxc_edge_stimulus": final['rxc_edge_stimulus'],
            "receive_trace": final['receive_trace'], "host_serial": final['host_serial'],
            "column_pcm": final['timing']['column_pcm'],
            "call_pin_stimulus": final['call_pin_experiment'],
            "receive_count_multiplier": receive_count_multiplier,
            "physical_waveform_or_packet_verified": False}
    return report, machine.clock.column_pcm.pcm() if machine.clock.column_pcm else None


def probe_column_pattern(raw, wire, **options):
    """Metadata-only column bench; the CLI never serializes raw PCM."""
    return _run_column_pattern(raw, wire, **options)[0]


def capture_column_pattern(raw, wire, **options):
    """Return the report and bounded actual column PCM for an independent receiver."""
    from .upms1200 import UPMS1200Error
    if options.get('pcm_sample_rate') is None:
        raise UPMS1200Error('column capture requires a PCM sample rate')
    return _run_column_pattern(raw, wire, **options)
