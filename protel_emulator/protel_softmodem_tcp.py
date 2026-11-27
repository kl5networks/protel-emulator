"""Byte-oriented TCP attachment for DD8822 and Asterisk app_softmodem.

The existing software-only modem bench uses app_softmodem as a TCP-to-audio
modem.  The measured protocol simulator simply listens on a TCP socket and
exchanges XNet bytes.  This module gives the firmware emulator the same digital
attachment point without moving analog modem behavior into Python:

    DD8822 -> candidate TXD binding -> 73K212L data plane -> 8N1 decoder
           -> TCP -> originating app_softmodem -> Asterisk audio -> manager

and the reverse direction:

    TCP bytes from app_softmodem -> 8N1 encoder -> 73K212L RXD queue
           -> explicitly bound firmware RX candidate

The listener defaults to loopback and accepts only one active client.  It does
not enable candidate TXD/RXD bindings automatically; the Virtual Phone sandbox
must opt into those separately.

A listener is tied to one specific firmware-machine instance. Runtime code may
call :meth:`invalidate` synchronously when that machine is cleared/replaced.
This immediately closes the accepting socket; an active handler notices the
invalidated flag before the next firmware pump and disconnects.  A ROM upload
or reboot can therefore never leave an old listener advancing stale firmware.

The active handler also re-checks TXD/RXD bindings before accepting bytes or
advancing firmware.  Removing either binding is therefore an immediate safety
boundary rather than merely changing how a still-running session behaves.
"""

from __future__ import annotations

import asyncio
import time


DEFAULT_HOST = "127.0.0.1"
DEFAULT_INSTRUCTION_BATCH = 500
DEFAULT_POLL_SECONDS = 0.005
MAX_INSTRUCTION_BATCH = 10000


class ProtelSoftmodemTransportError(ValueError):
    pass


class ProtelFirmwareByteSession:
    """Synchronous firmware/byte pump used by the async TCP listener."""

    def __init__(self, machine, trace=None):
        self.machine = machine
        self.trace = trace if trace is not None else getattr(machine, "trace", [])
        memory = getattr(machine, "memory", None)
        devices = getattr(memory, "devices", None)
        self.serial = getattr(devices, "modem_serial", None)
        self.data_plane = getattr(memory, "modem_data", None)
        if self.serial is None or self.data_plane is None:
            raise ProtelSoftmodemTransportError(
                "firmware machine does not expose the Protel modem serial/data boundary"
            )
        self.rx_transport_bytes = 0
        self.tx_transport_bytes = 0
        self.pumps = 0
        self.last_step_reason = None

    def bindings_ready(self):
        """True only while both explicitly selected firmware candidates exist."""
        return (
            self.data_plane.tx_binding is not None and
            self.data_plane.rx_binding is not None
        )

    def require_bindings(self):
        missing = []
        if self.data_plane.tx_binding is None:
            missing.append("TXD")
        if self.data_plane.rx_binding is None:
            missing.append("RXD")
        if missing:
            raise ProtelSoftmodemTransportError(
                "active Softmodem transport requires explicit %s binding(s)"
                % "/".join(missing)
            )
        return True

    def receive(self, data, source="softmodem-tcp"):
        self.require_bindings()
        raw = bytes(data)
        if raw:
            self.serial.feed_rx_bytes(raw, source=source)
            self.rx_transport_bytes += len(raw)
            self.trace.append({
                "kind": "protel-softmodem-rx",
                "bytes": len(raw),
                "source": str(source),
            })
        return len(raw)

    def pump(self, instructions=DEFAULT_INSTRUCTION_BATCH):
        self.require_bindings()
        try:
            instructions = int(instructions)
        except (TypeError, ValueError) as exc:
            raise ProtelSoftmodemTransportError(
                "instruction batch must be an integer"
            ) from exc
        if not 1 <= instructions <= MAX_INSTRUCTION_BATCH:
            raise ProtelSoftmodemTransportError(
                "instruction batch must be 1..%d" % MAX_INSTRUCTION_BATCH
            )
        self.last_step_reason = self.machine.step(instructions)
        self.pumps += 1
        out = self.serial.drain_tx_bytes()
        self.tx_transport_bytes += len(out)
        if out:
            self.trace.append({
                "kind": "protel-softmodem-tx",
                "bytes": len(out),
            })
        return out

    def snapshot(self):
        return {
            "pumps": self.pumps,
            "last_step_reason": self.last_step_reason,
            "rx_transport_bytes": self.rx_transport_bytes,
            "tx_transport_bytes": self.tx_transport_bytes,
            "bindings_ready": self.bindings_ready(),
            "serial": self.serial.snapshot(),
            "data_plane": self.data_plane.snapshot(),
        }


