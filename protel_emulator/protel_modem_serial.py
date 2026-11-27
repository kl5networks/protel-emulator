"""Byte/bit codec between DD8822's digital modem boundary and Softmodem.

Asterisk's app_softmodem already owns modulation, carrier training and audio.
The firmware emulator should therefore meet it at the same byte-oriented TCP
boundary used by the measured Protel simulator rather than synthesizing Bell
103/212 waveforms itself.

This module provides only that digital conversion:

* firmware-side TXD bits already accepted by ``Protel73K212LDataPlane`` are
  reconstructed as 10-bit asynchronous frames (start, 8 LSB-first, stop) and
  exposed as bytes;
* inbound bytes are expanded into the same 10-bit framing and queued at the
  modem RXD chip boundary;
* partial frames survive across calls and framing errors are surfaced rather
  than silently converted.

Whether DD8822 PD0/$0010.3 are physically the correct TXD/RXD wires remains a
separate explicit binding decision in ``protel_modem_data``.
"""

from __future__ import annotations

from collections import deque

from .protel_modem_data import Protel73K212LDataPlane


FRAME_BITS = 10


class ProtelAsyncSerialBridge:
    """Convert raw modem TXD/RXD bit queues to/from byte-oriented transport."""

    def __init__(self, data_plane: Protel73K212LDataPlane, trace=None):
        self.data_plane = data_plane
        self.trace = trace if trace is not None else []
        self.tx_pending = []
        self.tx_bytes = deque()
        self.tx_frames = 0
        self.tx_valid_frames = 0
        self.tx_framing_errors = 0
        self.rx_bytes = 0
        self.rx_bits = 0

    @staticmethod
    def encode_byte(value):
        value = int(value) & 0xFF
        return [0] + [((value >> i) & 1) for i in range(8)] + [1]

    @staticmethod
    def decode_frame(frame):
        bits = [1 if int(bit) else 0 for bit in frame]
        if len(bits) != FRAME_BITS:
            raise ValueError("async serial frame must contain exactly 10 bits")
        value = sum((bits[1 + i] & 1) << i for i in range(8))
        return {
            "bits": bits,
            "value": value,
            "start_ok": bits[0] == 0,
            "stop_ok": bits[-1] == 1,
            "valid": bits[0] == 0 and bits[-1] == 1,
        }

    def collect_txd(self, limit_bits=None):
        """Drain modem TXD bits and accumulate complete candidate bytes."""
        bits = self.data_plane.modem.drain_txd(limit_bits)
        self.tx_pending.extend(bits)
        completed = []
        while len(self.tx_pending) >= FRAME_BITS:
            frame = self.tx_pending[:FRAME_BITS]
            del self.tx_pending[:FRAME_BITS]
            row = self.decode_frame(frame)
            self.tx_frames += 1
            if row["valid"]:
                self.tx_valid_frames += 1
                self.tx_bytes.append(row["value"])
                completed.append(row["value"])
            else:
                self.tx_framing_errors += 1
            self.trace.append({
                "kind": "protel-modem-serial-tx-frame",
                "frame": row["bits"],
                "value": row["value"],
                "valid": row["valid"],
                "start_ok": row["start_ok"],
                "stop_ok": row["stop_ok"],
            })
        return completed

    def drain_tx_bytes(self, limit=None):
        """Collect current TXD bits, then return decoded transport bytes."""
        self.collect_txd()
        count = len(self.tx_bytes) if limit is None else min(
            len(self.tx_bytes), max(0, int(limit))
        )
        return bytes(self.tx_bytes.popleft() for _ in range(count))

    def feed_rx_bytes(self, data, source="byte-transport"):
        """Expand byte-oriented transport data into chip-side RXD frames."""
        raw = bytes(data)
        bits = []
        for value in raw:
            bits.extend(self.encode_byte(value))
        if bits:
            self.data_plane.feed_modem_rxd(bits, source=source)
        self.rx_bytes += len(raw)
        self.rx_bits += len(bits)
        self.trace.append({
            "kind": "protel-modem-serial-rx-bytes",
            "bytes": len(raw),
            "bits": len(bits),
            "source": str(source),
        })
        return len(raw)

    def snapshot(self):
        return {
            "tx_pending_bits": list(self.tx_pending),
            "tx_queued_bytes": len(self.tx_bytes),
            "tx_frames": self.tx_frames,
            "tx_valid_frames": self.tx_valid_frames,
            "tx_framing_errors": self.tx_framing_errors,
            "rx_bytes": self.rx_bytes,
            "rx_bits": self.rx_bits,
            "transport": "byte-oriented; intended attachment point for app_softmodem TCP",
            "analog_modem": "external app_softmodem/Asterisk responsibility",
        }
