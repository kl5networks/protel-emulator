"""Native REL host-policy fixtures with explicit electrical input timing.

Commands, pin levels and ideal RXC crossings are external stimuli. Firmware
state, call results and physical DTR wiring are never supplied by the bench.
"""

HOST_CONTROL_SCENARIOS = ('connection', 'late-input', 'pc5-held', 'pc5-close', 'pc5-close-ungated')


def validate_host_control_options(scenario, *, policy=2, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error
    if (scenario not in HOST_CONTROL_SCENARIOS or type(policy) is not int or policy not in (0, 1, 2)
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error('host-control bench needs a known scenario, integer policy 0..2 and 1..2000000 checkpoint steps')


def probe_rel_host_control(raw, scenario, *, policy=2, checkpoint_steps=2_000_000):
    from .upms1200 import UPMS1200Error, UPMS1200Image, UPMS1200Machine
    from .upms1200_rel import encode_rel_frame
    from .upms1200_session import _checkpoint
    validate_host_control_options(scenario, policy=policy, checkpoint_steps=checkpoint_steps)
    if UPMS1200Image(raw).revision not in ('3.7', '4.1'):
        raise UPMS1200Error('host-control bench requires an exact UPMS 3.7 or 4.1 image')
    machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
    machine.attach_receive_trace()
    host = machine.attach_host_serial()
    command = ('AT&D%dS7=1A\r' % policy).encode('ascii')
    host.queue(command, start_cycle=100_000)
    host.capture_tx(start_cycle=5_200_000)
    close_experiment = scenario in ('pc5-held', 'pc5-close', 'pc5-close-ungated')
    end = 12_000_000 if close_experiment else 8_000_000
    if close_experiment:
        host.capture_tx_edges(start_cycle=8_800_000, end_cycle=9_200_000)
    machine.attach_control_inputs({2: 8}).queue([dict(cpu_cycle=3_800_000, address=2, value=0)])
    input_cycle = 3_000_000 if scenario == 'late-input' else 50_000
    events = [dict(cpu_cycle=input_cycle, port='C', mask=32, value=0),
              dict(cpu_cycle=5_200_000, port='C', mask=4, value=0)]
    if close_experiment and scenario != 'pc5-held':
        events.append(dict(cpu_cycle=6_000_000, port='C', mask=32, value=32))
    if scenario in ('pc5-held', 'pc5-close'):
        events.append(dict(cpu_cycle=8_000_000, port='C', mask=4, value=4))
    machine.attach_call_pins().queue(events)
    frames = [encode_rel_frame(0x20, b'hello'), encode_rel_frame(0x60, b'again'), encode_rel_frame(0x20, b'done')]
    machine.attach_rel_peer(frames, host_bytes=b'world', end_cycle=end,
                            reply_delay_cycles=(1_200_000, 20_000) if close_experiment else None)
    checkpoints = []
    control_error = None

    def checkpoint(at):
        r = _checkpoint(machine, at, checkpoint_steps)
        checkpoints.append({k: r[k] for k in ('requested_cpu_cycle', 'deadline_reached', 'cpu_cycles', 'stop_reason')})
        return r['deadline_reached']

    for at in (3_600_000, 4_300_000, 6_000_000, 8_000_000):
        if not checkpoint(at):
            break
    if close_experiment and checkpoints[-1]['deadline_reached']:
        if checkpoint(10_000_000):
            if scenario != 'pc5-held':
                if machine.rel_peer.native_close_count != 1 or machine.bus.ctu.communication_mode != 'idle':
                    control_error = 'native-close-not-observed'
                else:
                    host.queue(b'AT\r', start_cycle=10_100_000)
            if control_error is None:
                checkpoint(end)
    final = machine.report()
    return {'scope': 'native REL host-policy electrical fixture; physical DTR wiring unverified',
            'scenario': scenario, 'policy': policy, 'command_hex': command.hex().upper(),
            'pc5_low_cpu_cycle': input_cycle, 'same_machine_without_reset': True,
            'control_error': control_error,
            'all_deadlines_reached': control_error is None and checkpoints[-1]['deadline_reached'] and checkpoints[-1]['requested_cpu_cycle'] == end,
            'checkpoints': checkpoints, 'final_stop_reason': machine.stop_reason,
            'final_communication_mode': final['ctu']['communication_mode'],
            'peer': final['rxc_edge_stimulus'], 'receive_trace': final['receive_trace'],
            'host_serial': final['host_serial'], 'port_observations': final['port_observations'],
            'call_pin_stimulus': final['call_pin_experiment'],
            'control_input_stimulus': final['control_input_experiment'],
            'physical_waveform_or_packet_verified': False}
