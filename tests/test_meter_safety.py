"""Batteries regulate on the served power: it must be current or absent."""

import time
from datetime import UTC, datetime
from email.utils import format_datetime

import httpx
import pytest

from src.config import Settings, SpoofConfig, TotalsConfig
from src.config.settings import DSMRConfig, HomeAssistantConfig
from src.data_sources.dsmr_discovery import DSMRDiscovery
from src.emulator import DataManager, MeterData, PhaseData, ShellyDevice
from src.emulator.data_manager import MeterReadError
from src.emulator.meter_data import build_em_status
from src.servers import HTTPServer, UDPServer

EM_REQUEST = {"id": 1, "method": "EM.GetStatus", "params": {"id": 0}}


class FakeHomeAssistant:
    """Home Assistant REST API with its own clock and its cached timestamps."""

    def __init__(self, clock):
        self.clock = clock
        self.skew = 0.0
        self.states: dict[str, tuple[str, str | None, float]] = {}
        self.last_telegram = clock[0]
        self.status = 200
        self.admin = True
        self.template_calls = 0

    def set(self, entity_id, state, unit="W"):
        self.states[entity_id] = (str(state), unit, self.clock[0])
        self.last_telegram = self.clock[0]

    def telegram(self):
        """Report the same values again: the states API does not show this."""
        self.last_telegram = self.clock[0]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.status is None:
            raise httpx.ConnectError("down")
        now = self.clock[0] + self.skew
        headers = {"Date": format_datetime(datetime.fromtimestamp(now, UTC), True)}
        if request.url.path == "/api/template":
            self.template_calls += 1
            if not self.admin:
                return httpx.Response(401)
            return httpx.Response(200, text=str(self.clock[0] - self.last_telegram))
        entity_id = request.url.path.removeprefix("/api/states/")
        if self.status != 200 or entity_id not in self.states:
            return httpx.Response(self.status if self.status != 200 else 404)
        state, unit, changed = self.states[entity_id]
        stamp = datetime.fromtimestamp(changed + self.skew, UTC).isoformat()
        return httpx.Response(
            200,
            headers=headers,
            json={
                "state": state,
                "attributes": {"unit_of_measurement": unit} if unit else {},
                "last_updated": stamp,
                "last_reported": stamp,
            },
        )


