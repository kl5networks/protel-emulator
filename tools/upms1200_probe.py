#!/usr/bin/env python3
"""Inspect private UPMS1200 ROMs and run the experimental controller probe.

Emits identities, vector addresses and bounded control observations, never
ROM/RAM bytes or private paths. PCM benches report counts/digests; no sockets
are opened and no audio files are written.
"""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from protel_emulator.upms1200 import (
    MAX_STEPS, ROM_SIZE, UPMS1200Error, UPMS1200Image,
    UPMS1200Machine, probe_control_writer, probe_timing_matrix,
)
from protel_emulator.upms1200_timing import CLOCK_PROFILES
from protel_emulator.upms1200_calls import DEFAULT_CALL_COMMANDS, FIXTURE_MASKS, probe_call_matrix
from protel_emulator.upms1200_status import (
    DEFAULT_STATUS_COMMAND, MAX_STATUS_STEPS, probe_status_matrix, status_cases,
)
from protel_emulator.upms1200_session import DEFAULT_SESSION_COMMAND, probe_session_matrix, validate_session_options
from protel_emulator.upms1200_receive_entry import probe_receive_entry_matrix, validate_receive_entry_options
from protel_emulator.upms1200_receive_trace import (probe_interval_candidates, probe_edge_pattern,
    validate_interval_options, validate_edge_pattern_options)
from protel_emulator.upms1200_rel import probe_rel_frame_helpers, probe_rel_transmit_helpers
from protel_emulator.upms1200_column_probe import probe_column_pattern, validate_column_options
from protel_emulator.upms1200_pcm import PCM_RATES
from protel_emulator.upms1200_pcm_relay import probe_native_pcm_relay, validate_native_pcm_relay_options
from protel_emulator.upms1200_pcm_transport import probe_streamed_native_pcm_relay, validate_streamed_pcm_options
from protel_emulator.upms1200_pcm_native import probe_raw_native_pcm_relay, validate_raw_pcm_options
from protel_emulator.upms1200_pcm_duplex import probe_native_pcm_duplex, validate_pcm_duplex_options
from protel_emulator.upms1200_rel_peer import (PEER_SCENARIOS, peer_scenario, peer_scenario_options,
                                      probe_rel_peer, validate_peer_options)
from protel_emulator.upms1200_lifecycle import probe_rel_lifecycle
from protel_emulator.upms1200_faults import FAULT_SCENARIOS, probe_rel_fault
from protel_emulator.upms1200_host_control import HOST_CONTROL_SCENARIOS, probe_rel_host_control


def pin_event(text):
    try:
        cycle, port, mask, value = text.split(":")
        event = {"cpu_cycle": int(cycle, 0), "port": port,
                 "mask": int(mask, 0), "value": int(value, 0)}
        if (not 1 <= event["cpu_cycle"] <= 10000000 or port not in FIXTURE_MASKS
                or not 1 <= event["mask"] <= 255 or event["mask"] & ~FIXTURE_MASKS[port]
                or not 0 <= event["value"] <= 255):
            raise ValueError
        return event
    except ValueError:
        raise argparse.ArgumentTypeError("pin event is CYCLE:A|C|D:MASK:VALUE; PA5/PC6, B and nonexistent PD bits are reserved")


def control_value(text):
    try:
        address, value = (int(part, 0) for part in text.split(":"))
        if not 0 <= address <= 7 or not 0 <= value <= 255:
            raise ValueError
        return address, value
    except ValueError:
        raise argparse.ArgumentTypeError("control read is ADDRESS:VALUE, address 0..7 and value 0..255")


def control_change(text):
    try:
        cycle, address, value = (int(part, 0) for part in text.split(":"))
        if not 1 <= cycle <= 10000000 or not 0 <= address <= 7 or not 0 <= value <= 255:
            raise ValueError
        return {"cpu_cycle": cycle, "address": address, "value": value}
    except ValueError:
        raise argparse.ArgumentTypeError("control change is CYCLE:ADDRESS:VALUE, future cycle 1..10000000, address 0..7, byte value")


