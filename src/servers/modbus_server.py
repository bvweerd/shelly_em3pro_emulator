"""Modbus TCP server for Shelly Pro 3EM emulation."""

import asyncio
import threading

from pymodbus.constants import ExcCodes
from pymodbus.pdu import ModbusControlBlock, ModbusDeviceIdentification
from pymodbus.server import ModbusTcpServer
from pymodbus.simulator import DataType, SimData, SimDevice

from ..config import get_logger
from ..emulator.data_manager import DataManager
from ..emulator.register_map import DEVICE_OFFSET, RegisterMap
from ..emulator.shelly_device import ShellyDevice

logger = get_logger(__name__)

# (first documented register, number of registers)
DEVICE_INFO = (30000, 100)
METER_BLOCKS = ((31000, 80), (31160, 70))

READ_FUNCTIONS = (3, 4)  # Holding registers and input registers


class ModbusServer:
    """Modbus TCP server for Shelly Pro 3EM emulation.

    Every register is served twice:

    - at the documented number minus 30000 (e.g. 1013), in the layout of a real
      device: 32-bit values with the low word first;
    - at the documented number itself (e.g. 31013) with the high word first, as
      this emulator has always done.
    """

    def __init__(
        self,
        device: ShellyDevice,
        data_manager: DataManager,
        host: str = "0.0.0.0",
        port: int = 502,
        unit_id: int = 1,
    ):
        """Initialize the Modbus server.

        Args:
            device: Shelly device configuration.
            data_manager: Data manager for meter data.
            host: Host address to bind to.
            port: Port to listen on.
            unit_id: Modbus unit ID.
        """
        self._device = device
        self._data_manager = data_manager
        self._host = host
        self._port = port
        self._unit_id = unit_id

        self._register_map = RegisterMap(device)
        self._server_thread: threading.Thread | None = None
        self._server: ModbusTcpServer | None = None
        self._stopping = False

    def start(self) -> None:
        """Start the Modbus server, or restart it if it has ended."""
        if self._server_thread is not None and self._server_thread.is_alive():
            return

        self._stopping = False
        self._server_thread = threading.Thread(
            target=self._run_server, daemon=True, name="modbus"
        )
        self._server_thread.start()

    def stop(self) -> None:
        """Stop the Modbus server."""
        self._stopping = True
        thread, self._server_thread = self._server_thread, None
        if thread is None:
            return

        server = self._server
        if server is not None and thread.is_alive():
            try:
                asyncio.run_coroutine_threadsafe(server.shutdown(), server.loop)
            except RuntimeError as e:  # The loop ended in the meantime
                logger.debug("Modbus server already ended", error=str(e))
        thread.join(timeout=5.0)
        logger.info("Modbus server stopped")

    def _run_server(self) -> None:
        """Serve until stopped."""
        try:
            asyncio.run(self._serve())
        except Exception as e:
            if not self._stopping:
                logger.error("Modbus server error", port=self._port, error=str(e))
        finally:
            self._server = None

    async def _serve(self) -> None:
        identity = ModbusDeviceIdentification()
        identity.VendorName = "Shelly"
        identity.ProductCode = self._device.model
        identity.VendorUrl = "https://shelly.cloud"
        identity.ProductName = "Shelly Pro 3EM"
        identity.ModelName = self._device.model
        identity.MajorMinorRevision = self._device.firmware_version

        blocks = (DEVICE_INFO, *METER_BLOCKS)
        device = SimDevice(
            id=self._unit_id,
            simdata=[
                SimData(first - offset, count=count, datatype=DataType.REGISTERS)
                for offset in (DEVICE_OFFSET, 0)
                for first, count in blocks
            ],
            action=self._on_request,
            mcb=ModbusControlBlock(identity=identity),
        )
        server = ModbusTcpServer(device, address=(self._host, self._port))
        self._server = server
        await server.serve_forever(background=True)
        logger.info("Modbus server started", host=self._host, port=self._port)
        if not self._stopping:
            await server.serving

    async def _on_request(
        self,
        function_code: int,
        start_address: int,
        address: int,
        count: int,
        registers: list[int],
        set_values: list[int] | list[bool] | None,
    ) -> ExcCodes | None:
        """Fill the requested registers, or refuse the request.

        pymodbus calls this for every request on a known address range and then
        answers from ``registers``.
        """
        if function_code not in READ_FUNCTIONS or set_values is not None:
            return ExcCodes.ILLEGAL_FUNCTION

        documented = address if address >= DEVICE_OFFSET else address + DEVICE_OFFSET
        data = self._data_manager.get_data()
        if documented >= METER_BLOCKS[0][0] and not data.is_usable:
            # An error, like a broken meter: never an old value
            return ExcCodes.DEVICE_FAILURE

        self._register_map.set_data(data)
        values = self._register_map.read_registers(address, count)
        offset = address - start_address
        registers[offset : offset + count] = values
        return None
