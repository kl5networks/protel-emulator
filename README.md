# protel-emulator

**By John Walker, for [KL5 Networks](https://kl5networks.com)** (White Clay Technologies LLC).

An emulator for Protel payphone boards, run from your own firmware images:
the 4000/8000 board (DD8822) found in Western Electric fortress retrofits,
the 7000, and the UPMS1200, the modem a 7000 calls in through at its own
1200 baud. Python, on [py65](https://github.com/mnaberez/py65)'s 65C02 core.
No firmware is included.

## Why KL5 exists

KL5 is a hobby project, made for fun. Payphones like the Protel and the
Nortel Millennium are great machines, and most of the ones that survive sit
in garages collecting dust because the network they were built for is gone.
KL5 is a way to get them working again: making calls, taking coins, calling
in to a manager and being programmed, on an ordinary VoIP line.

The hope is to bring more people in to set up and use their own phones, and
to make that easy. A phone that calls in needs something to answer it, so
the project grew a management console, and the console grew a fictional
telephone company to run it: KL5 Networks, at
[kl5networks.com](https://kl5networks.com). The company is make-believe.
The phones, the call-ins and this code are real.

This emulator is how most of that was worked out. A real board is slow to
reset, can't be single-stepped and won't tell you what it is waiting for,
so the firmware was run here first, against the same managers and modems
a real phone calls.

## What is here

| Area | Modules | What it is |
|---|---|---|
| DD8822 machine | `protel_machine`, `protel_hw`, `protel_bootstrap`, `protel_lean`, `protel_nvram`, `protel_state` | The 4000/8000 board: 65C02, banked EPROM, SRAM, the CTU and its timers |
| Board model | `protel_board_map`, `protel_board_devices`, `protel_board_io`, `protel_gpio`, `protel_keypad`, `protel_external_*` | Hook, coins, vault, coin relay and loop current as the firmware reads them; the keypad; the clock chip |
| Sound | `protel_dtmf`, `protel_modem_tx`, `protel_voice`, `protel_beep` | DTMF out (gaps included), the line transmitter, the voice prompts, the beeper |
| Modem chip | `protel_devices`, `protel_modem_*`, `protel_bell103`, `protel_rxc*`, `protel_txd`, `protel_receive` | The 73K212L: Bell 103 and Bell 212A, serial control, receive clock |
| 7000 | `protel_7000_bench`, `protel_7000_module`, `protel_7000_callin`, `protel_7000_native` | The 7000 board and its native 1200 baud FSK |
| UPMS1200 | `upms1200*`, `native1200`, `native_rel`, `native_modem` | The UPMS1200 modem's own firmware, and a software UPMS1200 that answers a 7000 |
| Answering modems | `dpsk212`, `protel_automodem`, `protel_pcm_peer`, `audiosocket` | A Bell 212A modem, an answering modem that works out from the phone's first sound whether it is Bell 103, 212A or a 7000, and Asterisk's AudioSocket framing to put either on a call |
| Catalogue | `protel_firmware` | Which board each known image belongs to |
| Probes | `*_probe`, `*_sweep`, `protel_input_experiment`, `tools/` | The experiments that found the board map. Kept because they are how you would check a different board revision |

The XNet protocol the phone speaks once its modem is up, and KL5-Net, a
manager that answers it, are in
[kl5networks/kl5core](https://github.com/kl5networks/kl5core). The modems
for a real line are in
[kl5networks/kl5-modems](https://github.com/kl5networks/kl5-modems).

## Firmware

Bring your own images. Each one is identified by its SHA-256, so the
file name does not matter. The images this was developed against are
preserved on the US Payphones wiki
([payphones.telesfor.org](https://payphones.telesfor.org/)):

| Board | Image | SHA-256 starts |
|---|---|---|
| 4000/8000 | DD8822-00-000 (M27C2001) | `938348351d6756dd` |
| 7000 | DD7018-00-356 (M27C2001) | `bdbd25fbc3dd0f4d` |
| 7000 | DD7018-00-800 (M27C2001) | `e2ce6cf266d7aaeb` |
| 7000 | DD7019-00-231 (M27C2001) | `5e8fdd9c9b474352` |
| UPMS1200 | 3.7 | `95493c9823bf9163` |
| UPMS1200 | 4.1 | `9aab16b28cddbb7d` |
| CTR200 | CAX203 2v00 | `7ff5d44a50702c61` |
| 2000 | DD4318-33-69A (27C010) | `93dad6b4dcd3eaa5` |

## Install and test

    pip install py65 git+https://github.com/kl5networks/kl5core
    python3 -m unittest discover -s tests -t . -q

That runs everything that needs no firmware. To run the rest, point it at
your images:

    KL5_DD8822_TEST_ROM=/path/to/DD8822-00-000.BIN \
    KL5_PROTEL7000_ROM_DIR=/path/to/roms \
    KL5_UPMS1200_ROM_DIR=/path/to/roms \
    KL5_CTR200_ROM_DIR=/path/to/roms \
        python3 -m unittest discover -s tests -t . -q

The firmware tests are slow: py65 is an interpreter. The UPMS1200 set takes
an hour or more on CPython. [PyPy](https://pypy.org/) runs the same code
about four times faster with identical results, and running a 7000 on a
live call in real time needs it.

## How far it is proven

Almost all of this was worked out in the emulator, from the firmware's own
code and what real phones did on the line, not from schematics or board
measurements. In the emulator, a DD8822 boots, takes keys and coins, passes
the manufacturer's diagnostic mode, dials out, and calls in to a manager at
300 and 1200 baud. The 7000 images call in at native
1200 through the software UPMS1200 and accept a download.

On real hardware, a Western Electric 1D with a DD8822 board has called in
through the answering modem here at 1200 baud over a Grandstream HT802. The
rest is emulator evidence. Treat it as a test bench, not a faithful copy of
the hardware: anything the firmware does that none of that exercised may
be wrong.

Comments in the code sometimes point at KL5's research notes by name.
Those notes are not published yet.

What is not here: the console page and session runner that drive a whole
emulated phone on a live call. They are tied to the KL5 console. The
pieces they use are all here.

## Notice

Not affiliated with Protel or any payphone maker. No firmware is included.
For phones you own.

## Licence and credits

MIT, Copyright (c) 2026 White Clay Technologies LLC: see `LICENSE`.

With thanks to the US Payphones wiki
([payphones.telesfor.org](https://payphones.telesfor.org/), Piotr
Czerniak, with PhilTel and danc256) for preserving the firmware images
and manuals; to Mike Naberezny and the py65 contributors for the 65C02
core; to Howard M. Harte, whose coin control board started KL5; and to the
participants in the Millennium and Protel channels on the PhilTel Discord.
