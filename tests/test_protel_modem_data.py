import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_devices import SSI73K212L  # noqa: E402
from protel_emulator.protel_modem_data import (  # noqa: E402
    Protel73K212LDataPlane,
    ProtelModemDataError,
)


class ProtelModemDataPlaneTest(unittest.TestCase):
    def make(self):
        trace = []
        modem = SSI73K212L(trace)
        plane = Protel73K212LDataPlane(modem, trace)
        return modem, plane, trace

    def test_unwired_txd_candidate_is_observed_but_not_forwarded(self):
        modem, plane, trace = self.make()
        self.assertFalse(plane.observe_firmware_txd(0, source="PD0@$B9AC"))
        self.assertEqual(modem.drain_txd(), [])
        snap = plane.snapshot()
        self.assertEqual(snap["state"], "unwired")
        self.assertEqual(snap["tx_candidate_bits"], 1)
        self.assertEqual(snap["tx_forwarded_bits"], 0)
        self.assertTrue(any(
            e.get("kind") == "73k212l-data-txd-candidate"
            and e.get("forwarded") is False
            for e in trace
        ))

    def test_experimental_txd_binding_forwards_bits_without_claiming_verified(self):
        modem, plane, _ = self.make()
        binding = plane.bind_txd("PORT_D.0 @ $B9AC", status="experimental")
        self.assertEqual(binding["status"], "experimental")
        self.assertTrue(plane.observe_firmware_txd(0))
        self.assertTrue(plane.observe_firmware_txd(1))
        self.assertEqual(modem.drain_txd(), [0, 1])
        self.assertEqual(plane.snapshot()["state"], "experimental")

    def test_verified_binding_requires_evidence(self):
        _, plane, _ = self.make()
        with self.assertRaises(ProtelModemDataError):
            plane.bind_txd("PORT_D.0", status="verified")
        got = plane.bind_txd(
            "PORT_D.0",
            status="verified",
            evidence="independent PCB continuity measurement",
        )
        self.assertEqual(got["status"], "verified")

    def test_unwired_rxd_sample_does_not_consume_modem_queue(self):
        modem, plane, _ = self.make()
        plane.feed_modem_rxd([0, 1, 0], source="softmodem-test")
        self.assertEqual(plane.sample_firmware_rxd(default=1), 1)
        self.assertEqual(len(modem.rxd_bits), 3)
        plane.bind_rxd("$0010.3", status="experimental")
        self.assertEqual(plane.sample_firmware_rxd(default=1), 0)
        self.assertEqual(plane.sample_firmware_rxd(default=1), 1)
        self.assertEqual(len(modem.rxd_bits), 1)
        snap = plane.snapshot()
        self.assertEqual(snap["rx_hidden_samples"], 1)
        self.assertEqual(snap["rx_sampled_bits"], 2)

    def test_fully_verified_state_requires_all_present_bindings_verified(self):
        _, plane, _ = self.make()
        plane.bind_txd("PORT_D.0", "verified", "pcb evidence")
        self.assertEqual(plane.snapshot()["state"], "verified")
        plane.bind_rxd("$0010.3", "experimental")
        self.assertEqual(plane.snapshot()["state"], "experimental")
        plane.bind_rxd("$0010.3", "verified", "pcb evidence")
        self.assertEqual(plane.snapshot()["state"], "verified")


if __name__ == "__main__":
    unittest.main()
