"""External-device rack for the Protel 4000/8000 hardware emulator.

The fitted chip models already exist, but the Protel PCB address/pin decode is
not fully verified yet. This rack gives one DD8822 board instance its own
modem, two EEPROMs and 128 KiB SRAM while keeping unproven CPU/bus connections
explicit.

The X28C256 pair is now supported by two independent lines of evidence:
Protel material distinguishes EPROM from E2ROM/download firmware, and DD8822
contains the exact X28C256 SDP-disable command sequence in two access paths.
One path reduces CPU $D555/$AAAA directly to device $5555/$2AAA; the other uses
a 16 KiB CPU window plus selector values 9/8 to reconstruct device A14.  The
remaining glue equations and physical chip ordering are still hypotheses, not
silently wired assumptions.

The separate HM628128 128 KiB SRAM is recorded as the leading candidate for
battery-backed working/configuration state on the non-flash board. That role is
still a hypothesis until DD8822/PCB decode proves where its banks appear.
"""

from __future__ import annotations

from .protel_devices import SSI73K212L, X28C256, X28C256_SIZE
from .protel_download_decode import decode_evidence
from .protel_modem_data import Protel73K212LDataPlane
from .protel_modem_serial import ProtelAsyncSerialBridge
from .protel_nvram import HM628128, HM628128_SIZE, NVRAM_ROLE_STATUS


DOWNLOAD_BANK_STATUS = "hypothesis"
DOWNLOAD_BANK_BYTES = X28C256_SIZE * 2


class ProtelBoardDevices:
    """Per-board external chips with wiring status kept explicit."""

    def __init__(self, trace=None, eeprom0=None, eeprom1=None, sram=None):
        self.trace = trace if trace is not None else []
        self.eeprom0 = X28C256(data=eeprom0, trace=self.trace)
        self.eeprom1 = X28C256(data=eeprom1, trace=self.trace)
        self.sram = HM628128(data=sram, trace=self.trace)
        self.modem = SSI73K212L(trace=self.trace)
        self.modem_data = Protel73K212LDataPlane(self.modem, self.trace)
        self.modem_serial = ProtelAsyncSerialBridge(self.modem_data, self.trace)
        self.bindings = {}
        self.trace.append({
            "kind": "protel-board-devices",
            "state": "unwired",
            "devices": ["HM628128", "X28C256 #0", "X28C256 #1", "SSI 73K212L"],
        })
        self.trace.append({
            "kind": "protel-device-purpose",
            "device": "X28C256 pair",
            "purpose": "download-firmware-bank",
            "status": DOWNLOAD_BANK_STATUS,
            "bytes": DOWNLOAD_BANK_BYTES,
        })
        self.trace.append({
            "kind": "protel-device-purpose",
            "device": "HM628128",
            "purpose": "battery-backed configuration/working-memory candidate",
            "status": NVRAM_ROLE_STATUS,
            "bytes": HM628128_SIZE,
        })

    def advance_us(self, delta):
        """Advance time-sensitive chips without claiming a CPU/bus mapping."""
        delta = max(0, int(delta))
        self.eeprom0.advance_us(delta)
        self.eeprom1.advance_us(delta)
        return delta

    def eeprom_images(self):
        """Return EEPROM contents suitable for a later state-store layer."""
        return self.eeprom0.image(), self.eeprom1.image()

    def sram_image(self):
        """Return candidate battery-backed SRAM contents for persistence."""
        return self.sram.image()

    def download_bank_candidate(self):
        """Describe firmware-bank evidence without choosing physical chip order."""
        decoded = decode_evidence()
        return {
            "status": DOWNLOAD_BANK_STATUS,
            "purpose": "download-firmware-bank",
            "device_count": 2,
            "bytes_per_device": X28C256_SIZE,
            "aggregate_bytes": DOWNLOAD_BANK_BYTES,
            "cpu_program_bytes": 0x10000,
            "ordering": "unproven",
            "chip_select_decode": "partial trace-derived evidence",
            "sdp_disable_exact_match": decoded["sdp_disable_exact_match"],
            "direct_window": decoded["direct_window"],
            "banked_window": decoded["banked_window"],
            "program_source_select": decoded["program_source_select"],
            "evidence": (
                "Protel reports operating program in EPROM versus E2ROM/download chip; "
                "DD8822 issues the exact X28C256 SDP-disable algorithm through both "
                "a direct A0-A14 path and a selector-assisted 16 KiB path"
            ),
        }

    def nvram_candidate(self):
        return {
            "status": NVRAM_ROLE_STATUS,
            "purpose": "battery-backed configuration/working-memory",
            "part": "HM628128",
            "bytes": HM628128_SIZE,
            "cpu_decode": "unproven",
            "evidence": (
                "non-flash board carries 128 KiB SRAM and lithium backup; "
                "Flash 8000C documentation says settings persist in flash and no longer require that lithium battery"
            ),
        }

    def snapshot(self):
        e0 = self.eeprom0.snapshot()
        e1 = self.eeprom1.snapshot()
        sram = self.sram.snapshot()
        bank_binding = self.bindings.get("low_window_banks")
        if bank_binding:
            sram = {**sram, "wired": True,
                    "cpu_decode": "experimental $22-selected low window",
                    "binding": dict(bank_binding), "physical_decode_verified": False}
        modem = self.modem.snapshot()
        data_plane = self.modem_data.snapshot()
        serial_transport = self.modem_serial.snapshot()
        modem_binding = self.bindings.get("modem_serial_control")
        if modem_binding:
            modem = {
                **modem,
                "control_wired": True,
                "control_binding": dict(modem_binding),
                "wiring": (
                    "73K212L serial register-control bus connected from inferred DD8822 Port-B bit-bang; "
                    "payload TXD/RXD require an explicit data-plane binding; analog/Softmodem path remains unwired"
                ),
            }
        else:
            modem = {**modem, "control_wired": False}
        modem["data_plane"] = data_plane
        modem["serial_transport"] = serial_transport

        wiring_status = (
            "partial"
            if self.bindings or data_plane.get("state") != "unwired"
            else "unwired"
        )
        return {
            "wiring_status": wiring_status,
            "bindings": dict(self.bindings),
            "sram": sram,
            "nvram_candidate": self.nvram_candidate(),
            "eeproms": [
                {**e0, "slot": 0, "role": "download-firmware-bank-candidate"},
                {**e1, "slot": 1, "role": "download-firmware-bank-candidate"},
            ],
            "download_bank": self.download_bank_candidate(),
            "modem": modem,
            "persistence": "device images supported; optional private virtual-phone checkpoints; physical decode unverified",
            "reason": (
                "modem register-control wiring is inferred and connected; "
                "the digital payload plane and byte transport boundary exist but remain unwired by default; "
                "the analog/Softmodem path remains unwired; EEPROM ordering and complete memory glue remain unverified"
                if modem_binding else
                "chip identities, firmware-store purpose and portions of the access decode are known; "
                "physical chip ordering and complete board glue remain unverified"
            ),
        }
