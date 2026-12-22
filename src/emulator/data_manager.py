"""Data manager for caching and synchronizing meter data."""

import dataclasses
import threading
import time
from dataclasses import dataclass, field

from ..config import PhaseConfig, Settings, TotalsConfig, get_logger
from ..data_sources import HomeAssistantClient, discover_dsmr_entities
from ..data_sources.homeassistant import POWER_UNITS

logger = get_logger(__name__)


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


# Longest age of a constant reading when Home Assistant cannot confirm that the
# meter still reports (see HomeAssistantClient.get_live_age).
UNCONFIRMED_MAX_AGE = 300.0

# No house connection reaches this per phase (3x80 A is 18 kW per phase).
MAX_PHASE_POWER_W = 100_000.0
PLAUSIBLE_VOLTAGE = (80.0, 300.0)

AUTH_FAILURE_POLL_INTERVAL = 60.0


class MeterReadError(Exception):
    """A configured power entity has no usable value."""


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


class DataManager:
    """Manages meter data fetching and caching."""

    def __init__(self, settings: Settings):
        """Initialize the data manager.

        Args:
            settings: Application settings.
        """
        self._settings = settings
        self._data = MeterData()
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        # Track last_updated timestamps per entity to sync with P1 meter updates
        self._last_timestamps: dict[str, str | None] = {}
        self._cycle_ages: list[float] = []
        self._last_problem: str | None = None

        # Initialize Home Assistant client
        ha_config = settings.homeassistant
        self._ha_client = HomeAssistantClient(
            url=ha_config.url,
            token=ha_config.token,
            use_https=ha_config.use_https,
            verify_ssl=ha_config.verify_ssl,
            timeout=ha_config.timeout,
        )

        # Spoof state
        self._spoof_active: bool = False
        self._spoof_last_tick: float = 0.0
        self._spoof_energy_baseline: float = 0.0
        self._spoof_energy_returned_baseline: float = 0.0
        self._spoof_accumulated_energy: float = 0.0
        self._spoof_accumulated_returned: float = 0.0

    def start(self) -> None:
        """Start the background polling thread."""
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return

        # Run auto-discovery if enabled
        if self._settings.dsmr.auto_discover:
            if self._settings.dsmr.single_phase or self._settings.dsmr.three_phase:
                logger.warning(
                    "Manually configured entities are only a fallback while "
                    "auto_discover is on; set it to false to use them"
                )
            self._run_discovery()

        self._stop_event.clear()
        self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._poll_thread.start()
        logger.info("Data manager started")

    def _needs_discovery(self, seconds_since_last: float) -> bool:
        """Check if auto-discovery should be retried.

        Every 30 s until entities are known; every 5 minutes while the known
        ones give no reading, because they may have been renamed or removed.
        """
        if not self._settings.dsmr.auto_discover:
            return False
        if not self._settings.dsmr.has_any_entity():
            return seconds_since_last >= 30
        return seconds_since_last >= 300 and not self.get_data().is_usable

    def _run_discovery(self) -> None:
        """Run DSMR entity auto-discovery."""
        ha_config = self._settings.homeassistant

        logger.info("Running DSMR entity auto-discovery...")

        try:
            discovered = discover_dsmr_entities(
                url=ha_config.url,
                token=ha_config.token,
                use_https=ha_config.use_https,
                verify_ssl=ha_config.verify_ssl,
            )

            if not discovered.has_power_data():
                logger.warning(
                    "No DSMR power entities discovered",
                    hint="Check Home Assistant DSMR integration or configure entities manually",
                )
                return

            # Build configuration from discovered entities
            single_phase = None
            three_phase = None

            if discovered.is_three_phase:
                three_phase = {
                    "phase_a": {
                        "voltage": discovered.phase_a.voltage,
                        "current": discovered.phase_a.current,
                        "power": discovered.phase_a.power,
                        "power_returned": discovered.phase_a.power_returned,
                    },
                    "phase_b": {
                        "voltage": discovered.phase_b.voltage,
                        "current": discovered.phase_b.current,
                        "power": discovered.phase_b.power,
                        "power_returned": discovered.phase_b.power_returned,
                    },
                    "phase_c": {
                        "voltage": discovered.phase_c.voltage,
                        "current": discovered.phase_c.current,
                        "power": discovered.phase_c.power,
                        "power_returned": discovered.phase_c.power_returned,
                    },
                }
                logger.info(
                    "Discovered three-phase configuration",
                    phase_a_power=discovered.phase_a.power,
                    phase_b_power=discovered.phase_b.power,
                    phase_c_power=discovered.phase_c.power,
                )
            else:
                single_phase = {
                    "power": discovered.power_total,
                    "power_returned": discovered.power_returned_total,
                }
                logger.info(
                    "Discovered single-phase configuration",
                    power=discovered.power_total,
                )

            totals = TotalsConfig(
                energy_delivered=discovered.totals.energy_delivered,
                energy_returned=discovered.totals.energy_returned,
                energy_delivered_tariff_1=discovered.totals.energy_delivered_tariff_1,
                energy_delivered_tariff_2=discovered.totals.energy_delivered_tariff_2,
                energy_returned_tariff_1=discovered.totals.energy_returned_tariff_1,
                energy_returned_tariff_2=discovered.totals.energy_returned_tariff_2,
            )

            # Update settings with discovered entities
            self._settings.dsmr.set_discovered_entities(
                single_phase=single_phase,
                three_phase=three_phase,
                totals=totals,
                is_three_phase=discovered.is_three_phase,
            )

            logger.info(
                "DSMR auto-discovery completed successfully",
                is_three_phase=discovered.is_three_phase,
            )

            # Log the discovered entities for debugging
            if discovered.is_three_phase:
                logger.info(
                    "Phase A entities",
                    power=discovered.phase_a.power or "(not found)",
                    power_returned=discovered.phase_a.power_returned or "(not found)",
                    current=discovered.phase_a.current or "(not found)",
                    voltage=discovered.phase_a.voltage or "(not found)",
                )
                logger.info(
                    "Phase B entities",
                    power=discovered.phase_b.power or "(not found)",
                    power_returned=discovered.phase_b.power_returned or "(not found)",
                    current=discovered.phase_b.current or "(not found)",
                    voltage=discovered.phase_b.voltage or "(not found)",
                )
                logger.info(
                    "Phase C entities",
                    power=discovered.phase_c.power or "(not found)",
                    power_returned=discovered.phase_c.power_returned or "(not found)",
                    current=discovered.phase_c.current or "(not found)",
                    voltage=discovered.phase_c.voltage or "(not found)",
                )
            else:
                logger.info(
                    "Single phase entities",
                    power=discovered.power_total or "(not found)",
                    power_returned=discovered.power_returned_total or "(not found)",
                )

        except Exception as e:
            logger.error("DSMR auto-discovery failed", error=str(e))

    def stop(self) -> None:
        """Stop the background polling thread."""
        self._stop_event.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=5.0)
            self._poll_thread = None
        self._ha_client.close()
        logger.info("Data manager stopped")

    @property
    def _spoof_configured(self) -> bool:
        """Return True if spoof entities are configured."""
        cfg = self._settings.spoof
        return bool(cfg.enable_sensor and cfg.power_entity)

    def get_data(self) -> MeterData:
        """Get the current meter data.

        Returns:
            Copy of current meter data.
        """
        with self._lock:
            return dataclasses.replace(
                self._data,
                phase_a=dataclasses.replace(self._data.phase_a),
                phase_b=dataclasses.replace(self._data.phase_b),
                phase_c=dataclasses.replace(self._data.phase_c),
            )

    def _poll_loop(self) -> None:
        """Background polling loop."""
        poll_interval = max(0.1, self._settings.homeassistant.poll_interval)
        last_discovery = time.monotonic()

        while not self._stop_event.is_set():
            if self._needs_discovery(time.monotonic() - last_discovery):
                self._run_discovery()
                last_discovery = time.monotonic()

            try:
                self._fetch_data()
                self._report_problem(
                    None if self.get_data().is_usable else "the meter reading is stale"
                )
            except MeterReadError as e:
                self._report_problem(str(e))
            except Exception as e:
                self._report_problem(f"unexpected error: {e}")

            # Home Assistant may ban an address that keeps failing to log in.
            wait = (
                AUTH_FAILURE_POLL_INTERVAL
                if self._ha_client.auth_failed is True
                else poll_interval
            )
            self._stop_event.wait(wait)

    def _report_problem(self, problem: str | None) -> None:
        """Log a change in availability once instead of on every poll."""
        if problem == self._last_problem:
            return
        self._last_problem = problem
        if problem is None:
            logger.info("Meter data available")
        else:
            logger.warning("No current meter data", reason=problem)

    def _fetch_data(self) -> None:
        """Fetch one reading from Home Assistant.

        The cached reading is only replaced by a complete one. When reading fails
        it stays in place and goes stale, it is never refreshed.

        Raises:
            MeterReadError: If the meter has no usable reading.
        """
        new_data = MeterData(max_age=self._settings.homeassistant.max_data_age)
        now = time.time()
        spoof_power = self._read_spoof_power() if self._spoof_configured else None

        try:
            any_changed = self._read_power(new_data)
            new_data.timestamp = now - self._reading_age(new_data)
        except MeterReadError:
            # Part of this reading was not stored, so the next one is a change.
            self._last_timestamps.clear()
            if spoof_power is None:
                raise
            # A spoofed value does not depend on the meter.
            new_data = MeterData(max_age=new_data.max_age)
            any_changed = True

        if spoof_power is None and not any_changed and self._data.is_valid:
            with self._lock:
                self._data.timestamp = new_data.timestamp
                self._data.max_age = new_data.max_age
            return

        totals = self._settings.dsmr.get_totals()
        new_data.total_energy = self._read_energy(
            totals.energy_delivered,
            totals.energy_delivered_tariff_1,
            totals.energy_delivered_tariff_2,
            previous=self._data.total_energy,
        )
        new_data.total_energy_returned = self._read_energy(
            totals.energy_returned,
            totals.energy_returned_tariff_1,
            totals.energy_returned_tariff_2,
            previous=self._data.total_energy_returned,
        )

        for phase in [new_data.phase_a, new_data.phase_b, new_data.phase_c]:
            phase.calculate_derived()

        if spoof_power is not None:
            self._apply_spoof(new_data, spoof_power, now)
            # The real reading is not stored; fetch it anew after spoofing.
            self._last_timestamps.clear()

        new_data.is_valid = True
        with self._lock:
            self._data = new_data

        logger.debug(
            "Data updated",
            total_power=new_data.total_power,
            phase_a_power=new_data.phase_a.active_power,
            phase_b_power=new_data.phase_b.active_power,
            phase_c_power=new_data.phase_c.active_power,
        )

    def _phase_configs(self) -> list[tuple[str, PhaseConfig]]:
        """Return the entities per phase; a single-phase total goes on phase A."""
        dsmr = self._settings.dsmr
        if dsmr.is_three_phase():
            return [
                (name, dsmr.get_phase_config(name))
                for name in ("phase_a", "phase_b", "phase_c")
            ]
        return [("phase_a", dsmr.get_single_phase_config())]

    def _read_power(self, data: MeterData) -> bool:
        """Read all phases into data and return whether any entity changed."""
        self._cycle_ages = []
        configs = self._phase_configs()
        if not any(c.power or c.power_returned for _, c in configs):
            raise MeterReadError("no power entities are configured or discovered")

        changed = False
        for name, config in configs:
            if self._fetch_phase_data(config, getattr(data, name)):
                changed = True
        return changed

    def _reading_age(self, data: MeterData) -> float:
        """Return how long ago the meter reported.

        Home Assistant keeps the last value when telegrams stop, so a frozen
        reading has to be recognised by its age.
        """
        if not self._cycle_ages:
            return 0.0
        age = min(self._cycle_ages)
        if age <= data.max_age:
            return age

        # The states API does not show repeated reports of the same value.
        entity_ids = [
            entity_id
            for _, config in self._phase_configs()
            for entity_id in (config.power, config.power_returned)
            if entity_id
        ]
        live_age = self._ha_client.get_live_age(entity_ids)
        if live_age is not None:
            return live_age
        data.max_age = max(data.max_age, UNCONFIRMED_MAX_AGE)
        return age

    def _read_energy(
        self, total: str, tariff_1: str, tariff_2: str, previous: float | None
    ) -> float | None:
        """Read an energy counter in Wh, from the total or the sum of the tariffs.

        A counter that cannot be read keeps its previous value: a drop would be
        booked as a meter reset.
        """
        value = self._ha_client.get_value(total) if total else None
        if value:
            return value

        tariffs = [e for e in (tariff_1, tariff_2) if e]
        if tariffs:
            values = [self._ha_client.get_value(e) for e in tariffs]
            if all(v is not None for v in values):
                return sum(v for v in values if v is not None)
        if value is not None or not (total or tariffs):
            return 0.0
        return previous or None

    def _read_spoof_power(self) -> float | None:
        """Return the spoofed power in W, or None to serve the real reading."""
        cfg = self._settings.spoof
        active = bool(self._ha_client.get_bool_state(cfg.enable_sensor))
        power = self._ha_client.get_value(cfg.power_entity) if active else None

        if active != self._spoof_active:
            logger.info("Power spoofing switched", active=active)
            self._spoof_last_tick = 0.0
        self._spoof_active = active

        if power is not None and abs(power) > MAX_PHASE_POWER_W:
            logger.warning("Ignoring implausible spoof power", power_w=power)
            return None
        return power

    def _apply_spoof(self, data: MeterData, spoof_power: float, now: float) -> None:
        """Replace the reading by the spoofed power, spread over three phases.

        The energy counters continue from their real value when spoofing started
        and accumulate the spoofed power, so that consumers see consistent data.
        """
        if self._spoof_last_tick == 0.0:
            self._spoof_last_tick = now
            self._spoof_energy_baseline = data.total_energy or 0.0
            self._spoof_energy_returned_baseline = data.total_energy_returned or 0.0
            self._spoof_accumulated_energy = 0.0
            self._spoof_accumulated_returned = 0.0

        energy = abs(spoof_power) * max(0.0, now - self._spoof_last_tick) / 3600.0
        self._spoof_last_tick = now
        if spoof_power >= 0:
            self._spoof_accumulated_energy += energy
        else:
            self._spoof_accumulated_returned += energy

        per_phase = spoof_power / 3.0
        for phase in [data.phase_a, data.phase_b, data.phase_c]:
            phase.power = max(per_phase, 0.0)
            phase.power_returned = max(-per_phase, 0.0)
            phase.current = abs(per_phase) / phase.voltage
            phase.apparent_power = 0.0  # reset so calculate_derived recomputes
            phase.calculate_derived()

        data.timestamp = now
        data.total_energy = self._spoof_energy_baseline + self._spoof_accumulated_energy
        data.total_energy_returned = (
            self._spoof_energy_returned_baseline + self._spoof_accumulated_returned
        )

    def _fetch_phase_data(self, config: PhaseConfig, phase_data: PhaseData) -> bool:
        """Fetch data for a single phase.

        Many DSMR meters provide no voltage; then 230 V is used. A missing
        current is derived from the power.

        Args:
            config: Phase configuration with entity IDs.
            phase_data: PhaseData object to update.

        Returns:
            True if any power entity changed since the previous poll.

        Raises:
            MeterReadError: If a configured power entity has no usable value.
        """
        changed = False

        if config.voltage:
            value = self._ha_client.get_value(config.voltage)
            low, high = PLAUSIBLE_VOLTAGE
            if value is not None and low <= value <= high:
                phase_data.voltage = value

        current = None
        if config.current:
            current = self._ha_client.get_value(config.current)

        if config.power:
            power, changed = self._read_power_entity(config.power)
            if power >= 0:
                phase_data.power = power
            else:
                phase_data.power_returned = -power

        # A negative consumption already is the return
        if config.power_returned and phase_data.power_returned == 0.0:
            power, return_changed = self._read_power_entity(config.power_returned)
            # Some sources report the returned power as a negative number.
            phase_data.power_returned = abs(power)
            changed = changed or return_changed

        phase_data.current = (
            abs(current)
            if current is not None
            else abs(phase_data.active_power) / phase_data.voltage
        )
        return changed

    def _read_power_entity(self, entity_id: str) -> tuple[float, bool]:
        """Return the power in W and whether the entity changed.

        Raises:
            MeterReadError: If the value is missing or implausible. Treating it as
                0 W would make a battery regulate on a wrong total.
        """
        entity = self._ha_client.get_entity_with_unit(entity_id)
        value = entity.converted_value
        if value is None:
            raise MeterReadError(f"{entity_id} has no value")
        if entity.unit and entity.unit not in POWER_UNITS:
            raise MeterReadError(f"{entity_id} is in {entity.unit}, not a power unit")
        if abs(value) > MAX_PHASE_POWER_W:
            raise MeterReadError(f"{entity_id} is implausible: {value:.0f} W")

        if entity.age is not None:
            self._cycle_ages.append(entity.age)
        changed = entity.last_updated != self._last_timestamps.get(entity_id)
        self._last_timestamps[entity_id] = entity.last_updated
        return value, changed
