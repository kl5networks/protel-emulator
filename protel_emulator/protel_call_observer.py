"""Passive DD8822 call milestones shared by the terminal and ROM probes.

An executed routine entry establishes only that stage, never a completed call.
No extra bus reads, firmware state changes or phone/security bytes are used.
"""

from collections import Counter, deque


CALL_LABELS = {0x9A69: 'keypad manager request', 0x98BA: 'number announcement',
               0xC1BB: 'call setup', 0x85C1: 'originate selection',
               0x85D3: 'originate selection rejected',
               0x862B: 'originate delay', 0xD706: 'outgoing receive-tone wait',
               0x8677: 'outgoing receive-tone wait returned',
               0xABAC: 'carrier-gated handshake continued',
               0xAB6E: 'modem handshake', 0xAB0F: 'call-in builder',
               0xAA97: 'command dispatch', 0xBDB3: 'voice span returned'}
CALL_STAGES = {'selection': ('originate_selection_reached', 0x85C1),
               'dialing': ('dialing_routine_reached', 0xD706),
               'tone-return': ('dialing_routine_returned', 0x8677),
               'handshake': ('modem_handshake_reached', 0xAB6E),
               'carrier': ('carrier_gate_passed', 0xABAC),
               'call-in': ('call_in_builder_reached', 0xAB0F),
               'commands': ('command_dispatch_reached', 0xAA97)}


class DD8822CallObserver:
    def __init__(self):
        self.counts = Counter()
        self.events = deque(maxlen=32)
        self.voice_waits = 0
        self.tone_return = None
        self.tone_accepted = False
        self.tone_match_pending = False

    def observe_instruction(self, pc, instructions, cpu=None):
        if pc == 'BDAB':
            self.voice_waits += 1
        address = int(pc, 16)
        label = CALL_LABELS.get(address)
        if label is not None:
            self.counts[address] += 1
            self.events.append({'pc': pc, 'event': label, 'instructions': instructions})
        if address == 0xD706:
            self.tone_match_pending = False
        # The manager path selects the band comparison at $D68A. Only its
        # actual taken BCC $D6B3 proves a match; disabled profiles and other
        # successful routine returns must not masquerade as receive evidence.
        if (address == 0xD68D and self.counts[0xD706] and cpu is not None
                and cpu.pc == 0xD6B3 and not cpu.p & cpu.CARRY):
            self.tone_match_pending = True
        # $8677 is SEI after the real JSR $D706. It preserves the routine's
        # return flags/A. Record the branch decision, not just return entry.
        # Do not infer acceptance from a breakpoint or from a supplied tone.
        if address == 0x8677 and self.counts[0xD706] and cpu is not None:
            carry = bool(cpu.p & cpu.CARRY)
            # $D651 returns internal A=$80, then $D706 translates that to
            # A=$01 at $D73A before returning to the outgoing caller.
            matched = self.tone_match_pending and not carry and cpu.a == 0x01
            self.tone_return = {'instructions': instructions, 'carry_set': carry,
                                'selected_profile_matched': matched,
                                'result': ('selected receive profile matched' if matched else
                                           'other call-progress return')}
            self.tone_accepted |= matched
            self.tone_match_pending = False

    def snapshot(self):
        return {'status': 'observed firmware entries; physical call path unverified',
                'events': list(self.events),
                'counts': {'%04X' % pc: n for pc, n in sorted(self.counts.items())},
                'voice_wait_iterations': self.voice_waits,
                'keypad_manager_request': bool(self.counts[0x9A69]),
                **{flag: bool(self.counts[pc]) for flag, pc in CALL_STAGES.values()},
                'originate_selection_rejected': bool(self.counts[0x85D3]),
                'originate_delay_reached': bool(self.counts[0x862B]),
                'dialing_routine_returned': bool(self.counts[0x8677]),
                'call_progress_tone_accepted': self.tone_accepted,
                'call_progress_return': dict(self.tone_return) if self.tone_return else None,
                'behavior_changed': False, 'physical_wiring_verified': False,
                'full_firmware_call': False}
