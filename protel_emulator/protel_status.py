"""Truthful implementation-status report for the DD8822 hardware emulator.

This intentionally distinguishes documented/verified core behavior from
trace-derived hypotheses and completely unwired board devices. The report is
returned to the Virtual Phone UI so an operator never has to infer emulator
fidelity from whether a button happens to exist.
"""

from __future__ import annotations


VERIFIED = "verified"
PARTIAL = "partial"
HYPOTHESIS = "hypothesis"
UNMAPPED = "unmapped"
UNWIRED = "unwired"
PENDING = "pending"


def _row(component, state, detail):
    return {"component": component, "state": state, "detail": detail}


def build_hardware_status(machine=None, board_io=None, board_devices=None):
    machine = machine or {}
    board_io = board_io or {}
    board_devices = board_devices or {}

    mapping = machine.get("mapping") or {}
    bootstrap = machine.get("low_sram_bootstrap") or {}
    timer = machine.get("timer") or {}
    row = machine.get("row_receive") or {}
    rxc = machine.get("rxc") or {}
    modem_control = machine.get("modem_control") or {}
    modem_snapshot = board_devices.get("modem") or {}
    modem_data = machine.get("modem_data") or modem_snapshot.get("data_plane") or {}
    status_0010 = machine.get("status_byte_0010") or {}
    txd_candidate = machine.get("txd_candidate") or {}
    download_observer = machine.get("download_decode_observer") or {}
    download_bank = board_devices.get("download_bank") or {}
    nvram = board_devices.get("nvram_candidate") or {}
    bank_map = machine.get("bank_map") or {}

    board_mapping = board_io.get("mapping_status") or "not-attached"
    device_wiring = board_devices.get("wiring_status") or "not-attached"

    reset_state = VERIFIED if mapping.get("layout") == "g65sc151-dd8822" else PARTIAL
    bootstrap_state = bootstrap.get("status") or PENDING
    bootstrap_detail = "pre-reset copy from EPROM low image matches observed startup but mechanism is not electrically proven"
    if bank_map.get("enabled"):
        bootstrap_detail = "existing bootstrap retained for common $0000-$01FF prefix; separate banked SRAM starts deterministic-zero"
    timer_state = VERIFIED if (
        timer.get("cpu_cycles_per_tick") == 2 and
        timer.get("low_power_timing_modeled") is True
    ) else PARTIAL
    # Even with maximum-frequency timing correct, low-power phi2 is deliberately
    # not modeled, so the CTU timer as a whole remains partial.
    if timer:
        timer_state = PARTIAL

    row_state = PARTIAL if row else PENDING
    rxc_state = PARTIAL if rxc else PENDING
    if board_mapping == "verified":
        gpio_state = VERIFIED
        board_map_state = VERIFIED
    elif board_mapping == "partial":
        gpio_state = PARTIAL
        board_map_state = PARTIAL
    elif board_mapping in ("unmapped", "not-attached"):
        gpio_state = PARTIAL if board_mapping == "unmapped" else PENDING
        board_map_state = UNMAPPED
    else:
        gpio_state = PENDING
        board_map_state = PENDING

    devices_state = UNWIRED if device_wiring == "unwired" else PENDING
    download_state = download_bank.get("status") or devices_state
    nvram_state = nvram.get("status") or devices_state
    nvram_detail = "modeled as battery-backed configuration/working-memory candidate; CPU bank/window decode is still unproven"
    if bank_map.get("enabled"):
        nvram_state = PARTIAL
        nvram_detail = (
            "experimental $22-selected ROM/SRAM window is enabled; $06/$16/$26/$36 "
            "use separate HM628128 banks; physical decode and write gates remain unverified"
        )
    observer_state = PARTIAL if download_observer else PENDING
    modem_state = PARTIAL if modem_control.get("status") else devices_state
    status_0010_state = PARTIAL if status_0010 else PENDING
    txd_state = PARTIAL if txd_candidate else PENDING

    data_state_name = modem_data.get("state")
    if data_state_name == "verified":
        modem_data_state = VERIFIED
    elif data_state_name == "experimental":
        modem_data_state = PARTIAL
    elif modem_data:
        modem_data_state = UNWIRED
    else:
        modem_data_state = PENDING

    observer_detail = (
        "PD2/source transitions and candidate high-memory writes are observed only; "
        "%d candidate writes and %d exact X28C256 SDP-disable sequence(s) seen; "
        "no EEPROM writes or memory remapping are applied"
        % (int(download_observer.get("candidate_writes", 0)),
           int(download_observer.get("sdp_disable_matches", 0)))
        if download_observer else
        "boot the verified DD8822 machine to observe candidate program-source and EEPROM accesses"
    )
    status_0010_detail = (
        "$0010 bit 3 is polled by the receive routine; instruction-attributed "
        "reads/writes are observed without changing memory. %d write(s), %d "
        "bit-3 transition(s) seen; physical role remains unresolved"
        % (int(status_0010.get("writes", 0)),
           int(status_0010.get("bit3_transitions", 0)))
        if status_0010 else
        "boot the verified DD8822 machine to determine whether firmware or board hardware changes $0010 bit 3"
    )
    txd_detail = (
        "DD8822's $B9AC Port-D write is reconstructed as ten-bit serial-shaped frames; "
        "%d candidate bit(s), %d valid frame(s) observed; PD0 physical identity is still unproven"
        % (int(txd_candidate.get("total_bits", 0)),
           int(txd_candidate.get("valid_frames", 0)))
        if txd_candidate else
        "boot the verified DD8822 machine to observe the firmware transmit helper on PD0"
    )
    modem_detail = (
        "Port-B serial register-control bus is connected with firmware/protocol-inferred wiring; "
        "payload TXD/RXD and analog/Softmodem path are separate layers"
        if modem_control else
        "73K212L chip model exists; control/data/analog board wiring is not attached"
    )
    if modem_data:
        modem_data_detail = (
            "digital payload boundary is %s; TX binding=%s, RX binding=%s; "
            "candidate TX bits are recorded while unwired and only forwarded by an explicit binding"
            % (
                data_state_name or "unwired",
                (modem_data.get("tx_binding") or {}).get("endpoint", "none"),
                (modem_data.get("rx_binding") or {}).get("endpoint", "none"),
            )
        )
    else:
        modem_data_detail = (
            "digital TXD/RXD boundary is not attached; analog Softmodem path is also pending"
        )

    if board_map_state == VERIFIED:
        board_map_detail = (
            "all active logical input bindings are independently evidenced and marked verified"
        )
    elif board_map_state == PARTIAL:
        board_map_detail = (
            "one or more logical input bindings are experimental; they drive the sandbox but are not hardware claims"
        )
    else:
        board_map_detail = (
            "logical controls exist; no raw CTU pin is assigned a phone function by default"
        )

    return [
        _row("DD8822 image identity", VERIFIED if machine.get("rom_sha256") else PENDING,
             "exact reference image is SHA-gated before the 4000/8000 model is selected"),
        _row("G65SC151 external reset/vector dispatch", reset_state,
             "$FFEE reset dispatch and CTU-specific interrupt slots are modeled"),
        _row("fixed high EPROM $8000-$FFFF", VERIFIED,
             "immutable high program source and reset trampoline are modeled"),
        _row("low SRAM initial state", bootstrap_state,
             bootstrap_detail),
        _row("G65SC151 internal RAM aliases", VERIFIED,
             "$00C0-$00EF aliases $01C0-$01EF; final bytes remain at $01F0-$01FF"),
        _row("GPIO electrical behavior", gpio_state,
             "output latches and sampled pins are separate; mapping fidelity follows explicit board-input binding provenance"),
        _row("16-bit CTU timer", timer_state,
             "CLK/4 timing and maskable interrupt vector are modeled in maximum-frequency mode; low-power phi2 remains pending"),
        _row("Row/Receive counter", row_state,
             "CCX=001 interval-timer timing and $FFF8 dispatch are modeled; tone/transmit/external-clock behavior remains partial"),
        _row("RXC pulse-width receive path", rxc_state,
             "CCX=010 and the receive side of CCX=101/110 capture both RXC edges, expose the captured RRC value and request $FFF8; the physical 73K212L-to-RXC board connection remains unwired"),
        _row("$0010 receive/status observer", status_0010_state, status_0010_detail),
        _row("PD0 transmit candidate", txd_state, txd_detail),
        _row("hook / PROGRAM / keypad board map", board_map_state, board_map_detail),
        _row("HM628128 128K SRAM", nvram_state,
             nvram_detail),
        _row("X28C256 access observer", observer_state, observer_detail),
        _row("two X28C256 EEPROMs", download_state,
             "exact SDP command/decode evidence exists and PD2 is a program-source candidate; physical chip ordering and complete board mapping remain unproven"),
        _row("SSI 73K212L modem", modem_state, modem_detail),
        _row("73K212L modem data plane", modem_data_state, modem_data_detail),
    ]
