"""DD8822 low-memory bootstrap model.

The reference firmware gives us a useful constraint on the Protel 4000/8000
memory decode without requiring ROM bytes in the repository:

* early external-reset code reads meaningful bytes from CPU addresses below
  $8000 that match EPROM offsets $08000-$0FFFF;
* startup then clears/writes those same low addresses and immediately expects
  the new RAM values to read back;
* before that first RAM readback there is no visible external-firmware write
  that proves a software-controlled ROM-overlay latch was switched off.

An always-on low ROM overlay is therefore wrong. The simplest behavior that
matches the trace is for lower external SRAM to be initialised from the EPROM's
second 32 KiB image before the firmware's external RESET dispatch, after which
it is ordinary writable/readable SRAM. That copy may be performed by the
G65SC151 internal bootstrap or by Protel board glue; KL5 does not claim which
until the hardware is verified.

This module keeps that *bootstrap hypothesis* isolated so it can be replaced
without rewriting the bus or CPU emulator if board-level evidence shows a
different mechanism with the same initial state.
"""

from __future__ import annotations

from .protel_board_devices import ProtelBoardDevices
from .protel_board_io import ProtelBoardIO
from .protel_hw import DD8822Image
from .protel_modem_bus import Protel4000DataBus
from .protel_modem_control import Protel4000GPIO


BOOTSTRAP_STATUS = "hypothesis"
BOOTSTRAP_SOURCE_OFFSET = 0x8000
BOOTSTRAP_BYTES = 0x8000


def make_boot_bus(image: DD8822Image, trace=None) -> Protel4000DataBus:
    """Return a DD8822 bus with the inferred pre-reset low-SRAM state.

    The diagnostic ``low_image_overlay`` is deliberately disabled. SRAM is
    copied once, before execution, then reads and writes both hit SRAM.

    The CTU port implementation separates output latches from physical pin
    levels.  On the known DD8822 path Port B is additionally connected to the
    SSI 73K212L *control* interface using the bit-bang mapping recovered from
    $B4F8-$B557.  That mapping is explicitly tagged as firmware/protocol
    inferred.

    The modem's dedicated TXD/RXD payload interface is exposed through an
    explicit data-plane boundary.  It starts completely unwired: firmware-side
    candidates may be observed, but nothing reaches/leaves the modem unless an
    experimental or independently verified binding is applied deliberately.
    The 4000/8000-specific bus can project modem RXD onto $0010.3 only after
    that exact receive sink is explicitly bound.

    Logical hook/PROGRAM/etc. signals use a separate binding layer and have no
    default pin assignments yet.  The fitted EEPROM/SRAM devices also remain
    disconnected until their complete Protel board decode is proven.
    """
    trace = trace if trace is not None else []
    bus = Protel4000DataBus(image, trace, low_image_overlay=False)
    bus.devices = ProtelBoardDevices(trace)
    bus.ctu = Protel4000GPIO(bus.devices.modem, trace)
    bus.modem_control = bus.ctu.modem_control
    bus.modem_data = bus.devices.modem_data
    bus.board_io = ProtelBoardIO(bus.ctu, trace)
    bus.devices.bindings["modem_serial_control"] = {
        "status": "firmware-protocol-inferred",
        "port": "PORT_B",
        "address_bits": [0, 1, 2],
        "exclk_bit": 4,
        "rd_bit": 5,
        "wr_bit": 6,
        "data_bit": 7,
        "pb3": "unassigned",
        "scope": "73K212L register control only",
    }
    bus.low_ram[:] = image.low_image
    # Mark the whole range as initialised so turning diagnostic overlay on
    # later cannot accidentally hide the preloaded SRAM contents.
    bus.low_written[:] = b"\x01" * len(bus.low_written)
    trace.append({
        "kind": "dd8822-bootstrap",
        "status": BOOTSTRAP_STATUS,
        "source": "EPROM $08000-$0FFFF",
        "target": "external SRAM $0000-$7FFF",
        "bytes": BOOTSTRAP_BYTES,
        "external_devices": (
            "modem control connected; modem payload boundary exposed but unwired; "
            "EEPROM/SRAM decode pending"
        ),
    })
    return bus


def bootstrap_description(image: DD8822Image):
    """Metadata suitable for the debugger without exposing firmware bytes."""
    return {
        "status": BOOTSTRAP_STATUS,
        "source_eprom_offset": BOOTSTRAP_SOURCE_OFFSET,
        "bytes": BOOTSTRAP_BYTES,
        "target_start": 0,
        "target_end": 0x7FFF,
        "reference_dd8822": image.is_reference_dd8822,
        "gpio_model": "output-latch + sampled physical pin",
        "board_signal_bindings": "explicit; hook/program/etc. unassigned by default",
        "modem_control": "Port-B serial control inferred from DD8822 + 73K212L protocol",
        "modem_data_path": (
            "explicit TXD/RXD boundary exists; RX $0010.3 overlay is available only after an explicit binding"
        ),
        "external_devices": "two X28C256 + HM628128 instantiated; complete memory decode unresolved",
        "reason": (
            "startup needs low-image initial bytes and later reads back writes; "
            "an always-on low-ROM overlay cannot satisfy both"
        ),
    }
