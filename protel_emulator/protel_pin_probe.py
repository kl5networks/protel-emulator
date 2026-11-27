"""Raw GPIO stimulus and differential tracing for DD8822 bring-up.

This is deliberately a *diagnostic* layer, not a phone-signal map. We know
DD8822 samples several G65SC151 port bits, but a firmware branch alone does not
prove whether a bit is hook, PROGRAM, DTMF status, line sense, coin sense, etc.

The probe therefore talks only in electrical terms: PORT_D bit 2 low/high,
PORT_C bit 4 low/high, and so on. It can boot two fresh DD8822 machines,
execute the same baseline, apply one pin stimulus to only one machine, then
compare control flow and state. A semantic binding is added later only when
that differential evidence agrees with independent board/behavior evidence.
"""

from __future__ import annotations

from dataclasses import dataclass

from .protel_gpio import G65SC151GPIO, PORT_VALID_MASK
from .protel_hw import (
    REG_PORT_A,
    REG_PORT_B,
    REG_PORT_C,
    REG_PORT_D,
    REGISTER_NAMES,
)
from .protel_machine import DD8822FirmwareMachine


PORTS = {
    "A": REG_PORT_A,
    "B": REG_PORT_B,
    "C": REG_PORT_C,
    "D": REG_PORT_D,
    "PORT_A": REG_PORT_A,
    "PORT_B": REG_PORT_B,
    "PORT_C": REG_PORT_C,
    "PORT_D": REG_PORT_D,
}


class PinProbeError(ValueError):
    pass


def parse_pin(port, bit):
    if isinstance(port, str):
        key = port.strip().upper()
        if key not in PORTS:
            raise PinProbeError("port must be A, B, C or D")
        address = PORTS[key]
    else:
        address = int(port) & 0xFFFF
        if address not in PORT_VALID_MASK:
            raise PinProbeError("$%04X is not a CTU GPIO port" % address)
    bit = int(bit)
    if not 0 <= bit <= 7 or not (PORT_VALID_MASK[address] & (1 << bit)):
        raise PinProbeError("%s has no bit %d" % (REGISTER_NAMES[address], bit))
    return address, bit


def _gpio(machine):
    memory = getattr(machine, "memory", None)
    gpio = getattr(memory, "ctu", None)
    if not isinstance(gpio, G65SC151GPIO):
        raise PinProbeError("machine does not expose the G65SC151 GPIO model")
    return gpio


def drive_pin(machine, port, bit, level, source="raw-probe"):
    """Drive one CTU physical pin low/high without assigning it a meaning."""
    address, bit = parse_pin(port, bit)
    level = 1 if int(level) else 0
    mask = 1 << bit
    value = mask if level else 0
    pins = _gpio(machine).drive_port(address, value, mask, source=source)
    return {
        "port": REGISTER_NAMES[address],
        "address": "%04X" % address,
        "bit": bit,
        "level": level,
        "pins": "%02X" % pins,
    }


def release_pin(machine, port, bit, source="raw-probe"):
    address, bit = parse_pin(port, bit)
    mask = 1 << bit
    pins = _gpio(machine).release_port(address, mask, source=source)
    return {
        "port": REGISTER_NAMES[address],
        "address": "%04X" % address,
        "bit": bit,
        "released": True,
        "pins": "%02X" % pins,
    }


def _ram_diff(a, b, limit=64):
    ma = getattr(a, "memory", None)
    mb = getattr(b, "memory", None)
    ra = getattr(ma, "low_ram", None)
    rb = getattr(mb, "low_ram", None)
    if ra is None or rb is None:
        return []
    out = []
    for address, (va, vb) in enumerate(zip(ra, rb)):
        if va != vb:
            out.append({
                "address": "%04X" % address,
                "released": "%02X" % va,
                "stimulated": "%02X" % vb,
            })
            if len(out) >= int(limit):
                break
    return out


def _registers(machine):
    c = machine.cpu
    return {
        "pc": "%04X" % c.pc,
        "a": "%02X" % c.a,
        "x": "%02X" % c.x,
        "y": "%02X" % c.y,
        "sp": "%02X" % c.sp,
        "p": "%02X" % c.p,
        "cycles": int(c.processorCycles),
        "instructions": int(machine.instructions),
    }


