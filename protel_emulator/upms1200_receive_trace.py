"""Opt-in bounded electrical/decoder observations for exact UPMS images.

Only captured CTU values, firmware-computed intervals, decoded return values
and execution metadata are exposed. No generic RAM inspection or stimulus
repair occurs. A clear-carry return is not independent payload acceptance.
"""

from collections import Counter, deque
from hashlib import sha256

from .protel_hw import REG_ROW_RX_LO, REG_ROW_RX_HI, REG_COLUMN_TX
from .upms1200_rel import MAX_REL_WIRE


class UPMSReceiveTrace:
    def __init__(self, machine):
        self.machine = machine
        self.sites_enabled = machine.image.revision in ("3.7", "4.1")
        self.events = deque(maxlen=128)
        self.counts = Counter()
        self.intervals = Counter()
        self.returns = Counter()
        self.last_interval_cycle = None
        self.active_decoder_sp = None
        self.decoder_start_cycle = None
        self.shift_carries = deque(maxlen=16)
        self.shift_count = 0
        self.decoder_returns = deque(maxlen=64)
        self.return_history_omitted = 0
        self.accepted_bytes = deque(maxlen=128)
        self.accepted_byte_counts = Counter()
        self.transmit_cells = Counter()
        self.transmit_history = deque(maxlen=128)
        self.last_transmit_cycle = None
        self.receive_frames = deque(maxlen=32)
        self.receive_frame_count = 0
        self.current_receive_frame = None
        self.pending_ack_advance = False
        # A whole wire frame must fit, or a correct long reply reads as a
        # truncated one and the peer reports a CRC failure that never happened.
        self.transmit_bytes = deque(maxlen=MAX_REL_WIRE)
        self.transmit_byte_count = 0
        self.transmit_frames = deque(maxlen=32)
        self.pending_receive_wrap = False
        self.host_data_digest = sha256()
        self.host_data_bytes = 0

    def event(self, kind, **fields):
        self.counts[kind] += 1
        self.events.append({"kind": kind, "cpu_cycle": self.machine.bus.cpu_cycle,
                            "pc": "%04X" % self.machine.bus.pc if self.machine.bus.pc is not None else None,
                            **fields})

    def io_read(self, address, value):
        ctu = self.machine.bus.ctu
        if address in (REG_ROW_RX_LO, REG_ROW_RX_HI) and ctu.pulse_width_receive_active:
            self.event("capture-read", address="%04X" % address, value=value,
                       capture=ctu.row_capture if ctu.row_capture_valid else None)

    def ram_write(self, address, value):
        # Exact-ROM receive ISR stores its computed interval at E1B5. The
        # ring location is observed only at this executed store, never dumped.
        if self.sites_enabled and self.machine.bus.pc == 0xE1B5 and 0x7F80 <= address < 0x7FC0:
            cycle = self.machine.bus.cpu_cycle
            elapsed = None if self.last_interval_cycle is None else cycle - self.last_interval_cycle
            self.last_interval_cycle = cycle
            self.intervals[value] += 1
            self.event("firmware-interval", value=value, elapsed_cpu_cycles=elapsed)
        elif self.sites_enabled and self.machine.bus.pc == 0xE1EA and 0x7B00 <= address < 0x7D00:
            self.host_data_digest.update(bytes([value]))
            self.host_data_bytes += 1
            self.event('firmware-host-data-store', value=value, address='%04X' % address)

    def io_write(self, address, value):
        if self.sites_enabled and address == REG_COLUMN_TX and self.machine.bus.pc == 0xE239:
            cycle = self.machine.bus.cpu_cycle
            elapsed = None if self.last_transmit_cycle is None else cycle - self.last_transmit_cycle
            self.last_transmit_cycle = cycle
            ctu = self.machine.bus.ctu
            self.transmit_cells[value, ctu.timer_reload] += 1
            self.transmit_history.append({"cpu_cycle": cycle, "column_reload": value,
                                          "timer_reload": ctu.timer_reload,
                                          "communication_mode": ctu.communication_mode,
                                          "elapsed_cpu_cycles": elapsed, "firmware_site": "E239"})
            self.event("firmware-transmit-cell", column_reload=value,
                       timer_reload=ctu.timer_reload, communication_mode=ctu.communication_mode,
                       elapsed_cpu_cycles=elapsed)

    def instruction(self, pc, opcode):
        if not self.sites_enabled:
            return
        cpu = self.machine.cpu
        if pc == 0xE447:
            self.event('firmware-rel-session-started')
        elif pc == 0xE7BE:
            self.event('firmware-rel-session-cleared')
        elif pc == 0xE259 and not cpu.p & cpu.ZERO:
            self.event('firmware-host-output-blocked')
        if pc == 0xE516:
            self.current_receive_frame = {"control": cpu.a, "cpu_cycle": self.machine.bus.cpu_cycle,
                                          "provisional_payload_bytes": 0, "crc_passed": False,
                                          "payload_committed": False, "transmit_ack_advanced": False,
                                          "buffer_full": False}
            self.pending_ack_advance = False
            self.pending_receive_wrap = False
        elif pc == 0xE544:
            self.pending_receive_wrap = True
        elif pc == 0xE550 and self.pending_receive_wrap:
            self.pending_receive_wrap = False
            self.event('firmware-receive-ring-wrapped')
        elif pc == 0xE55A:
            self.pending_receive_wrap = False
            if self.current_receive_frame:
                self.current_receive_frame['buffer_full'] = True
            self.event('firmware-receive-buffer-full')
        elif pc == 0xE1FB and cpu.a == 0x7B:
            self.event('firmware-host-data-ring-wrapped')
        elif pc == 0xE72A and cpu.a == 0x7B:
            self.event('firmware-transmit-data-ring-wrapped')
        elif pc == 0xE58A and self.current_receive_frame:
            self.current_receive_frame['payload_committed'] = True
            self.event('firmware-receive-payload-committed', control=self.current_receive_frame['control'])
        elif pc == 0xE5A1:
            self.pending_ack_advance = True
        elif pc == 0xE5AB and self.pending_ack_advance:
            if self.current_receive_frame:
                self.current_receive_frame['transmit_ack_advanced'] = True
            self.pending_ack_advance = False
            self.event('firmware-transmit-ack-advanced')
        elif pc == 0xE231:
            # A is the actual byte loaded from the pending handshake. Observe
            # the executed load, without reading or consuming the handshake.
            self.transmit_bytes.append(cpu.a)
            self.transmit_byte_count += 1
            self.event('firmware-transmit-byte', value=cpu.a)
        elif pc == 0xE7AF:
            self._finish_transmit_frame()
        if pc == 0xE578:
            if self.current_receive_frame:
                self.current_receive_frame['crc_passed'] = True
                self.receive_frames.append(self.current_receive_frame)
                self.receive_frame_count += 1
            self.event("firmware-crc-gate-passed")
        elif pc in (0xE568, 0xE56F, 0xE576) and not cpu.p & cpu.ZERO:
            if self.current_receive_frame:
                self.current_receive_frame['rejection'] = {0xE568: 'trailer', 0xE56F: 'crc-low', 0xE576: 'crc-high'}[pc]
                self.receive_frames.append(self.current_receive_frame)
                self.receive_frame_count += 1
            self.event("firmware-frame-rejected",
                       reason={0xE568: "FF trailer mismatch", 0xE56F: "CRC low mismatch",
                               0xE576: "CRC high mismatch"}[pc])
        if pc == 0xE283:
            self.active_decoder_sp = cpu.sp
            self.decoder_start_cycle = self.machine.bus.cpu_cycle
            self.shift_carries.clear()
            self.shift_count = 0
            self.event("decoder-entry")
        elif pc == 0xE38C and self.active_decoder_sp is not None:
            carry = int(bool(cpu.p & cpu.CARRY))
            self.shift_carries.append(carry)
            self.shift_count += 1
            self.event("decoder-shift", carry=carry, shift_state=cpu.memory[0x00E0])
        if opcode == 0x60 and self.active_decoder_sp == cpu.sp:
            carry = int(bool(cpu.p & cpu.CARRY))
            self.returns[cpu.a, carry] += 1
            record = {"value": cpu.a, "carry": carry,
                      "cpu_cycle": self.machine.bus.cpu_cycle,
                      "duration_cpu_cycles": self.machine.bus.cpu_cycle - self.decoder_start_cycle,
                      "shift_carries": list(self.shift_carries),
                      "shift_history": "most recent 16 decisions",
                      "shifts_omitted": self.shift_count - len(self.shift_carries)}
            if len(self.decoder_returns) == self.decoder_returns.maxlen:
                self.return_history_omitted += 1
            self.decoder_returns.append(record)
            self.event("decoder-return", value=cpu.a, carry=carry,
                       duration_cpu_cycles=record["duration_cpu_cycles"],
                       shifts=self.shift_count)
            self.active_decoder_sp = None

    def _finish_transmit_frame(self):
        from .upms1200 import UPMS1200Error
        from .upms1200_rel import decode_rel_frame
        count = self.transmit_byte_count
        row = {'cpu_cycle': self.machine.bus.cpu_cycle, 'observed_bytes': count,
               'bytes_outside_history': count - len(self.transmit_bytes),
               'crc_valid': False, 'wire_hex': None, 'control': None, 'payload_hex': None}
        if count and count == len(self.transmit_bytes):
            wire = bytes(self.transmit_bytes)
            row['wire_hex'] = wire.hex().upper()
            try:
                frame = decode_rel_frame(wire)
            except UPMS1200Error:
                row['reconstruction_error'] = 'observed bytes do not form one valid REL frame'
            else:
                row.update(crc_valid=True, control=frame.control, payload_hex=frame.payload.hex().upper())
        else:
            row['reconstruction_error'] = 'empty or truncated byte history'
        self.transmit_frames.append(row)
        self.event('firmware-transmit-frame-finished', crc_valid=row['crc_valid'], observed_bytes=count)
        self.transmit_bytes.clear()
        self.transmit_byte_count = 0

    def accepted_byte(self, address, value):
        if self.sites_enabled and self.machine.bus.pc == 0xE52D:
            if self.current_receive_frame:
                self.current_receive_frame['provisional_payload_bytes'] += 1
            row = {"address": "%04X" % address, "value": value,
                   "cpu_cycle": self.machine.bus.cpu_cycle,
                   "firmware_site": "E52D packet-buffer store after decoder and receive validator"}
            self.accepted_bytes.append(row)
            self.accepted_byte_counts[value] += 1
            self.event("firmware-accepted-byte", **row)

    def report(self):
        return {"enabled": True, "exact_image_sites_enabled": self.sites_enabled,
                "scope": "passive captures, decoder, CRC gate and column requests; no audio or host delivery proved",
                "counts": dict(self.counts),
                "firmware_host_data_bytes": self.host_data_bytes,
                "firmware_host_data_sha256": self.host_data_digest.hexdigest(),
                "interval_histogram": [{"value": v, "count": n} for v, n in sorted(self.intervals.items())],
                "decoder_return_histogram": [{"value": v, "carry": c, "count": n}
                                             for (v, c), n in sorted(self.returns.items())],
                "decoder_in_progress": self.active_decoder_sp is not None,
                "recent_decoder_returns": list(self.decoder_returns),
                "decoder_returns_outside_history": self.return_history_omitted,
                "firmware_accepted_byte_stores": self.counts["firmware-accepted-byte"],
                "accepted_bytes_outside_history": self.counts["firmware-accepted-byte"] - len(self.accepted_bytes),
                "accepted_byte_counts": [{"value": v, "count": n} for v, n in sorted(self.accepted_byte_counts.items())],
                "recent_firmware_accepted_bytes": list(self.accepted_bytes),
                "transmit_cell_histogram": [{"column_reload": value, "timer_reload": timer, "count": count}
                                            for (value, timer), count in sorted(self.transmit_cells.items())],
                "recent_transmit_cells": list(self.transmit_history),
                "transmit_cells_outside_history": self.counts["firmware-transmit-cell"] - len(self.transmit_history),
                "recent_receive_frames": [dict(row) for row in self.receive_frames],
                "receive_frames_outside_history": self.receive_frame_count - len(self.receive_frames),
                "recent_transmit_frames": list(self.transmit_frames),
                "transmit_frames_outside_history": self.counts['firmware-transmit-frame-finished'] - len(self.transmit_frames),
                "transmit_frame_in_progress_bytes": self.transmit_byte_count,
                "events_outside_history": sum(self.counts.values()) - len(self.events),
                "recent_events": list(self.events)}


