"""Bounded turn-driven REL electrical peer for the exact private ROMs.

This supplies RXC edges and inferred host pin input. It observes executed
transmit-turn completion and PA6 flow permission, without changing CPU state,
firmware buffers, decoded bits or CTU configuration. No analog path is modeled.
"""

from collections import deque
from hashlib import sha256

from .protel_hw import REG_PORT_A
from .upms1200_tone import UPMSColumnTone

PEER_SCENARIOS = ('acknowledged', 'missed-ack', 'duplicate', 'corrupt-recovery', 'flow-stream',
                  'ack-poll', 'idle-timeout', 'timeout-recovery', 'peer-busy',
                  'receive-wrap', 'receive-full', 'host-wrap', 'plus-data')

MAX_PEER_FRAMES = 32
MAX_PEER_WIRE_BYTES = 1024
MAX_PEER_HOST_BYTES = 1024
MAX_PEER_CYCLES = 30_000_000


def peer_scenario_options(name):
    from .upms1200 import UPMS1200Error
    if name not in PEER_SCENARIOS:
        raise UPMS1200Error("unknown REL peer scenario")
    if name == 'ack-poll':
        return dict(end_cycle=7_000_000)
    if name == 'idle-timeout':
        return dict(end_cycle=10_000_000)
    if name in ('timeout-recovery', 'plus-data'):
        return dict(end_cycle=10_000_000, reply_delay_cycles=(3_000_000, 20_000))
    if name == 'receive-wrap':
        return dict(end_cycle=14_000_000)
    if name == 'receive-full':
        return dict(end_cycle=10_000_000)
    if name == 'host-wrap':
        return dict(end_cycle=20_000_000)
    return dict(end_cycle=8_000_000)


def peer_scenario(name):
    """Explicit wire scripts; control-bit expectations are tested, not injected."""
    from .upms1200 import UPMS1200Error
    from .upms1200_rel import encode_rel_frame
    if name not in PEER_SCENARIOS:
        raise UPMS1200Error("unknown REL peer scenario")
    if name == 'flow-stream':
        return ([encode_rel_frame(0x20 if n % 2 == 0 else 0x60, bytes([65 + n])) for n in range(8)],
                bytes(range(64)))
    first = encode_rel_frame(0x20, b'hello')
    if name in ('receive-wrap', 'receive-full'):
        count = 511 if name == 'receive-wrap' else 512
        payload = (bytes(range(256)) * 2)[:count]
        return [encode_rel_frame(0x20, payload), encode_rel_frame(0x60, b'after-wrap')], b''
    if name == 'host-wrap':
        return ([encode_rel_frame(0x20 if n % 2 == 0 else 0x60, bytes([65 + n])) for n in range(32)],
                bytes(range(256)) * 2 + bytes(range(64)))
    if name == 'peer-busy':
        return [encode_rel_frame(c, p) for c, p in ((0x28, b'hello'), (0x68, b'again'),
                (0x20, b'done'), (0x60, b'exit'))], b'world'
    if name == 'idle-timeout':
        return [first], b'world'
    if name == 'ack-poll':
        return [first, encode_rel_frame(0, b''), encode_rel_frame(0x60, b'done')], b'world'
    if name in ('acknowledged', 'timeout-recovery', 'plus-data'):
        return [first, encode_rel_frame(0x60, b'again'), encode_rel_frame(0x20, b'done')], b'+++' if name == 'plus-data' else b'world'
    if name == 'corrupt-recovery':
        corrupt = bytearray(first)
        corrupt[-5] ^= 1
        return [bytes(corrupt), first, encode_rel_frame(0x60, b'done')], b'world'
    second = first if name == 'duplicate' else encode_rel_frame(0x20, b'again')
    return [first, second, encode_rel_frame(0x60, b'done')], b'world'


