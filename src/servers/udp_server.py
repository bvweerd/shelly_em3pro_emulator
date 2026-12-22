"""UDP JSON-RPC server for Shelly Pro 3EM emulation."""

import ipaddress
import json
import socket
import threading
import time

from ..config import get_logger
from ..emulator.data_manager import DataManager
from ..emulator.meter_data import build_em_status
from ..emulator.shelly_device import ShellyDevice

logger = get_logger(__name__)

# Per client; a battery polls about once per second
REQUESTS_PER_SECOND = 20.0
REQUEST_BURST = 40.0
MAX_CLIENTS = 256


class UDPServer:
    """UDP server for Shelly JSON-RPC protocol.

    Handles EM.GetStatus and EM1.GetStatus requests from Marstek devices.
    """

    def __init__(
        self,
        device: ShellyDevice,
        data_manager: DataManager,
        host: str = "0.0.0.0",
        ports: list[int] | None = None,
    ):
        """Initialize the UDP server.

        Args:
            device: Shelly device configuration.
            data_manager: Data manager for meter data.
            host: Host address to bind to.
            ports: List of ports to listen on.
        """
        self._device = device
        self._data_manager = data_manager
        self._host = host
        self._ports = ports or [1010, 2220, 22222]

        self._sockets: dict[int, socket.socket] = {}
        self._threads: list[threading.Thread] = []
        self._stop_event = threading.Event()
        # Client address -> (remaining requests, time of the last one)
        self._budgets: dict[str, tuple[float, float]] = {}
        self._budget_lock = threading.Lock()

    def start(self) -> None:
        """Listen on all configured ports; repeat to retry ports that failed."""
        self._stop_event.clear()

        for port in self._ports:
            if port in self._sockets:
                continue
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((self._host, port))
            except OSError as e:
                sock.close()
                logger.error("Failed to bind UDP port", port=port, error=str(e))
                continue
            sock.settimeout(1.0)  # Allow periodic checking for stop
            self._sockets[port] = sock

            thread = threading.Thread(
                target=self._listen_loop,
                args=(sock, port),
                daemon=True,
                name=f"udp-{port}",
            )
            thread.start()
            self._threads.append(thread)
            logger.info("UDP server started", host=self._host, port=port)

    def stop(self) -> None:
        """Stop the UDP server."""
        self._stop_event.set()
        for sock in self._sockets.values():
            sock.close()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._sockets.clear()
        self._threads.clear()

    def _listen_loop(self, sock: socket.socket, port: int) -> None:
        """Answer requests one by one until the server stops.

        Answering takes no I/O besides the send, so a queue or thread pool would
        only let a flood of packets pile up in memory.

        Args:
            sock: Socket to listen on.
            port: Port number (for logging).
        """
        while not self._stop_event.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError as e:
                if self._stop_event.is_set():
                    return
                # For example "network unreachable", or on Windows a client that
                # closed its port. The battery needs this loop: keep listening.
                logger.warning("UDP receive error", port=port, error=str(e))
                self._stop_event.wait(0.1)
                continue
            self._handle_request(sock, data, addr, port)

    def _is_allowed(self, address: str) -> bool:
        """Whether to answer this source address.

        The answer is over ten times the size of the request and the source of a
        UDP packet can be forged. Answering only the local network, at a limited
        rate, makes the emulator useless for amplification attacks.
        """
        if ipaddress.ip_address(address).is_global:
            return False

        now = time.monotonic()
        with self._budget_lock:
            if len(self._budgets) >= MAX_CLIENTS and address not in self._budgets:
                self._budgets.clear()
            budget, last = self._budgets.get(address, (REQUEST_BURST, now))
            budget = min(REQUEST_BURST, budget + (now - last) * REQUESTS_PER_SECOND)
            allowed = budget >= 1
            self._budgets[address] = (budget - 1 if allowed else budget, now)
        return allowed

    def _handle_request(
        self,
        sock: socket.socket,
        data: bytes,
        addr: tuple,
        port: int,
    ) -> None:
        """Handle an incoming UDP request; never raises.

        Args:
            sock: Socket to send response on.
            data: Request data.
            addr: Client address.
            port: Server port.
        """
        try:
            if not self._is_allowed(addr[0]):
                logger.debug("UDP request refused", client=addr[0])
                return

            # The data comes from the network: repr keeps control characters out
            # of the log.
            logger.debug("UDP request", port=port, client=addr, data=repr(data[:200]))
            request = json.loads(data)
            if not isinstance(request, dict):
                return

            response = self._process_request(request)
            if response:
                payload = json.dumps(response, separators=(",", ":")).encode()
                sock.sendto(payload, addr)
                logger.debug("UDP response", client=addr, data=repr(payload[:200]))

        except (ValueError, RecursionError) as e:
            logger.debug("Invalid UDP request", client=addr, error=str(e))
        except Exception as e:
            logger.error("Error handling UDP request", error=str(e))

    def _process_request(self, request: dict) -> dict | None:
        """Process a JSON-RPC request.

        Args:
            request: Parsed request dictionary.

        Returns:
            Response dictionary, or None if no response needed.
        """
        method = request.get("method", "")
        request_id = request.get("id", 0)

        if (
            method in ("EM.GetStatus", "EM1.GetStatus")
            and not self._data_manager.get_data().is_usable
        ):
            # Stay silent, like a meter that is offline. Batteries know how to
            # handle that; an old or zero value they would regulate on, and
            # Marstek firmware does not handle an error in the response well.
            logger.debug("No current meter data, not answering", method=method)
            return None

        if method == "EM.GetStatus":
            return self._create_em_response(request_id)
        elif method == "EM1.GetStatus":
            return self._create_em1_response(request_id)
        elif method == "Shelly.GetDeviceInfo":
            return self._create_device_info_response(request_id)
        elif method == "EM.GetCTTypes":
            return self._create_ct_types_response(request_id)

        return None

    def _create_em_response(self, request_id: int) -> dict:
        """Create response for EM.GetStatus.

        Args:
            request_id: Request ID to echo back.

        Returns:
            Response dictionary with power values for all phases.
        """
        data = self._data_manager.get_data()
        result = build_em_status(data)

        # Apply decimal enforcer to power values (Marstek expects decimal points)
        result["a_act_power"] = self._format_power(data.phase_a.active_power)
        result["b_act_power"] = self._format_power(data.phase_b.active_power)
        result["c_act_power"] = self._format_power(data.phase_c.active_power)
        result["total_act_power"] = self._format_power(data.total_power)

        return {
            "id": request_id,
            "src": self._device.device_id,
            "dst": "unknown",
            "result": result,
        }

    def _create_em1_response(self, request_id: int) -> dict:
        """Create response for EM1.GetStatus (single-phase format).

        Args:
            request_id: Request ID to echo back.

        Returns:
            Response dictionary with total power value.
        """
        data = self._data_manager.get_data()
        total_power = self._format_power(data.total_power)

        return {
            "id": request_id,
            "src": self._device.device_id,
            "dst": "unknown",
            "result": {
                "id": 0,
                "act_power": total_power,
            },
        }

    def _create_device_info_response(self, request_id: int) -> dict:
        """Create response for Shelly.GetDeviceInfo.

        Args:
            request_id: Request ID to echo back.

        Returns:
            Response dictionary with device information.
        """
        return {
            "id": request_id,
            "src": self._device.device_id,
            "dst": "unknown",
            "result": self._device.get_device_info(),
        }

    def _create_ct_types_response(self, request_id: int) -> dict:
        """Create response for EM.GetCTTypes.

        Args:
            request_id: Request ID to echo back.

        Returns:
            Response dictionary with supported CT types.
        """
        return {
            "id": request_id,
            "src": self._device.device_id,
            "dst": "unknown",
            "result": {"types": ["120A", "50A"]},
        }

    @staticmethod
    def _format_power(power: float) -> float:
        """Format power value with decimal enforcer.

        Marstek devices expect power values with decimal points.
        This adds a small offset if the value is a whole number.

        Args:
            power: Power value in watts.

        Returns:
            Formatted power value.
        """
        decimal_enforcer = 0.001

        if abs(power) < 0.1:
            # Preserve sign for small values
            return decimal_enforcer if power >= 0 else -decimal_enforcer

        result = round(power, 1)
        if result == round(result) or result == 0:
            # Add enforcer in the direction of the sign
            if result >= 0:
                result += decimal_enforcer
            else:
                result -= decimal_enforcer

        return result