def validate_interval_options(half_periods, transition_cycle=5_000_000,
                              end_cycle=6_300_000, checkpoint_steps=2_000_000):
    from .upms1200 import MAX_STEPS, UPMS1200Error
    if (not isinstance(half_periods, (list, tuple)) or not 1 <= len(half_periods) <= 8
            or any(type(p) is not int or not 16 <= p <= MAX_STEPS for p in half_periods)
            or len(set(half_periods)) != len(half_periods)
            or type(transition_cycle) is not int or type(end_cycle) is not int
            or not 3_600_000 <= transition_cycle < end_cycle <= 10_000_000
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error("interval probe needs up to eight unique periods 16..1000000, ordered bounded deadlines and a 1..2000000 checkpoint budget")


def validate_edge_pattern_options(payload, zero_half_period, one_half_period, bit_cycles,
                                  repeats=16, start_cycle=5_000_000, end_cycle=6_300_000,
                                  checkpoint_steps=2_000_000, stop_cells=2):
    from .upms1200 import MAX_STEPS, UPMS1200Error
    if (not isinstance(payload, (bytes, bytearray)) or not 1 <= len(payload) <= 64
            or any(type(n) is not int or not 16 <= n <= MAX_STEPS for n in (zero_half_period, one_half_period))
            or zero_half_period == one_half_period or type(bit_cycles) is not int or not 128 <= bit_cycles <= 32768
            or type(repeats) is not int or not 1 <= repeats <= 256
            or type(stop_cells) is not int or stop_cells not in (1, 2)
            or type(start_cycle) is not int or type(end_cycle) is not int
            or not 3_600_000 <= start_cycle < end_cycle <= 10_000_000
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error("edge-pattern probe needs 1..64 payload bytes, unique bounded half periods, 128..32768 bit cycles, 1..256 repeats, one or two stop cells and ordered bounded deadlines")


def probe_interval_candidates(raw, half_periods=(240, 600), *, transition_cycle=5_000_000,
                              end_cycle=6_300_000, checkpoint_steps=2_000_000):
    """Compare finite constant RXC edge intervals after the known REL setup.

    These are anonymous cycle values, not assumed Protel frequencies. Every
    case uses a fresh exact-image run with the same initial command/status/
    PC5 fixture. Returns and packet-buffer stores remain direct ROM evidence.
    """
    from .upms1200 import UPMS1200Error, UPMS1200Machine, UPMS1200Image
    from .upms1200_session import DEFAULT_SESSION_COMMAND, _checkpoint

    validate_interval_options(half_periods, transition_cycle, end_cycle, checkpoint_steps)
    periods = tuple(half_periods)
    if UPMS1200Image(raw).revision not in ("3.7", "4.1"):
        raise UPMS1200Error("interval probe requires an exact UPMS 3.7 or 4.1 image")

    cases = []
    for period in periods:
        machine = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
        machine.attach_receive_trace()
        machine.attach_host_serial().queue(DEFAULT_SESSION_COMMAND.encode("ascii") + b"\r", start_cycle=100_000)
        machine.attach_control_inputs({2: 8}).queue([{"cpu_cycle": 3_800_000, "address": 2, "value": 0}])
        machine.attach_call_pins().queue([{"cpu_cycle": 3_000_000, "port": "C", "mask": 32, "value": 0}])
        # Keep the pre-transition REL stimulus fixed at the 400-cycle train;
        # begin candidate intervals at a known edge deadline.
        edges = list(range(400, transition_cycle + 1, 400))
        edges.extend(range(transition_cycle + period, end_cycle + 1, period))
        machine.attach_rxc_edges(edges)
        checkpoints = []
        for deadline in (min(3_600_000, transition_cycle), min(4_300_000, transition_cycle), end_cycle):
            if checkpoints and deadline <= checkpoints[-1]["requested_cpu_cycle"]:
                continue
            row = _checkpoint(machine, deadline, checkpoint_steps)
            checkpoints.append(row)
            if not row["deadline_reached"]:
                break
        final = machine.report()
        trace = final["receive_trace"]
        cases.append({"post_setup_half_period_cpu_cycles": period,
                      "edge_source": "explicit timing after identical 400-cycle precondition",
                      "deadlines": [r["requested_cpu_cycle"] for r in checkpoints],
                      "all_deadlines_reached": bool(checkpoints and checkpoints[-1]["deadline_reached"] and checkpoints[-1]["requested_cpu_cycle"] == end_cycle),
                      "final_stop_reason": machine.stop_reason,
                      "checkpoints": [{k: r[k] for k in ("requested_cpu_cycle", "deadline_reached", "cpu_cycles", "stop_reason")} for r in checkpoints],
                      "rxc_edge_stimulus": final["rxc_edge_stimulus"],
                      "receive_trace": trace})
    return {"scope": "firmware receive interval experiment; no audio, native tone or interoperable packet identified",
            "transition_cpu_cycle": transition_cycle, "end_cpu_cycle": end_cycle,
            "cases": cases}


def probe_edge_pattern(raw, payload, *, zero_half_period, one_half_period, bit_cycles,
                       repeats=16, start_cycle=5_000_000, end_cycle=6_300_000,
                       checkpoint_steps=2_000_000, stop_cells=2):
    """Run an explicit 8N1/8N2-like two-interval edge candidate into the ROM.

    The framing and bit-to-interval mapping are deliberately test inputs, not
    claims about Protel's line format. A bounded report compares firmware
    buffer stores with submitted bytes without repairing or aligning them.
    """
    from .upms1200 import UPMS1200Error, UPMS1200Machine, UPMS1200Image
    from .upms1200_session import DEFAULT_SESSION_COMMAND, _checkpoint

    validate_edge_pattern_options(payload, zero_half_period, one_half_period, bit_cycles,
                                  repeats, start_cycle, end_cycle, checkpoint_steps, stop_cells)
    payload = bytes(payload)
    if UPMS1200Image(raw).revision not in ("3.7", "4.1"):
        raise UPMS1200Error("edge-pattern probe requires an exact UPMS 3.7 or 4.1 image")

    submitted = payload * repeats
    cells = []
    for value in submitted:
        cells.append(0)  # Candidate start cell; framing is unverified.
        cells.extend((value >> bit) & 1 for bit in range(8))
        cells.extend([1] * stop_cells)
    edges = list(range(400, start_cycle + 1, 400))
    cursor = start_cycle
    scheduled_cells = 0
    for bit in cells:
        half = one_half_period if bit else zero_half_period
        edge = cursor + half
        boundary = cursor + bit_cycles
        while edge < boundary:
            if edge > end_cycle:
                break
            edges.append(edge)
            if len(edges) > 65_536:
                raise UPMS1200Error("edge-pattern candidate exceeds the 65536-edge stimulus bound")
            edge += half
        cursor = boundary
        scheduled_cells += 1
        if cursor >= end_cycle:
            break
    edges = [cycle for cycle in edges if cycle <= end_cycle]
    machine = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
    machine.attach_receive_trace()
    machine.attach_host_serial().queue(DEFAULT_SESSION_COMMAND.encode("ascii") + b"\r", start_cycle=100_000)
    machine.attach_control_inputs({2: 8}).queue([{"cpu_cycle": 3_800_000, "address": 2, "value": 0}])
    machine.attach_call_pins().queue([{"cpu_cycle": 3_000_000, "port": "C", "mask": 32, "value": 0}])
    machine.attach_rxc_edges(edges)
    checkpoints = []
    for deadline in (min(3_600_000, start_cycle), min(4_300_000, start_cycle), end_cycle):
        if checkpoints and deadline <= checkpoints[-1]["requested_cpu_cycle"]:
            continue
        row = _checkpoint(machine, deadline, checkpoint_steps)
        checkpoints.append(row)
        if not row["deadline_reached"]:
            break
    final = machine.report()
    trace = final["receive_trace"]
    stores = [event["value"] for event in trace["recent_firmware_accepted_bytes"]]
    expected = list(submitted)
    return {"scope": "two-interval electrical candidate; framing and native modulation unverified",
            "candidate_framing": "8 data bits, no parity, %s stop cell%s (experimental hypothesis)" %
                                 ("one" if stop_cells == 1 else "two", "" if stop_cells == 1 else "s"),
            "stop_cell_count": stop_cells,
            "zero_half_period_cpu_cycles": zero_half_period,
            "one_half_period_cpu_cycles": one_half_period,
            "bit_cell_cpu_cycles": bit_cycles,
            "submitted_bytes_hex": payload.hex(), "repeat_count": repeats,
            "edge_count": len(edges),
            "requested_bit_cells": len(cells), "scheduled_bit_cells": scheduled_cells,
            "entire_pattern_within_deadline": start_cycle + len(cells) * bit_cycles <= end_cycle,
            "all_deadlines_reached": bool(checkpoints and checkpoints[-1]["deadline_reached"] and checkpoints[-1]["requested_cpu_cycle"] == end_cycle),
            "buffer_store_count": trace["firmware_accepted_byte_stores"],
            "buffer_store_histogram": trace["accepted_byte_counts"],
            "recent_buffer_store_bytes": stores,
            "recent_stores_equal_submitted_prefix": (None if trace["accepted_bytes_outside_history"]
                                                      else bool(stores) and stores == expected[:len(stores)]),
            "prefix_comparison_scope": "complete store history required; null when history was truncated",
            "checkpoints": [{k: r[k] for k in ("requested_cpu_cycle", "deadline_reached", "cpu_cycles", "stop_reason")} for r in checkpoints],
            "final_stop_reason": machine.stop_reason,
            "rxc_edge_stimulus": final["rxc_edge_stimulus"],
            "receive_trace": trace,
            "physical_waveform_or_packet_verified": False}
