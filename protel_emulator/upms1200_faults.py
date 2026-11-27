"""Bounded native REL fault experiments using only external pin/edge input."""

FAULT_SCENARIOS = ('host-stall', 'rxc-loss', 'rxc-active-control', 'rxc-transient', 'rxc-reconnect')


def validate_fault_options(scenario, *, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error
    if (scenario not in FAULT_SCENARIOS or type(checkpoint_steps) is not int
            or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error('fault bench needs a known scenario and 1..2000000 checkpoint steps')


def probe_rel_fault(raw, scenario, *, checkpoint_steps=2_000_000):
    from .upms1200_rel import encode_rel_frame
    from .upms1200_rel_peer import _prepare_peer_machine, validate_peer_options
    from .upms1200_session import _checkpoint
    validate_fault_options(scenario, checkpoint_steps=checkpoint_steps)
    end = 14_000_000 if scenario == 'rxc-transient' else 28_000_000 if scenario == 'rxc-reconnect' else 20_000_000
    if scenario == 'host-stall':
        payload = bytes(range(256)) + bytes(range(144))
        frames = [encode_rel_frame(0x20, payload), encode_rel_frame(0x60, bytes(range(200))),
                  encode_rel_frame(0x00), encode_rel_frame(0x60, b'after-stall')]
        options = dict(end_cycle=end, reply_delay_cycles=(20_000, 3_000_000, 3_000_000))
    else:
        frames = [encode_rel_frame(0x20, b'hello')]
        options = dict(end_cycle=end, host_bytes=b'world')
    validate_peer_options(frames, **options, checkpoint_steps=checkpoint_steps)
    machine = _prepare_peer_machine(raw, frames, options, host_output_ready=scenario != 'host-stall')
    if scenario in ('rxc-loss', 'rxc-transient', 'rxc-reconnect'):
        machine.rel_peer.stop_rxc_at(6_000_000)
    checkpoints = []
    error = None

    def checkpoint(label, at):
        nonlocal error
        r = _checkpoint(machine, at, checkpoint_steps)
        row = {k: r[k] for k in ('requested_cpu_cycle', 'deadline_reached', 'cpu_cycles', 'stop_reason')}
        row.update(label=label, communication_mode=r['ctu']['communication_mode'],
                   host_tx_captures=r['host_serial']['tx_captures'],
                   host_text=r['host_serial']['recent_valid_tx_text'],
                   native_session_clears=r['receive_trace']['counts'].get('firmware-rel-session-cleared', 0),
                   native_host_output_blocks=r['receive_trace']['counts'].get('firmware-host-output-blocked', 0),
                   delivered_rxc_edges=r['rxc_edge_stimulus']['delivered_edges'],
                   receive_frames=r['receive_trace']['recent_receive_frames'],
                   native_reply_controls=[f['control'] for f in r['rxc_edge_stimulus']['recent_native_replies']])
        checkpoints.append(row)
        if not r['deadline_reached']:
            error = 'checkpoint-unfinished'
        return r['deadline_reached']

    initial = [('answer-wait', 3_600_000), ('initial-rel', 4_300_000)]
    if scenario == 'host-stall':
        initial.extend([('first-packet-pending', 8_000_000), ('host-stalled', 10_500_000)])
    elif scenario == 'rxc-transient':
        initial.append(('input-stop-boundary', 6_000_000))
    else:
        initial.extend([('input-stop-boundary', 6_000_000), ('timeout-wait', 8_000_000),
                        ('timeout-wait', 12_000_000), ('timeout-wait', 16_000_000), ('loss-or-control', 18_000_000)])
    for label, at in initial:
        if not checkpoint(label, at):
            break
    if error is None and scenario == 'host-stall':
        machine.bus.call_pins.queue([dict(cpu_cycle=11_100_000, port='C', mask=4, value=0)])
        for label, at in (('draining', 14_000_000), ('fresh-data', 18_000_000), ('final', 20_000_000)):
            if not checkpoint(label, at):
                break
    elif error is None and scenario == 'rxc-transient':
        machine.rel_peer.resume_rxc_at(9_000_000)
        if checkpoint('input-restored', 9_200_000):
            machine.rel_peer.append_frames([encode_rel_frame(0x60, b'after-drop'),
                                           encode_rel_frame(0x20, b'done')],
                                          host_bytes=b'fresh', start_cycle=10_000_000)
            for label, at in (('fresh-data', 11_000_000), ('final', end)):
                if not checkpoint(label, at):
                    break
    elif error is None and scenario == 'rxc-reconnect':
        if machine.rel_peer.native_close_count != 1 or machine.bus.ctu.communication_mode != 'idle':
            error = 'native-input-loss-close-not-observed'
        else:
            machine.rel_peer.resume_rxc_at(18_010_000)
            machine.bus.control_inputs.queue([dict(cpu_cycle=18_010_000, address=2, value=8),
                                              dict(cpu_cycle=21_800_000, address=2, value=0)])
            machine.bus.call_pins.queue([dict(cpu_cycle=18_010_000, port='C', mask=32, value=32),
                                        dict(cpu_cycle=21_000_000, port='C', mask=32, value=0)])
            machine.bus.host_serial.queue(b'ATA\r', start_cycle=18_100_000)
            for at in (19_000_000, 20_000_000, 21_000_000, 22_000_000, 23_000_000):
                if not checkpoint('re-answer-wait', at):
                    break
        if error is None and (machine.bus.receive_trace.counts['firmware-rel-session-started'] != 2
                or machine.bus.ctu.communication_mode != 'pulse-width-timer'):
            error = 'second-native-rel-setup-not-observed'
        if error is None:
            machine.rel_peer.append_frames([encode_rel_frame(0x20, b'second'), encode_rel_frame(0x60, b'finish'),
                                           encode_rel_frame(0x10), encode_rel_frame(0x50)],
                                          host_bytes=b'fresh', start_cycle=24_000_000)
            checkpoint('second-native-close', 26_000_000)
        if error is None and machine.rel_peer.native_close_count != 2:
            error = 'second-native-close-not-observed'
        if error is None:
            machine.bus.host_serial.queue(b'AT\r', start_cycle=26_100_000)
            checkpoint('command-query-after-reconnect', end)
    elif error is None:
        if scenario == 'rxc-loss':
            if machine.rel_peer.native_close_count != 1 or machine.bus.ctu.communication_mode != 'idle':
                error = 'native-input-loss-close-not-observed'
            else:
                machine.bus.host_serial.queue(b'AT\r', start_cycle=18_100_000)
        if error is None:
            checkpoint('command-query-after-loss' if scenario == 'rxc-loss' else 'active-control', end)
    final = machine.report()
    return {'scope': 'native REL electrical fault fixture; physical handshake and line behavior unverified',
            'scenario': scenario, 'same_machine_without_reset': True,
            'all_deadlines_reached': error is None and checkpoints[-1]['requested_cpu_cycle'] == end,
            'fault_error': error, 'checkpoints': checkpoints, 'final_stop_reason': machine.stop_reason,
            'final_communication_mode': final['ctu']['communication_mode'],
            'peer': final['rxc_edge_stimulus'], 'receive_trace': final['receive_trace'],
            'host_serial': final['host_serial'], 'call_pin_stimulus': final['call_pin_experiment'],
            'control_input_stimulus': final['control_input_experiment'],
            'physical_waveform_or_packet_verified': False}
