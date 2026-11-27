import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE  # noqa: E402
from protel_emulator.protel_modem_data import RX_STATUS_ENDPOINT  # noqa: E402
from protel_emulator.protel_modem_serial import ProtelAsyncSerialBridge  # noqa: E402
from protel_emulator.protel_observed import DD8822ObservedMachine  # noqa: E402
from protel_emulator.protel_softmodem_tcp import ProtelFirmwareByteSession  # noqa: E402


TX_ENDPOINT = "PORT_D.0@$B9AC"
TX_HELPER_PC = 0xB9AC
STOP_PC = 0x9000


class ObservedFirmwareTransportIntegrationTest(unittest.TestCase):
    """Synthetic-ROM proof of the real DD8822 emulator/transport composition."""

    def make_rom(self, tx_byte=0x4B):
        raw = bytearray([0xFF]) * EPROM_SIZE

        # Production-style external RESET dispatch used by the DD8822 model:
        # $FFEE -> $FE47 -> JMP $8002.
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))

        # A tiny synthetic program emits one async frame. Each bit is loaded
        # into the Port-D latch shape with PD1/PD2 high, then calls the exact
        # $B9AC STA $F3 observation point used by the verified DD8822 image.
        program = bytearray()
        for bit in ProtelAsyncSerialBridge.encode_byte(tx_byte):
            program += bytes((
                0xA9, 0x07 if bit else 0x06,       # LDA #Port-D value
                0x20, TX_HELPER_PC & 0xFF, TX_HELPER_PC >> 8,  # JSR $B9AC
            ))
        program += bytes((0x4C, STOP_PC & 0xFF, STOP_PC >> 8))
        raw[0x0002:0x0002 + len(program)] = program

        # $B9AC: STA $F3 ; RTS. The observer deliberately keys off this real
        # DD8822 transmit write PC, not off a test-only hook.
        helper = TX_HELPER_PC - 0x8000
        raw[helper:helper + 3] = bytes((0x85, 0xF3, 0x60))

        # Stable breakpoint target.
        stop = STOP_PC - 0x8000
        raw[stop:stop + 3] = bytes((0x4C, 0x00, 0x90))
        return bytes(raw)

    def machine(self, tx_byte=0x4B):
        raw = self.make_rom(tx_byte)
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)
        machine = DD8822ObservedMachine(raw)
        machine.memory.modem_data.bind_txd(TX_ENDPOINT, status="experimental")
        machine.memory.modem_data.bind_rxd(
            RX_STATUS_ENDPOINT, status="experimental"
        )
        machine.set_debug(breakpoints=[STOP_PC])
        return machine

    def test_observed_machine_emits_transport_byte_through_real_stack(self):
        machine = self.machine(0x4B)
        session = ProtelFirmwareByteSession(machine)

        self.assertEqual(session.pump(500), b"K")
        snap = machine.snapshot()
        self.assertEqual(snap["txd_candidate"]["valid_frames"], 1)
        self.assertEqual(snap["txd_candidate"]["decoded_hex"], ["4B"])
        self.assertEqual(snap["modem_data"]["tx_forwarded_bits"], 10)
        self.assertEqual(session.snapshot()["tx_transport_bytes"], 1)
        self.assertEqual(machine.stop_reason, "")

    def test_transport_rx_byte_reaches_bound_status_overlay_on_real_bus(self):
        machine = self.machine()
        session = ProtelFirmwareByteSession(machine)
        expected = ProtelAsyncSerialBridge.encode_byte(0x41)

        self.assertEqual(session.receive(b"A"), 1)
        self.assertEqual(len(machine.memory.devices.modem.rxd_bits), 10)

        seen = []
        for _ in expected:
            visible = machine.memory[0x0010]
            seen.append(1 if visible & 0x08 else 0)

        self.assertEqual(seen, expected)
        self.assertEqual(len(machine.memory.devices.modem.rxd_bits), 0)
        data = machine.memory.modem_data.snapshot()
        self.assertEqual(data["rx_sampled_bits"], 10)
        self.assertEqual(data["rx_status_overlays"], 10)
        self.assertEqual(session.snapshot()["rx_transport_bytes"], 1)


if __name__ == "__main__":
    unittest.main()
