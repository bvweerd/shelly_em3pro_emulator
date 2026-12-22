"""Meter data as the servers present it."""

import time
from dataclasses import dataclass, field


@dataclass
class PhaseData:
    """Data for a single phase."""

    voltage: float = 230.0  # V
    current: float = 0.0  # A
    power: float = 0.0  # W (positive = consumption, negative = production)
    power_returned: float = 0.0  # W
    apparent_power: float = 0.0  # VA
    power_factor: float = 1.0
    frequency: float = 50.0  # Hz

    # Energy totals (Wh)
    energy_total: float = 0.0
    energy_returned_total: float = 0.0

    @property
    def active_power(self) -> float:
        """Net active power (consumption - production)."""
        return self.power - self.power_returned

    def calculate_derived(self) -> None:
        """Calculate derived values from primary measurements."""
        # Apparent power: magnitude = V × I, sign follows active power
        # direction (negative = export) to match real Shelly Pro 3EM.
        # It is never below the active power; DSMR rounds current to whole amps.
        if self.apparent_power == 0.0 and self.voltage > 0:
            magnitude = max(self.voltage * abs(self.current), abs(self.active_power))
            sign = -1 if self.active_power < 0 else 1
            self.apparent_power = sign * magnitude

        if abs(self.apparent_power) > 0:
            self.power_factor = min(
                1.0, abs(self.active_power) / abs(self.apparent_power)
            )


@dataclass
class MeterData:
    """Complete meter data."""

    phase_a: PhaseData = field(default_factory=PhaseData)
    phase_b: PhaseData = field(default_factory=PhaseData)
    phase_c: PhaseData = field(default_factory=PhaseData)

    # Totals
    # Wh; None = configured but not read yet. Never report 0 for that: consumers
    # treat a counter going 0 -> real value as consumption.
    total_energy: float | None = 0.0
    total_energy_returned: float | None = 0.0

    # Metadata
    timestamp: float = 0.0  # When the meter reported, not when it was fetched
    is_valid: bool = False
    max_age: float = 60.0

    @property
    def is_stale(self) -> bool:
        """Check if data is too old to be considered reliable."""
        if self.timestamp <= 0:
            return False
        age = time.time() - self.timestamp
        # A clearly negative age means the system clock was set back.
        return age > self.max_age or age < -self.max_age

    @property
    def is_usable(self) -> bool:
        """Whether the data may be served as the current reading."""
        return self.is_valid and not self.is_stale

    @property
    def total_power(self) -> float:
        """Total active power across all phases."""
        return (
            self.phase_a.active_power
            + self.phase_b.active_power
            + self.phase_c.active_power
        )

    @property
    def total_current(self) -> float:
        """Total current across all phases."""
        return self.phase_a.current + self.phase_b.current + self.phase_c.current

    @property
    def total_apparent_power(self) -> float:
        """Total apparent power across all phases."""
        return (
            self.phase_a.apparent_power
            + self.phase_b.apparent_power
            + self.phase_c.apparent_power
        )


def build_em_status(meter_data: MeterData, em_id: int = 0) -> dict:
    """Build the EM component status dict from meter data.

    Without a current reading every measurement is null, as the Shelly API
    allows, with the error ``power_meter_failure``. An old value must never look
    current: batteries regulate on it.

    Args:
        meter_data: Current meter data.
        em_id: EM component ID (default 0).

    Returns:
        Dictionary with EM status fields.
    """
    usable = meter_data.is_usable

    def number(value: float, digits: int) -> float | None:
        return round(value, digits) if usable else None

    status: dict = {"id": em_id}
    for name, phase in (
        ("a", meter_data.phase_a),
        ("b", meter_data.phase_b),
        ("c", meter_data.phase_c),
    ):
        status |= {
            f"{name}_current": number(phase.current, 3),
            f"{name}_voltage": number(phase.voltage, 1),
            f"{name}_act_power": number(phase.active_power, 1),
            f"{name}_aprt_power": number(phase.apparent_power, 1),
            f"{name}_pf": number(phase.power_factor, 2),
            f"{name}_freq": number(phase.frequency, 1),
            f"{name}_errors": [],
        }
    return status | {
        "n_current": None,
        "n_errors": [],
        "total_current": number(meter_data.total_current, 3),
        "total_act_power": number(meter_data.total_power, 1),
        "total_aprt_power": number(meter_data.total_apparent_power, 1),
        "user_calibrated_phase": [],
        "errors": [] if usable else ["power_meter_failure"],
    }
