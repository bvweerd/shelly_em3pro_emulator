"""Tests for the Modbus server, over a real connection.

An earlier version only tested the register callbacks with pymodbus mocked. Those
tests stayed green when a pymodbus update stopped calling them.
"""

import socket
import struct
import time

import pytest

from src.emulator import MeterData
from src.servers import ModbusServer

from .conftest import ModbusTestClient, registers_to_float, registers_to_uint32

ILLEGAL_FUNCTION, ILLEGAL_ADDRESS, DEVICE_FAILURE = 1, 2, 4


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def connect(port: int, unit_id: int = 1) -> ModbusTestClient:
    client = ModbusTestClient("127.0.0.1", port, unit_id)
    deadline = time.monotonic() + 5
    while not client.connect():
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    return client


def device_float(registers: list[int]) -> float:
    """Decode a float as clients of a real Shelly do: low word first."""
    return registers_to_float(registers[::-1])


@pytest.fixture
def server(shelly_device, mock_data_manager):
    server = ModbusServer(shelly_device, mock_data_manager, "127.0.0.1", free_port())
    server.start()
    yield server
    server.stop()


@pytest.fixture
def client(server):
    client = connect(server._port)
    yield client
    client.close()


@pytest.mark.parametrize("read", ["read_input_registers", "read_holding_registers"])
def test_total_power(client, read):
    assert registers_to_float(getattr(client, read)(31013, 2)) == 3000
    assert device_float(getattr(client, read)(1013, 2)) == 3000


def test_real_device_layout_in_one_read(client):
    """Total and phase powers, the way existing Shelly clients poll them."""
    registers = client.read_input_registers(1013, 53)
    powers = [device_float(registers[i : i + 2]) for i in (0, 11, 31, 51)]
    assert powers == [3000, 1150, 850, 1000]


def test_device_identification(client, shelly_device):
    """Function 43/14: the names of a Shelly, not those of pymodbus."""
    client.sock.sendall(struct.pack(">HHHBBBBB", 1, 0, 5, 1, 0x2B, 0x0E, 0x02, 0))
    body = client.sock.recv(1024)[6:]
    # unit, function, MEI type, read code, conformity, more, next, object count
    assert body[1:3] == b"\x2b\x0e"
    objects, rest = {}, body[8:]
    while rest:
        number, size = rest[0], rest[1]
        objects[number], rest = rest[2 : 2 + size].decode(), rest[2 + size :]
    assert objects[0x00] == "Shelly"
    assert objects[0x01] == shelly_device.model
    assert objects[0x02] == shelly_device.firmware_version
    assert objects[0x04] == "Shelly Pro 3EM"


def test_export_is_negative(client, sample_meter_data):
    sample_meter_data.phase_a.power = 0
    sample_meter_data.phase_a.power_returned = 2500
    assert device_float(client.read_input_registers(1024, 2)) == -2500
    assert registers_to_float(client.read_input_registers(31024, 2)) == -2500


def test_energy_and_timestamp(client, sample_meter_data):
    assert device_float(client.read_input_registers(1162, 2)) == 15_000_000
    low, high = client.read_input_registers(1000, 2)
    assert registers_to_uint32([high, low]) == int(sample_meter_data.timestamp)


def test_device_info(client):
    assert client.read_input_registers(30000, 3) == [0xAABB, 0xCCDD, 0xEEFF]
    raw = struct.pack(">48H", *client.read_input_registers(0, 48))
    assert raw[:12] == b"AABBCCDDEEFF"
    assert raw[12:32].rstrip(b"\0") == b"SPEM-003CEBEU"
    assert raw[32:].rstrip(b"\0") == b"Test Shelly Pro 3EM"


def test_read_starting_halfway_a_value(client):
    assert (
        client.read_input_registers(31014, 1)
        == client.read_input_registers(31013, 2)[1:]
    )


@pytest.mark.parametrize("block", [0, 30000])
def test_no_current_reading_is_an_error(client, mock_data_manager, block):
    """The server must keep its last registers to itself."""
    client.read_input_registers(block + 1013, 2)
    mock_data_manager.get_data.return_value = MeterData()
    for address in (1000, 1013, 1064, 1162):
        with pytest.raises(ValueError, match=f"error: {DEVICE_FAILURE}"):
            client.read_input_registers(block + address, 2)
    assert client.read_input_registers(block + 6, 1), "device info stays readable"


@pytest.mark.parametrize(
    ("address", "count"),
    [(500, 1), (1079, 2), (1080, 1), (29999, 2), (31079, 2), (31230, 1), (65535, 1)],
)
def test_unknown_addresses(client, address, count):
    with pytest.raises(ValueError, match=f"error: {ILLEGAL_ADDRESS}"):
        client.read_input_registers(address, count)


def test_writes_are_refused(client):
    before = client.read_input_registers(31013, 2)
    client.sock.send(struct.pack(">HHHBBHH", 9, 0, 6, 1, 6, 31013, 1))
    response = client.sock.recv(1024)
    assert response[7:9] == bytes([0x86, ILLEGAL_FUNCTION])
    assert client.read_input_registers(31013, 2) == before


def test_coils_are_refused(client):
    client.sock.send(struct.pack(">HHHBBHH", 9, 0, 6, 1, 1, 31013, 1))
    assert client.sock.recv(1024)[7] == 0x81


def test_garbage_does_not_stop_the_server(server, client):
    client.sock.send(b"\xff" * 300)
    assert connect(server._port).read_input_registers(31013, 2)


def test_other_unit_id_is_refused(server, client):
    with pytest.raises(ValueError, match="Modbus error"):
        connect(server._port, unit_id=7).read_input_registers(31013, 2)


def test_start_is_idempotent_and_restarts(server, client):
    thread = server._server_thread
    server.start()
    assert server._server_thread is thread

    client.close()
    server.stop()
    server.stop()
    assert not thread.is_alive()

    server.start()
    assert connect(server._port).read_input_registers(31013, 2)


def test_port_in_use_can_be_retried(shelly_device, mock_data_manager):
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        server = ModbusServer(shelly_device, mock_data_manager, "127.0.0.1", port)
        server.start()
        server._server_thread.join(timeout=5)
        assert not server._server_thread.is_alive()
    server.start()
    assert connect(port).read_input_registers(31013, 2)
    server.stop()


def test_defaults(shelly_device, mock_data_manager):
    server = ModbusServer(shelly_device, mock_data_manager)
    assert (server._host, server._port, server._unit_id) == ("0.0.0.0", 502, 1)
