"""Passive decode of the digits DD8822 dials onto the line.

The firmware's tone dialer is $F735..$F75F (found 2026-10-05, the first
emulated outgoing call): it puts the CTU into communication mode 7, DTMF
($F7 = $67), with a column period from the ROM table at $F776,X in $F6 and a
row period from $F766,X in $F4 ($F5 zero), X being the digit's code; $F82E
drops the mode again ($F7 = $60). On the reference ROM both bursts and gaps
are 80 ms.

The two tables are standard DTMF, fourth column included: the four row
periods and four column periods each step by the ratio between neighbouring
DTMF frequencies (697/770/852/941 and 1209/1336/1477/1633 Hz -- period times
frequency is ~68,000 for all eight), and code 1-9 sit at their digits, 10 is
0, 0 is *, 15 is #, 11-14 are A-D. So a burst is decoded from the (row,
column) pair the firmware wrote, in the firmware's own table, not from a
frequency the emulator would have to synthesise.

Observation only: nothing here changes CPU state. The tones themselves are
rendered onto the line by the transmitter (protel_modem_tx), from the same
registers, via tone_pair().
"""

from collections import deque

from .virtual_audio import CPU_HZ

REG_ROW, REG_COLUMN, REG_CONTROL = 0xF4, 0xF6, 0xF7
DTMF_MODE = 7

# $F766 and $F776 on the reference ROM, indexed by digit code.
ROW_PERIODS = bytes.fromhex("48626262585858505050486258504848")
COLUMN_PERIODS = bytes.fromhex("3838332e38332e38332e33292929292e")
CODE_KEYS = "*1234567890ABCD#"
KEYS = {(ROW_PERIODS[c], COLUMN_PERIODS[c]): CODE_KEYS[c] for c in range(16)}
# The standard tone each period stands for. A period the tables do not hold
# (never written by the reference ROM) is converted with the tables' own
# constant: period x frequency ~= 68,000.
ROW_HZ = {0x62: 697, 0x58: 770, 0x50: 852, 0x48: 941}
COLUMN_HZ = {0x38: 1209, 0x33: 1336, 0x2E: 1477, 0x29: 1633}
PERIOD_HZ_CONSTANT = 68000


def tone_pair(row_period, column_period):
    """(row Hz, column Hz) for the periods in $F4 and $F6, or None for a zero period."""
    row_period &= 0xFF
    column_period &= 0xFF
    if not row_period or not column_period:
        return None
    return (ROW_HZ.get(row_period, round(PERIOD_HZ_CONSTANT / row_period)),
            COLUMN_HZ.get(column_period, round(PERIOD_HZ_CONSTANT / column_period)))


class DD8822DtmfObserver:
    def __init__(self):
        self.row = None
        self.column = None
        self.mode = 0
        self.current = None
        self.digits = ""
        self.bursts = deque(maxlen=32)
        self.unknown = 0

    def observe(self, events, cpu):
        for event in events:
            if event.get("kind") != "ctu-write":
                continue
            address, value = event.get("address"), event.get("value")
            if value is None:
                continue
            if address == REG_ROW:
                self.row = value
            elif address == REG_COLUMN:
                self.column = value
            elif address == REG_CONTROL:
                mode = value & 7
                if mode == DTMF_MODE and self.mode != DTMF_MODE:
                    key = KEYS.get((self.row, self.column))
                    if key is None:
                        self.unknown += 1
                    self.current = {"key": key or "?", "row": "%02X" % (self.row or 0),
                                    "column": "%02X" % (self.column or 0),
                                    "start_cycle": cpu.processorCycles}
                elif mode != DTMF_MODE and self.mode == DTMF_MODE and self.current is not None:
                    burst = self.current
                    burst["ms"] = round((cpu.processorCycles - burst["start_cycle"]) * 1000 / CPU_HZ)
                    self.bursts.append(burst)
                    self.digits = (self.digits + burst["key"])[-64:]
                    self.current = None
                self.mode = mode

    def snapshot(self):
        return {"status": "experimental: decoded from the firmware's DTMF tables",
                "source": "CTU mode 7 ($F7), row $F4, column $F6",
                "digits": self.digits, "in_burst": self.current is not None,
                "bursts": [dict(b) for b in self.bursts], "unknown_pairs": self.unknown,
                "line_audio": "rendered by the line transmitter (modem_tx) when it is enabled",
                "physical_tone_verified": False}
