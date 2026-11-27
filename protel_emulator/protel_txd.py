"""Observer for DD8822's firmware-generated Port-D bit stream.

Static analysis of the verified DD8822 image identifies a transmit helper at
$B98C.  It emits ten iterations and writes the resulting bit to PORT_D at
$B9AC while preserving the other Port-D bits.  The shape is consistent with a
10-bit asynchronous frame: start, eight LSB-first data bits, stop.

This module deliberately stops at *firmware observation*.  Reconstructing the
byte stream is useful evidence for the eventual modem bridge, but it does not
by itself prove that physical PD0 is wired to SSI 73K212L TXD on the Protel
PCB.  An optional candidate sink may receive each observed bit; the board's
modem data-plane boundary itself decides whether that bit is merely recorded
or is allowed through an explicit experimental/verified binding.
"""

from __future__ import annotations

from collections import deque

from .protel_hw import REG_PORT_D


TX_WRITE_PC = 0xB9AC
TX_BIT_MASK = 0x01
FRAME_BITS = 10
STATUS = "firmware-inferred"


class DD8822TxCandidateObserver:
    """Reconstruct candidate async bytes from DD8822's $B9AC PD0 writes."""

    def __init__(self, trace=None, history=64, candidate_sink=None):
        self.trace = trace if trace is not None else []
        self.candidate_sink = candidate_sink
        self.bits = []
        self.frames = deque(maxlen=max(1, int(history)))
        self.bytes = deque(maxlen=max(1, int(history)))
        self.total_bits = 0
        self.total_frames = 0
        self.valid_frames = 0
        self.framing_errors = 0
        self.sink_events = 0

    @staticmethod
    def _pc(pc):
        if isinstance(pc, str):
            text = pc.strip().lower().replace("0x", "")
            return int(text, 16) & 0xFFFF
        return int(pc) & 0xFFFF

    def observe_instruction(self, pc, events):
        """Consume bus events caused by one completed CPU instruction."""
        if self._pc(pc) != TX_WRITE_PC:
            return 0

        writes = [
            event for event in events
            if event.get("kind") == "ctu-write"
            and int(event.get("address", -1)) == REG_PORT_D
        ]
        if not writes:
            return 0

        # $B9AC is one STA $F3 instruction, therefore normally one event. Use
        # the final event defensively if instrumentation ever emits more than
        # one representation of that write.
        value = int(writes[-1].get("value", 0)) & 0xFF
        bit = 1 if value & TX_BIT_MASK else 0
        self.bits.append(bit)
        self.total_bits += 1
        self.trace.append({
            "kind": "dd8822-tx-candidate-bit",
            "status": STATUS,
            "pc": "%04X" % TX_WRITE_PC,
            "bit": bit,
            "index": (self.total_bits - 1) % FRAME_BITS,
            "port_value": value,
        })

        # Passing the bit to a candidate sink does not itself assert wiring.
        # Protel73K212LDataPlane records it while unwired and only forwards it
        # to the modem when an explicit binding has been enabled.
        if self.candidate_sink is not None:
            self.candidate_sink(bit, source="PORT_D.0@$B9AC")
            self.sink_events += 1

        if len(self.bits) >= FRAME_BITS:
            frame = self.bits[:FRAME_BITS]
            del self.bits[:FRAME_BITS]
            self._complete_frame(frame)
        return 1

    def _complete_frame(self, frame):
        frame = [1 if bit else 0 for bit in frame]
        self.total_frames += 1
        start_ok = frame[0] == 0
        stop_ok = frame[-1] == 1
        value = sum((frame[1 + i] & 1) << i for i in range(8))
        valid = start_ok and stop_ok
        if valid:
            self.valid_frames += 1
            self.bytes.append(value)
        else:
            self.framing_errors += 1

        row = {
            "frame": list(frame),
            "value": value,
            "hex": "%02X" % value,
            "start_ok": start_ok,
            "stop_ok": stop_ok,
            "valid": valid,
        }
        self.frames.append(row)
        self.trace.append({
            "kind": "dd8822-tx-candidate-frame",
            "status": STATUS,
            **row,
        })

    def snapshot(self):
        return {
            "status": STATUS,
            "source_pc": "%04X" % TX_WRITE_PC,
            "port": "PORT_D",
            "bit": 0,
            "interpretation": (
                "DD8822 firmware emits ten-bit serial-shaped frames through "
                "PD0 here; physical PD0->73K212L TXD wiring remains unproven"
            ),
            "behavior_changed": False,
            "candidate_sink_attached": self.candidate_sink is not None,
            "sink_events": self.sink_events,
            "total_bits": self.total_bits,
            "pending_bits": list(self.bits),
            "total_frames": self.total_frames,
            "valid_frames": self.valid_frames,
            "framing_errors": self.framing_errors,
            "decoded_bytes": list(self.bytes),
            "decoded_hex": ["%02X" % value for value in self.bytes],
            "frames": list(self.frames),
        }