def read_image(path):
    # Bound intake before allocating even if a path points at a larger file.
    with path.open("rb") as stream:
        raw = stream.read(ROM_SIZE + 1)
    return UPMS1200Image(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rom", type=Path, action="append", required=True,
                        help="operator-supplied 32768-byte EPROM; repeat to compare")
    parser.add_argument("--boot", action="store_true", help="run explicit CTU/RAM hypothesis")
    parser.add_argument("--steps", type=int, default=100_000)
    parser.add_argument("--timed", action="store_true", help="advance CTU counters/IRQs during --boot")
    parser.add_argument("--clock-profile", choices=CLOCK_PROFILES, default="legacy",
                        help="explicit clock/mask-option experiment during --boot --timed")
    parser.add_argument("--serial-command", help="ASCII host command; append CR and send as pin-level 8N1")
    parser.add_argument("--serial-bit-cycles", type=int, default=746,
                        help="host bit period in CPU cycles, not a measured baud rate (default 746)")
    parser.add_argument("--serial-start-cycle", type=int, default=100000,
                        help="absolute CPU-cycle deadline for the first host start bit (default 100000)")
    parser.add_argument("--timing-matrix", action="store_true",
                        help="fresh-reset frozen/timed comparisons and optional RXC trains")
    parser.add_argument("--rxc-half-period", type=int, action="append", default=[],
                        help="synthetic RXC half period in CPU cycles; repeat for matrix, max eight")
    parser.add_argument("--control-writer-sweep", action="store_true",
                        help="isolated ROM helper: all 256 bytes at all eight addresses")
    parser.add_argument("--rel-frame-helpers", action="store_true",
                        help="isolated CRC/escape/filter helpers and CRC gate; synthetic caller, no modem connection")
    parser.add_argument("--rel-transmit-helpers", action="store_true",
                        help="isolated timer ISR: all byte values, cell order and column requests; no audio")
    parser.add_argument("--call-matrix", action="store_true",
                        help="fresh-reset AT/ATA/ATD1/ATH/B0/B1 cases using datasheet-unprescaled timing")
    parser.add_argument("--call-command", action="append", default=[],
                        help="replace default call-matrix commands; repeat, max eight")
    parser.add_argument("--pin-event", type=pin_event, action="append", default=[],
                        help="paired matrix stimulus CYCLE:PORT:MASK:VALUE (decimal or 0x hex); ordered, max 256")
    parser.add_argument("--control-read", type=control_value, action="append", default=[],
                        help="paired matrix external read fixture ADDRESS:VALUE; no chip semantics, max eight unique addresses")
    parser.add_argument("--control-change", type=control_change, action="append", default=[],
                        help="paired matrix read-byte change CYCLE:ADDRESS:VALUE; ordered, max 256")
    parser.add_argument("--status-matrix", action="store_true",
                        help="fresh-reset 00/FF baselines and paired single-bit read-byte experiments")
    parser.add_argument("--status-command", default=DEFAULT_STATUS_COMMAND)
    parser.add_argument("--status-address", type=int, default=2)
    parser.add_argument("--status-bit", type=int, action="append", default=[],
                        help="select unique bits 0..7; defaults to all eight")
    parser.add_argument("--status-steps", type=int, default=1100000,
                        help="total instructions per status case, 1..2000000 (separate from --steps)")
    parser.add_argument("--status-transition-cycle", type=int,
                        help="add paired 00-to-FF and FF-to-00 changes at this CPU cycle")
    parser.add_argument("--session-matrix", action="store_true",
                        help="paired answer/escape/final-command sessions with fixed or changed host bit periods")
    parser.add_argument("--session-command", default=DEFAULT_SESSION_COMMAND)
    parser.add_argument("--session-final-command", default="ATH")
    parser.add_argument("--session-post-bit-cycles", type=int, default=2984,
                        help="changed case's host bit period after answer checkpoint, default 2984")
    parser.add_argument("--receive-entry-matrix", action="store_true",
                        help="REL setup with held/changed status, PC5 low and optional RXC trains")
    parser.add_argument("--receive-end-cycle", type=int,
                        help="final CPU-cycle deadline: receive benches up to 10000000, REL peer up to 30000000; defaults depend on the selected bench")
    parser.add_argument("--receive-interval-cycles", type=int, action="append", default=[],
                        help="anonymous RXC half-period candidate for --receive-trace; repeat up to eight")
    parser.add_argument("--receive-edge-pattern-hex", help="experimental payload bytes for a two-interval 8N2-like edge probe")
    parser.add_argument("--receive-edge-zero-half-period", type=int, help="candidate default: 240 CPU cycles")
    parser.add_argument("--receive-edge-one-half-period", type=int, help="candidate default: 600 CPU cycles")
    parser.add_argument("--receive-edge-bit-cycles", type=int, help="candidate default: 746 CPU cycles")
    parser.add_argument("--receive-edge-repeats", type=int, help="candidate default: 16")
    parser.add_argument("--receive-edge-stop-cells", type=int, choices=(1, 2),
                        help="candidate default: 2; isolated REL transmitter emits one stop cell")
    parser.add_argument("--receive-trace", action="store_true",
                        help="passively trace captures, computed intervals and decoder returns during --receive-entry-matrix")
    parser.add_argument("--receive-column-pattern-hex",
                        help="standalone counter/phase RXC candidate with supplied wire bytes; optional sampled PCM route")
    parser.add_argument("--receive-column-bit-cycles", type=int, help="column candidate default: 748 CPU cycles")
    parser.add_argument("--receive-column-repeats", type=int, help="column candidate default: 8")
    parser.add_argument('--receive-column-pcm-rate', type=int, choices=PCM_RATES,
                        help='sample the column candidate into PCM, then estimate RXC crossings; buffered ideal-waveform fixture')
    parser.add_argument("--receive-column-reload-offset", type=int, choices=(1, 2),
                        help="1=manufacturer frequency table, 2=stated formula (default)")
    parser.add_argument("--receive-column-count-multiplier", type=int, choices=(1, 2),
                        help="receive counter experiment: 1=earlier clock, 2=double counts (default)")
    parser.add_argument("--receive-column-host-ready-cycle", type=int,
                        help="explicit PC2-low deadline to allow firmware host output; pin identity unverified")
    parser.add_argument("--receive-column-host-pattern-hex", help="optional online host-pin bytes for the column bench")
    parser.add_argument("--receive-column-host-start-cycle", type=int,
                        help="online host-pin start deadline; required with --receive-column-host-pattern-hex")
    parser.add_argument('--rel-peer-scenario', choices=PEER_SCENARIOS,
                        help='standalone turn-driven electrical peer with inferred host flow control; no audio')
    parser.add_argument('--rel-lifecycle', choices=('close', 'reconnect'),
                        help='native REL close or close/re-answer/data/close/AT query in one continuing machine')
    parser.add_argument('--rel-fault-scenario', choices=FAULT_SCENARIOS,
                        help='native host-stall or RXC loss/restore/reconnect/control fixture; fixed bounded checkpoints')
    parser.add_argument('--rel-host-control', choices=HOST_CONTROL_SCENARIOS,
                        help='native REL host-policy or PC5 close/held fixture; fixed 8M/12M deadlines, physical DTR wiring unverified')
    parser.add_argument('--rel-host-policy', type=int, choices=(0, 1, 2),
                        help='actual initial AT&D policy for --rel-host-control; default 2')
    parser.add_argument('--native-pcm-relay', action='store_true',
                        help='actual native column PCM into a separate firmware receiver with an explicit idle-carrier prefix')
    parser.add_argument('--native-pcm-rate', type=int, choices=PCM_RATES,
                        help='native PCM relay sample rate; default 8000')
    parser.add_argument('--native-pcm-join', choices=('matched', 'inverted'),
                        help='matched carrier prefix or prefix-only phase inversion; default matched')
    parser.add_argument('--native-pcm-host-pattern-hex',
                        help='native source host payload (1..64 bytes); default world')
    parser.add_argument('--native-pcm-stream', action='store_true',
                        help='drain incremental native output into a causal streaming receiver; explicit startup prefix remains')
    parser.add_argument('--native-pcm-chunk-samples', type=int,
                        help='stream chunk or duplex link delay, 1..1600 samples; default 160 for stream or 10 ms for duplex')
    parser.add_argument('--native-pcm-raw', action='store_true',
                        help='stream the complete native output from reset; no fitted carrier prefix')
    parser.add_argument('--native-pcm-delay-samples', type=int,
                        help='raw signal delay 0..1600 samples; default 0; requires --native-pcm-raw')
    parser.add_argument('--native-pcm-invert-polarity', action='store_true',
                        help='invert the whole raw native signal; requires --native-pcm-raw')
    parser.add_argument('--native-pcm-duplex', action='store_true',
                        help='couple two native PCM outputs after one explicit bootstrap poll; native ACK/retry turns')
    parser.add_argument('--native-pcm-return-pattern-hex',
                        help='second endpoint host payload, 1..8 bytes; default back; requires --native-pcm-duplex')
    args = parser.parse_args()
    if args.native_pcm_duplex and (args.native_pcm_relay or args.native_pcm_stream or args.native_pcm_raw
                                  or args.native_pcm_join is not None):
        parser.error('--native-pcm-duplex is standalone; omit relay, stream, raw and fitted-join flags')
    if args.native_pcm_return_pattern_hex is not None and not args.native_pcm_duplex:
        parser.error('--native-pcm-return-pattern-hex requires --native-pcm-duplex')
    if args.native_pcm_raw and not args.native_pcm_stream:
        parser.error('--native-pcm-raw requires --native-pcm-stream')
    if (args.native_pcm_delay_samples is not None or args.native_pcm_invert_polarity) and not args.native_pcm_raw:
        parser.error('raw signal options require --native-pcm-raw')
    if args.native_pcm_raw and args.native_pcm_join is not None:
        parser.error('--native-pcm-join is a fitted-prefix option; omit it for raw PCM')
    if args.native_pcm_stream and not args.native_pcm_relay:
        parser.error('--native-pcm-stream requires --native-pcm-relay')
    if args.native_pcm_chunk_samples is not None and not (args.native_pcm_stream or args.native_pcm_duplex):
        parser.error('--native-pcm-chunk-samples requires --native-pcm-stream or --native-pcm-duplex')
    if any(value is not None for value in (args.native_pcm_rate, args.native_pcm_join,
            args.native_pcm_host_pattern_hex)) and not (args.native_pcm_relay or args.native_pcm_duplex):
        parser.error('native PCM parameters require --native-pcm-relay or --native-pcm-duplex')
    if args.native_pcm_relay or args.native_pcm_duplex:
        args.native_pcm_rate = 8000 if args.native_pcm_rate is None else args.native_pcm_rate
        args.native_pcm_join = 'matched' if args.native_pcm_join is None else args.native_pcm_join
        try:
            args.native_pcm_host_bytes = (b'world' if args.native_pcm_host_pattern_hex is None else
                                         bytes.fromhex(args.native_pcm_host_pattern_hex))
            if args.native_pcm_duplex:
                args.native_pcm_chunk_samples = (args.native_pcm_rate // 100 if args.native_pcm_chunk_samples is None
                                                else args.native_pcm_chunk_samples)
                args.native_pcm_return_bytes = (b'back' if args.native_pcm_return_pattern_hex is None else
                                               bytes.fromhex(args.native_pcm_return_pattern_hex))
                validate_pcm_duplex_options(first_host_bytes=args.native_pcm_host_bytes,
                    second_host_bytes=args.native_pcm_return_bytes, sample_rate=args.native_pcm_rate,
                    block_samples=args.native_pcm_chunk_samples)
            validate_native_pcm_relay_options(host_bytes=args.native_pcm_host_bytes,
                sample_rate=args.native_pcm_rate, join_phase=args.native_pcm_join)
            if args.native_pcm_stream:
                args.native_pcm_chunk_samples = 160 if args.native_pcm_chunk_samples is None else args.native_pcm_chunk_samples
                validate_streamed_pcm_options(host_bytes=args.native_pcm_host_bytes,
                    sample_rate=args.native_pcm_rate, join_phase=args.native_pcm_join,
                    chunk_samples=args.native_pcm_chunk_samples)
                if args.native_pcm_raw:
                    args.native_pcm_delay_samples = 0 if args.native_pcm_delay_samples is None else args.native_pcm_delay_samples
                    validate_raw_pcm_options(host_bytes=args.native_pcm_host_bytes,
                        sample_rate=args.native_pcm_rate, chunk_samples=args.native_pcm_chunk_samples,
                        delay_samples=args.native_pcm_delay_samples, invert_polarity=args.native_pcm_invert_polarity)
        except (ValueError, UPMS1200Error) as exc:
            parser.error(str(exc))
    if args.rel_host_policy is not None and not args.rel_host_control:
        parser.error('--rel-host-policy requires --rel-host-control')
    if args.rel_host_policy is None:
        args.rel_host_policy = 2
    if args.receive_end_cycle is not None and not (args.receive_entry_matrix or args.receive_column_pattern_hex is not None or args.rel_peer_scenario):
        parser.error("--receive-end-cycle requires a receive bench or --rel-peer-scenario")
    if args.receive_end_cycle is None:
        args.receive_end_cycle = peer_scenario_options(args.rel_peer_scenario)['end_cycle'] if args.rel_peer_scenario else 6_300_000
    if args.rel_peer_scenario:
        args.rel_peer_frames, args.rel_peer_host_bytes = peer_scenario(args.rel_peer_scenario)
        args.rel_peer_options = peer_scenario_options(args.rel_peer_scenario)
        args.rel_peer_options['end_cycle'] = args.receive_end_cycle
        try:
            validate_peer_options(args.rel_peer_frames, host_bytes=args.rel_peer_host_bytes,
                                  **args.rel_peer_options)
        except UPMS1200Error as exc:
            parser.error(str(exc))
    if (args.receive_trace or args.receive_interval_cycles) and not args.receive_entry_matrix:
        parser.error("receive trace options require --receive-entry-matrix")
    if args.receive_edge_pattern_hex is not None and not args.receive_entry_matrix:
        parser.error("--receive-edge-pattern-hex requires --receive-entry-matrix")
    edge_options = ("receive_edge_zero_half_period", "receive_edge_one_half_period",
                    "receive_edge_bit_cycles", "receive_edge_repeats", "receive_edge_stop_cells")
    if any(getattr(args, name) is not None for name in edge_options) and args.receive_edge_pattern_hex is None:
        parser.error("receive edge parameters require --receive-edge-pattern-hex")
    for name, default in zip(edge_options, (240, 600, 746, 16, 2)):
        if getattr(args, name) is None:
            setattr(args, name, default)
    if args.receive_edge_pattern_hex is not None:
        try:
            args.receive_edge_payload = bytes.fromhex(args.receive_edge_pattern_hex)
        except ValueError:
            parser.error("edge pattern must be even-length hexadecimal")
        if not 1 <= len(args.receive_edge_payload) <= 64:
            parser.error("edge-pattern payload must be 1..64 bytes")
    column_options = ('receive_column_bit_cycles', 'receive_column_repeats', 'receive_column_reload_offset',
                      'receive_column_count_multiplier', 'receive_column_host_ready_cycle', 'receive_column_host_start_cycle')
    if (any(getattr(args, name) is not None for name in column_options)
            or args.receive_column_host_pattern_hex is not None
            or args.receive_column_pcm_rate is not None) and args.receive_column_pattern_hex is None:
        parser.error("column parameters require --receive-column-pattern-hex")
    for name, default in zip(column_options, (748, 8, 2, 2, None, None)):
        if getattr(args, name) is None:
            setattr(args, name, default)
    if args.receive_column_pattern_hex is not None:
        try:
            args.receive_column_wire = bytes.fromhex(args.receive_column_pattern_hex)
            args.receive_column_host_bytes = (bytes.fromhex(args.receive_column_host_pattern_hex)
                if args.receive_column_host_pattern_hex is not None else None)
            validate_column_options(args.receive_column_wire, bit_cycles=args.receive_column_bit_cycles,
                repeats=args.receive_column_repeats, reload_offset=args.receive_column_reload_offset,
                receive_count_multiplier=args.receive_column_count_multiplier,
                host_ready_cycle=args.receive_column_host_ready_cycle,
                online_host_bytes=args.receive_column_host_bytes,
                online_host_start_cycle=args.receive_column_host_start_cycle,
                end_cycle=args.receive_end_cycle)
        except (ValueError, UPMS1200Error) as exc:
            parser.error(str(exc))
    try:
        if args.receive_interval_cycles:
            validate_interval_options(args.receive_interval_cycles, end_cycle=args.receive_end_cycle)
        if args.receive_edge_pattern_hex is not None:
            validate_edge_pattern_options(args.receive_edge_payload,
                args.receive_edge_zero_half_period, args.receive_edge_one_half_period,
                args.receive_edge_bit_cycles, args.receive_edge_repeats,
                stop_cells=args.receive_edge_stop_cells, end_cycle=args.receive_end_cycle)
    except UPMS1200Error as exc:
        parser.error(str(exc))
    if args.receive_entry_matrix:
        try:
            validate_receive_entry_options(args.rxc_half_period, args.serial_bit_cycles, args.serial_start_cycle,
                                           end_cycle=args.receive_end_cycle)
        except UPMS1200Error as exc:
            parser.error(str(exc))
    if (args.session_command != DEFAULT_SESSION_COMMAND or args.session_final_command != "ATH"
            or args.session_post_bit_cycles != 2984) and not args.session_matrix:
        parser.error("session options require --session-matrix")
    if args.session_matrix:
        try:
            validate_session_options(command=args.session_command, final_command=args.session_final_command,
                bit_cycles=args.serial_bit_cycles, post_bit_cycles=args.session_post_bit_cycles,
                start_cycle=args.serial_start_cycle)
        except UPMS1200Error as exc:
            parser.error(str(exc))
    if (args.status_bit or args.status_transition_cycle is not None
            or args.status_command != DEFAULT_STATUS_COMMAND or args.status_address != 2
            or args.status_steps != 1100000) and not args.status_matrix:
        parser.error("status experiment options require --status-matrix")
    try:
        status_cases(args.status_address, args.status_bit or tuple(range(8)), args.status_transition_cycle)
    except ValueError as exc:
        parser.error(str(exc))
    if (not 1 <= args.status_steps <= MAX_STATUS_STEPS or not 1 <= len(args.status_command) <= 255
            or any(not 32 <= ord(c) <= 126 for c in args.status_command)):
        parser.error("status matrix needs a printable ASCII command and 1..2000000 steps per case")
    if not 1 <= args.steps <= MAX_STEPS:
        parser.error("steps must be 1..1000000")
    if args.timed and not args.boot:
        parser.error("--timed requires --boot; --timing-matrix already includes a timed case")
    if args.clock_profile != "legacy" and not (args.boot and args.timed):
        parser.error("clock profiles require --boot --timed")
    if args.serial_command is not None and not (args.boot and args.timed):
        parser.error("serial commands require --boot --timed")
    if args.serial_command is not None:
        if (not args.serial_command or len(args.serial_command) > 255
                or any(not 32 <= ord(c) <= 126 for c in args.serial_command)):
            parser.error("serial command must be 1..255 printable ASCII characters")
    if not 128 <= args.serial_bit_cycles <= 32768 or not 0 < args.serial_start_cycle <= 10000000:
        parser.error("serial needs 128..32768 bit cycles and a start cycle of 1..10000000")
    if args.rxc_half_period and not (args.timing_matrix or args.receive_entry_matrix or args.boot and args.timed):
        parser.error("RXC requires --timing-matrix, --receive-entry-matrix or --boot --timed")
    if args.boot and len(args.rxc_half_period) > 1:
        parser.error("--boot accepts one RXC period; use --timing-matrix for a sweep")
    if args.call_command and not args.call_matrix:
        parser.error("--call-command requires --call-matrix")
    if args.pin_event and not (args.call_matrix or args.session_matrix):
        parser.error("--pin-event requires --call-matrix or --session-matrix")
    if (len(args.call_command) > 8 or any(not 1 <= len(c) <= 255 or
            any(not 32 <= ord(ch) <= 126 for ch in c) for c in args.call_command)):
        parser.error("call commands must be 1..8 printable ASCII commands of 1..255 characters")
    if (len(args.pin_event) > 256 or any(a["cpu_cycle"] > b["cpu_cycle"]
            for a, b in zip(args.pin_event, args.pin_event[1:]))):
        parser.error("pin events must be ordered by CPU cycle, max 256")
    if (args.control_read or args.control_change) and not (args.call_matrix or args.session_matrix):
        parser.error("control read experiments require --call-matrix or --session-matrix")
    if args.control_change and not args.control_read:
        parser.error("--control-change requires --control-read")
    if len(args.control_read) > 8 or len({a for a, _ in args.control_read}) != len(args.control_read):
        parser.error("control reads require at most eight unique addresses")
    if (len(args.control_change) > 256 or any(a["cpu_cycle"] > b["cpu_cycle"]
            for a, b in zip(args.control_change, args.control_change[1:]))):
        parser.error("control changes must be ordered by CPU cycle, max 256")
    try:
        images = [read_image(path) for path in args.rom]
        reports = []
        for image in images:
            row = {"inspection": image.report()}
            if args.boot:
                machine = UPMS1200Machine(image.raw, timed=args.timed,
                                          rxc_half_period=next(iter(args.rxc_half_period), None),
                                          clock_profile=args.clock_profile)
                if args.serial_command is not None:
                    host = machine.attach_host_serial(args.serial_bit_cycles)
                    host.queue(args.serial_command.encode("ascii") + b"\r", start_cycle=args.serial_start_cycle)
                machine.run(args.steps)
                row["boot"] = machine.report()
            if args.timing_matrix:
                row["timing_matrix"] = probe_timing_matrix(image.raw, args.steps, args.rxc_half_period)
            if args.control_writer_sweep:
                row["control_writer"] = probe_control_writer(image.raw)
            if args.rel_frame_helpers:
                row["rel_frame_helpers"] = probe_rel_frame_helpers(image.raw)
            if args.rel_transmit_helpers:
                row["rel_transmit_helpers"] = probe_rel_transmit_helpers(image.raw)
            if args.rel_peer_scenario:
                row['rel_peer'] = probe_rel_peer(image.raw, args.rel_peer_frames,
                    host_bytes=args.rel_peer_host_bytes, **args.rel_peer_options)
                row['rel_peer']['scenario'] = args.rel_peer_scenario
            if args.rel_lifecycle:
                row['rel_lifecycle'] = probe_rel_lifecycle(image.raw, reconnect=args.rel_lifecycle == 'reconnect')
            if args.rel_fault_scenario:
                row['rel_fault'] = probe_rel_fault(image.raw, args.rel_fault_scenario)
            if args.rel_host_control:
                row['rel_host_control'] = probe_rel_host_control(image.raw, args.rel_host_control, policy=args.rel_host_policy)
            if args.native_pcm_relay:
                if args.native_pcm_raw:
                    row['native_pcm_relay'] = probe_raw_native_pcm_relay(image.raw,
                        host_bytes=args.native_pcm_host_bytes, sample_rate=args.native_pcm_rate,
                        chunk_samples=args.native_pcm_chunk_samples, delay_samples=args.native_pcm_delay_samples,
                        invert_polarity=args.native_pcm_invert_polarity)
                elif args.native_pcm_stream:
                    row['native_pcm_relay'] = probe_streamed_native_pcm_relay(image.raw,
                        host_bytes=args.native_pcm_host_bytes, sample_rate=args.native_pcm_rate,
                        join_phase=args.native_pcm_join, chunk_samples=args.native_pcm_chunk_samples)
                else:
                    row['native_pcm_relay'] = probe_native_pcm_relay(image.raw,
                        host_bytes=args.native_pcm_host_bytes, sample_rate=args.native_pcm_rate,
                        join_phase=args.native_pcm_join)
            if args.native_pcm_duplex:
                row['native_pcm_duplex'] = probe_native_pcm_duplex(image.raw,
                    first_host_bytes=args.native_pcm_host_bytes, second_host_bytes=args.native_pcm_return_bytes,
                    sample_rate=args.native_pcm_rate, block_samples=args.native_pcm_chunk_samples)
            if args.receive_column_pattern_hex is not None:
                row['column_pattern'] = probe_column_pattern(image.raw, args.receive_column_wire,
                    bit_cycles=args.receive_column_bit_cycles, repeats=args.receive_column_repeats,
                    reload_offset=args.receive_column_reload_offset,
                    receive_count_multiplier=args.receive_column_count_multiplier,
                    host_ready_cycle=args.receive_column_host_ready_cycle,
                    online_host_bytes=args.receive_column_host_bytes,
                    online_host_start_cycle=args.receive_column_host_start_cycle, end_cycle=args.receive_end_cycle,
                    pcm_sample_rate=args.receive_column_pcm_rate)
            if args.call_matrix:
                row["call_matrix"] = probe_call_matrix(image.raw,
                    commands=tuple(args.call_command) or DEFAULT_CALL_COMMANDS, steps=args.steps,
                    bit_cycles=args.serial_bit_cycles, start_cycle=args.serial_start_cycle,
                    pin_events=args.pin_event, control_values=dict(args.control_read) if args.control_read else None,
                    control_changes=args.control_change)
            if args.status_matrix:
                row["status_matrix"] = probe_status_matrix(image.raw,
                    command=args.status_command, address=args.status_address,
                    bits=args.status_bit or tuple(range(8)), steps=args.status_steps,
                    bit_cycles=args.serial_bit_cycles, start_cycle=args.serial_start_cycle,
                    transition_cycle=args.status_transition_cycle)
            if args.session_matrix:
                row["session_matrix"] = probe_session_matrix(image.raw,
                    command=args.session_command, final_command=args.session_final_command,
                    bit_cycles=args.serial_bit_cycles, post_bit_cycles=args.session_post_bit_cycles,
                    start_cycle=args.serial_start_cycle, pin_events=args.pin_event,
                    control_values=dict(args.control_read) if args.control_read else None,
                    control_changes=args.control_change)
            if args.receive_entry_matrix:
                row["receive_entry_matrix"] = probe_receive_entry_matrix(image.raw,
                    rxc_half_periods=args.rxc_half_period, bit_cycles=args.serial_bit_cycles,
                    start_cycle=args.serial_start_cycle, receive_trace=args.receive_trace,
                    end_cycle=args.receive_end_cycle)
                if args.receive_interval_cycles:
                    row["interval_candidates"] = probe_interval_candidates(
                        image.raw, tuple(args.receive_interval_cycles), end_cycle=args.receive_end_cycle)
                if args.receive_edge_pattern_hex is not None:
                    row["edge_pattern"] = probe_edge_pattern(
                        image.raw, args.receive_edge_payload,
                        zero_half_period=args.receive_edge_zero_half_period,
                        one_half_period=args.receive_edge_one_half_period,
                        bit_cycles=args.receive_edge_bit_cycles,
                        repeats=args.receive_edge_repeats,
                        stop_cells=args.receive_edge_stop_cells,
                        end_cycle=args.receive_end_cycle)
            reports.append(row)
        comparisons = [{"left_sha256": images[0].sha256, "right_sha256": image.sha256,
                        "different_bytes": sum(a != b for a, b in zip(images[0].raw, image.raw))}
                       for image in images[1:]]
    except OSError:
        parser.exit(1, "Cannot read a supplied private ROM.\n")
    except (UPMS1200Error, ValueError) as exc:
        # A PCM queue can refuse late input mid-run with ValueError; that is
        # an experiment's result, not a traceback.
        parser.exit(1, "%s\n" % exc)
    print(json.dumps({"scope": "UPMS1200 exploration; no analog communications implemented",
                      "images": reports, "comparisons": comparisons}, indent=2))


if __name__ == "__main__":
    main()
