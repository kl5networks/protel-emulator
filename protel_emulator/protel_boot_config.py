"""Boot-time experiment switches and a bounded raw key pulse for the DD8822.

These are the engine half of the console's firmware bench, kept without its
web page: configure_boot_experiments() turns the board model's optional
pieces on before the firmware runs, and apply_keypad_pulse() holds one key
for a bounded number of instructions and always releases it.
"""

from .protel_keypad import DD8822Keypad


def configure_boot_experiments(rt, bank_map=False, clock_cycles=None, clear_2d_bit1=False,
                              external_irq=False, raw_keypad=False, voice_clock_cycles=None):
    """Apply individually selected hypotheses to a fresh, unstepped DD8822."""
    machine = getattr(rt, "machine", None)
    if machine is None or not callable(getattr(machine, "enable_bank_map", None)):
        raise ValueError("boot the DD8822 hardware machine first")
    if machine.instructions:
        raise ValueError("reset before configuring boot experiments")
    if type(bank_map) is not bool or type(clear_2d_bit1) is not bool:
        raise ValueError("bank_map and clear_2d_bit1 must be booleans")
    if type(external_irq) is not bool or type(raw_keypad) is not bool:
        raise ValueError("external_irq and raw_keypad must be booleans")
    if external_irq and machine.external_irq is not None:
        raise ValueError("external IRQ is already enabled")
    if raw_keypad:
        if machine.keypad is not None:
            raise ValueError("raw keypad is already enabled")
        DD8822Keypad.validate_bus(machine.memory)
    if clock_cycles is not None:
        if type(clock_cycles) is not int or not 200 <= clock_cycles <= 10000:
            raise ValueError("clock_cycles must be an integer from 200 to 10000")
        if machine.external_clock is not None or machine.memory.external_inputs.get(0x24, {}).get("mask", 0) & 0x20:
            raise ValueError("external clock/status input is already configured")
    if voice_clock_cycles is not None:
        if type(voice_clock_cycles) is not int or not 200 <= voice_clock_cycles <= 10000:
            raise ValueError('voice_clock_cycles must be an integer from 200 to 10000')
        if machine.voice_clock is not None or machine.memory.external_inputs.get(0x24, {}).get('mask', 0) & 0x80:
            raise ValueError('voice clock/status input is already configured')
    if bank_map and machine.memory.bank_map is not None:
        raise ValueError("experimental bank map is already enabled")
    server = getattr(rt, "softmodem_server", None)
    if server is not None:
        snap = server.snapshot()
        if snap.get("listening") or snap.get("client_active"):
            raise ValueError("stop the firmware Softmodem listener before configuring boot experiments")
    # All validation precedes mutation, including clock/input conflicts.
    if bank_map:
        machine.enable_bank_map()
    if clock_cycles is not None:
        machine.enable_external_clock(clock_cycles)
    if voice_clock_cycles is not None:
        machine.enable_voice_clock(voice_clock_cycles)
    if clear_2d_bit1:
        machine.memory.drive_status_input(0x2D, 0, 2, "operator-selected boot/shutdown input experiment")
    if external_irq:
        machine.enable_external_irq()
    if raw_keypad:
        machine.enable_keypad()
    return machine.snapshot()


def apply_keypad_pulse(rt, code, hold_steps=100000, post_steps=100000, settle_steps=0):
    """Execute a bounded raw key pulse, releasing even if firmware stops/fails."""
    machine = getattr(rt, "machine", None)
    keypad = getattr(machine, "keypad", None)
    if keypad is None:
        raise ValueError("enable the raw keypad boot experiment first")
    if type(code) is not int or not 0 <= code <= 15:
        raise ValueError("raw key code must be an integer from 0 to 15")
    for name, value in (("hold_steps", hold_steps), ("post_steps", post_steps)):
        if type(value) is not int or not 0 <= value <= 100000:
            raise ValueError("%s must be an integer from 0 to 100000" % name)
    if hold_steps == 0:
        raise ValueError("hold_steps must be positive")
    if type(settle_steps) is not int or not 0 <= settle_steps <= 1000000:
        raise ValueError('settle_steps must be an integer from 0 to 1000000')
    if getattr(machine, "running", False) or getattr(rt, "program_button", False):
        raise ValueError("finish the current firmware input operation before applying a raw key")
    server = getattr(rt, "softmodem_server", None)
    if server is not None:
        snap = server.snapshot()
        if snap.get("listening") or snap.get("client_active"):
            raise ValueError("stop the firmware Softmodem listener before applying a raw key")
    start = machine.instructions
    keypad.press(code)
    try:
        hold_reason = machine.step(hold_steps)
    finally:
        keypad.release()
    # The ROM polls release on its timer cadence, not at the next instruction.
    # A 1K release interval can leave $75 holding the previous code and causes
    # a subsequent identical digit to be ignored. Keep a full bounded interval.
    post_reason = (machine.step(post_steps)
                   if post_steps and hold_reason == "step limit" else "not stepped")
    settled = 0
    settle_reason = 'not stepped'
    # Long service checksum/default work can outlast the release interval.
    # Observe the ROM-owned common-prefix key latch; never clear it externally.
    if settle_steps and hold_reason == 'step limit' and post_reason == 'step limit':
        while machine.memory.low_ram[getattr(machine, 'key_latch', 0x75)] and settled < settle_steps:
            before = machine.instructions
            settle_reason = machine.step(min(1000, settle_steps - settled))
            settled += machine.instructions - before
            if settle_reason != 'step limit':
                break
    return {"code": code, "instructions_executed": machine.instructions - start,
            "hold_stop_reason": hold_reason, "post_stop_reason": post_reason,
            'release_seen': machine.memory.low_ram[getattr(machine, 'key_latch', 0x75)] == 0 if settle_steps else None,
            'settle_instructions': settled, 'settle_stop_reason': settle_reason,
            "keypad": keypad.snapshot(), "program_mode_confirmed": False}
