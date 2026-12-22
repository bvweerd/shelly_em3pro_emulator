"""Home Assistant REST API client."""

import math
import time
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ..config import get_logger

logger = get_logger(__name__)


# Units that need conversion to base units (W, Wh)
UNIT_CONVERSIONS = {
    "mW": 0.001,  # mW to W
    "kW": 1000.0,  # kW to W
    "MW": 1000000.0,  # MW to W
    "kWh": 1000.0,  # kWh to Wh
    "MWh": 1000000.0,  # MWh to Wh
}

POWER_UNITS = ("mW", "W", "kW", "MW")
UNUSABLE_STATES = ("unavailable", "unknown", "", None)

LIVE_AGE_TEMPLATE = (
    "{{ (now() - (expand(ids) | map(attribute='last_reported') | max))"
    ".total_seconds() }}"
)


@dataclass
class EntityValue:
    """Value with unit information."""

    value: float | None
    unit: str | None
    converted_value: float | None  # Value in base units (W, Wh)
    last_updated: str | None = None  # ISO timestamp from Home Assistant
    age: float | None = None  # Seconds since the last report, on HA's clock


def _server_time(response: httpx.Response) -> float:
    """Return Home Assistant's clock, so that clock skew does not affect ages."""
    try:
        return parsedate_to_datetime(response.headers["Date"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return time.time()


def _state_age(data: dict[str, Any], now: float) -> float | None:
    """Return the seconds between now and the newest timestamp of a state."""
    stamps = []
    for key in ("last_reported", "last_updated"):
        try:
            stamps.append(datetime.fromisoformat(data[key]).timestamp())
        except (KeyError, TypeError, ValueError):
            continue
    return max(0.0, now - max(stamps)) if stamps else None


class HomeAssistantClient:
    """Client for fetching data from Home Assistant REST API."""

    def __init__(
        self,
        url: str,
        token: str,
        use_https: bool = False,
        verify_ssl: bool = True,
        timeout: float = 10.0,
    ):
        """Initialize the Home Assistant client.

        Args:
            url: Base URL of Home Assistant (e.g., http://192.168.1.100:8123).
            token: Long-lived access token.
            use_https: Whether to use HTTPS.
            verify_ssl: Whether to verify SSL certificates.
            timeout: Request timeout in seconds.
        """
        # Normalize URL
        self._base_url = url.rstrip("/")
        if use_https and self._base_url.startswith("http://"):
            self._base_url = self._base_url.replace("http://", "https://", 1)

        self._token = token
        self._timeout = timeout
        self._verify_ssl = verify_ssl

        self._client = httpx.Client(
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=timeout,
            verify=verify_ssl,
        )

        self._connected = False
        self._last_error: str | None = None
        self._templates_allowed = True
        self.auth_failed = False

    def get_value(self, entity_id: str, auto_convert: bool = True) -> float | None:
        """Get the current value of an entity.

        Args:
            entity_id: The entity ID (e.g., sensor.power_consumption).
            auto_convert: If True, convert power to W and energy to Wh.

        Returns:
            The state as a finite float, or None if there is no usable value.
        """
        entity = self.get_entity_with_unit(entity_id)
        return entity.converted_value if auto_convert else entity.value

    def get_entity_with_unit(self, entity_id: str) -> EntityValue:
        """Get an entity's value, unit and age.

        Args:
            entity_id: The entity ID.

        Returns:
            EntityValue; its values are None if the entity has no usable value.
        """
        response = self._get_state(entity_id)
        if response is None:
            return EntityValue(None, None, None)
        data, now = response

        try:
            value = float(data["state"])
            if not math.isfinite(value):
                raise ValueError(f"not a finite number: {data['state']}")
        except (TypeError, ValueError) as e:
            self._last_error = f"Value error: {e}"
            logger.debug(
                "Entity state is not a number", entity_id=entity_id, error=str(e)
            )
            return EntityValue(None, None, None)

        unit = (data.get("attributes") or {}).get("unit_of_measurement")
        factor = UNIT_CONVERSIONS.get(unit, 1.0) if unit else 1.0
        return EntityValue(
            value=value,
            unit=unit,
            converted_value=value * factor,
            last_updated=data.get("last_updated"),
            age=_state_age(data, now),
        )

    def get_bool_state(self, entity_id: str) -> bool | None:
        """Get the boolean state of an entity such as a binary_sensor.

        Args:
            entity_id: The entity ID (e.g., binary_sensor.spoof_active).

        Returns:
            True if state is "on", False if not, None if unavailable/error.
        """
        response = self._get_state(entity_id)
        return None if response is None else response[0]["state"] == "on"

    def get_live_age(self, entity_ids: list[str]) -> float | None:
        """Get the seconds since Home Assistant last received any of the entities.

        The states API caches ``last_reported``: it does not move while a sensor
        keeps reporting the same value. A template sees the real time, but
        rendering one takes an administrator token.

        Returns:
            Age in seconds, or None if Home Assistant cannot tell.
        """
        if not self._templates_allowed:
            return None
        try:
            response = self._client.post(
                f"{self._base_url}/api/template",
                json={
                    "template": LIVE_AGE_TEMPLATE,
                    "variables": {"ids": entity_ids},
                },
            )
            if response.status_code in (401, 403):
                # Never retry: Home Assistant counts this as a failed login.
                self._templates_allowed = False
                logger.warning(
                    "The Home Assistant token has no administrator rights, so a "
                    "constant reading cannot be told from a dead meter"
                )
                return None
            response.raise_for_status()
            age = float(response.text)
            return age if math.isfinite(age) else None
        except (httpx.HTTPError, ValueError) as e:
            logger.debug("Could not read the live age", error=str(e))
            return None

    def _get_state(self, entity_id: str) -> tuple[dict[str, Any], float] | None:
        """Fetch a state object and the time on Home Assistant's clock.

        Failures are logged at debug level only: the data manager polls every
        second and reports a change in availability once.
        """
        if not entity_id:
            return None

        try:
            response = self._client.get(f"{self._base_url}/api/states/{entity_id}")
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            self.auth_failed = status in (401, 403)
            self._last_error = f"HTTP error: {status}"
            logger.debug("HTTP error", entity_id=entity_id, status_code=status)
            return None
        except Exception as e:
            self._connected = False
            self._last_error = f"Request error: {e}"
            logger.debug("Request error", entity_id=entity_id, error=str(e))
            return None

        self.auth_failed = False
        if not isinstance(data, dict) or data.get("state") in UNUSABLE_STATES:
            self._last_error = f"Entity unavailable: {entity_id}"
            return None

        self._connected = True
        self._last_error = None
        return data, _server_time(response)

    def is_connected(self) -> bool:
        """Check if connected to Home Assistant.

        Returns:
            True if the last request was successful.
        """
        return self._connected

    def test_connection(self) -> bool:
        """Test the connection to Home Assistant.

        Returns:
            True if connection is successful.
        """
        try:
            url = f"{self._base_url}/api/"
            response = self._client.get(url)
            response.raise_for_status()

            data = response.json()
            if "message" in data:
                logger.info("Connected to Home Assistant", message=data["message"])
                self._connected = True
                return True

            return False

        except Exception as e:
            logger.error("Connection test failed", error=str(e))
            self._connected = False
            return False

    def close(self) -> None:
        """Close the HTTP client."""
        self._client.close()

    @property
    def last_error(self) -> str | None:
        """Get the last error message."""
        return self._last_error
