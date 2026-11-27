"""Fresh-reset differential status experiments, never a carrier model.

Every candidate byte is supplied through the existing PB7 fixture. Replies,
control writes and sampled bytes come from execution/observation of the ROM.
"""

DEFAULT_STATUS_COMMAND = "AT&D0S7=1A"
MAX_STATUS_STEPS = 2_000_000


def status_cases(address=2, bits=tuple(range(8)), transition_cycle=None):
    """Bounded deterministic plan: two baselines, paired bit changes, transitions."""
    if (type(address) is not int or not 0 <= address <= 7
            or not isinstance(bits, (tuple, list)) or not 1 <= len(bits) <= 8
            or any(type(b) is not int or not 0 <= b <= 7 for b in bits)
            or len(set(bits)) != len(bits)
            or transition_cycle is not None and (type(transition_cycle) is not int
                                                 or not 1 <= transition_cycle <= 10_000_000)):
        raise ValueError("status matrix needs address 0..7, unique bits 0..7 and optional cycle 1..10000000")
    cases = [{"id": "baseline-00", "initial_value": 0, "reference": None},
             {"id": "baseline-FF", "initial_value": 255, "reference": None}]
    for bit in sorted(bits):
        cases.extend((
            {"id": "set-bit-%d" % bit, "initial_value": 1 << bit,
             "reference": "baseline-00", "changed_bit": bit},
            {"id": "clear-bit-%d" % bit, "initial_value": 255 ^ (1 << bit),
             "reference": "baseline-FF", "changed_bit": bit}))
    if transition_cycle is not None:
        for initial, final in ((0, 255), (255, 0)):
            cases.append({"id": "transition-%02X-%02X" % (initial, final),
                          "initial_value": initial, "reference": "baseline-%02X" % initial,
                          "changes": [{"cpu_cycle": transition_cycle, "address": address, "value": final}]})
    return cases


def probe_status_matrix(raw, *, command=DEFAULT_STATUS_COMMAND, address=2,
                        bits=tuple(range(8)), steps=1_100_000, bit_cycles=746,
                        start_cycle=100_000, transition_cycle=None):
    """Execute up to twenty independently reset cases, at most two million steps each.

    Comparisons concern the retained serial transcript and control-write sequence.
    Changed output is causal evidence only within this fixture and finite budget.
    Timing shifts alone are not counted as transcript/sequence differences.
    """
    from .upms1200 import MAX_STEPS, UPMS1200Error, UPMS1200Machine

    try:
        plan = status_cases(address, bits, transition_cycle)
    except ValueError as exc:
        raise UPMS1200Error(str(exc)) from exc
    if (not isinstance(command, str) or not 1 <= len(command) <= 255
            or any(not 32 <= ord(c) <= 126 for c in command)
            or type(steps) is not int or not 1 <= steps <= MAX_STATUS_STEPS):
        raise UPMS1200Error("status matrix needs a printable ASCII command and 1..2000000 steps per case")
    cases = []
    references = {}
    for candidate in plan:
        machine = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
        try:
            host = machine.attach_host_serial(bit_cycles)
            host.queue(command.encode("ascii") + b"\r", start_cycle=start_cycle)
            inputs = machine.attach_control_inputs({address: candidate["initial_value"]})
            if candidate.get("changes"):
                inputs.queue(candidate["changes"])
        except ValueError as exc:
            raise UPMS1200Error(str(exc)) from exc
        remaining = steps
        while remaining:
            chunk = min(remaining, MAX_STEPS)
            machine.run(chunk)
            remaining -= chunk
            if machine.stop_reason != "instruction-budget":
                break
        serial = host.report()
        control = machine.bus.control.report()
        writes = [(e["address"], e["value"]) for e in control["recent_writes"]]
        signature = (serial["recent_valid_tx_text"], writes)
        reference = references.get(candidate["reference"])
        cases.append({**candidate, "cpu_cycles": machine.cpu.processorCycles,
            "instructions": machine.instructions, "final_pc": "%04X" % machine.cpu.pc,
            "stop_reason": machine.stop_reason,
            "host_serial": serial, "control_bus": control,
            "control_input_experiment": inputs.report(),
            "communication_mode": machine.bus.ctu.snapshot()["communication_mode"],
            "rxc_edges": machine.rxc_edges, "ignored_rom_writes": machine.bus.rom_writes,
            "comparison": None if reference is None else {
                "tx_text_changed": signature[0] != reference[0],
                "control_write_sequence_changed": signature[1] != reference[1],
                "retained_history_only": True}})
        references[candidate["id"]] = signature
    return {"scope": "supplied-byte differential experiment; no audio, carrier or hardware interop proved",
            "command": command, "address": address, "steps_per_case": steps,
            "clock_profile": "datasheet-unprescaled", "case_count": len(cases), "cases": cases}
