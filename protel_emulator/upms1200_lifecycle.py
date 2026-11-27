"""Native REL close/re-answer fixtures in one continuing machine.

Only host pins, explicit external status values and PC5 events are supplied.
The ROM clears/reinitializes its own session state. No reset, RAM mutation,
saved-state restore, parser reply or decoded receive data is injected.
"""


def validate_lifecycle_options(*, reconnect=False, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error
    if type(reconnect) is not bool or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000:
        raise UPMS1200Error('lifecycle needs a boolean reconnect choice and 1..2000000 checkpoint steps')


def probe_rel_lifecycle(raw, *, reconnect=False, checkpoint_steps=2_000_000):
    from .upms1200_rel import encode_rel_frame
    from .upms1200_rel_peer import _prepare_peer_machine, validate_peer_options
    from .upms1200_session import _checkpoint
    validate_lifecycle_options(reconnect=reconnect, checkpoint_steps=checkpoint_steps)
    end = 15_000_000 if reconnect else 7_000_000
    frames = [encode_rel_frame(0x20, b'hello'), encode_rel_frame(0x50), encode_rel_frame(0x10)]
    options = dict(host_bytes=b'world', end_cycle=end)
    validate_peer_options(frames, **options, checkpoint_steps=checkpoint_steps)
    machine = _prepare_peer_machine(raw, frames, options)
    host = machine.bus.host_serial
    peer = machine.rel_peer
    checkpoints = []
    error = None

    def checkpoint(label, at):
        nonlocal error
        r = _checkpoint(machine, at, checkpoint_steps)
        counts = r['receive_trace']['counts']
        checkpoints.append({k: r[k] for k in ('requested_cpu_cycle', 'deadline_reached', 'cpu_cycles', 'stop_reason')})
        checkpoints[-1].update(label=label, communication_mode=r['ctu']['communication_mode'],
            native_session_starts=counts.get('firmware-rel-session-started', 0),
            native_session_clears=counts.get('firmware-rel-session-cleared', 0),
            host_text=r['host_serial']['recent_valid_tx_text'])
        if not r['deadline_reached']:
            error = 'checkpoint-unfinished'
        return r['deadline_reached']

    for label, at in (('answer-wait', 3600000), ('initial-rel', 4300000), ('first-close', 6000000)):
        if not checkpoint(label, at):
            break
    if error is None and (peer.native_close_count != 1 or not peer.report()['script_exchange_complete']):
        error = 'first-native-close-not-observed'
    if reconnect and error is None:
        machine.bus.control_inputs.queue([dict(cpu_cycle=6010000, address=2, value=8),
                                          dict(cpu_cycle=9800000, address=2, value=0)])
        machine.bus.call_pins.queue([dict(cpu_cycle=6010000, port='C', mask=32, value=32),
                                    dict(cpu_cycle=9000000, port='C', mask=32, value=0)])
        host.queue(b'ATA\r', start_cycle=6100000)
        for at in (7000000, 8000000, 9000000, 10000000, 11000000):
            if not checkpoint('re-answer-wait', at):
                break
        if error is None and (machine.bus.receive_trace.counts['firmware-rel-session-started'] != 2
                or machine.bus.ctu.communication_mode != 'pulse-width-timer'):
            error = 'second-native-rel-setup-not-observed'
        if error is None:
            host.capture_tx(start_cycle=12000000)
            peer.append_frames([encode_rel_frame(0x20, b'second'), encode_rel_frame(0x60, b'finish'),
                                encode_rel_frame(0x10), encode_rel_frame(0x50)],
                               host_bytes=b'fresh', start_cycle=12000000)
            checkpoint('second-close', 14000000)
        if error is None and (peer.native_close_count != 2 or not peer.report()['script_exchange_complete']):
            error = 'second-native-close-not-observed'
        if error is None:
            host.capture_tx(start_cycle=14100000)
            host.queue(b'AT\r', start_cycle=14100000)
            checkpoint('command-query-after-close', end)
    elif error is None:
        checkpoint('closed-idle', end)
    final = machine.report()
    return {"scope": "native REL close/re-answer electrical fixture; physical call signaling and interoperability unverified",
            "reconnect": reconnect, "same_machine_without_reset": True,
            "all_deadlines_reached": error is None and checkpoints[-1]['requested_cpu_cycle'] == end,
            "lifecycle_error": error, "checkpoints": checkpoints,
            "final_stop_reason": machine.stop_reason, "final_communication_mode": final['ctu']['communication_mode'],
            "peer": final['rxc_edge_stimulus'], "receive_trace": final['receive_trace'],
            "host_serial": final['host_serial'], "call_pin_stimulus": final['call_pin_experiment'],
            "control_input_stimulus": final['control_input_experiment'],
            "physical_waveform_or_packet_verified": False}
