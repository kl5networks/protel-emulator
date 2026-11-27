import asyncio
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_board_devices import ProtelBoardDevices  # noqa: E402
from protel_emulator.protel_modem_data import RX_STATUS_ENDPOINT  # noqa: E402
from protel_emulator.protel_modem_serial import ProtelAsyncSerialBridge  # noqa: E402
from protel_emulator.protel_softmodem_tcp import (  # noqa: E402
    ProtelFirmwareByteSession,
    ProtelSoftmodemTCPServer,
    ProtelSoftmodemTransportError,
)


class FakeFirmwareMachine:
    def __init__(self, tx_byte=None):
        self.trace = []
        self.devices = ProtelBoardDevices(self.trace)
        self.memory = SimpleNamespace(
            devices=self.devices,
            modem_data=self.devices.modem_data,
        )
        self.tx_byte = tx_byte
        self.emitted = False
        self.steps = 0

    def step(self, count):
        self.steps += int(count)
        if self.tx_byte is not None and not self.emitted:
            for bit in ProtelAsyncSerialBridge.encode_byte(self.tx_byte):
                self.devices.modem_data.observe_firmware_txd(
                    bit, source="fake-firmware"
                )
            self.emitted = True
        return "step limit"


class FirmwareByteSessionTest(unittest.TestCase):
    def test_session_pumps_firmware_bits_to_transport_bytes(self):
        machine = FakeFirmwareMachine(tx_byte=0x4B)
        machine.devices.modem_data.bind_txd(
            "PORT_D.0@$B9AC", status="experimental"
        )
        machine.devices.modem_data.bind_rxd(
            RX_STATUS_ENDPOINT, status="experimental"
        )
        session = ProtelFirmwareByteSession(machine)
        self.assertEqual(session.pump(100), b"K")
        snap = session.snapshot()
        self.assertEqual(snap["tx_transport_bytes"], 1)
        self.assertEqual(snap["pumps"], 1)
        self.assertTrue(snap["bindings_ready"])
        self.assertEqual(machine.steps, 100)

    def test_session_receive_expands_transport_bytes_to_modem_rxd_bits(self):
        machine = FakeFirmwareMachine()
        machine.devices.modem_data.bind_txd(
            "PORT_D.0@$B9AC", status="experimental"
        )
        machine.devices.modem_data.bind_rxd(
            RX_STATUS_ENDPOINT, status="experimental"
        )
        session = ProtelFirmwareByteSession(machine)
        self.assertEqual(session.receive(b"A"), 1)
        self.assertEqual(
            list(machine.devices.modem.rxd_bits),
            ProtelAsyncSerialBridge.encode_byte(0x41),
        )
        self.assertEqual(session.snapshot()["rx_transport_bytes"], 1)

    def test_session_refuses_pump_or_receive_after_binding_loss(self):
        machine = FakeFirmwareMachine()
        machine.devices.modem_data.bind_txd(
            "PORT_D.0@$B9AC", status="experimental"
        )
        machine.devices.modem_data.bind_rxd(
            RX_STATUS_ENDPOINT, status="experimental"
        )
        session = ProtelFirmwareByteSession(machine)
        machine.devices.modem_data.unbind_rxd()
        self.assertFalse(session.bindings_ready())
        with self.assertRaises(ProtelSoftmodemTransportError):
            session.pump(10)
        with self.assertRaises(ProtelSoftmodemTransportError):
            session.receive(b"A")
        self.assertEqual(machine.steps, 0)


class SoftmodemTCPServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_loopback_server_emits_firmware_byte_and_accepts_rx_byte(self):
        machine = FakeFirmwareMachine(tx_byte=0x51)
        machine.devices.modem_data.bind_txd(
            "PORT_D.0@$B9AC", status="experimental"
        )
        machine.devices.modem_data.bind_rxd(
            RX_STATUS_ENDPOINT, status="experimental"
        )
        session = ProtelFirmwareByteSession(machine)
        server = ProtelSoftmodemTCPServer(
            session,
            host="127.0.0.1",
            port=0,
            instruction_batch=10,
            poll_seconds=0.002,
        )
        port = await server.start()
        self.assertGreater(port, 0)

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            got = await asyncio.wait_for(reader.readexactly(1), timeout=1.0)
            self.assertEqual(got, b"Q")

            writer.write(b"A")
            await writer.drain()
            for _ in range(100):
                if len(machine.devices.modem.rxd_bits) >= 10:
                    break
                await asyncio.sleep(0.005)
            self.assertEqual(
                list(machine.devices.modem.rxd_bits)[:10],
                ProtelAsyncSerialBridge.encode_byte(0x41),
            )
            self.assertTrue(server.snapshot()["client_active"])
        finally:
            writer.close()
            await writer.wait_closed()
            for _ in range(100):
                if not server.client_active:
                    break
                await asyncio.sleep(0.005)
            await server.stop()

        self.assertFalse(server.snapshot()["listening"])
        self.assertEqual(server.snapshot()["connections"], 1)

    async def test_invalidate_closes_listener_and_stops_active_firmware_pumps(self):
        machine = FakeFirmwareMachine()
        machine.devices.modem_data.bind_txd(
            "PORT_D.0@$B9AC", status="experimental"
        )
        machine.devices.modem_data.bind_rxd(
            RX_STATUS_ENDPOINT, status="experimental"
        )
        session = ProtelFirmwareByteSession(machine)
        server = ProtelSoftmodemTCPServer(
            session,
            host="127.0.0.1",
            port=0,
            instruction_batch=7,
            poll_seconds=0.002,
        )
        port = await server.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            for _ in range(100):
                if machine.steps:
                    break
                await asyncio.sleep(0.005)
            self.assertGreater(machine.steps, 0)
            before = machine.steps
            self.assertTrue(server.invalidate("test machine replacement"))
            self.assertFalse(server.snapshot()["listening"])
            self.assertTrue(server.snapshot()["invalidated"])

            for _ in range(100):
                if not server.client_active:
                    break
                await asyncio.sleep(0.005)
            stopped_at = machine.steps
            await asyncio.sleep(0.03)
            self.assertEqual(machine.steps, stopped_at)
            self.assertGreaterEqual(stopped_at, before)

            with self.assertRaises((ConnectionRefusedError, OSError)):
                await asyncio.open_connection("127.0.0.1", port)
            with self.assertRaises(ProtelSoftmodemTransportError):
                await server.start()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            await server.stop()

    async def test_unbinding_active_candidate_disconnects_before_next_pump(self):
        machine = FakeFirmwareMachine()
        machine.devices.modem_data.bind_txd(
            "PORT_D.0@$B9AC", status="experimental"
        )
        machine.devices.modem_data.bind_rxd(
            RX_STATUS_ENDPOINT, status="experimental"
        )
        session = ProtelFirmwareByteSession(machine)
        server = ProtelSoftmodemTCPServer(
            session,
            host="127.0.0.1",
            port=0,
            instruction_batch=5,
            poll_seconds=0.002,
        )
        port = await server.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            for _ in range(100):
                if machine.steps:
                    break
                await asyncio.sleep(0.005)
            self.assertGreater(machine.steps, 0)
            machine.devices.modem_data.unbind_rxd()
            steps_at_unbind = machine.steps

            for _ in range(100):
                if not server.client_active:
                    break
                await asyncio.sleep(0.005)
            self.assertFalse(server.client_active)
            stopped_at = machine.steps
            await asyncio.sleep(0.03)
            self.assertEqual(machine.steps, stopped_at)
            self.assertGreaterEqual(stopped_at, steps_at_unbind)
            self.assertEqual(server.snapshot()["binding_disconnects"], 1)
            self.assertFalse(server.snapshot()["session"]["bindings_ready"])
            self.assertEqual(await asyncio.wait_for(reader.read(1), timeout=1.0), b"")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            await server.stop()

    async def test_binding_loss_at_worker_preflight_is_recorded_without_cpu_work(self):
        machine = FakeFirmwareMachine()
        machine.devices.modem_data.bind_txd('PORT_D.0@$B9AC', status='experimental')
        machine.devices.modem_data.bind_rxd(RX_STATUS_ENDPOINT, status='experimental')
        session = ProtelFirmwareByteSession(machine)
        pump = session.pump

        def lose_binding(batch):
            machine.devices.modem_data.unbind_rxd()
            return pump(batch)

        session.pump = lose_binding
        server = ProtelSoftmodemTCPServer(session, host='127.0.0.1', port=0,
                                         instruction_batch=5, poll_seconds=0.002)
        port = await server.start()
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        try:
            self.assertEqual(await asyncio.wait_for(reader.read(1), 1), b'')
            self.assertFalse(server.client_active)
            self.assertEqual(machine.steps, 0)
            self.assertEqual(server.snapshot()['binding_disconnects'], 1)
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()


if __name__ == "__main__":
    unittest.main()
