"""Explicit raw-key experiment for DD8822's F055 input contract.

$24.0 low selects the $28 low-nibble lookup at F063. These are firmware
addresses, not verified keypad PCB wiring. No logical digit mapping is guessed.
"""


class DD8822Keypad:
    EVIDENCE = "operator-selected raw key experiment; DD8822 F055/F063"

    @staticmethod
    def validate_bus(bus):
        for address, mask in ((0x24, 1), (0x28, 15)):
            if bus.external_inputs.get(address, {}).get("mask", 0) & mask:
                raise ValueError("raw keypad status/code input is already configured")

    def __init__(self, bus):
        self.validate_bus(bus)
        self.bus = bus
        self.code = None
        self.presses = 0
        bus.drive_status_input(0x28, 0, 15, self.EVIDENCE)
        bus.drive_status_input(0x24, 1, 1, self.EVIDENCE)

    def press(self, code):
        if type(code) is not int or not 0 <= code <= 15:
            raise ValueError("raw key code must be an integer from 0 to 15")
        if self.code is not None:
            raise ValueError("release the held raw key first")
        self.bus.drive_status_input(0x28, code, 15, self.EVIDENCE)
        self.bus.drive_status_input(0x24, 0, 1, self.EVIDENCE)
        self.code = code
        self.presses += 1

    def release(self):
        self.bus.drive_status_input(0x24, 1, 1, self.EVIDENCE)
        self.code = None

    def disconnect(self):
        self.bus.release_status_input(0x24, 1)
        self.bus.release_status_input(0x28, 15)

    def snapshot(self):
        return {"enabled": True, "status": "experimental", "held_code": self.code,
                "presses": self.presses, "strobe": "$24.0 active low",
                "code_input": "$28.0..3", "physical_wiring_verified": False,
                "logical_key_mapping_verified": False}
