import socket
import threading

from zeroconf import IPVersion, ServiceInfo, Zeroconf

from ..config import get_logger

logger = get_logger(__name__)


class MDNSServer(threading.Thread):
    """Advertises the emulator as a Shelly device via mDNS."""

    CHECK_INTERVAL = 30.0  # Seconds between checks of the own address

    def __init__(
        self,
        device_name: str,
        mac_address: str,
        http_port: int,
        host: str = "",
        model: str = "SPEM-003CEBEU",
        firmware_version: str = "1.1.0",
        fw_id: str = "20231219-133625/1.1.0-g9eb7ffd",
        device_id: str = "",
    ):
        super().__init__(name="mdns")
        self.device_name = device_name
        self.mac_address = mac_address.replace(":", "").upper()  # MAC without colons
        self.http_port = http_port
        self.host = host  # Optional: bind to specific IP
        self.model = model
        self.firmware_version = firmware_version
        self.fw_id = fw_id
        # The ID in the advertisement has to match Shelly.GetDeviceInfo
        self.device_id = device_id or f"shellypro3em-{self.mac_address[-6:].lower()}"
        self.zeroconf: Zeroconf | None = None
        self.services: list[ServiceInfo] = []
        self.advertised_ip = ""
        self._stop_event = threading.Event()
        self.daemon = (
            True  # Allow main program to exit even if this thread is still running
        )

    def get_local_ip(self) -> str:
        """Attempts to get the local IP address."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # Doesn't actually connect, just tells OS to route traffic
            s.connect(("10.255.255.255", 1))
            IP = str(s.getsockname()[0])
        except Exception:
            IP = "127.0.0.1"  # Fallback
        finally:
            s.close()
        return IP

    def _current_ip(self) -> str:
        """Return the configured or detected address to advertise."""
        if self.host and self.host != "0.0.0.0":
            return self.host
        return self.get_local_ip()

    def run(self):
        """Advertise, and again when the address changes or registering failed.

        The network may not be up yet when a host boots, and a DHCP address can
        change while the emulator runs.
        """
        while not self._stop_event.is_set():
            ip_address = self._current_ip()
            if ip_address == "127.0.0.1" and ip_address != self.host:
                logger.debug("mDNS: No network address yet")
            elif ip_address != self.advertised_ip:
                self.close()
                self.register()
            self._stop_event.wait(self.CHECK_INTERVAL)
        self.close()

    def register(self):
        """Advertise the services on the current address."""
        ip_address = self._current_ip()
        # Create Zeroconf with specific interface to avoid VPN/virtual interface issues
        try:
            # Try to bind only to the specified IP's interface
            self.zeroconf = Zeroconf(
                interfaces=[ip_address],
                ip_version=IPVersion.V4Only,
            )
        except Exception as e:
            logger.warning(
                f"mDNS: Could not bind to specific interface, using all: {e}"
            )
            try:
                self.zeroconf = Zeroconf()
            except OSError as error:  # run() tries again
                logger.error(f"mDNS: No usable network interface: {error}")
                return

        logger.info(f"mDNS: Using IP address {ip_address} for advertisement.")

        # Properties for Shelly Gen2 device advertisement
        # These match what Home Assistant's Shelly integration expects
        properties = {
            "id": self.device_id,
            "mac": self.mac_address,
            "model": self.model,
            "gen": "2",  # Critical: Gen2 device
            "app": "Pro3EM",
            "ver": self.firmware_version,
            "fw_id": self.fw_id,
            "arch": "esp32",
            "auth_en": "false",
            "auth_domain": "",
            "discoverable": "true",
        }

        # Service name must start with "shelly" for Home Assistant discovery
        # Format: shellypro3em-XXXXXX (last 6 chars of MAC)
        shelly_service_name = (
            f"shellypro3em-{self.mac_address[-6:].lower()}._shelly._tcp.local."
        )

        # Server hostname for mDNS (the .local hostname that resolves to IP)
        server_hostname = f"shellypro3em-{self.mac_address[-6:].lower()}.local."

        shelly_service = ServiceInfo(
            "_shelly._tcp.local.",
            shelly_service_name,
            addresses=[socket.inet_aton(ip_address)],
            port=self.http_port,
            properties=properties,
            server=server_hostname,
        )

        # HTTP service name MUST start with "shelly*" for Home Assistant zeroconf discovery
        # Home Assistant manifest.json specifies: {"type": "_http._tcp.local.", "name": "shelly*"}
        http_service_name = (
            f"shellypro3em-{self.mac_address[-6:].lower()}._http._tcp.local."
        )
        http_service = ServiceInfo(
            "_http._tcp.local.",
            http_service_name,
            addresses=[socket.inet_aton(ip_address)],
            port=self.http_port,
            properties=properties,
            server=server_hostname,
        )

        logger.info(
            f"mDNS: Registering service {shelly_service_name} on port {self.http_port}"
        )
        logger.info(
            f"mDNS: Registering service {http_service_name} on port {self.http_port}"
        )
        try:
            for service in (shelly_service, http_service):
                self.zeroconf.register_service(service)
                self.services.append(service)
            self.advertised_ip = ip_address
            logger.info("mDNS: Services registered successfully.")
        except Exception as e:
            logger.error(f"mDNS: Failed to register services: {e}")

    def close(self):
        """Withdraw the advertisement."""
        zeroconf, self.zeroconf = self.zeroconf, None
        services, self.services = self.services, []
        self.advertised_ip = ""
        if zeroconf is None:
            return
        for service in services:
            try:
                zeroconf.unregister_service(service)
            except Exception as e:
                logger.warning(f"mDNS: Error during unregistration: {e}")
        zeroconf.close()

    def stop(self):
        """Stop advertising."""
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=5)
        else:
            self.close()
