"""How fast the DD8822 firmware engine runs, and proof that a speedup changed
nothing.

The real board's G65SC151 runs phi2 = 3.579545 MHz / 2. Py65 is an
interpreter, and the trace-first bus around it records every access, so the
emulated board runs well below that. The two numbers this module reports are
the ones that decide whether the virtual phone can stand in for hardware:
emulated phi2 cycles per wall-clock second, and that as a fraction of real
time. A modem call is wall-clock -- 300 baud is 300 baud -- so anything below
1.0 cannot hold a live call.

``fingerprint`` is the other half. A faster hot path is worthless if it moves
an interrupt by one cycle, and nothing in the console would show that: the
firmware would just take a different branch minutes later. So every
optimisation is checked by running the same budget before and after and
comparing the CPU, every chip's bytes, the CTU's state and the counters the
interrupt logic keeps.
"""

from __future__ import annotations

import hashlib
import json
import time


PHI2_HZ = 3579545 / 2

# The configuration the bench's service probes boot with
# (protel_program_path._service_machine): the one that reaches the keypad.
SERVICE_CONFIG = {'bank_map': True, 'clear_2d_bit1': True,
                  'raw_keypad': True, 'external_irq': True}


class _Rt:
    def __init__(self, machine):
        self.machine = machine


def boot(rom, *, machine_type=None, service=True, **kwargs):
    """A fresh DD8822 machine, with the bench's service configuration."""
    if machine_type is None:
        from .protel_observed import DD8822ObservedMachine
        machine_type = DD8822ObservedMachine
    machine = machine_type(rom, **kwargs)
    if service:
        # Imported here: the bench page pulls in FastAPI, which a bare engine
        # host (or PyPy without the web stack) need not have.
        from .protel_boot_config import configure_boot_experiments
        configure_boot_experiments(_Rt(machine), **SERVICE_CONFIG)
    return machine


def run(machine, instructions):
    """Step exactly ``instructions`` (breakpoints aside) in the terminal's
    batch size. Returns (instructions run, phi2 cycles, wall seconds)."""
    start_i = machine.instructions
    start_c = int(machine.cpu.processorCycles)
    t0 = time.perf_counter()
    while machine.instructions - start_i < instructions:
        reason = machine.step(min(100000, instructions - (machine.instructions - start_i)))
        if reason != 'step limit':
            break
    wall = time.perf_counter() - t0
    return (machine.instructions - start_i,
            int(machine.cpu.processorCycles) - start_c, wall)


def measure(rom, instructions=200000, *, warmup=20000, **boot_kwargs):
    machine = boot(rom, **boot_kwargs)
    if warmup:
        run(machine, warmup)
    done, cycles, wall = run(machine, instructions)
    wall = max(wall, 1e-9)
    return {
        'machine': type(machine).__name__,
        'profile': getattr(machine, 'profile', 'research'),
        'instructions': done,
        'cycles': cycles,
        'seconds': round(wall, 3),
        'instructions_per_second': round(done / wall),
        'cycles_per_second': round(cycles / wall),
        'real_time': round(cycles / wall / PHI2_HZ, 3),
        'pc': '%04X' % machine.cpu.pc,
    }


def fingerprint(machine):
    """Everything that decides what the firmware does next, hashed.

    Read straight from the chips' backing stores, never through the bus: a
    bus read of the timer counter clears its interrupt latch, so measuring
    through the bus would change the thing being measured.
    """
    c = machine.cpu
    mem = machine.memory
    devices = mem.devices
    ctu = mem.ctu
    h = hashlib.sha256()
    for blob in (bytes(mem.low_ram), bytes(mem.internal_ram.data), bytes(mem.low_written), devices.sram.image(),
                 *devices.eeprom_images()):
        h.update(hashlib.sha256(blob).digest())
    state = {
        'cpu': [c.pc, c.a, c.x, c.y, c.sp, c.p, int(c.processorCycles),
                bool(getattr(c, 'waiting', False))],
        'instructions': machine.instructions,
        'ctu': ctu.snapshot(),
        'timer': [machine.timer_interrupt_latched, machine.timer_overflows,
                  machine.interrupts_delivered, machine.timer_cycle_remainder],
        'row': [machine.row_interrupt_pending, machine.row_overflows,
                machine.row_interrupts_delivered, machine.row_cycle_remainder],
        'io_touched': sorted(machine.io_touched),
        'bank_map': mem.bank_map.snapshot() if getattr(mem, 'bank_map', None) else None,
        'modem': devices.modem.snapshot().get('registers'),
    }
    h.update(json.dumps(state, sort_keys=True, default=str).encode())
    return h.hexdigest()
