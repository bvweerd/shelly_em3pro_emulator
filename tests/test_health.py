"""Tests for the container health check."""

import socket

import pytest

from src import health
from src.config import Settings
from src.servers import UDPServer


@pytest.fixture
def settings():
    settings = Settings()
    settings.servers.modbus.enabled = False
    settings.servers.http.enabled = False
    settings.servers.udp.enabled = False
    return settings


@pytest.fixture
def listener():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        yield s.getsockname()[1]


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_uses_the_configured_ports(settings, listener):
    settings.servers.http.enabled = True
    settings.servers.http.port = listener
    assert health.failing_servers(settings) == []


def test_one_dead_server_is_unhealthy(settings, listener, monkeypatch, capsys):
    settings.servers.http.enabled = True
    settings.servers.http.port = listener
    settings.servers.modbus.enabled = True
    settings.servers.modbus.port = closed_port()
    monkeypatch.setattr(health, "load_config", lambda: settings)
    assert health.main() == 1
    assert "modbus" in capsys.readouterr().out


def test_udp(settings, shelly_device, mock_data_manager, monkeypatch):
    port = closed_port()
    settings.servers.udp.enabled = True
    settings.servers.udp.ports = [port]
    monkeypatch.setattr(health, "TIMEOUT", 1.0)
    assert health.failing_servers(settings) == [f"udp:{port}"]

    server = UDPServer(shelly_device, mock_data_manager, "127.0.0.1", [port])
    server.start()
    assert health.failing_servers(settings) == []
    server.stop()
