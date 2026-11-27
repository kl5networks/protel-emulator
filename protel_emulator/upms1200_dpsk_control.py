"""Paired actual-ROM DPSK-request experiments with anonymous status inputs.

Candidate interpretations use SSI 73K212/K212L register definitions. They
are passive labels, not verified UPMS hardware or dynamically modeled chip
state. CONNECT labels alone cannot establish a carrier or a data transfer.
"""

from .upms1200 import UPMS1200Error, UPMS1200Machine
from .upms1200_session import _checkpoint

COMMAND = 'AT&D0S7=1B1A'


def interpret_k212_write(address, value):
    """Return an explicitly selected K212-family interpretation, never state."""
    if (type(address) is not int or not 0 <= address <= 7
            or type(value) is not int or not 0 <= value <= 255):
        raise ValueError('candidate control write needs address 0..7 and byte value')
    out = {'candidate_family': 'SSI 73K212/K212L', 'chip_identity_verified': False,
           'address': address, 'value': value}
    if address == 0:
        mode = (value >> 2) & 15
        names = {0: 'power-down', 1: 'DPSK internal-sync', 2: 'DPSK external-sync',
                 3: 'DPSK slave-sync', 4: 'DPSK async-8-char-bits',
                 5: 'DPSK async-9-char-bits', 6: 'DPSK async-10-char-bits',
                 7: 'DPSK async-11-char-bits', 12: 'Bell 103 FSK'}
        out.update(register='CR0', mode=mode, mode_name=names.get(mode, 'unassigned'),
                   transmit_enabled=bool(value & 2),
                   direction='originate' if value & 1 else 'answer',
                   reserved_bits_set=bool(value & 0xC0))
        if 1 <= mode <= 7:
            out.update(candidate_bit_rate=1200, candidate_symbol_rate=600,
                       candidate_tx_carrier_hz=1200 if value & 1 else 2400)
        if mode in (6, 7):
            out['candidate_character_format'] = '8N1' if mode == 6 else '8+parity+1-stop or 8N2'
    elif address == 1:
        out.update(register='CR1', test_mode=('normal', 'analog-loop', 'remote-digital-loop',
                   'local-digital-loop')[value & 3], reset=bool(value & 4),
                   clock_output='16x-bit-rate' if value & 8 else 'crystal',
                   scrambler_bypass=bool(value & 16), detect_interrupt=bool(value & 32),
                   transmit_pattern=('TXD', 'alternating', 'mark', 'space')[value >> 6])
    elif address == 3:
        out.update(register='TR', dtmf_code=value & 15, dtmf_enabled=bool(value & 16),
                   answer_tone_enabled=bool(value & 32), rxd_output_disabled=bool(value & 128),
                   reserved_bit_set=bool(value & 64))
    else:
        out['register'] = 'unassigned-for-this-write-profile'
    return out


def validate_dpsk_control_options(transition_cycle=2350000, end_cycle=3600000,
                                  checkpoint_steps=2000000):
    if (type(transition_cycle) is not int or not 2300000 <= transition_cycle <= 2500000
            or type(end_cycle) is not int or not 3500000 <= end_cycle <= 4000000
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2000000):
        raise UPMS1200Error('DPSK request bench needs transition 2300000..2500000, end 3500000..4000000 and 1..2000000 steps')


def probe_dpsk_control(raw, *, transition_cycle=2350000, end_cycle=3600000,
                       checkpoint_steps=2000000):
    """Three continuing reset cases: unchanged, timely, and late status bit 5.

    Every case starts at address-2 value 08. Timely/late cases change it to
    28. No PCM, decoded data, CPU PC, buffer, chip model or call result is
    supplied. &D0 removes the existing host-pin abort from this experiment.
    """
    validate_dpsk_control_options(transition_cycle, end_cycle, checkpoint_steps)
    cases = []
    for name, at in (('unchanged-08', None), ('timely-08-to-28', transition_cycle),
                     ('late-08-to-28', 2650000)):
        machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        host = machine.attach_host_serial()
        host.queue(COMMAND.encode('ascii') + b'\r', start_cycle=100000)
        inputs = machine.attach_control_inputs({2: 8})
        if at is not None:
            inputs.queue([{'cpu_cycle': at, 'address': 2, 'value': 40}])
        checkpoint = _checkpoint(machine, end_cycle, checkpoint_steps)
        bus = checkpoint['control_bus']
        interpreted = [{**event, 'candidate_interpretation': interpret_k212_write(
                        event['address'], event['value'])} for event in bus['recent_writes']]
        cr0 = [event['value'] for event in bus['recent_writes'] if event['address'] == 0]
        complete = checkpoint['deadline_reached'] and bus['writes_outside_history'] == 0
        cases.append({'case': name, 'status_change_cycle': at, 'checkpoint': checkpoint,
                      'candidate_writes': interpreted,
                      'complete_write_history': complete,
                      'dpsk_request_retained': complete and bool(cr0) and cr0[-1] == 0x1A,
                      'returned_to_fsk_after_dpsk_request': complete and 0x1A in cr0
                          and cr0.index(0x1A) < len(cr0) - 1 and cr0[-1] == 0x32,
                      'serial_text': host.report()['recent_valid_tx_text']})
    return {'scope': 'actual-ROM control sequence under anonymous status fixture; no audio or DPSK transfer',
            'command': COMMAND, 'initial_address_2': 8, 'changed_address_2': 40,
            'timely_transition_cycle': transition_cycle, 'late_transition_cycle': 2650000,
            'end_cycle': end_cycle, 'cases': cases,
            'chip_identity_verified': False, 'physical_wiring_verified': False,
            'audio_carrier_verified': False, 'dpsk_payload_verified': False}
