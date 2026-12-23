"""Shelly Gen2 HTTP API Server.

Implements the Shelly Gen2 HTTP API as documented at:
https://shelly-api-docs.shelly.cloud/gen2/
"""

import asyncio
import json
import threading
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..config import get_logger
from ..emulator import DataManager, ShellyDevice
from ..emulator.meter_data import build_em_status

logger = get_logger(__name__)

METHOD_NOT_FOUND = -32601


class JsonRpcResponse(BaseModel):
    jsonrpc: str = "2.0"
    result: Any | None = None
    error: dict[str, Any] | None = None
    id: int | None = None


class RpcError(Exception):
    """An error that a Shelly device would answer with."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def em_id(params: dict[str, Any]) -> int:
    """Return the requested component ID; the device only has component 0."""
    requested = params.get("id", 0)
    if requested != 0:
        raise RpcError(-105, f"Argument 'id', value {requested!r} not found!")
    return 0


def is_foreign_origin(websocket: WebSocket) -> bool:
    """Whether a browser opened this connection from another site.

    Browsers do not apply the same-origin policy to WebSockets, so any web page
    could otherwise read the meter. Other clients send no Origin header.
    """
    origin = websocket.headers.get("origin")
    return origin is not None and urlsplit(origin).netloc != websocket.headers.get(
        "host"
    )


class HTTPServer:
    """Shelly Gen2 HTTP API Server with WebSocket support."""

    SHELLY_PUSH_INTERVAL = 1  # Seconds between checking for data to push
    MAX_REQUEST_SIZE = 64 * 1024
    MAX_CONNECTIONS = 64

    def __init__(
        self, device: ShellyDevice, data_manager: DataManager, host: str, port: int
    ):
        self.device = device
        self.data_manager = data_manager
        self.host = host
        self.port = port
        self.server_thread: threading.Thread | None = None
        self.uvicorn_server = None
        # Map WebSocket -> client source ID for proper dst in notifications
        self.websocket_clients: dict[WebSocket, str] = {}

        self._push_task_stop_event = asyncio.Event()
        self._push_task: asyncio.Task | None = None

        @asynccontextmanager
        async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
            await self._start_push_task()
            yield
            await self._stop_push_task()

        self._methods: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "Shelly.ListMethods": lambda params: {"methods": list(self._methods)},
            "Shelly.GetDeviceInfo": lambda params: self._get_device_info(),
            "Shelly.GetStatus": lambda params: self._get_full_status(),
            "Shelly.GetConfig": lambda params: self._get_full_config(),
            "Shelly.GetComponents": self._get_components,
            "EM.GetStatus": lambda params: self._get_em_status(em_id(params)),
            "EM.GetConfig": lambda params: self._get_em_config(em_id(params)),
            "EM.GetCTTypes": lambda params: self._get_ct_types(),
            "EMData.GetStatus": lambda params: self._get_emdata_status(em_id(params)),
            # The Pro 3EM of this firmware has no scripts, but clients ask
            "Script.List": lambda params: {"scripts": []},
            "Script.GetCode": lambda params: {"data": ""},
        }

        # No interactive docs: a real device has none either
        self.app_instance = FastAPI(
            title="Shelly Pro 3EM Emulator",
            lifespan=lifespan,
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )
        self._setup_websocket()  # WebSocket must be registered before HTTP routes
        self._setup_routes()

    def _get_device_info(self) -> dict:
        """Get device info in Gen2 format."""
        info = self.device.get_device_info()
        info["name"] = self.device.device_name
        info["slot"] = 0
        return info

    def _get_em_status(self, em_id: int = 0) -> dict:
        """Get EM component status (Gen2 EM.GetStatus)."""
        return build_em_status(self.data_manager.get_data(), em_id)

    def _get_emdata_status(self, em_id: int = 0) -> dict:
        """Get EMData component status (Gen2 EMData.GetStatus)."""
        data = self.data_manager.get_data()

        def energy(value: float | None) -> float | None:
            # A counter keeps its last value while the meter is silent: nothing
            # regulates on it, 0 would be booked as a meter reset, and Home
            # Assistant's Shelly integration fails on null.
            return round(value, 2) if data.is_valid and value is not None else None

        return {
            "id": em_id,
            "a_total_act_energy": energy(data.phase_a.energy_total),
            "a_total_act_ret_energy": energy(data.phase_a.energy_returned_total),
            "b_total_act_energy": energy(data.phase_b.energy_total),
            "b_total_act_ret_energy": energy(data.phase_b.energy_returned_total),
            "c_total_act_energy": energy(data.phase_c.energy_total),
            "c_total_act_ret_energy": energy(data.phase_c.energy_returned_total),
            "total_act": energy(data.total_energy),
            "total_act_ret": energy(data.total_energy_returned),
        }

    def _get_sys_status(self) -> dict:
        """Get Sys component status."""
        return {
            "mac": self.device.mac_address,
            "restart_required": False,
            "time": time.strftime("%H:%M", time.localtime()),
            "unixtime": int(time.time()),
            "uptime": self.device.get_uptime(),
            "ram_size": 245388,
            "ram_free": 139388,
            "fs_size": 524288,
            "fs_free": 163840,
            "available_updates": {},
        }

    def _get_wifi_status(self) -> dict:
        """Get WiFi component status."""
        return {
            "sta_ip": self.host if self.host != "0.0.0.0" else "192.168.1.100",
            "status": "got ip",
            "ssid": "WiFi",
            "rssi": -55,
        }

    def _get_full_status(self) -> dict:
        """Get full device status (Gen2 Shelly.GetStatus)."""
        return {
            "sys": self._get_sys_status(),
            "wifi": self._get_wifi_status(),
            "em:0": self._get_em_status(0),
            "emdata:0": self._get_emdata_status(0),
        }

    def _get_em_config(self, em_id: int = 0) -> dict:
        """Get EM component config."""
        return {
            "id": em_id,
            "name": None,
            "blink_mode_selector": "active_energy",
            "phase_selector": "all",
            "monitor_phase_sequence": False,
            "ct_type": "120A",
            "reverse": {},
        }

    def _get_ct_types(self) -> dict:
        """Get supported current transformer types (Gen2 EM.GetCTTypes)."""
        return {"types": ["120A", "50A"]}

    def _get_full_config(self) -> dict:
        """Get full device config (Gen2 Shelly.GetConfig)."""
        return {
            "sys": {
                "device": {
                    "name": self.device.device_name,
                    "mac": self.device.mac_address,
                    "fw_id": self.device.fw_id,
                    "discoverable": True,
                },
            },
            "wifi": {
                "ap": {"enable": False},
                "sta": {"enable": True, "ssid": "WiFi"},
                "sta1": {"enable": False},
            },
            "em:0": self._get_em_config(0),
        }

    def _get_components(self, params: dict | None = None) -> dict:
        """Get device components (Gen2 Shelly.GetComponents).

        This method returns the list of components on the device.
        For Pro 3EM this includes em:0 and emdata:0.

        Args:
            params: Optional parameters including offset, dynamic_only, include, keys.

        Returns:
            Dictionary with components, cfg_rev, offset, and total.
        """
        params = params or {}
        offset = params.get("offset", 0)
        dynamic_only = params.get("dynamic_only", False)
        include = params.get("include", [])
        keys_filter = params.get("keys")

        # Define static components for Pro 3EM
        all_components: list[dict[str, Any]] = [
            {"key": "em:0"},
            {"key": "emdata:0"},
        ]

        # Filter by dynamic_only (we have no dynamic components)
        if dynamic_only:
            components = []
        else:
            components = all_components

        # Filter by keys if provided
        if keys_filter:
            components = [c for c in components if c["key"] in keys_filter]

        # Add status/config if requested
        for comp in components:
            if "status" in include:
                if comp["key"] == "em:0":
                    comp["status"] = self._get_em_status(0)
                elif comp["key"] == "emdata:0":
                    comp["status"] = self._get_emdata_status(0)
            if "config" in include and comp["key"] == "em:0":
                comp["config"] = self._get_em_config(0)

        # Apply offset
        total = len(components)
        components = components[offset:]

        return {
            "components": components,
            "cfg_rev": 0,
            "offset": offset,
            "total": total,
        }

    def _build_notify_status(self, full: bool = False, dst: str = "user_1") -> dict:
        """Build a NotifyStatus or NotifyFullStatus notification.

        Args:
            full: If True, build NotifyFullStatus with all components.
                  If False, build NotifyStatus with changed components only.
            dst: Destination client ID for the notification.
        """
        device_id = self.device.device_id

        params: dict[str, Any] = {
            "ts": time.time(),
        }

        if full:
            # NotifyFullStatus includes all component statuses
            params["sys"] = self._get_sys_status()
            params["wifi"] = self._get_wifi_status()
            params["em:0"] = self._get_em_status(0)
            params["emdata:0"] = self._get_emdata_status(0)
        else:
            # NotifyStatus - include EM data (the frequently changing data)
            params["em:0"] = self._get_em_status(0)
            params["emdata:0"] = self._get_emdata_status(0)

        return {
            "src": device_id,
            "dst": dst,
            "method": "NotifyFullStatus" if full else "NotifyStatus",
            "params": params,
        }

    async def _send_status_update(self):
        """Send a NotifyStatus notification to all connected WebSocket clients."""
        if not self.websocket_clients:
            return

        # Send to all clients, track failed ones for removal
        clients_to_remove = []

        for client, client_src in list(self.websocket_clients.items()):
            notification = self._build_notify_status(full=False, dst=client_src)
            notification_json = json.dumps(notification)
            try:
                await asyncio.wait_for(client.send_text(notification_json), timeout=5.0)
                logger.debug(f"WebSocket NotifyStatus sent to {client.client}")
            except TimeoutError:
                logger.warning(
                    f"WebSocket send timeout for {client.client}, removing zombie connection"
                )
                clients_to_remove.append(client)
            except WebSocketDisconnect:
                logger.info(
                    f"WebSocket client {client.client} disconnected during push."
                )
                clients_to_remove.append(client)
            except Exception as e:
                logger.warning(
                    f"Error sending WebSocket push notification to {client.client}: {e}"
                )
                clients_to_remove.append(client)

        # Remove disconnected clients
        for client in clients_to_remove:
            if client in self.websocket_clients:
                del self.websocket_clients[client]

    async def _run_push_task(self):
        """Background task to periodically push status updates to WebSocket clients."""
        logger.info("WebSocket push task started.")
        while not self._push_task_stop_event.is_set():
            try:
                await asyncio.sleep(self.SHELLY_PUSH_INTERVAL)
                await self._send_status_update()
            except asyncio.CancelledError:
                logger.info("WebSocket push task cancelled.")
                break
            except Exception:
                logger.exception("WebSocket push task error")
                # Continue loop - don't let a single error stop all future pushes
        logger.info("WebSocket push task stopped.")

    async def _start_push_task(self):
        """Start the WebSocket push background task."""
        self._push_task_stop_event.clear()
        self._push_task = asyncio.create_task(self._run_push_task())

    async def _stop_push_task(self):
        """Stop the WebSocket push background task."""
        if self._push_task:
            self._push_task_stop_event.set()
            await (
                self._push_task
            )  # Wait for the task to finish its current loop iteration and stop
            self._push_task = None

    def _setup_routes(self):
        """Setup HTTP routes for Gen2 API."""

        @self.app_instance.get("/shelly")
        async def get_shelly() -> dict:
            """Device identification (equivalent to Shelly.GetDeviceInfo)."""
            return self._get_device_info()

        @self.app_instance.post("/rpc")
        async def rpc_post(request: Request) -> JSONResponse:
            """RPC frame endpoint for all methods."""
            body = b""
            async for chunk in request.stream():
                body += chunk
                if len(body) > self.MAX_REQUEST_SIZE:
                    return JSONResponse(
                        {"code": 413, "message": "Request too large"}, 413
                    )
            return JSONResponse(await self._handle_frame(body))

        @self.app_instance.get("/rpc/{method}")
        async def rpc_get(method: str, request: Request) -> JSONResponse:
            """Method call with query parameters; returns the bare result."""
            params: dict[str, Any] = {}
            for name, value in request.query_params.items():
                try:
                    params[name] = json.loads(value)
                except (ValueError, RecursionError):
                    params[name] = value
            response = await self._handle_rpc(method, params, None)
            if response.error is None:
                return JSONResponse(response.result)
            if response.error["code"] == METHOD_NOT_FOUND:
                return JSONResponse(
                    {"code": 404, "message": f"No handler for {method}"}, 404
                )
            return JSONResponse(response.error, 500)

    def _setup_websocket(self):
        """Setup WebSocket endpoint for Gen2 RPC."""

        @self.app_instance.websocket("/rpc")
        async def websocket_rpc(websocket: WebSocket) -> None:
            """WebSocket endpoint for JSON-RPC communication (required by Home Assistant)."""
            if is_foreign_origin(websocket):
                logger.warning("Refused a WebSocket from another web site")
                await websocket.close(code=1008)
                return
            await websocket.accept()
            # Default destination until the client sends its own src
            self.websocket_clients[websocket] = "user_1"
            logger.info(
                "WebSocket client connected",
                client=str(websocket.client),
                total=len(self.websocket_clients),
            )

            try:
                # The Home Assistant Shelly integration waits for this
                initial_status = self._build_notify_status(full=True)
                await websocket.send_text(json.dumps(initial_status))

                while True:
                    data = await websocket.receive_text()
                    logger.debug("WebSocket received", data=repr(data[:200]))
                    response = await self._handle_frame(data)
                    if "dst" in response:
                        self.websocket_clients[websocket] = response["dst"]
                    await websocket.send_text(json.dumps(response))

            except WebSocketDisconnect:
                logger.info(
                    "WebSocket client disconnected", client=str(websocket.client)
                )
            except Exception:
                logger.exception("WebSocket error")
            finally:
                self.websocket_clients.pop(websocket, None)

    async def _handle_frame(self, data: str | bytes) -> dict[str, Any]:
        """Handle an RPC request frame and return the response frame.

        Format: {"id": N, "src": "device", "dst": "client", "result": {...}}
        """
        frame: dict[str, Any] = {"id": None, "src": self.device.device_id}
        try:
            request = json.loads(data)
        except (ValueError, RecursionError):
            return frame | {"error": {"code": -32700, "message": "Parse error"}}

        method = request.get("method") if isinstance(request, dict) else None
        params = request.get("params") or {} if isinstance(request, dict) else {}
        if not isinstance(method, str) or not isinstance(params, dict):
            return frame | {"error": {"code": -32600, "message": "Invalid request"}}

        frame["id"] = request.get("id")
        if isinstance(request.get("src"), str):
            frame["dst"] = request["src"][:64]
        response = await self._handle_rpc(method, params, None)
        if response.error:
            return frame | {"error": response.error}
        return frame | {"result": response.result}

    async def _handle_rpc(
        self, method: str, params: dict | None, request_id: int | None
    ) -> JsonRpcResponse:
        """Handle JSON-RPC request."""
        handler = self._methods.get(method)
        if handler is None:
            return JsonRpcResponse(
                error={"code": METHOD_NOT_FOUND, "message": "Method not found"},
                id=request_id,
            )
        try:
            return JsonRpcResponse(result=handler(params or {}), id=request_id)
        except RpcError as e:
            return JsonRpcResponse(
                error={"code": e.code, "message": e.message}, id=request_id
            )
        except Exception:
            logger.exception("RPC method failed", method=method)
            return JsonRpcResponse(
                error={"code": -32000, "message": "Internal error"}, id=request_id
            )

    def start(self):
        """Start the HTTP server, or restart it if it has ended."""
        if self.server_thread and self.server_thread.is_alive():
            return

        config = uvicorn.Config(
            self.app_instance,
            host=self.host,
            port=self.port,
            log_level="warning",
            access_log=False,
            ws_max_size=self.MAX_REQUEST_SIZE,
            limit_concurrency=self.MAX_CONNECTIONS,
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(config)
        self.uvicorn_server = server

        def serve() -> None:
            try:
                asyncio.run(server.serve())
            except SystemExit:  # uvicorn exits when it cannot bind
                logger.error("HTTP server could not start", port=self.port)
            except Exception as e:
                logger.error("HTTP server error", port=self.port, error=str(e))

        self.server_thread = threading.Thread(target=serve, daemon=True, name="http")
        self.server_thread.start()
        logger.info("HTTP server starting", host=self.host, port=self.port)

    def stop(self):
        """Stop the HTTP server."""
        if self.server_thread and self.server_thread.is_alive():
            self.uvicorn_server.should_exit = True
            self.server_thread.join(timeout=5)
            if self.server_thread.is_alive():
                logger.warning("HTTP server thread did not terminate gracefully.")
        self.server_thread = None
        self.uvicorn_server = None
        logger.info("HTTP server stopped.")