def validate_peer_options(frames, *, host_bytes=b'', start_cycle=5_000_000,
                          end_cycle=8_000_000, guard_cycles=20_000,
                          bit_cycles=748, reload_offset=2, checkpoint_steps=2_000_000,
                          reply_delay_cycles=None):
    from .upms1200 import UPMS1200Error
    if (not isinstance(frames, (list, tuple)) or not 1 <= len(frames) <= MAX_PEER_FRAMES
            or any(not isinstance(w, (bytes, bytearray)) or not 1 <= len(w) <= MAX_PEER_WIRE_BYTES for w in frames)
            or not isinstance(host_bytes, (bytes, bytearray)) or len(host_bytes) > MAX_PEER_HOST_BYTES
            or type(start_cycle) is not int or type(end_cycle) is not int
            or not 4_300_000 <= start_cycle <= 9_800_000 or not start_cycle < end_cycle <= MAX_PEER_CYCLES or start_cycle % 400
            or type(guard_cycles) is not int or not 10_000 <= guard_cycles <= 100_000
            or reply_delay_cycles is not None and (
                not isinstance(reply_delay_cycles, (list, tuple)) or len(reply_delay_cycles) != len(frames) - 1
                or any(type(n) is not int or not 10_000 <= n <= 3_000_000 for n in reply_delay_cycles))
            or type(bit_cycles) is not int or not 128 <= bit_cycles <= 32768
            or type(reload_offset) is not int or reload_offset not in (1, 2)
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error("REL peer needs 1..32 frames of 1..1024 wire bytes, 0..1024 host bytes, a 400-aligned start in 4300000..9800000, end through 30000000, guard 10000..100000, bit cycles 128..32768, reload offset 1 or 2 and checkpoint budget 1..2000000; optional per-turn delays need one 10000..3000000 value per subsequent frame")


class UPMSRELPeer:
    def __init__(self, machine, frames, *, host_bytes=b'', start_cycle=5_000_000,
                 end_cycle=8_000_000, guard_cycles=20_000, bit_cycles=748, reload_offset=2,
                 reply_delay_cycles=None):
        from .upms1200 import UPMS1200Error
        validate_peer_options(frames, host_bytes=host_bytes, start_cycle=start_cycle,
                              end_cycle=end_cycle, guard_cycles=guard_cycles,
                              bit_cycles=bit_cycles, reload_offset=reload_offset,
                              reply_delay_cycles=reply_delay_cycles)
        if machine.cpu.processorCycles >= start_cycle:
            raise UPMS1200Error("REL peer must attach before its first frame")
        self.machine = machine
        self.frames = tuple(bytes(w) for w in frames)
        self.host_bytes = bytes(host_bytes)
        self.start_cycle = start_cycle
        self.end_cycle = end_cycle
        self.guard_cycles = guard_cycles
        self.reply_delay_cycles = tuple(reply_delay_cycles) if reply_delay_cycles is not None else (guard_cycles,) * (len(frames) - 1)
        self.bit_cycles = bit_cycles
        self.tone = UPMSColumnTone(reload_offset)
        self.level = machine.bus.ctu.rxc_level
        self.precondition_period = 200
        self.precondition_next = (machine.cpu.processorCycles // 200 + 1) * 200
        self.last_cycle = start_cycle
        self.reload = 30
        self.boundaries = deque()
        self.active_frame = None
        self.frame_history = []  # At most 32 explicitly supplied frames.
        self.scheduled_frames = 0
        self.completed_frames = 0
        self.delivered_edges = 0
        self.replies = deque(maxlen=32)
        self.reply_count = 0
        self.reply_payload_digest = sha256()
        self.reply_payload_bytes = 0
        self.awaiting_reply = False
        self.native_closes = deque(maxlen=32)
        self.native_close_count = 0
        self.appended_segments = []
        self.host_queued = 0
        self.host_input_history = deque(maxlen=128)
        self.closed = False
        self.failure = None
        self.rxc_stop_cycle = None
        self.rxc_stopped = False
        self.rxc_stop_applied = False
        self.rxc_resume_cycle = None
        self.rxc_resumed = False
        self.rxc_frozen_source_cycle = None
        self._schedule_frame(start_cycle)

    def stop_rxc_at(self, cpu_cycle):
        """Hold the external RXC level at an explicit deadline.

        The CPU, CTU clocks and native output keep running. Pending wire
        boundaries stay pending instead of being reported as delivered.
        A completed script may explicitly restart the external source once.
        """
        from .upms1200 import UPMS1200Error
        now = self.machine.cpu.processorCycles
        if (self.closed or self.failure or self.rxc_stop_cycle is not None
                or type(cpu_cycle) is not int or not max(now + 1, self.start_cycle) <= cpu_cycle < self.end_cycle):
            raise UPMS1200Error("RXC stop needs one future integer deadline at or after the peer start and before its final deadline")
        self.rxc_stop_cycle = cpu_cycle

    def resume_rxc_at(self, cpu_cycle):
        """Restart one stopped external source from its saved oscillator phase.

        Only a completed wire script can resume. No missed wire boundaries
        are replayed and no firmware state or CTU clock is restored.
        """
        from .upms1200 import UPMS1200Error
        now = self.machine.cpu.processorCycles
        if (self.closed or self.failure or not self.rxc_stopped or self.rxc_resume_cycle is not None
                or self.boundaries or self.active_frame is not None or self.awaiting_reply
                or self.completed_frames != len(self.frames) or type(cpu_cycle) is not int
                or not now < cpu_cycle < self.end_cycle):
            raise UPMS1200Error("RXC resume needs one stopped completed script and a future deadline before the peer end")
        self.rxc_resume_cycle = cpu_cycle

    def append_frames(self, frames, *, host_bytes=b'', start_cycle):
        """Continue a finished external script; never reset firmware or tone."""
        from .upms1200 import UPMS1200Error
        now = self.machine.cpu.processorCycles
        if (self.closed or self.failure or self.rxc_stop_cycle is not None and not self.rxc_resumed
                or self.boundaries or self.active_frame is not None
                or self.awaiting_reply or self.completed_frames != len(self.frames)
                or not isinstance(frames, (tuple, list)) or not frames
                or type(start_cycle) is not int or not now + 10000 <= start_cycle < self.end_cycle
                or not isinstance(host_bytes, (bytes, bytearray))):
            raise UPMS1200Error("append needs a completed peer script, new frames/host bytes and a future start at least 10000 cycles ahead before the deadline")
        combined = self.frames + tuple(frames)
        combined_host = self.host_bytes + bytes(host_bytes)
        delays = self.reply_delay_cycles + (self.guard_cycles,) * len(frames)
        validate_peer_options(combined, host_bytes=combined_host, start_cycle=self.start_cycle,
            end_cycle=self.end_cycle, guard_cycles=self.guard_cycles, bit_cycles=self.bit_cycles,
            reload_offset=self.tone.reload_offset, reply_delay_cycles=delays)
        first = len(self.frames)
        self.frames = tuple(bytes(w) for w in combined)
        self.host_bytes = combined_host
        self.reply_delay_cycles = delays
        self.appended_segments.append(dict(first_frame_index=first, start_cpu_cycle=start_cycle))
        self._schedule_frame(start_cycle)

    def _schedule_frame(self, start):
        from .upms1200 import UPMS1200Error
        if self.boundaries or self.active_frame is not None:
            raise UPMS1200Error("REL peer cannot overlap incoming frames")
        wire = self.frames[self.scheduled_frames]
        row = {"index": self.scheduled_frames, "wire_hex": wire.hex().upper(),
               "start_cpu_cycle": start, "end_cpu_cycle": start + len(wire) * 10 * self.bit_cycles,
               "started": False, "completed": False}
        self.frame_history.append(row)
        at = start
        for byte in wire:
            for bit in (0, *((byte >> n) & 1 for n in range(8)), 1):
                self.boundaries.append((at, 30 if bit else 56))
                at += self.bit_cycles
        self.boundaries.append((at, 30))
        self.scheduled_frames += 1

    def _next_crossing(self):
        if self.tone.ticks_remaining is None:
            self.tone.enable(self.reload)
        steps = 13 - self.tone.phase_step % 13
        ticks = self.tone.ticks_remaining + (steps - 1) * (self.reload + self.tone.reload_offset)
        return self.last_cycle + (ticks * 2 + 3) // 4

    @property
    def next_cycle(self):
        if self.closed:
            return None
        candidates = [self.end_cycle]
        if self.rxc_stopped:
            return min(self.end_cycle, self.rxc_resume_cycle) if self.rxc_resume_cycle is not None else self.end_cycle
        if self.rxc_stop_cycle is not None and not self.rxc_stop_applied:
            candidates.append(self.rxc_stop_cycle)
        if self.precondition_next is not None:
            candidates.append(self.precondition_next)
        else:
            candidates.append(self._next_crossing())
        if self.boundaries:
            candidates.append(self.boundaries[0][0])
        return min(candidates)

    def process(self, cycle):
        if cycle != self.next_cycle:
            return
        if cycle == self.rxc_stop_cycle and not self.rxc_stop_applied:
            self.rxc_stopped = True
            self.rxc_stop_applied = True
            self.rxc_frozen_source_cycle = self.last_cycle
            return
        if self.rxc_stopped:
            if cycle == self.rxc_resume_cycle:
                self.rxc_stopped = False
                self.rxc_resumed = True
                self.last_cycle = cycle
                return
            if cycle == self.end_cycle:
                self.closed = True
            return
        if self.precondition_next is not None:
            if cycle == self.precondition_next:
                self._edge()
                self.precondition_next = cycle + self.precondition_period if cycle < self.start_cycle else None
        else:
            before = self.tone.zero_crossings
            self.tone.advance(self.last_cycle, cycle - self.last_cycle, 4, self.reload)
            self.last_cycle = cycle
            if self.tone.zero_crossings > before:
                self._edge()
        if self.boundaries and self.boundaries[0][0] == cycle:
            if self.active_frame is None:
                self.active_frame = self.frame_history[-1]
                self.active_frame['started'] = True
            _, self.reload = self.boundaries.popleft()
            if not self.boundaries:
                self.active_frame['completed'] = True
                self.completed_frames += 1
                self.awaiting_reply = True
                self.active_frame = None
        if cycle == self.end_cycle:
            self.closed = True

    def _edge(self):
        self.level ^= 1
        self.machine.clock.feed_rxc(self.level, source='turn-driven-column-peer')
        self.delivered_edges += 1

    def instruction(self, pc):
        now = self.machine.cpu.processorCycles
        if self.closed or self.failure or now < self.start_cycle:
            return
        if pc == 0xE7BE:
            self.native_closes.append(dict(cpu_cycle=now, firmware_site='E7BE'))
            self.native_close_count += 1
            self.awaiting_reply = False
        if pc == 0xE7AF:
            # The passive observer ran first and captured bytes loaded by the
            # actual serializer. Do not infer success from requested buffers.
            reply = dict(self.machine.bus.receive_trace.transmit_frames[-1])
            self.replies.append(reply)
            self.reply_count += 1
            if not reply['crc_valid']:
                self.failure = 'native reply is incomplete or fails independent CRC validation'
                return
            payload = bytes.fromhex(reply['payload_hex'])
            self.reply_payload_digest.update(payload)
            self.reply_payload_bytes += len(payload)
            if self.active_frame is not None:
                self.failure = 'native reply overlaps an active peer frame'
                return
            if self.awaiting_reply:
                self.awaiting_reply = False
                if self.scheduled_frames < len(self.frames):
                    self._schedule_frame(now + self.reply_delay_cycles[self.scheduled_frames - 1])
        host = self.machine.bus.host_serial
        ctu = self.machine.bus.ctu
        if (self.host_queued < len(self.host_bytes) and not host.rx_events
                and now >= host.rx_available_cycle
                and ctu.communication_mode == 'single-tone-column'
                and not ctu._pins(REG_PORT_A) & 0x40):
            start = now + host.bit_cycles
            if start + 12 * host.bit_cycles <= self.end_cycle:
                value = self.host_bytes[self.host_queued]
                host.queue(bytes([value]), start_cycle=start)
                self.host_input_history.append({"value": value, "queued_cpu_cycle": now,
                                               "start_cpu_cycle": start, "pa6_low": True,
                                               "communication_mode": ctu.communication_mode})
                self.host_queued += 1

    def report(self):
        return {"enabled": True, "source": "bounded turn-driven ideal column polarity; no analog line",
                "start_cpu_cycle": self.start_cycle, "end_cpu_cycle": self.end_cycle,
                "guard_cpu_cycles": self.guard_cycles, "bit_cpu_cycles": self.bit_cycles,
                "reply_delay_cpu_cycles": list(self.reply_delay_cycles),
                "receive_count_multiplier": self.machine.clock.receive_count_multiplier,
                "precondition_half_period_cpu_cycles": self.precondition_period,
                "delivered_edges": self.delivered_edges, "next_cpu_cycle": self.next_cycle,
                "pending_bit_boundaries": len(self.boundaries), "closed_at_deadline": self.closed,
                "rxc_stop_cpu_cycle": self.rxc_stop_cycle, "rxc_stopped": self.rxc_stopped,
                "rxc_stop_applied": self.rxc_stop_applied,
                "rxc_resume_cpu_cycle": self.rxc_resume_cycle, "rxc_resumed": self.rxc_resumed,
                "rxc_frozen_source_cpu_cycle": self.rxc_frozen_source_cycle,
                "requested_frames": len(self.frames), "scheduled_frames": self.scheduled_frames,
                "completed_frames": self.completed_frames, "peer_frames": list(self.frame_history),
                "awaiting_native_reply": self.awaiting_reply,
                "native_close_count": self.native_close_count,
                "recent_native_closes": list(self.native_closes),
                "native_closes_outside_history": self.native_close_count - len(self.native_closes),
                "appended_segments": list(self.appended_segments),
                "script_exchange_complete": self.completed_frames == len(self.frames) and not self.awaiting_reply and not self.failure,
                "native_reply_count": self.reply_count, "recent_native_replies": list(self.replies),
                "native_replies_outside_history": self.reply_count - len(self.replies), "failure": self.failure,
                "native_payload_bytes": self.reply_payload_bytes,
                "native_payload_sha256": self.reply_payload_digest.hexdigest(),
                "host_bytes_hex": self.host_bytes.hex().upper(), "host_bytes_queued": self.host_queued,
                "host_bytes_not_queued": len(self.host_bytes) - self.host_queued,
                "host_input_history": list(self.host_input_history),
                "host_input_history_outside_history": self.host_queued - len(self.host_input_history),
                "host_flow_scope": "PA6-low with column mode inferred from firmware; physical handshake identity unverified",
                "final_tone": self.tone.snapshot(4, self.reload)}


def _prepare_peer_machine(raw, frames, options, *, host_output_ready=True):
    from .upms1200 import UPMS1200Image, UPMS1200Machine, UPMS1200Error
    from .upms1200_session import DEFAULT_SESSION_COMMAND
    if type(host_output_ready) is not bool:
        raise UPMS1200Error("host output readiness must be a boolean electrical fixture choice")
    if UPMS1200Image(raw).revision not in ('3.7', '4.1'):
        raise UPMS1200Error("REL peer requires an exact UPMS 3.7 or 4.1 image")
    machine = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled', receive_count_multiplier=2)
    machine.attach_receive_trace()
    host = machine.attach_host_serial()
    host.queue(DEFAULT_SESSION_COMMAND.encode('ascii') + b'\r', start_cycle=100000)
    ready = options.get('start_cycle', 5_000_000) + 200000
    host.capture_tx(start_cycle=ready)
    machine.attach_control_inputs({2: 8}).queue([dict(cpu_cycle=3800000, address=2, value=0)])
    events = [dict(cpu_cycle=3000000, port='C', mask=32, value=0)]
    if host_output_ready:
        events.append(dict(cpu_cycle=ready, port='C', mask=4, value=0))
    machine.attach_call_pins().queue(events)
    machine.attach_rel_peer(frames, **options)
    return machine


def probe_rel_peer(raw, frames, *, host_bytes=b'', start_cycle=5_000_000,
                   end_cycle=8_000_000, guard_cycles=20_000, bit_cycles=748,
                   reload_offset=2, checkpoint_steps=2_000_000, reply_delay_cycles=None):
    from .upms1200_session import _checkpoint
    options = dict(host_bytes=host_bytes, start_cycle=start_cycle, end_cycle=end_cycle,
                   guard_cycles=guard_cycles, bit_cycles=bit_cycles, reload_offset=reload_offset,
                   reply_delay_cycles=reply_delay_cycles)
    validate_peer_options(frames, **options, checkpoint_steps=checkpoint_steps)
    machine = _prepare_peer_machine(raw, frames, options)
    checkpoints = []
    deadlines = (3600000, 4300000, *range(8_000_000, end_cycle, 4_000_000), end_cycle)
    for deadline in deadlines:
        row = _checkpoint(machine, deadline, checkpoint_steps)
        checkpoints.append({k: row[k] for k in ('requested_cpu_cycle', 'deadline_reached', 'cpu_cycles', 'stop_reason')})
        if not row['deadline_reached']:
            break
    final = machine.report()
    return {"scope": "reset-path scripted electrical peer; physical waveform, board pins and interoperability unverified",
            "all_deadlines_reached": checkpoints[-1]['deadline_reached'] and checkpoints[-1]['requested_cpu_cycle'] == end_cycle,
            "checkpoints": checkpoints, "final_stop_reason": machine.stop_reason,
            "final_communication_mode": final['ctu']['communication_mode'],
            "peer": final['rxc_edge_stimulus'], "receive_trace": final['receive_trace'],
            "host_serial": final['host_serial'],
            "call_pin_stimulus": final['call_pin_experiment'],
            "control_input_stimulus": final['control_input_experiment'],
            "physical_waveform_or_packet_verified": False}
