#!/usr/bin/env python3
"""DPSK reference PCM or actual-ROM control experiments; no full modem call."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from protel_emulator.upms1200 import UPMS1200Error
from protel_emulator.upms1200_dpsk_control import probe_dpsk_control, validate_dpsk_control_options
from protel_emulator.upms1200_dpsk_pcm import probe_dpsk_pcm


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--control', action='store_true', help='paired actual-ROM status sequence; no PCM')
    parser.add_argument('--rom', action='append', default=[], help='private exact image, only with --control; max two')
    parser.add_argument('--payload-hex', help='PCM reference payload, default hello; 1..1024 bytes')
    parser.add_argument('--channel', choices=('originate', 'answer'))
    parser.add_argument('--rate', type=int, help='PCM rate 8000/16000/48000')
    parser.add_argument('--chunk-samples', type=int, help='PCM chunk 1..1600, default 160')
    parser.add_argument('--carrier-phase', type=float, help='unknown TX phase radians, within +/-2pi')
    parser.add_argument('--invert-polarity', action='store_true')
    parser.add_argument('--stop-bits', type=int, choices=(1, 2), help='PCM transmit stop bits, default 2 (the 1D board sends 11-bit characters)')
    parser.add_argument('--transition-cycle', type=int, help='control status change 2300000..2500000')
    parser.add_argument('--end-cycle', type=int, help='control checkpoint 3500000..4000000')
    parser.add_argument('--steps', type=int, help='control budget 1..2000000 per case')
    args = parser.parse_args(argv)
    pcm_options = (args.payload_hex, args.channel, args.rate, args.chunk_samples, args.carrier_phase,
                   args.stop_bits)
    control_options = (args.transition_cycle, args.end_cycle, args.steps)
    try:
        if args.control:
            if not 1 <= len(args.rom) <= 2 or any(v is not None for v in pcm_options) or args.invert_polarity:
                parser.error('--control needs one/two ROMs and cannot use PCM options')
            transition = 2350000 if args.transition_cycle is None else args.transition_cycle
            end = 3600000 if args.end_cycle is None else args.end_cycle
            steps = 2000000 if args.steps is None else args.steps
            validate_dpsk_control_options(transition, end, steps)
            images = []
            for filename in args.rom:
                with open(filename, 'rb') as source:
                    raw = source.read(32769)
                images.append(probe_dpsk_control(raw, transition_cycle=transition,
                                                end_cycle=end, checkpoint_steps=steps))
            result = {'mode': 'control', 'images': images}
        else:
            if args.rom or any(v is not None for v in control_options):
                parser.error('ROMs and control deadlines require --control')
            payload = b'hello' if args.payload_hex is None else bytes.fromhex(args.payload_hex)
            result = {'mode': 'pcm', **probe_dpsk_pcm(payload,
                channel='originate' if args.channel is None else args.channel,
                sample_rate=8000 if args.rate is None else args.rate,
                chunk_samples=160 if args.chunk_samples is None else args.chunk_samples,
                carrier_phase=0 if args.carrier_phase is None else args.carrier_phase,
                invert_polarity=args.invert_polarity,
                stop_bits=2 if args.stop_bits is None else args.stop_bits)}
    except (UPMS1200Error, ValueError) as exc:
        parser.error(str(exc))
    except OSError:
        parser.error('private ROM could not be read')
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
