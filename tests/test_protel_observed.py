import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator import protel_machine  # noqa: E402
from protel_emulator.protel_download_decode import X28C256_SDP_DISABLE  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE, REG_PORT_B, REG_PORT_D  # noqa: E402
from protel_emulator.protel_observed import DD8822ObservedMachine  # noqa: E402
from protel_emulator.protel_txd import TX_WRITE_PC  # noqa: E402


class ObservedMachineTest(unittest.TestCase):
    def _rom_with_program(self, program):
        raw = bytearray([0xFF]) * EPROM_SIZE
        raw[0x7FEE:0x7FF0] = bytes((0x47, 0xFE))
        raw[0x7E47:0x7E4A] = bytes((0x4C, 0x02, 0x80))
        raw[0x0002:0x0002 + len(program)] = bytes(program)
        raw[0x1000:0x1003] = bytes((0x4C, 0x00, 0x90))
        return bytes(raw)

    def make_rom(self):
        program = bytearray()
        # The direct X28C256 access path is observed with selector 0. DD8822's
        # helper shadows that selector in both $40 and $11; reproduce that
        # state here so this test exercises the evidence-backed direct decode
        # rather than relying on the observer's old permissive default.
        program += bytes((
            0xA9, 0x00,       # LDA #$00
            0x85, 0x40,       # STA $40
            0x85, 0x11,       # STA $11
        ))
        # Candidate download source: PD2 low, PD0/PD1 high.
        program += bytes((0xA9, 0x03, 0x85, 0xF3))  # LDA #$03 ; STA $F3
        for device_address, value in X28C256_SDP_DISABLE:
            cpu_address = 0x8000 | device_address
            program += bytes((0xA9, value, 0x8D,
                              cpu_address & 0xFF, cpu_address >> 8))
        # Restore PD2 high then spin.
        program += bytes((0xA9, 0x07, 0x85, 0xF3,
                          0x4C, 0x00, 0x90))  # JMP $9000
        return self._rom_with_program(program)

    def machine(self, raw=None):
        raw = raw or self.make_rom()
        old = protel_machine.DD8822_SHA256
        protel_machine.DD8822_SHA256 = hashlib.sha256(raw).hexdigest()
        self.addCleanup(setattr, protel_machine, "DD8822_SHA256", old)
        return DD8822ObservedMachine(raw)

    def test_executed_bus_writes_match_sdp_sequence_without_programming_eeprom(self):
        m = self.machine()
        m.set_debug(breakpoints=[0x9000])
        reason = m.step(200)
        self.assertEqual(reason, "breakpoint $9000")
        observer = m.snapshot()["download_decode_observer"]
        self.assertEqual(observer["selector_candidate"], 0)
        self.assertEqual(observer["sdp_disable_matches"], 1)
        self.assertEqual(observer["candidate_writes"], len(X28C256_SDP_DISABLE))
        self.assertEqual(observer["source"], "eprom-candidate")
        self.assertFalse(observer["writes_applied_to_eeprom"])
        self.assertFalse(observer["memory_mapping_changed"])
        self.assertEqual(m.memory.devices.eeprom0.image()[0x5555], 0xFF)
        self.assertEqual(m.memory.devices.eeprom1.image()[0x5555], 0xFF)
        self.assertTrue(any(e.get("kind") == "x28c256-sdp-disable-match"
                            for e in m.trace))

    def test_status_byte_observer_reports_instruction_that_flips_bit3(self):
        # DD8822's inferred low-SRAM bootstrap starts this synthetic location at
        # $FF. Clear bit 3 first, then set it, so both transitions are real and
        # the test also guards the bootstrap initial-state contract.
        raw = self._rom_with_program(bytes((
            0x64, 0x10,       # $8002 STZ $10: bit3 1 -> 0 (from bootstrap $FF)
            0xA9, 0x08,       # $8004 LDA #$08
            0x85, 0x10,       # $8006 STA $10: bit3 0 -> 1
            0x4C, 0x00, 0x90, # $8008 JMP $9000
        )))
        m = self.machine(raw)
        m.set_debug(breakpoints=[0x9000])
        self.assertEqual(m.step(20), "breakpoint $9000")
        observer = m.snapshot()["status_byte_0010"]
        self.assertEqual(observer["writes"], 2)
        self.assertEqual(observer["bit3_transitions"], 2)
        self.assertEqual(
            observer["bit3_producer_pcs"],
            [{"pc": "8002", "count": 1}, {"pc": "8006", "count": 1}],
        )
        self.assertFalse(observer["behavior_changed"])

    def test_txd_candidate_reaches_boundary_but_not_modem_until_bound(self):
        m = self.machine()
        event = {"kind": "ctu-write", "address": REG_PORT_D, "value": 0x06}
        self.assertEqual(
            m.tx_candidate_observer.observe_instruction(TX_WRITE_PC, [event]), 1
        )
        snap = m.snapshot()
        self.assertEqual(snap["txd_candidate"]["sink_events"], 1)
        self.assertEqual(snap["modem_data"]["state"], "unwired")
        self.assertEqual(snap["modem_data"]["tx_candidate_bits"], 1)
        self.assertEqual(snap["modem_data"]["tx_forwarded_bits"], 0)
        self.assertEqual(m.memory.devices.modem.drain_txd(), [])

        m.memory.modem_data.bind_txd("PORT_D.0@$B9AC", "experimental")
        event = {"kind": "ctu-write", "address": REG_PORT_D, "value": 0x07}
        m.tx_candidate_observer.observe_instruction(TX_WRITE_PC, [event])
        self.assertEqual(m.memory.devices.modem.drain_txd(), [1])
        self.assertEqual(m.snapshot()["modem_data"]["state"], "experimental")

    def test_xnet_uart_observer_does_not_forward_into_old_modem_binding(self):
        m = self.machine()
        m.memory.modem_data.bind_txd("PORT_D.0@$B9AC", "experimental")
        m.xnet_uart_observer.observe_instruction(0xB6F0, [
            {"kind": "ctu-write", "address": REG_PORT_B, "value": 0}])
        self.assertEqual(m.snapshot()["xnet_uart"]["pending_bits"], [0])
        self.assertEqual(m.memory.devices.modem.drain_txd(), [])
        m.reset()
        self.assertEqual(m.snapshot()["xnet_uart"]["pending_bits"], [])


if __name__ == "__main__":
    unittest.main()
