"""Live DD8822 machine with passive observers and an opt-in clock experiment.

The receive-capable hardware machine remains the behavioral implementation.
By default this subclass watches per-instruction bus events and adds diagnostics
without changing the memory map, applying EEPROM writes, or assigning unknown
board wiring.

Explicit serial/voice clock experiments project $24.5/$24.7 and enter the
existing NMI vector. Both are disconnected by default and cleared on reset.
Separate opt-in board IRQ and raw-key experiments project only explicitly
selected inputs. Physical keypad/switch decode remains unverified.

Current observers cover:
* trace-derived X28C256/program-source activity;
* DD8822 zero-page status byte $0010, including the instruction PCs that
  change bit 3 used by the receive routine near $B8F0; and
* ten-bit serial-shaped frames emitted by the transmit helper through PD0 at
  $B9AC. Those candidate bits are handed to the explicit modem data-plane
  boundary, which records them while unwired and forwards them only if an
  experimental/verified TXD binding is deliberately enabled; and
* the separate XNet UART helper's PB3 frames, observed without forwarding
  into that older PD0 binding. Its PC0 RX and external NMI clock remain
  firmware-inferred rather than verified physical wiring; and
* PA3 transitions executed by the firmware beep loop, with caller attribution
  and no automatic declaration that a tone establishes PROGRAM mode; and
* executed three-bit voice output, decoded as experimental three-bit ADPCM monitor
  PCM without using audio playback completion to change CPU state; and
* the digits the tone dialer sends (CTU DTMF mode), decoded from the
  firmware's own row/column tables (protel_dtmf.py).
"""

from __future__ import annotations

from .protel_download_observer import DownloadDecodeObserver
from .protel_beep import DD8822BeepObserver
from .protel_voice import DD8822VoiceObserver
from .protel_dtmf import DD8822DtmfObserver
from .protel_call_observer import CALL_LABELS, DD8822CallObserver
from .protel_rxc_tone import DD8822RXCTestTone
from .protel_rxc_pcm import DD8822RXCPCM
from .protel_modem_pcm import DD8822ModemPCM
from .protel_modem_tx import DD8822ModemTX
from .protel_external_clock import DD8822ExternalClock, DD8822VoiceClock
from .protel_external_irq import DD8822ExternalIRQ
from .protel_keypad import DD8822Keypad
from .protel_machine import DD8822FirmwareMachine, allow_lean_hook
from .protel_rxc import DD8822ReceiveMachine
from .protel_status_byte import DD8822StatusByteObserver
from .protel_txd import TX_WRITE_PC, DD8822TxCandidateObserver
from .protel_xnet_uart import TX_DATA_PCS, TX_START_PC, DD8822XnetUARTObserver

# Every PC at which an observer below acts without needing an event from that
# instruction. The phone profile runs the observers only at these PCs and on
# instructions that emitted an event; test_protel_phone_profile checks this list
# against the PCs written into each observer's source.
OBSERVER_PCS = frozenset((
    0xE23D, 0xE26D, 0xE279,            # beep: PHX entry, PA3 edge, end
    0xBD90, 0xD2FB, 0xBDB3,            # voice: gate on, DAC write, span end
    0xBDAB, 0xD68D, *CALL_LABELS,      # call path
    TX_WRITE_PC, TX_START_PC, *TX_DATA_PCS,
    0xAB6E,                            # RXC tone/PCM release at the handshake
))


_PARENT_SERVICE_IS_CTU = (DD8822ReceiveMachine._service_interrupts
                          is DD8822FirmwareMachine._service_interrupts)


