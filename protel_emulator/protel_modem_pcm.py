"""Cycle-paced modem PCM input (Bell 103, and 212A DPSK since 2026-10-06) and
separately selected PC0 RXD hypothesis.

The bounded queue reuses the comparator input's transport/pacing contract.
This source feeds only the modem DSP: it never drives RXC/C7 or serial clocks,
queues synthetic bytes, invokes a ROM helper, or advances CPU instructions.
"""

from .protel_modem_dpsk import ModemReceiver
from .protel_hw import REG_PORT_C
from .protel_rxc_pcm import DD8822RXCPCM
from .virtual_audio import CPU_HZ, RATE


class DD8822ModemPCM(DD8822RXCPCM):
    SOURCE = 'explicit Bell 103 PCM receive / PC0 hypothesis'

    def __init__(self, machine, bind_pc0=False):
        if type(bind_pc0) is not bool:
            raise ValueError('PC0 receive binding must be a boolean')
        if bind_pc0 and machine.memory.ctu.external_mask[REG_PORT_C] & 1:
            raise ValueError('PC0 already has an external input')
        if machine.memory.modem_data.rx_binding is not None:
            raise ValueError('release the older modem RX binding before PCM receive')
        super().__init__(machine)
        self.modem = machine.memory.devices.modem
        self.receiver = ModemReceiver(self.modem)
        self.bind_pc0 = self.owns_pc0 = bind_pc0
        self.pc0_level = 1
        if bind_pc0:
            self.ctu.drive_port(REG_PORT_C, 1, 1, source=self.SOURCE)

    def _drive_rxd(self):
        level = (self.modem.rxd_level if self.receiver.supported and not self.modem.tone & 0x80 else 1)
        if self.owns_pc0 and level != self.pc0_level:
            self.pc0_level = level
            # High releases the pin electrically while reserving ownership;
            # firmware low output latches still win under the GPIO model.
            self.ctu.drive_port(REG_PORT_C, level, 1, source=self.SOURCE)

    def clock_fall(self):
        """RXCLK's falling edge (DPSK synchronous modes): the next received
        bit onto RXD and PC0 now, before the NMI the same edge raises."""
        with self.lock:
            if self.completion_reason is None:
                self.receiver.clock_fall()
                self._drive_rxd()

    def service(self, machine):
        with self.lock:
            if self.completion_reason is not None:
                return
            if machine.memory.ctu is not self.ctu:
                self.complete(machine, 'machine replaced or reset')
                return
            self.receiver.sync()
            self._drive_rxd()
            now = machine.cpu.processorCycles
            if self.next_cycle is None:
                if not self.samples:
                    return
                self.next_cycle = now + CPU_HZ / RATE
            if now < self.next_cycle:
                return
            if not self.samples:
                self.underruns += 1
                self.next_cycle = None
                self.active = False
                self.receiver.reset_stream()
                self._drive_rxd()
                return
            self.next_cycle = (now + CPU_HZ / RATE if now - self.next_cycle >= CPU_HZ / RATE
                               else self.next_cycle + CPU_HZ / RATE)
            self.receiver.sample(self.samples.popleft())
            self.consumed_samples += 1
            self.active = self.receiver.supported
            self._drive_rxd()

    def complete(self, machine, reason):
        with self.lock:
            if self.completion_reason is not None:
                return
            self.receiver.reset_stream()
            if self.owns_pc0:
                self.ctu.release_port(REG_PORT_C, 1, source=self.SOURCE)
                self.owns_pc0 = False
            super().complete(machine, reason)

    def snapshot(self):
        with self.lock:
            base = super().snapshot()
            return {k: base[k] for k in ('enabled', 'source', 'sample_rate', 'format',
                    'active', 'completion_reason', 'queued_samples', 'queue_limit_samples',
                    'accepted_samples', 'consumed_samples', 'dropped_samples', 'underruns')} | {
                    'status': 'experimental Bell 103 / Bell 212A PCM receive',
                    'pc0_receive_hypothesis': self.bind_pc0, 'receiver': self.receiver.snapshot(),
                    'physical_wiring_verified': False, 'full_modem_call_verified': False,
                    'transmit_audio_implemented': True, 'proprietary_1200_supported': False}
