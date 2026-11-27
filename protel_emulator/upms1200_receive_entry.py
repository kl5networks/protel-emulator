"""Reset-to-REL receive setup under explicit status, PC5 and RXC fixtures.

Execution-site counts are passive exact-image observations, not decoded
payloads. Constant RXC trains are electrical stimuli without audio meaning.
"""

from .upms1200 import MAX_STEPS, UPMS1200Error, UPMS1200Machine
from .upms1200_session import DEFAULT_SESSION_COMMAND, _checkpoint

CHECKPOINTS = (3_600_000, 4_300_000, 6_300_000)
RECEIVE_SITES = {
    "rel_setup": 0xE420,
    "external_disable_setup": 0xE447,
    "pulse_width_setup": 0xE4B4,
    "decoder_call": 0xE4ED,
    "receive_recovery": 0xE5DC,
}


def validate_receive_entry_options(rxc_half_periods=(), bit_cycles=746, start_cycle=100_000,
                                   checkpoint_steps=2_000_000, end_cycle=6_300_000):
    if (not isinstance(rxc_half_periods, (list, tuple)) or len(rxc_half_periods) > 4
            or any(type(p) is not int or not 16 <= p <= MAX_STEPS for p in rxc_half_periods)
            or len(set(rxc_half_periods)) != len(rxc_half_periods)
            or type(bit_cycles) is not int or not 128 <= bit_cycles <= 32768
            or type(start_cycle) is not int or start_cycle < 1
            or start_cycle + (len(DEFAULT_SESSION_COMMAND) + 1) * 12 * bit_cycles >= 3_000_000
            or type(end_cycle) is not int or not CHECKPOINTS[-1] <= end_cycle <= 10_000_000
            or type(checkpoint_steps) is not int or not 1 <= checkpoint_steps <= 2_000_000):
        raise UPMS1200Error("receive entry needs up to four unique RXC half periods of 16..1000000, a host command before cycle 3000000, an end cycle of 6300000..10000000 and 1..2000000 checkpoint steps")


def probe_receive_entry_matrix(raw, *, rxc_half_periods=(), bit_cycles=746,
                               start_cycle=100_000, checkpoint_steps=2_000_000, receive_trace=False,
                               end_cycle=6_300_000):
    """Compare held 08 vs 08-to-00, each with no RXC and selected trains.

PC5 is pulled low at cycle 3000000 in every case; its board role is unknown.
Only the initial host command is sent. No online host escape is supplied.
"""
    if type(receive_trace) is not bool:
        raise UPMS1200Error("receive trace must be a boolean")
    validate_receive_entry_options(rxc_half_periods, bit_cycles, start_cycle, checkpoint_steps, end_cycle)
    checkpoints = CHECKPOINTS + ((end_cycle,) if end_cycle > CHECKPOINTS[-1] else ())
    cases = []
    for transition in (False, True):
        for period in (None, *rxc_half_periods):
            machine = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled",
                                      rxc_half_period=period)
            if receive_trace:
                machine.attach_receive_trace()
            host = machine.attach_host_serial(bit_cycles)
            host.queue(DEFAULT_SESSION_COMMAND.encode("ascii") + b"\r", start_cycle=start_cycle)
            inputs = machine.attach_control_inputs({2: 8})
            changes = [{"cpu_cycle": 3_800_000, "address": 2, "value": 0}] if transition else []
            if changes:
                inputs.queue(changes)
            pins = [{"cpu_cycle": 3_000_000, "port": "C", "mask": 32, "value": 0}]
            machine.attach_call_pins().queue(pins)
            row = {"condition": "08-to-00" if transition else "held-08",
                   "rxc_half_period_cpu_cycles": period, "control_changes": changes,
                   "pin_events": pins, "checkpoints": []}
            for deadline in checkpoints:
                report = _checkpoint(machine, deadline, checkpoint_steps)
                report["receive_execution_sites"] = {
                    "enabled": machine.image.revision in ("3.7", "4.1"),
                    "scope": "passive exact-ROM PC counts; no payload acceptance implied",
                    "sites": [{"name": name, "pc": "%04X" % pc,
                               "executions": machine.hotspots[pc]}
                              for name, pc in RECEIVE_SITES.items()]
                    if machine.image.revision in ("3.7", "4.1") else []}
                row["checkpoints"].append(report)
                if not report["deadline_reached"]:
                    break
            row["case_stop_reason"] = "all-checkpoints-reached" if len(row["checkpoints"]) == len(checkpoints) and report["deadline_reached"] else "checkpoint-unfinished"
            cases.append(row)
    return {"scope": "REL receive-entry experiment; no audio or interoperable call proved",
            "command": DEFAULT_SESSION_COMMAND, "serial_start_cpu_cycle": start_cycle,
            "checkpoint_steps_limit": checkpoint_steps,
            "checkpoint_cpu_cycles": list(checkpoints),
            "rxc_scope": "constant electrical train from reset; no tone or baud identity assigned",
            "cases": cases}
