"""Browser handset audio and an explicit loopback AudioSocket line boundary.

PCM is 8 kHz mono signed 16-bit little endian. Microphone samples are never
recorded, echoed, or mistaken for modem bytes. An optional local AudioSocket
peer carries the analog line audio; connecting it does not implement the
73K212L modem or establish a firmware call. Queues stay bounded and disconnects
close the peer so an abandoned browser cannot leave a call behind.
"""

import asyncio
from collections import deque
import struct
import uuid

from . import audiosocket


RATE = 8000
CPU_HZ = 3579545 / 2


def waveform_pcm(edges, end_cycle, amplitude=6000):
    """Integrate executed pin levels over each sample, limiting a tone to 2 s."""
    if len(edges) < 4:
        return b""
    start = edges[0][0]
    end = min(end_cycle, start + 2 * CPU_HZ)
    count = max(0, int((end - start) * RATE / CPU_HZ))
    if not count:
        return b""
    step = CPU_HZ / RATE
    index, level = 0, edges[0][1]
    samples = []
    for n in range(count):
        left, right = start + n * step, start + (n + 1) * step
        area, cursor = 0, left
        while index + 1 < len(edges) and edges[index + 1][0] < right:
            index += 1
            boundary = max(cursor, edges[index][0])
            area += (boundary - cursor) * (1 if level else -1)
            cursor, level = boundary, edges[index][1]
        area += (right - cursor) * (1 if level else -1)
        samples.append(round(amplitude * area / step))
    return struct.pack('<%dh' % len(samples), *samples)


def validate_pcm(data):
    if not data or len(data) % 2 or len(data) > 3200:
        raise ValueError('PCM frames must contain 1..1600 signed 16-bit samples')