@pytest.fixture
def clock(monkeypatch):
    """A settable time.time()."""
    now = [1_800_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


@pytest.fixture
def ha(clock):
    return FakeHomeAssistant(clock)


def make_manager(ha, dsmr: DSMRConfig, **kwargs) -> DataManager:
    manager = DataManager(
        Settings(
            homeassistant=HomeAssistantConfig(url="http://ha"), dsmr=dsmr, **kwargs
        )
    )
    manager._ha_client._client = httpx.Client(transport=httpx.MockTransport(ha))
    return manager


@pytest.fixture
def three_phase(ha):
    phases = {}
    for name, line in (("phase_a", "l1"), ("phase_b", "l2"), ("phase_c", "l3")):
        phases[name] = {
            "power": f"sensor.in_{line}",
            "power_returned": f"sensor.out_{line}",
        }
        ha.set(f"sensor.in_{line}", 100)
        ha.set(f"sensor.out_{line}", 0)
    return make_manager(ha, DSMRConfig(auto_discover=False, three_phase=phases))


def poll(manager):
    """One iteration of the poll loop."""
    try:
        manager._fetch_data()
    except MeterReadError:
        pass
    return manager.get_data()


@pytest.mark.parametrize("status", [None, 401, 404, 502])
def test_old_value_expires_when_home_assistant_fails(ha, clock, three_phase, status):
    assert poll(three_phase).total_power == 300
    ha.status = status
    for _ in range(61):
        clock[0] += 1
        data = poll(three_phase)
    assert not data.is_usable


def test_old_value_expires_when_a_phase_is_unavailable(ha, clock, three_phase):
    poll(three_phase)
    ha.set("sensor.in_l2", "unavailable")
    ha.set("sensor.in_l1", 5000)
    assert poll(three_phase).total_power == 300, "no partial total"
    clock[0] += 61
    ha.set("sensor.in_l1", 5001)
    assert not poll(three_phase).is_usable


def test_change_during_a_failed_poll_is_not_lost(ha, clock, three_phase):
    poll(three_phase)
    ha.set("sensor.in_l1", 5000)
    l2 = ha.states.pop("sensor.in_l2")
    poll(three_phase)
    ha.states["sensor.in_l2"] = l2
    clock[0] += 1
    assert poll(three_phase).phase_a.power == 5000


def test_frozen_meter_expires(ha, clock, three_phase):
    """Home Assistant answers, but the meter sends no telegrams any more."""
    poll(three_phase)
    clock[0] += 59
    assert poll(three_phase).is_usable
    clock[0] += 3
    assert not poll(three_phase).is_usable


def test_constant_reading_stays_valid(ha, clock, three_phase):
    poll(three_phase)
    for _ in range(100):
        clock[0] += 10
        ha.telegram()
        assert poll(three_phase).is_usable


def test_without_admin_rights_a_constant_reading_expires_later(ha, clock, three_phase):
    ha.admin = False
    poll(three_phase)
    for _ in range(29):
        clock[0] += 10
        assert poll(three_phase).is_usable
    clock[0] += 20
    assert not poll(three_phase).is_usable
    assert ha.template_calls == 1, "a refused template must not be retried"


@pytest.mark.parametrize("skew", [-7200, 7200])
def test_clock_difference_with_home_assistant_is_ignored(ha, clock, three_phase, skew):
    ha.skew = skew
    assert poll(three_phase).is_usable
    clock[0] += 61
    assert not poll(three_phase).is_usable


@pytest.mark.parametrize("state", ["nan", "inf", "-inf", "", "unknown", "1e9"])
def test_implausible_power_is_not_served(ha, three_phase, state):
    ha.set("sensor.in_l1", state)
    assert not poll(three_phase).is_usable


def test_power_entity_with_an_energy_unit_is_not_served(ha, three_phase):
    ha.set("sensor.in_l1", 12, unit="kWh")
    assert not poll(three_phase).is_usable


def test_system_clock_set_back_makes_data_stale():
    data = MeterData(is_valid=True, timestamp=time.time() + 3600)
    assert not data.is_usable


@pytest.mark.parametrize("returned", [800, -800])
def test_export_is_negative(ha, three_phase, returned):
    ha.set("sensor.in_l1", 0)
    ha.set("sensor.out_l1", returned)
    data = poll(three_phase)
    assert data.phase_a.active_power == -800
    assert data.total_power == -600


def test_single_phase_uses_the_returned_power(ha):
    ha.set("sensor.used", 0, "kW")
    ha.set("sensor.returned", 2.5, "kW")
    manager = make_manager(
        ha,
        DSMRConfig(
            auto_discover=False,
            single_phase={"power": "sensor.used", "power_returned": "sensor.returned"},
        ),
    )
    assert poll(manager).total_power == -2500


def test_missing_current_is_derived_from_power(ha, three_phase):
    ha.set("sensor.in_l1", 2300)
    phase = poll(three_phase).phase_a
    assert phase.current == pytest.approx(10)
    assert phase.apparent_power == pytest.approx(2300)


def test_energy_counter_never_drops_when_a_tariff_is_unavailable(ha, clock):
    ha.set("sensor.used", 100)
    ha.set("sensor.t1", 1000, "kWh")
    ha.set("sensor.t2", 2000, "kWh")
    manager = make_manager(
        ha,
        DSMRConfig(
            auto_discover=False,
            single_phase={"power": "sensor.used"},
            totals=TotalsConfig(
                energy_delivered_tariff_1="sensor.t1",
                energy_delivered_tariff_2="sensor.t2",
                energy_returned="sensor.missing",
            ),
        ),
    )
    data = poll(manager)
    assert data.total_energy == 3_000_000
    assert data.total_energy_returned is None, "unknown is not 0"

    clock[0] += 1
    ha.set("sensor.used", 200)
    ha.set("sensor.t2", "unavailable")
    data = poll(manager)
    assert data.total_power == 200
    assert data.total_energy == 3_000_000


class TestSpoofing:
    @pytest.fixture
    def manager(self, ha):
        ha.set("sensor.used", 500)
        ha.set("input_boolean.spoof", "off", None)
        ha.set("input_number.spoof", -900)
        return make_manager(
            ha,
            DSMRConfig(auto_discover=False, single_phase={"power": "sensor.used"}),
            spoof=SpoofConfig("input_boolean.spoof", "input_number.spoof"),
        )

    def test_real_value_returns_after_spoofing(self, ha, clock, manager):
        assert poll(manager).total_power == 500
        ha.set("input_boolean.spoof", "on", None)
        data = poll(manager)
        assert data.total_power == pytest.approx(-900)
        assert data.phase_b.active_power == pytest.approx(-300)
        clock[0] += 3600
        assert poll(manager).total_energy_returned == pytest.approx(900)
        ha.set("input_boolean.spoof", "off", None)
        ha.telegram()
        assert poll(manager).total_power == 500

    def test_works_without_a_meter(self, ha, manager):
        ha.set("sensor.used", "unavailable")
        ha.set("input_boolean.spoof", "on", None)
        assert poll(manager).is_usable

    def test_without_a_value_the_real_reading_is_served(self, ha, manager):
        ha.set("input_boolean.spoof", "on", None)
        ha.set("input_number.spoof", "unavailable")
        assert poll(manager).total_power == 500

    def test_does_not_hide_an_unreachable_home_assistant(self, ha, clock, manager):
        poll(manager)
        ha.status = None
        clock[0] += 61
        assert not poll(manager).is_usable


class TestServedStatus:
    @pytest.fixture
    def stale_manager(self, ha, clock, three_phase):
        poll(three_phase)
        clock[0] += 3600
        return three_phase

    @pytest.fixture
    def device(self):
        return ShellyDevice("test", "Test", "AA:BB:CC:DD:EE:FF")

    @pytest.mark.parametrize("method", ["EM.GetStatus", "EM1.GetStatus"])
    def test_udp_is_silent(self, stale_manager, device, method):
        server = UDPServer(device, stale_manager)
        assert server._process_request(EM_REQUEST | {"method": method}) is None
        assert server._process_request({"id": 1, "method": "Shelly.GetDeviceInfo"})

    def test_http_reports_null_and_an_error(self, stale_manager, device):
        server = HTTPServer(device, stale_manager, "127.0.0.1", 0)
        status = server._get_em_status()
        assert status["errors"] == ["power_meter_failure"]
        assert status["total_act_power"] is None
        assert status["a_act_power"] is None

    def test_http_keeps_the_energy_counters(self, ha, clock, device):
        """A counter does not steer a battery, and clients such as the Shelly
        integration of Home Assistant fail on null."""
        ha.set("sensor.used", 500)
        ha.set("sensor.imported", 12.5, "kWh")
        manager = make_manager(
            ha,
            DSMRConfig(
                auto_discover=False,
                single_phase={"power": "sensor.used"},
                totals=TotalsConfig(energy_delivered="sensor.imported"),
            ),
        )
        server = HTTPServer(device, manager, "127.0.0.1", 0)
        assert server._get_emdata_status()["total_act"] is None, "never read"

        poll(manager)
        clock[0] += 3600
        assert not manager.get_data().is_usable
        status = server._get_emdata_status()
        assert status["total_act"] == 12500
        assert None not in status.values()

    def test_current_reading_has_no_error(self):
        data = MeterData(
            phase_a=PhaseData(power=1.26), is_valid=True, timestamp=time.time()
        )
        status = build_em_status(data)
        assert status["errors"] == []
        assert status["total_act_power"] == 1.3


class TestDiscoverySelectsTheMeter:
    @pytest.fixture
    def discovery(self):
        return DSMRDiscovery("http://ha", "")

    def test_prefers_the_meter_over_an_appliance(self, discovery):
        ids = [
            "sensor.dishwasher_power_consumption",
            "sensor.electricity_meter_power_consumption",
        ]
        assert discovery._match_entities(ids)["power_consumption"] == ids[1]

    def test_ignores_sag_counters(self, discovery):
        ids = [
            "sensor.electricity_meter_voltage_sags_phase_l1",
            "sensor.electricity_meter_voltage_phase_l1",
        ]
        assert discovery._match_entities(ids)["voltage_l1"] == ids[1]

    def test_ignores_entities_with_another_unit(self, discovery):
        entity_id = "sensor.electricity_meter_power_consumption"
        assert discovery._match_entities([entity_id], {entity_id: "kWh"}) == {}

    def test_home_assistant_tariff_names(self, discovery):
        """Home Assistant spells it as "tarif"."""
        ids = [
            f"sensor.electricity_meter_energy_{kind}_tarif_{n}"
            for kind in ("consumption", "production")
            for n in (1, 2)
        ]
        matched = discovery._match_entities(ids)
        assert [matched[k] for k in sorted(matched)] == ids


def test_empty_yaml_sections_are_ignored(tmp_path):
    from src.config import load_config

    path = tmp_path / "config.yaml"
    path.write_text("shelly:\nservers:\n  udp:\ndsmr:\n  totals:\nspoof:\n")
    settings = load_config(str(path))
    assert settings.servers.udp.ports == [1010, 2220, 22222]
    assert settings.dsmr.auto_discover is True