class DD8822ObservedMachine(DD8822ReceiveMachine):
    """DD8822 + RXC model + observer-only reverse-engineering diagnostics."""

    LEAN_WATCH_PCS = OBSERVER_PCS

    def reset(self):
        old_tx = getattr(self, 'modem_tx', None)
        if old_tx is not None:
            old_tx.complete('machine reset')
        old_pcm = getattr(self, 'rxc_pcm', None)
        if old_pcm is not None:
            old_pcm.complete(self, 'machine reset')
        old_modem_pcm = getattr(self, 'modem_pcm', None)
        if old_modem_pcm is not None:
            old_modem_pcm.complete(self, 'machine reset')
        super().reset()
        self.external_clock = None
        self.voice_clock = None
        self.external_nmi_return_sp = None
        self.external_irq = None
        self.keypad = None
        self.rxc_test_tone = None
        self.rxc_pcm = None
        self.modem_pcm = None
        self.modem_tx = None
        self.beep_observer = DD8822BeepObserver(self.trace)
        self.voice_observer = DD8822VoiceObserver()
        self.dtmf_observer = DD8822DtmfObserver()
        self.call_observer = DD8822CallObserver()
        self.download_observer = DownloadDecodeObserver(self.trace)
        self.xnet_uart_observer = DD8822XnetUARTObserver(self.trace)
        self.status_byte_observer = DD8822StatusByteObserver(self.trace)
        self.tx_candidate_observer = DD8822TxCandidateObserver(
            self.trace,
            candidate_sink=self.memory.modem_data.observe_firmware_txd,
        )

    def enable_external_clock(self, period_cycles=300):
        if self.external_clock is not None:
            raise ValueError("external clock is already enabled")
        self.external_clock = DD8822ExternalClock(self, period_cycles)
        return self.external_clock.snapshot()

    def enable_bank_map(self):
        if self.instructions:
            raise ValueError("reset before enabling the experimental bank map")
        return self.memory.enable_bank_map()

    def enable_voice_clock(self, period_cycles=300):
        if self.voice_clock is not None:
            raise ValueError('voice clock is already enabled')
        self.voice_clock = DD8822VoiceClock(self, period_cycles)
        return self.voice_clock.snapshot()

    def disable_voice_clock(self):
        if self.voice_clock is not None:
            self.memory.release_status_input(0x24, 0x80)
            self.voice_clock = None

    def enable_external_irq(self):
        if self.external_irq is not None:
            raise ValueError("external IRQ is already enabled")
        self.external_irq = DD8822ExternalIRQ()
        return self.external_irq.snapshot()

    def enable_rxc_test_tone(self, frequencies, sample_c7=False):
        if self.rxc_pcm is not None and self.rxc_pcm.snapshot()['enabled']:
            raise ValueError('RXC PCM input is already enabled')
        if self.rxc_test_tone is not None:
            raise ValueError('RXC test tone is already enabled')
        self.rxc_test_tone = DD8822RXCTestTone(self, frequencies, sample_c7)
        return self.rxc_test_tone.snapshot()

    def enable_rxc_pcm(self, sample_c7=False):
        if self.rxc_pcm is not None and self.rxc_pcm.snapshot()['enabled']:
            raise ValueError('RXC PCM input is already enabled')
        if self.rxc_test_tone is not None and self.rxc_test_tone.snapshot()['enabled']:
            raise ValueError('RXC test tone is already enabled')
        self.rxc_pcm = DD8822RXCPCM(self, sample_c7)
        return self.rxc_pcm.snapshot()

    def disable_rxc_pcm(self):
        if self.rxc_pcm is not None:
            self.rxc_pcm.complete(self, 'PCM input disabled')
            self.rxc_pcm = None

    def enable_modem_pcm(self, bind_pc0=False):
        if self.modem_pcm is not None and self.modem_pcm.snapshot()['enabled']:
            raise ValueError('modem PCM input is already enabled')
        self.modem_pcm = DD8822ModemPCM(self, bind_pc0)
        return self.modem_pcm.snapshot()

    def enable_modem_tx(self):
        if self.modem_tx is not None and self.modem_tx.snapshot()['enabled']:
            raise ValueError('modem transmit audio is already enabled')
        self.modem_tx = DD8822ModemTX(self)
        return self.modem_tx.snapshot()

    def disable_modem_tx(self):
        if self.modem_tx is not None:
            self.modem_tx.complete('modem transmit audio disabled')
            self.modem_tx = None

    def disable_modem_pcm(self):
        if self.modem_pcm is not None:
            self.modem_pcm.complete(self, 'modem PCM input disabled')
            self.modem_pcm = None

    def disable_rxc_test_tone(self):
        if self.rxc_test_tone is not None:
            self.rxc_test_tone.disconnect(self)
            self.rxc_test_tone = None

    def disable_external_irq(self):
        self.external_irq = None

    def enable_keypad(self):
        if self.keypad is not None:
            raise ValueError("raw keypad is already enabled")
        self.keypad = DD8822Keypad(self.memory)
        return self.keypad.snapshot()

    def disable_keypad(self):
        if self.keypad is not None:
            self.keypad.disconnect()
            self.keypad = None

    def disable_external_clock(self):
        if self.external_clock is not None:
            self.memory.release_status_input(0x24, 0x20)
            self.external_clock = None

    def _dispatch_external_nmi(self):
        c = self.cpu
        self.external_nmi_return_sp = c.sp
        if hasattr(c, "waiting"):
            c.waiting = False
        c.stPushWord(c.pc)
        c.p &= ~c.BREAK
        c.stPush(c.p | c.UNUSED)
        c.p |= c.INTERRUPT
        c.pc = self.image.vector("nmi")
        c.processorCycles += 7
        self.trace.append({"kind": "dd8822-external-nmi", "vector": "FFEC",
                           "pc": "%04X" % c.pc, "status": "experimental"})
        self._advance_timer(7)
        self._advance_row_receive(7)

    # Every source starts disconnected. Class defaults, so the per-instruction
    # service below reads plain attributes rather than six getattr() calls.
    external_clock = voice_clock = external_irq = keypad = None
    rxc_test_tone = rxc_pcm = modem_pcm = None

    def _service_interrupts(self):
        if self.modem_tx is not None:
            self.modem_tx.service(self)
        if self.rxc_test_tone is not None:
            self.rxc_test_tone.service(self)
        if self.rxc_pcm is not None:
            self.rxc_pcm.service(self)
        if self.modem_pcm is not None:
            self.modem_pcm.service(self)
        clock = self.external_clock
        if clock is not None and clock.service(self):
            return True
        voice = self.voice_clock
        if voice is not None and voice.service(self):
            return True
        # The parent's service only ever acts on these two flags; skip the
        # call when neither is up (unless someone overrides it in between).
        if ((self.row_interrupt_pending or self.timer_interrupt_latched
             or not _PARENT_SERVICE_IS_CTU)
                and super()._service_interrupts()):
            return True
        irq = self.external_irq
        return irq.service(self) if irq is not None else False

    def _fast_deadline(self):
        # The base covers the CTU counters; add this machine's own sources.
        # Each is either quiet until a known cycle or needs every instruction.
        deadline = self._ctu_deadline()
        if deadline is None or self.rxc_test_tone is not None:
            return None
        # The line inputs and the transmitter are clocked by 8 kHz samples;
        # each says when it next does anything (protel_rxc_pcm, protel_modem_tx).
        for source in (self.rxc_pcm, self.modem_pcm, self.modem_tx):
            if source is not None:
                due = source.quiet_until(self, self._synced)
                if due is None:
                    return None
                if due < deadline:
                    deadline = due
        watch = None
        for clock in (self.external_clock, self.voice_clock):
            if clock is not None:
                edge = clock.quiet_until(self, self._synced)
                if edge is None:
                    return None
                if edge < deadline:
                    deadline = edge
                sp = clock.watch_sp(self)
                if sp is False or (sp is not None and watch is not None and sp != watch):
                    return None
                if sp is not None:
                    watch = sp
        self._fast_watch_sp = watch
        return deadline

    def _lazy_sources(self):
        tx = self.modem_tx
        return (tx,) if tx is not None and getattr(tx, 'lazy', False) else ()

    def _maskable_pending(self):
        # The board IRQ is maskable too: armed, it waits on the I flag exactly
        # like the CTU's own sources (protel_external_irq.service).
        return (super()._maskable_pending()
                or (self.external_irq is not None and self.external_irq.armed(self)))

    def _instruction_pc(self):
        # Attribute RAM/GPIO accesses to the instruction that caused them, not
        # the CPU's already-advanced next PC. step() records that PC as it
        # appends its `cpu` marker; this used to scan the trace backwards for
        # the marker, the same answer at a cost paid on every instruction.
        pc = self._step_pc
        return "%04X" % ((self.cpu.pc if pc is None else pc) & 0xFFFF)

    @allow_lean_hook
    def _process_ctu_events(self, events):
        super()._process_ctu_events(events)
        if self.modem_tx is not None:
            self.modem_tx.service(self)
        pc = self._instruction_pc()
        self.download_observer.observe_all(events)
        self.status_byte_observer.observe_instruction(pc, events)
        self.tx_candidate_observer.observe_instruction(pc, events)
        self.xnet_uart_observer.observe_instruction(pc, events)
        self.beep_observer.observe_instruction(pc, events, self.cpu, self.memory)
        self.voice_observer.observe_instruction(pc, events, self.cpu)
        self.dtmf_observer.observe(events, self.cpu)
        self.call_observer.observe_instruction(pc, self.instructions, self.cpu)
        if pc == 'AB6E' and self.rxc_test_tone is not None:
            self.rxc_test_tone.complete(self, 'executed modem handshake entry')
        if pc == 'AB6E' and self.rxc_pcm is not None:
            self.rxc_pcm.complete(self, 'executed modem handshake entry')

    def snapshot(self):
        out = super().snapshot()
        out["download_decode_observer"] = self.download_observer.snapshot()
        out["status_byte_0010"] = self.status_byte_observer.snapshot()
        out["txd_candidate"] = self.tx_candidate_observer.snapshot()
        out["xnet_uart"] = self.xnet_uart_observer.snapshot()
        out["firmware_beep"] = self.beep_observer.snapshot()
        out['firmware_voice'] = self.voice_observer.snapshot()
        out['firmware_dtmf'] = self.dtmf_observer.snapshot()
        out['firmware_call_path'] = self.call_observer.snapshot()
        out['rxc_test_tone'] = self.rxc_test_tone.snapshot() if self.rxc_test_tone else {'enabled': False}
        out['rxc_pcm'] = self.rxc_pcm.snapshot() if self.rxc_pcm else {'enabled': False}
        out['modem_pcm'] = self.modem_pcm.snapshot() if self.modem_pcm else {'enabled': False}
        out['modem_tx'] = self.modem_tx.snapshot() if self.modem_tx else {'enabled': False}
        out["external_clock"] = (self.external_clock.snapshot() if self.external_clock
                                 else {"enabled": False})
        out['voice_clock'] = self.voice_clock.snapshot() if self.voice_clock else {'enabled': False}
        out["experimental_status_inputs"] = self.memory.status_input_snapshot()
        out["external_irq"] = (self.external_irq.snapshot() if self.external_irq
                               else {"enabled": False})
        out["raw_keypad"] = (self.keypad.snapshot() if self.keypad
                             else {"enabled": False})
        out["bank_map"] = (self.memory.bank_map.snapshot() if self.memory.bank_map
                           else {"enabled": False})
        if self.memory.bank_map is not None:
            out["low_sram_bootstrap"] = {
                **out["low_sram_bootstrap"],
                "target_end": 0x01FF, "bytes": 0x200,
                "reason": "bootstrap retained only for common prefix; banked SRAM starts deterministic-zero",
                "bank_map_override": True,
            }
        out["modem_data"] = self.memory.modem_data.snapshot()
        out['modem_registers'] = self.memory.devices.modem.snapshot()['registers']
        return out
