"""Health check for the container: every enabled server has to respond."""

import json
import socket
import sys

from .config import Settings, load_config

TIMEOUT = 3.0


def check_tcp(host: str, port: int) -> bool:
    """Check if a TCP server accepts connections."""
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT):
            return True
    except OSError:
        return False


def check_udp(host: str, port: int) -> bool:
    """Check if the UDP server answers a request."""
    request = {"id": 0, "method": "Shelly.GetDeviceInfo"}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(TIMEOUT)
            s.sendto(json.dumps(request).encode(), (host, port))
            return bool(s.recv(4096))
    except OSError:
        return False


def failing_servers(settings: Settings) -> list[str]:
    """Return the enabled servers that do not respond."""

    def local(host: str) -> str:
        return "127.0.0.1" if host in ("", "0.0.0.0") else host

    servers = settings.servers
    failing = []
    if servers.modbus.enabled and not check_tcp(
        local(servers.modbus.host), servers.modbus.port
    ):
        failing.append("modbus")
    if servers.http.enabled and not check_tcp(
        local(servers.http.host), servers.http.port
    ):
        failing.append("http")
    if servers.udp.enabled:
        failing += [
            f"udp:{port}"
            for port in servers.udp.ports
            if not check_udp(local(servers.udp.host), port)
        ]
    return failing


def main() -> int:
    """Return 0 if all enabled servers respond, 1 otherwise."""
    failing = failing_servers(load_config())
    if failing:
        print("Not responding:", ", ".join(failing))
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