def _state_registers(machine):
    """Architectural CPU state excluding expected timing/count metadata."""
    c = machine.cpu
    return (c.pc, c.a, c.x, c.y, c.sp, c.p)


def _run_pair(reference, stimulated, count, sample_limit=64):
    """Run two machines lockstep and capture the first PC divergence.

    The main emulator keeps a bounded diagnostic trace. Long probes must not
    infer first divergence by indexing that deque because old entries can be
    evicted. Reading each CPU's PC before each instruction makes this result
    independent of trace-buffer size and event volume.
    """
    first = None
    ref_samples = []
    stim_samples = []
    for i in range(max(0, int(count))):
        ref_pc = "%04X" % reference.cpu.pc
        stim_pc = "%04X" % stimulated.cpu.pc
        if len(ref_samples) < int(sample_limit):
            ref_samples.append(ref_pc)
            stim_samples.append(stim_pc)
        if first is None and ref_pc != stim_pc:
            first = {
                "index": i,
                "released_pc": ref_pc,
                "stimulated_pc": stim_pc,
            }
        reference.step(1)
        stimulated.step(1)
    return first, ref_samples, stim_samples


@dataclass(frozen=True)
class ProbeWindow:
    pre_steps: int = 0
    post_steps: int = 10000

    @classmethod
    def parse(cls, pre_steps=0, post_steps=10000):
        pre = max(0, min(int(pre_steps), 250000))
        post = max(1, min(int(post_steps), 250000))
        return cls(pre_steps=pre, post_steps=post)


def differential_probe(rom, port, bit, level=0, pre_steps=0,
                       post_steps=10000, machine_factory=DD8822FirmwareMachine):
    """Compare released pin vs one electrically driven pin on fresh machines.

    Both machines execute the same baseline with all external GPIO released.
    The stimulated machine then has one selected pin driven to ``level``; the
    reference machine keeps it released. Both execute the same post-stimulus
    instruction budget in lockstep.

    This is intentionally observational. A difference demonstrates that the
    firmware can see/respond to the pin under that state; it does not identify
    what the physical Protel PCB connects to that pin.
    """
    address, bit = parse_pin(port, bit)
    window = ProbeWindow.parse(pre_steps, post_steps)
    reference = machine_factory(bytes(rom))
    stimulated = machine_factory(bytes(rom))

    if window.pre_steps:
        # Baseline is intentionally bulk-executed for speed. Both instances are
        # deterministic and begin from identical released-pin state.
        reference.step(window.pre_steps)
        stimulated.step(window.pre_steps)

    baseline_reference = _state_registers(reference)
    baseline_stimulated = _state_registers(stimulated)
    stimulus = drive_pin(stimulated, address, bit, level,
                         source="differential-probe")

    first, ref_samples, stim_samples = _run_pair(
        reference, stimulated, window.post_steps
    )

    ram_differences = _ram_diff(reference, stimulated)
    ref_state = _state_registers(reference)
    stim_state = _state_registers(stimulated)
    control_flow_diverged = first is not None
    state_diverged = ref_state != stim_state or bool(ram_differences)

    ref_snap = reference.snapshot()
    stim_snap = stimulated.snapshot()
    return {
        "pin": stimulus,
        "window": {
            "pre_steps": window.pre_steps,
            "post_steps": window.post_steps,
        },
        "baseline_equal": baseline_reference == baseline_stimulated,
        "diverged": control_flow_diverged or state_diverged,
        "control_flow_diverged": control_flow_diverged,
        "state_diverged": state_diverged,
        "first_divergence": first,
        "released": {
            "registers": _registers(reference),
            "ctu": ref_snap.get("ctu", {}),
            "timer": ref_snap.get("timer", {}),
            "row_receive": ref_snap.get("row_receive", {}),
            "rxc": ref_snap.get("rxc", {}),
        },
        "stimulated": {
            "registers": _registers(stimulated),
            "ctu": stim_snap.get("ctu", {}),
            "timer": stim_snap.get("timer", {}),
            "row_receive": stim_snap.get("row_receive", {}),
            "rxc": stim_snap.get("rxc", {}),
        },
        "ram_differences": ram_differences,
        "pc_samples": {
            "released": ref_samples,
            "stimulated": stim_samples,
        },
        "interpretation": (
            "electrical/control-flow observation only; no physical phone "
            "signal identity is implied by this result"
        ),
    }