class VirtualAudioSession:
    def __init__(self, runtime):
        self.runtime = runtime
        self.uuid = uuid.uuid4()
        self.server = None
        self.writer = None
        self.peer_task = None
        self.clients = set()
        self.browser_open = False
        self.closed = False
        self.speaker = deque(maxlen=50)
        self.received_bytes = 0
        self.transmitted_bytes = 0
        self.dropped_mic_bytes = 0
        self.dropped_speaker_frames = 0
        self.firmware_tones = 0
        self.firmware_voice_spans = 0
        self.last_error = ''
        self.rxc_pcm = None
        self.rxc_machine = None
        self.modem_pcm = None
        self.modem_machine = None
        self.modem_tx = None
        self.tx_machine = None
        self.transmitted_modem_bytes = 0

    def queue_speaker(self, pcm):
        for offset in range(0, len(pcm), 320):
            if len(self.speaker) == self.speaker.maxlen:
                self.dropped_speaker_frames += 1
            self.speaker.append(pcm[offset:offset + 320])

    def _transmitting(self):
        # The firmware owns the line while its transmitter is producing audio
        # -- modem carrier, or a dialled digit -- and the handset mic is cut,
        # as a payphone mutes the transmitter while it dials. Once a call out
        # has dialled, the line is the caller's again.
        if self.modem_tx is None:
            return False
        snap = self.modem_tx.snapshot()
        return snap['enabled'] and (snap['active'] or snap['dialling'] or snap['queued_frames']
                                    or snap['partial_samples'])

    async def microphone(self, pcm):
        validate_pcm(pcm)
        if self.writer is None or self.runtime.hook != 'offhook' or self._transmitting():
            self.dropped_mic_bytes += len(pcm)
            return
        self.writer.write(audiosocket.audio_frame(pcm))
        await asyncio.wait_for(self.writer.drain(), 2)
        self.transmitted_bytes += len(pcm)

    async def start_line(self, port=0, rxc_pcm=False, sample_c7=False,
                         modem_pcm=False, bind_pc0=False, modem_tx=False):
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError('audio line port must be an integer from 0 to 65535')
        if self.closed or not self.browser_open:
            raise ValueError('enable browser audio first')
        if self.runtime.hook != 'offhook':
            raise ValueError('lift the handset before starting the audio line')
        if self.server is not None:
            raise ValueError('audio line is already listening')
        if type(rxc_pcm) is not bool or type(sample_c7) is not bool:
            raise ValueError('PCM receive and C7 options must be booleans')
        if type(modem_pcm) is not bool or type(bind_pc0) is not bool:
            raise ValueError('modem PCM and PC0 options must be booleans')
        if type(modem_tx) is not bool:
            raise ValueError('modem transmit option must be a boolean')
        if sample_c7 and not rxc_pcm:
            raise ValueError('C7 sample hypothesis requires PCM receive')
        if bind_pc0 and not modem_pcm:
            raise ValueError('PC0 receive binding requires modem PCM')
        machine = getattr(self.runtime, 'machine', None)
        if (rxc_pcm and not hasattr(machine, 'enable_rxc_pcm')
                or modem_pcm and not hasattr(machine, 'enable_modem_pcm')
                or modem_tx and not hasattr(machine, 'enable_modem_tx')):
            raise ValueError('PCM receive requires an attached DD8822 receive machine')
        try:
            if rxc_pcm:
                machine.enable_rxc_pcm(sample_c7)
                self.rxc_machine, self.rxc_pcm = machine, machine.rxc_pcm
            if modem_pcm:
                machine.enable_modem_pcm(bind_pc0)
                self.modem_machine, self.modem_pcm = machine, machine.modem_pcm
            if modem_tx:
                machine.enable_modem_tx()
                self.tx_machine, self.modem_tx = machine, machine.modem_tx
            self.server = await asyncio.start_server(self._peer, '127.0.0.1', port)
        except BaseException:
            self._stop_receive('audio line failed to start')
            raise
        return self.snapshot()

    def _stop_receive(self, reason):
        if self.rxc_pcm is not None:
            self.rxc_pcm.complete(self.rxc_machine, reason)
        if self.modem_pcm is not None:
            self.modem_pcm.complete(self.modem_machine, reason)
        if self.modem_tx is not None:
            self.modem_tx.complete(reason)

    def sync_receive(self):
        if self.rxc_pcm is not None and getattr(self.runtime, 'machine', None) is not self.rxc_machine:
            self._stop_receive('firmware machine replaced')
        if self.modem_pcm is not None and getattr(self.runtime, 'machine', None) is not self.modem_machine:
            self._stop_receive('firmware machine replaced')
        if self.modem_tx is not None and getattr(self.runtime, 'machine', None) is not self.tx_machine:
            self._stop_receive('firmware machine replaced')

    async def send_modem_audio(self):
        self.sync_receive()
        if self.modem_tx is None or self.writer is None or self.runtime.hook != 'offhook':
            return
        pcm = self.modem_tx.take_audio()
        if pcm is not None:
            self.writer.write(audiosocket.audio_frame(pcm))
            await asyncio.wait_for(self.writer.drain(), 2)
            self.transmitted_modem_bytes += len(pcm)

    def queue_line(self, pcm):
        # Only authenticated line input can reach the explicit comparator.
        # Microphone and speaker/beep/voice PCM never loop back into firmware.
        self.queue_speaker(pcm)
        self.sync_receive()
        if self.rxc_pcm is not None:
            self.rxc_pcm.feed(pcm)
        if self.modem_pcm is not None:
            self.modem_pcm.feed(pcm)

    async def _peer(self, reader, writer):
        owner = False
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            if self.closed:
                raise ValueError('audio session is closed')
            header = await asyncio.wait_for(reader.readexactly(3), 5)
            length = int.from_bytes(header[1:], 'big')
            if header[0] != audiosocket.UUID or length != 16:
                raise ValueError('audio peer must send its UUID first')
            identity = await asyncio.wait_for(reader.readexactly(16), 5)
            if (identity != self.uuid.bytes or self.closed or self.writer is not None
                    or self.runtime.hook != 'offhook'):
                raise ValueError('audio peer UUID, handset state or ownership rejected')
            self.writer = writer
            self.peer_task = asyncio.current_task()
            if self.modem_tx is not None:
                self.modem_tx.discard_audio()  # attachment never replays old carrier/data
            owner = True
            while not self.closed:
                header = await asyncio.wait_for(reader.readexactly(3), 30)
                length = int.from_bytes(header[1:], 'big')
                if length > 3200:
                    raise ValueError('audio peer frame exceeds 200 ms')
                payload = await asyncio.wait_for(reader.readexactly(length), 5)
                if header[0] == audiosocket.TERMINATE and not payload:
                    break
                if header[0] != audiosocket.AUDIO:
                    raise ValueError('audio peer must use 8 kHz mono PCM')
                validate_pcm(payload)
                if self.runtime.hook == 'offhook':
                    self.queue_line(payload)
                    self.received_bytes += len(payload)
        except (ValueError, asyncio.TimeoutError) as exc:
            self.last_error = str(exc)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(task)
            if owner and self.writer is writer:
                self.writer = None
                self.peer_task = None
                self._stop_receive('audio peer disconnected')
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def hangup_peer(self):
        self._stop_receive('audio line stopped or handset hung up')
        writer, task = self.writer, self.peer_task
        self.writer = None
        self.peer_task = None
        if writer is not None:
            if not writer.is_closing():
                writer.write(audiosocket.terminate_frame())
            writer.close()
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.speaker.clear()

    async def stop_line(self):
        server, self.server = self.server, None
        if server is not None:
            server.close()
            await server.wait_closed()
        await self.hangup_peer()
        tasks = [task for task in self.clients if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        self.closed = True
        self.browser_open = False
        await self.stop_line()

    def snapshot(self):
        port = self.server.sockets[0].getsockname()[1] if self.server else None
        return {'browser_connected': self.browser_open, 'sample_rate': RATE,
                'format': 'signed 16-bit mono little endian',
                'line_listening': self.server is not None, 'line_connected': self.writer is not None,
                'line_host': '127.0.0.1', 'line_port': port, 'line_uuid': str(self.uuid),
                'audio_socket_application': ('AudioSocket(%s,127.0.0.1:%d)' % (self.uuid, port)
                                             if port else None),
                'received_bytes': self.received_bytes, 'transmitted_bytes': self.transmitted_bytes,
                'dropped_mic_bytes': self.dropped_mic_bytes,
                'dropped_speaker_frames': self.dropped_speaker_frames,
                'firmware_tones': self.firmware_tones, 'last_error': self.last_error,
                'firmware_voice_spans': self.firmware_voice_spans,
                'voice_dac_verified': False,
                'rxc_pcm': self.rxc_pcm.snapshot() if self.rxc_pcm else {'enabled': False},
                'modem_pcm': self.modem_pcm.snapshot() if self.modem_pcm else {'enabled': False},
                'modem_tx': self.modem_tx.snapshot() if self.modem_tx else {'enabled': False},
                'transmitted_modem_bytes': self.transmitted_modem_bytes,
                'modem_audio_integrated': False, 'firmware_call_confirmed': False}
