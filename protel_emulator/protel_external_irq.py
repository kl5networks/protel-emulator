"""Opt-in DD8822 board IRQ experiment for explicitly driven status inputs.

F88F dispatches (~$24 & $23 & 7) through F8A8. Only bits supplied by an
experimental read overlay can request this interrupt; ordinary RAM values do
not become hardware inputs. PCB decode and priority against CTU sources remain
unverified. This controller neither acknowledges inputs nor writes ROM state.
"""


class DD8822ExternalIRQ:
    def __init__(self):
        self.delivered = 0
        self.last_sources = 0

    def service(self, machine):
        cpu = machine.cpu
        if cpu.p & cpu.INTERRUPT:
            return False
        # Runs after every instruction, so the common "no source" answer is
        # reached in as few lookups as possible.
        memory = machine.memory
        inputs = memory.external_inputs.get(0x24)
        if inputs is None:          # nothing driven: no source can be asserted
            return False
        sources = (~inputs.get("value", 0) & inputs.get("mask", 0) & 7 &
                   memory.low_ram[0x23])
        if not sources:
            return False
        if hasattr(cpu, "waiting"):
            cpu.waiting = False
        cpu.stPushWord(cpu.pc)
        cpu.p &= ~cpu.BREAK
        cpu.stPush(cpu.p | cpu.UNUSED)
        cpu.p |= cpu.INTERRUPT
        cpu.p &= ~cpu.DECIMAL
        cpu.pc = machine.image.vector("external")
        cpu.processorCycles += 7
        self.delivered += 1
        self.last_sources = sources
        machine.trace.append({"kind": "dd8822-external-irq", "vector": "FFFA",
                              "pc": "%04X" % cpu.pc, "sources": "%02X" % sources,
                              "status": "experimental"})
        machine._advance_timer(7)
        machine._advance_row_receive(7)
        return True

    def armed(self, machine):
        """True when some source is asserted and only the CPU's I flag stands
        between it and an interrupt -- the phone loop then services it after
        every instruction, as research does."""
        memory = machine.memory
        inputs = memory.external_inputs.get(0x24)
        if inputs is None:
            return False
        return bool(~inputs.get("value", 0) & inputs.get("mask", 0) & 7 &
                    memory.low_ram[0x23])

    def snapshot(self):
        return {"enabled": True, "status": "experimental",
                "status_input": "$24.0..2", "mask_byte": "$23.0..2",
                "vector": "FFFA", "irqs_delivered": self.delivered,
                "last_sources": "%02X" % self.last_sources,
                "trigger": "level, explicitly driven inputs only",
                "physical_wiring_verified": False,
                "priority_verified": False}
