"""Observe DD8822's XNet UART writes, separately from the PD0 serial helper.

The XNet packet builder at $B162 calls $B377 -> $B5A2. That transmitter
queues an inverted byte in $02F9 and its NMI routine drives PB3: start at
$B6F0, data/stop at $B706/$B70A. The receive helper at $B561 samples PC0
at $B67C/$B6AC/$B71F. This is firmware evidence, not verified PCB wiring.

Observation never clocks the CPU, injects interrupts, changes pins, or
forwards bits into a bound modem. In particular it does not silently route
these bits through the older PD0/$0010.3 transport experiment.
"""

from collections import deque

from .protel_hw import REG_PORT_B
from .protel_modem_serial import ProtelAsyncSerialBridge


TX_START_PC = 0xB6F0
TX_DATA_PCS = frozenset((0xB706, 0xB70A))
RX_SAMPLE_PC = 0xB6AC


class DD8822XnetUARTObserver:
    def __init__(self, trace=None, history=64):
        self.trace = trace if trace is not None else []
        self.pending = []
        self.frames = deque(maxlen=max(1, int(history)))
        self.total_frames = 0
        self.valid_frames = 0
        self.framing_errors = 0
        self.incomplete_frames = 0
        self.orphan_bits = 0

    def observe_instruction(self, pc, events):
        pc = int(pc, 16) if isinstance(pc, str) else int(pc)
        if pc != TX_START_PC and pc not in TX_DATA_PCS:
            return 0
        writes = [e for e in events if e.get("kind") == "ctu-write"
                  and e.get("address") == REG_PORT_B]
        if not writes:
            return 0
        bit = (int(writes[-1]["value"]) >> 3) & 1
        if pc == TX_START_PC:
            if self.pending:
                self.incomplete_frames += 1
            self.pending = [bit]
        elif self.pending:
            self.pending.append(bit)
        else:
            self.orphan_bits += 1
            return 1
        if len(self.pending) == 10:
            row = ProtelAsyncSerialBridge.decode_frame(self.pending)
            self.pending = []
            self.total_frames += 1
            self.valid_frames += int(row["valid"])
            self.framing_errors += int(not row["valid"])
            self.frames.append(row)
            self.trace.append({"kind": "dd8822-xnet-uart-frame",
                               "status": "firmware-inferred", **row})
        return 1

    def snapshot(self):
        return {
            "status": "firmware-inferred",
            "tx_candidate": "PORT_B.3",
            "rx_candidate": "PORT_C.0",
            "tx_helper": "B5A2",
            "rx_helper": "B561",
            "interrupt": "NMI; external clock/status decode unresolved",
            "behavior_changed": False,
            "total_frames": self.total_frames,
            "valid_frames": self.valid_frames,
            "framing_errors": self.framing_errors,
            "incomplete_frames": self.incomplete_frames,
            "orphan_bits": self.orphan_bits,
            "pending_bits": list(self.pending),
            "decoded_hex": ["%02X" % r["value"] for r in self.frames if r["valid"]],
            "physical_wiring_verified": False,
        }
