"""The heater's error and warning codes, decoded from its /status bit fields.

VolatileErrors clear by themselves once the cause goes away (the element
stays off meanwhile, except for the E4 warning). NonVolatileErrors stay
until a technician resets the thermostat. Codes are the ones the heater's
documentation and app use (E2, A1, ...).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .entity import as_int

# NonVolatileErrors bit 0x02: heating paused because it's too hot around the
# heater. It resumes by itself, so it is an info notice with its own sensor,
# not an error.
HIGH_AMBIENT_PAUSE_BIT = 0x02


@dataclass(frozen=True)
class HeaterError:
    code: str
    description: str
    # True when a technician has to reset the thermostat (non-volatile).
    needs_reset: bool = False


VOLATILE: dict[int, HeaterError] = {
    0x01: HeaterError("E2", "Upper temperature probe short-circuited"),
    0x02: HeaterError("E2", "Upper temperature probe disconnected (open circuit)"),
    0x04: HeaterError("E2", "Lower temperature probe short-circuited"),
    0x08: HeaterError("E2", "Lower temperature probe disconnected (open circuit)"),
    0x10: HeaterError("E3", "The two temperature probes differ by more than 50 °C"),
    0x20: HeaterError("E9", "The thermostat has lost contact with its Wi-Fi module"),
    0x40: HeaterError("E4", "Slow heating: element on for 2 hours with little temperature rise (warning; a hot tap left open can cause it)"),
}

NON_VOLATILE: dict[int, HeaterError] = {
    0x01: HeaterError("A3", "Water temperature rising with the element off", True),
    0x08: HeaterError("A2", "Element switched on without water (dry heating)", True),
    0x10: HeaterError("A1", "Upper temperature probe above 105 °C", True),
    0x20: HeaterError("A1", "Lower temperature probe above 105 °C", True),
    0x40: HeaterError("A4", "Thermostat memory corrupted", True),
}


def active_errors(status: dict[str, Any]) -> list[HeaterError] | None:
    """The errors a /status reading reports, in bit order; None if it has neither field.

    The high-ambient pause is left out. Bits without a known meaning are
    listed as unknown rather than dropped.
    """
    volatile = as_int(status.get("VolatileErrors"))
    lasting = as_int(status.get("NonVolatileErrors"))
    if volatile is None and lasting is None:
        return None
    found: list[HeaterError] = []
    for field, value, known, needs_reset in (
        ("VolatileErrors", volatile, VOLATILE, False),
        ("NonVolatileErrors", lasting, NON_VOLATILE, True),
    ):
        if not value or value < 0:
            continue
        # The fields are small bit masks; a nonsense value can't list more
        # than 32 entries.
        for bit in (1 << shift for shift in range(32)):
            if value & bit and not (needs_reset and bit == HIGH_AMBIENT_PAUSE_BIT):
                found.append(
                    known.get(bit)
                    or HeaterError("?", f"Unknown error ({field} bit 0x{bit:02x})", needs_reset)
                )
    return found