class ProtelSoftmodemTCPServer:
    """Single-client loopback TCP server for an originating app_softmodem."""

    def __init__(self, session: ProtelFirmwareByteSession,
                 host=DEFAULT_HOST, port=0,
                 instruction_batch=DEFAULT_INSTRUCTION_BATCH,
                 poll_seconds=DEFAULT_POLL_SECONDS,
                 trace=None):
        self.session = session
        self.host = str(host or DEFAULT_HOST)
        self.port = int(port)
        self.instruction_batch = max(
            1, min(int(instruction_batch), MAX_INSTRUCTION_BATCH)
        )
        self.poll_seconds = max(0.001, float(poll_seconds))
        self.trace = trace if trace is not None else session.trace
        self.server = None
        self.bound_port = None
        self.client_active = False
        self.connections = 0
        self.rejected_connections = 0
        self.started_at = None
        self.invalidated = False
        self.invalidate_reason = ""
        self.binding_disconnects = 0

    async def start(self):
        if self.invalidated:
            raise ProtelSoftmodemTransportError(
                "cannot restart an invalidated firmware listener"
            )
        if self.server is not None:
            return self.bound_port
        self.server = await asyncio.start_server(
            self._handle_client, self.host, self.port
        )
        sock = self.server.sockets[0]
        self.bound_port = int(sock.getsockname()[1])
        self.started_at = time.time()
        self.trace.append({
            "kind": "protel-softmodem-listen",
            "host": self.host,
            "port": self.bound_port,
        })
        return self.bound_port

    def invalidate(self, reason="firmware machine replaced"):
        """Synchronously make this listener incapable of pumping its machine.

        ``asyncio.Server.close()`` is intentionally synchronous.  Calling it
        from the runtime's machine setter immediately stops new accepts even
        though ``wait_closed()`` must be awaited later.  Active handlers also
        check ``invalidated`` before accepting bytes or executing another CPU
        batch, so the stale machine cannot advance after this method returns.
        """
        if self.invalidated:
            return False
        self.invalidated = True
        self.invalidate_reason = str(reason or "firmware machine replaced")
        server = self.server
        if server is not None:
            server.close()
        self.trace.append({
            "kind": "protel-softmodem-invalidate",
            "reason": self.invalidate_reason,
        })
        return True

    async def stop(self):
        server = self.server
        self.server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        self.trace.append({"kind": "protel-softmodem-stop"})

    def _bindings_ready(self, peer):
        if self.session.bindings_ready():
            return True
        self.binding_disconnects += 1
        self.trace.append({
            "kind": "protel-softmodem-binding-lost",
            "peer": repr(peer),
            "disconnects": self.binding_disconnects,
            "data_plane": self.session.data_plane.snapshot(),
        })
        return False

    async def _handle_client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        if self.invalidated:
            writer.close()
            await writer.wait_closed()
            return
        if self.client_active:
            self.rejected_connections += 1
            writer.close()
            await writer.wait_closed()
            self.trace.append({
                "kind": "protel-softmodem-reject",
                "peer": repr(peer),
                "reason": "one active client already connected",
            })
            return
        if not self._bindings_ready(peer):
            writer.close()
            await writer.wait_closed()
            return

        self.client_active = True
        self.connections += 1
        self.trace.append({
            "kind": "protel-softmodem-connect",
            "peer": repr(peer),
        })
        try:
            while not self.invalidated:
                if not self._bindings_ready(peer):
                    break
                data = None
                try:
                    data = await asyncio.wait_for(
                        reader.read(4096), timeout=self.poll_seconds
                    )
                except asyncio.TimeoutError:
                    pass

                if self.invalidated or not self._bindings_ready(peer):
                    break
                if data == b"":
                    break
                if data:
                    self.session.receive(data, source="softmodem-tcp")

                # Check invalidation and bindings a final time immediately
                # before CPU work. This closes the race where firmware is
                # rebooted or a candidate is unbound after socket input arrives
                # but before the background Py65 batch starts.
                if self.invalidated or not self._bindings_ready(peer):
                    break
                out = await asyncio.to_thread(
                    self.session.pump, self.instruction_batch
                )
                if self.invalidated or not self._bindings_ready(peer):
                    break
                if out:
                    writer.write(out)
                    await writer.drain()
        except ProtelSoftmodemTransportError:
            # Bindings can disappear between the event-loop check and the
            # worker's own preflight. Record that disconnect exactly once;
            # unrelated transport errors still propagate.
            if not self.invalidated and self._bindings_ready(peer):
                raise
        finally:
            self.client_active = False
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            self.trace.append({
                "kind": "protel-softmodem-disconnect",
                "peer": repr(peer),
                "invalidated": self.invalidated,
                "bindings_ready": self.session.bindings_ready(),
            })

    def snapshot(self):
        return {
            "listening": self.server is not None and not self.invalidated,
            "host": self.host,
            "port": self.bound_port,
            "client_active": self.client_active,
            "connections": self.connections,
            "rejected_connections": self.rejected_connections,
            "binding_disconnects": self.binding_disconnects,
            "instruction_batch": self.instruction_batch,
            "poll_seconds": self.poll_seconds,
            "invalidated": self.invalidated,
            "invalidate_reason": self.invalidate_reason,
            "session": self.session.snapshot(),
        }
