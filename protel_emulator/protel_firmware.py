"""Protel board/firmware catalogue for the KL5 Virtual Phone.

This module contains *descriptions*, never ROM bytes. A Virtual Phone pairs
one board profile with one operator-supplied firmware image. Keeping those
separate is intentional: several revisions may run on the same board, and a
7000 is not a 4000/8000 merely because both images happen to fit an M27C2001.

The initial catalogue is transcribed from the public Protel preservation
index at payphones.telesfor.org (firmware/documentation section). It is only a
starting point for emulation: model-specific CPU, banking and modem facts stay
"unknown" here until a board/manual/capture verifies them. KL5 never fetches,
bundles or redistributes those ROMs. The SHA-256 of the operator's local image
is the identity used by the debugger.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BoardProfile:
    key: str
    label: str
    cpu: str
    firmware_prefixes: tuple[str, ...] = ()
    eprom: str = ""
    modem: str = ""
    rom_layout: str = "unknown"
    notes: str = ""
    preserved_images: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self):
        return {
            "key": self.key,
            "label": self.label,
            "cpu": self.cpu,
            "firmware_prefixes": list(self.firmware_prefixes),
            "eprom": self.eprom,
            "modem": self.modem,
            "rom_layout": self.rom_layout,
            "notes": self.notes,
            "preserved_images": list(self.preserved_images),
        }


# `generic` is important during reverse engineering. Selecting it means
# "show me what this image does; do not silently assume a known Protel map."
PROFILES = {
    "generic-65c02": BoardProfile(
        key="generic-65c02",
        label="Generic 65C02 / unknown Protel",
        cpu="65C02",
        rom_layout="probe",
        notes="No model assumptions. Probe reset vectors/banks and log I/O.",
    ),
    "protel-4000-8000": BoardProfile(
        key="protel-4000-8000",
        label="Protel 4000 / 8000 (non-flash)",
        cpu="G65SC151 / 65C02 family",
        firmware_prefixes=("DD88",),
        eprom="M27C2001 256 KiB",
        modem="73K212L; Bell 103 / Bell 212A",
        rom_layout="128 KiB program + 128 KiB voice; bank map TBD",
        notes="4000 and 8000 share the DD88xx firmware family.",
        preserved_images=(
            "Protel_4000_8000-M27C2001-DD8822-00-000.BIN",
        ),
    ),
    "protel-7000": BoardProfile(
        key="protel-7000",
        label="Protel 7000 (non-flash)",
        cpu="unknown until verified from board/manual",
        firmware_prefixes=("DD70",),
        eprom="M27C2001 256 KiB",
        modem="Protel-specific 1200 mode; 300-bps fallback; exact modulation/peripheral map to verify",
        rom_layout="bank map and voice split must be established from ROM/board",
        notes="Do not reuse the 4000/8000 CPU, modem or bank map by assumption. Public sources disagree on the exact 1200 modulation.",
        preserved_images=(
            "Protel_7000-M27C2001-DD7018-00-356.BIN",
            "Protel_7000-M27C2001-DD7018-00-800.BIN",
            "Protel_7000-M27C2001-DD7019-00-231.BIN",
        ),
    ),
    "protel-7000c": BoardProfile(
        key="protel-7000c",
        label="Protel 7000C (flash)",
        cpu="unknown until verified from board/manual",
        firmware_prefixes=("DD74",),
        eprom="flash / downloadable firmware",
        modem="Protel-specific 1200 mode; 300-bps fallback; exact modulation/peripheral map to verify",
        rom_layout="flash map TBD",
        notes="Separate profile because flash persistence/update behavior differs from non-flash 7000.",
    ),
    "protel-2000": BoardProfile(
        key="protel-2000",
        label="Protel 2000",
        cpu="65C02 + G65SC151 CTU: the 7000's board model runs it (protel_2000.py)",
        firmware_prefixes=("DD43",),
        eprom="27C010 128 KiB program; prompts on a separate voice chip (CDX333 27C010)",
        modem="73K-family on CTU port B, the DD8822's wiring: Bell 103 / 212A",
        rom_layout="the 7000's: file $0000-$7FFF fixed at $8000; $22 selects $x0 program, $x6 SRAM, $x8 voice",
        notes="DD4318 is the 7000 code without the native FSK path. Emulator evidence only.",
        preserved_images=(
            "Protel_2000_27C010-DD4318-33-69A.BIN",
        ),
    ),
    "protel-310": BoardProfile(
        key="protel-310",
        label="Protel 310 chassis",
        cpu="unknown",
        firmware_prefixes=("DD72",),
        rom_layout="TBD",
        notes="Firmware revision listings identify DD72xx as Model 310; no EPROM image is bundled.",
    ),
    "protel-ctr200": BoardProfile(
        key="protel-ctr200",
        label="Protel CTR200",
        cpu="65C02 with G65SC151-style CTU (shared $FFEC-$FFFF vector layout); CPU OSC/4 from its 300 bit/s FSK loop",
        firmware_prefixes=("CTR200", "CAX203"),
        eprom="two 27C512 64 KiB parts on one board",
        rom_layout="unknver upper half = program ($FFEE -> $8002); other three halves voice; $8000-$FFFF banked by PD2, voice half by PB1..0",
        notes="The two images are one board's two EPROMs, not revisions: the firmware's ROM test sums the three voice halves to 1111/2222/3333. protel_ctr200_bench.py boots them together to the installer menu; no hardware emulator is selected.",
        preserved_images=("protel-ctr200-cax203-2v00.bin", "protel-ctr200-unknver-firmware.bin"),
    ),
}


KNOWN_REVISIONS = {
    "DD7031-00-620": "protel-7000",
    "DD7431-97-430": "protel-7000c",
    "DD7030-00-970": "protel-7000",
    "DD7230-00-150": "protel-310",
    "DD8830-00-330": "protel-4000-8000",
    "DD7024-00-560": "protel-7000",
    "DD8822-00-000": "protel-4000-8000",
    "DD4322-00-000": "protel-2000",
    "DD7024-00-500": "protel-7000",
    "DD7024-00-000": "protel-7000",
    "DD7019-00-231": "protel-7000",
    "DD7018-00-800": "protel-7000",
    "DD7018-00-356": "protel-7000",
    "DD7018-00-69A": "protel-7000",
    "DD4318-33-69A": "protel-2000",
    "DD8818-00-699": "protel-4000-8000",
    "DD4318-33-37": "protel-2000",
    "DD8818-33-37": "protel-4000-8000",
}


def get_profile(key):
    try:
        return PROFILES[key]
    except KeyError:
        raise ValueError("unknown Protel board profile %r" % key)


def list_profiles():
    return [p.as_dict() for p in PROFILES.values()]


def suggest_profile(firmware_id="", filename=""):
    """Return a conservative board-profile suggestion or generic.

    Never auto-select from file size. Multiple boards use similarly sized
    EPROMs; doing so would be the exact kind of hidden assumption this lab is
    meant to expose.
    """
    fid = (firmware_id or "").upper()
    name = (filename or "").upper()
    for rev, key in KNOWN_REVISIONS.items():
        if rev in fid or rev in name:
            return key
    for key, profile in PROFILES.items():
        if key == "generic-65c02":
            continue
        if any(prefix in fid or prefix in name for prefix in profile.firmware_prefixes):
            return key
    return "generic-65c02"
