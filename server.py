#!/usr/bin/env python3
"""
server.py - ASCOM Alpaca ObservingConditions server backed by a DHT-22 sensor.

FastAPI edition – OpenAPI 3.0 spec and interactive docs are served automatically:
  /docs        Swagger UI
  /redoc       ReDoc
  /openapi.json  Raw OpenAPI 3.0 JSON

Usage
-----
    python server.py [options]

    --host        Bind address (default: 0.0.0.0)
    --port        HTTP port    (default: 11111)
    --gpio        BCM GPIO pin the DHT-22 data line is connected to (default: 4)
    --period      Sensor read period in milliseconds (default: 5000)
    --log-level   Logging level: DEBUG|INFO|WARNING|ERROR (default: INFO)
"""

import argparse
import json
import logging
import socket
import sys
import threading
from contextlib import asynccontextmanager
from typing import Generic, List, Optional, TypeVar

import uvicorn
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from dht_reader import DHTReader

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def configure_logging(level_name: str = "INFO") -> None:
    """Configure root logger with a timestamped console handler."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    fmt = (
        "%(asctime)s  %(levelname)-8s  %(name)-20s  %(threadName)-14s  %(message)s"
    )
    logging.basicConfig(
        level=level,
        format=fmt,
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
    )
    if level > logging.DEBUG:
        logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logger.debug("Logging initialised at level %s", level_name.upper())


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ASCOM Alpaca error codes
# ---------------------------------------------------------------------------

ALPACA_OK               = 0
ALPACA_NOT_IMPLEMENTED  = 0x400   # 1024
ALPACA_INVALID_VALUE    = 0x401   # 1025
ALPACA_VALUE_NOT_SET    = 0x402   # 1026
ALPACA_NOT_CONNECTED    = 0x403   # 1027

_ERR_MSG_NOT_CONN = "Device is not connected"
_ERR_MSG_NO_DATA  = "No sensor data available yet"
_ERR_MSG_NOT_SUPP = "This property is not supported by this device"

# ---------------------------------------------------------------------------
# Alpaca UDP discovery
# ---------------------------------------------------------------------------

ALPACA_DISCOVERY_PORT  = 32227
ALPACA_DISCOVERY_QUERY = b"alpacadiscovery1"


class AlpacaDiscoveryServer:
    """Listens for Alpaca UDP discovery broadcasts and replies with our port."""

    def __init__(self, alpaca_port: int) -> None:
        self._alpaca_port = alpaca_port
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

    def start(self) -> None:
        logger.info(
            "Starting Alpaca UDP discovery listener on port %d", ALPACA_DISCOVERY_PORT
        )
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.settimeout(1.0)
            self._sock.bind(("", ALPACA_DISCOVERY_PORT))
        except OSError as exc:
            logger.error(
                "Cannot bind UDP discovery port %d: %s – discovery disabled",
                ALPACA_DISCOVERY_PORT,
                exc,
            )
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, name="alpaca-discovery", daemon=True
        )
        self._thread.start()
        logger.info("Alpaca UDP discovery listener started")

    def stop(self) -> None:
        self._running = False
        if self._sock:
            self._sock.close()
        logger.info("Alpaca UDP discovery listener stopped")

    def _run(self) -> None:
        logger.debug("Discovery thread entering receive loop")
        response = json.dumps({"AlpacaPort": self._alpaca_port}).encode()
        while self._running:
            try:
                data, addr = self._sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip() == ALPACA_DISCOVERY_QUERY:
                logger.info(
                    "Alpaca discovery request from %s:%d replying AlpacaPort=%d",
                    addr[0], addr[1], self._alpaca_port,
                )
                try:
                    self._sock.sendto(response, addr)
                except OSError as exc:
                    logger.warning("Discovery reply failed: %s", exc)
        logger.debug("Discovery thread exiting")


# ---------------------------------------------------------------------------
# Transaction counter
# ---------------------------------------------------------------------------

class _TransactionCounter:
    """Thread-safe server transaction ID generator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = 0

    def next(self) -> int:
        with self._lock:
            self._value += 1
            return self._value


_tx = _TransactionCounter()

# ---------------------------------------------------------------------------
# Pydantic response model
# ---------------------------------------------------------------------------

T = TypeVar("T")


class AlpacaResponse(BaseModel, Generic[T]):
    """Alpaca REST response envelope.

    ``Value`` is present on success and excluded when ``None``
    (use ``response_model_exclude_none=True`` on each route).
    """

    ClientTransactionID: int = 0
    ServerTransactionID: int = 0
    ErrorNumber: int = 0
    ErrorMessage: str = ""
    Value: Optional[T] = None


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------

def create_app(
    reader: DHTReader,
    discovery: AlpacaDiscoveryServer,
    device_number: int = 0,
) -> FastAPI:
    """Create and configure the FastAPI application."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Starting DHT reader and Alpaca discovery")
        reader.start()
        discovery.start()
        logger.info("DHT reader and Alpaca discovery started")
        yield
        logger.info("Stopping DHT reader and Alpaca discovery")
        reader.stop()
        discovery.stop()
        stats = reader.stats
        logger.info(
            "Final stats: reads=%d errors=%d error_rate=%.1f%%",
            stats["total_reads"], stats["total_errors"], stats["error_rate_pct"],
        )

    app = FastAPI(
        title="DHT-22 ASCOM Alpaca ObservingConditions",
        version="1.0.0",
        description=(
            "ASCOM Alpaca REST API for a DHT-22 temperature/humidity sensor.  \n"
            "Provides **temperature**, **humidity**, and calculated **dew point**.  \n"
            "All other ObservingConditions properties return `ErrorNumber` 1024 (not implemented)."
        ),
        openapi_tags=[
            {"name": "Management",           "description": "Alpaca management API"},
            {"name": "Device",               "description": "ASCOM common device properties"},
            {"name": "ObservingConditions",  "description": "ObservingConditions interface"},
        ],
        lifespan=lifespan,
    )

    base = f"/api/v1/observingconditions/{device_number}"

    # -----------------------------------------------------------------------
    # Middleware: request / response logging
    # -----------------------------------------------------------------------

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        client = request.client.host if request.client else "unknown"
        logger.debug("→ %s %s  client=%s", request.method, request.url.path, client)
        response = await call_next(request)
        logger.debug(
            "← %s %s  status=%d", request.method, request.url.path, response.status_code
        )
        return response

    # -----------------------------------------------------------------------
    # Exception handlers (Alpaca-format JSON for HTTP errors)
    # -----------------------------------------------------------------------

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            logger.warning("404: %s %s", request.method, request.url.path)
            msg = f"Unknown endpoint: {request.url.path}"
        elif exc.status_code == 405:
            logger.warning("405: %s %s", request.method, request.url.path)
            msg = "Method not allowed"
        else:
            msg = str(exc.detail)
        return JSONResponse(
            content={
                "ClientTransactionID": 0,
                "ServerTransactionID": _tx.next(),
                "ErrorNumber": ALPACA_NOT_IMPLEMENTED,
                "ErrorMessage": msg,
            },
            status_code=exc.status_code,
        )

    # -----------------------------------------------------------------------
    # Response helpers (closures)
    # -----------------------------------------------------------------------

    def _ok(value=None, client_tx: int = 0) -> dict:
        body: dict = {
            "ClientTransactionID": client_tx,
            "ServerTransactionID": _tx.next(),
            "ErrorNumber": ALPACA_OK,
            "ErrorMessage": "",
        }
        if value is not None:
            body["Value"] = value
        return body

    def _err(error_number: int, message: str, client_tx: int = 0) -> dict:
        return {
            "ClientTransactionID": client_tx,
            "ServerTransactionID": _tx.next(),
            "ErrorNumber": error_number,
            "ErrorMessage": message,
        }

    def _not_implemented(client_tx: int = 0) -> dict:
        return _err(ALPACA_NOT_IMPLEMENTED, _ERR_MSG_NOT_SUPP, client_tx)

    def _require_reading(client_tx: int = 0):
        """Return ``(reading, None)`` or ``(None, error_dict)``."""
        if not reader.is_running:
            logger.warning("Property requested but device is not connected")
            return None, _err(ALPACA_NOT_CONNECTED, _ERR_MSG_NOT_CONN, client_tx)
        reading = reader.latest
        if reading is None:
            logger.warning("Property requested but no sensor data available yet")
            return None, _err(ALPACA_VALUE_NOT_SET, _ERR_MSG_NO_DATA, client_tx)
        return reading, None

    # -----------------------------------------------------------------------
    # Management API
    # -----------------------------------------------------------------------

    @app.get("/management/apiversions", tags=["Management"],
             summary="Supported Alpaca API versions",
             response_model=AlpacaResponse[List[int]], response_model_exclude_none=True)
    def mgmt_apiversions(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok([1], client_tx=ClientTransactionID)

    @app.get("/management/v1/description", tags=["Management"],
             summary="Server description metadata",
             response_model_exclude_none=True)
    def mgmt_description(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok({
            "ServerName": "DHT-22 Alpaca Server",
            "Manufacturer": "DIY",
            "ManufacturerVersion": "1.0.0",
            "Location": "Local",
        }, client_tx=ClientTransactionID)

    @app.get("/management/v1/configureddevices", tags=["Management"],
             summary="List of configured Alpaca devices",
             response_model_exclude_none=True)
    def mgmt_configureddevices(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok([{
            "DeviceName": "DHT-22 ObservingConditions",
            "DeviceType": "ObservingConditions",
            "DeviceNumber": device_number,
            "UniqueID": "dht22-observingconditions-0001",
        }], client_tx=ClientTransactionID)

    # -----------------------------------------------------------------------
    # Common ASCOM device properties
    # -----------------------------------------------------------------------

    @app.get(f"{base}/connected", tags=["Device"],
             summary="Get connection state",
             response_model=AlpacaResponse[bool], response_model_exclude_none=True)
    def get_connected(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok(reader.is_running, client_tx=ClientTransactionID)

    @app.put(f"{base}/connected", tags=["Device"],
             summary="Connect or disconnect the device",
             response_model_exclude_none=True)
    def put_connected(
        Connected: str = Form(..., description="'true' to connect, 'false' to disconnect"),
        ClientTransactionID: int = Form(0),
        ClientID: int = Form(0),
    ):
        raw = Connected.lower()
        if raw == "true":
            if not reader.is_running:
                logger.info("Client requested connect – starting DHTReader")
                reader.start()
        elif raw == "false":
            if reader.is_running:
                logger.info("Client requested disconnect – stopping DHTReader")
                reader.stop()
        else:
            logger.warning("PUT connected: invalid value %r", raw)
            return _err(ALPACA_INVALID_VALUE, f"Invalid Connected value: {raw!r}", ClientTransactionID)
        return _ok(client_tx=ClientTransactionID)

    @app.get(f"{base}/description", tags=["Device"],
             summary="Human-readable device description",
             response_model=AlpacaResponse[str], response_model_exclude_none=True)
    def get_description(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok("DHT-22 temperature and humidity sensor", client_tx=ClientTransactionID)

    @app.get(f"{base}/driverinfo", tags=["Device"],
             summary="Driver name and version",
             response_model=AlpacaResponse[str], response_model_exclude_none=True)
    def get_driverinfo(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok("DHT-22 Alpaca Driver v1.0  –  adafruit_dht backend", client_tx=ClientTransactionID)

    @app.get(f"{base}/driverversion", tags=["Device"],
             summary="Driver version string",
             response_model=AlpacaResponse[str], response_model_exclude_none=True)
    def get_driverversion(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok("1.0", client_tx=ClientTransactionID)

    @app.get(f"{base}/interfaceversion", tags=["Device"],
             summary="ASCOM interface version number",
             response_model=AlpacaResponse[int], response_model_exclude_none=True)
    def get_interfaceversion(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok(1, client_tx=ClientTransactionID)

    @app.get(f"{base}/name", tags=["Device"],
             summary="Device name",
             response_model=AlpacaResponse[str], response_model_exclude_none=True)
    def get_name(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok("DHT-22 ObservingConditions", client_tx=ClientTransactionID)

    @app.get(f"{base}/supportedactions", tags=["Device"],
             summary="Non-standard actions supported by this driver",
             response_model=AlpacaResponse[List[str]], response_model_exclude_none=True)
    def get_supportedactions(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok([], client_tx=ClientTransactionID)

    # -----------------------------------------------------------------------
    # ObservingConditions – averageperiod
    # -----------------------------------------------------------------------

    @app.get(f"{base}/averageperiod", tags=["ObservingConditions"],
             summary="Averaging period (hours)",
             description="Returns the sensor poll interval in hours. No internal averaging is performed.",
             response_model=AlpacaResponse[float], response_model_exclude_none=True)
    def get_averageperiod(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _ok(reader.period_ms / 3_600_000.0, client_tx=ClientTransactionID)

    @app.put(f"{base}/averageperiod", tags=["ObservingConditions"],
             summary="Set averaging period (hours)",
             response_model_exclude_none=True)
    def put_averageperiod(
        AveragePeriod: float = Form(..., description="Period in hours (≥ 0)"),
        ClientTransactionID: int = Form(0),
        ClientID: int = Form(0),
    ):
        if AveragePeriod < 0:
            return _err(ALPACA_INVALID_VALUE, "AveragePeriod must be ≥ 0", ClientTransactionID)
        new_ms = max(1, int(AveragePeriod * 3_600_000))
        logger.info("averageperiod changed: %.6f h → %d ms", AveragePeriod, new_ms)
        reader.period_ms = new_ms
        return _ok(client_tx=ClientTransactionID)

    # -----------------------------------------------------------------------
    # ObservingConditions – supported sensor properties
    # -----------------------------------------------------------------------

    @app.get(f"{base}/temperature", tags=["ObservingConditions"],
             summary="Ambient temperature (°C)",
             description="Current temperature from the DHT-22 (range −40 to +80 °C, ±0.5 °C).",
             response_model=AlpacaResponse[float], response_model_exclude_none=True)
    def get_temperature(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        reading, err = _require_reading(ClientTransactionID)
        if err:
            return err
        logger.debug("temperature → %.2f°C  (age=%.1fs)", reading.temperature_c, reading.age_seconds())
        return _ok(reading.temperature_c, client_tx=ClientTransactionID)

    @app.get(f"{base}/humidity", tags=["ObservingConditions"],
             summary="Relative humidity (%)",
             description="Current relative humidity (0–100 %, ±2 % RH).",
             response_model=AlpacaResponse[float], response_model_exclude_none=True)
    def get_humidity(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        reading, err = _require_reading(ClientTransactionID)
        if err:
            return err
        logger.debug("humidity → %.1f%%  (age=%.1fs)", reading.humidity_pct, reading.age_seconds())
        return _ok(reading.humidity_pct, client_tx=ClientTransactionID)

    @app.get(f"{base}/dewpoint", tags=["ObservingConditions"],
             summary="Dew point (°C)",
             description="Dew point in °C, calculated from temperature and humidity via the Magnus formula.",
             response_model=AlpacaResponse[float], response_model_exclude_none=True)
    def get_dewpoint(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        reading, err = _require_reading(ClientTransactionID)
        if err:
            return err
        logger.debug("dewpoint → %.2f°C  (age=%.1fs)", reading.dewpoint_c, reading.age_seconds())
        return _ok(reading.dewpoint_c, client_tx=ClientTransactionID)

    # -----------------------------------------------------------------------
    # ObservingConditions – unsupported properties
    # -----------------------------------------------------------------------

    def _unsupported(ClientTransactionID: int = Query(0), ClientID: int = Query(0)):
        return _not_implemented(ClientTransactionID)

    for _prop in [
        "cloudcover", "pressure", "rainrate", "skybrightness", "skyquality",
        "skytemperature", "starfwhm", "winddirection", "windgust", "windspeed",
    ]:
        app.add_api_route(
            f"{base}/{_prop}",
            _unsupported,
            methods=["GET"],
            tags=["ObservingConditions"],
            summary=f"{_prop.capitalize()} — not implemented",
            response_model_exclude_none=True,
            operation_id=f"get_{_prop}",
        )

    # -----------------------------------------------------------------------
    # ObservingConditions – sensordescription
    # -----------------------------------------------------------------------

    _SENSOR_DESCRIPTIONS = {
        "temperature": "DHT-22 temperature sensor (range −40 °C to +80 °C, ±0.5 °C)",
        "humidity":    "DHT-22 capacitive humidity sensor (range 0–100 %, ±2 % RH)",
        "dewpoint":    "Calculated from temperature and humidity using the Magnus formula",
    }
    _SUPPORTED_SENSORS = frozenset(_SENSOR_DESCRIPTIONS)
    _ALL_SENSORS = frozenset({
        "cloudcover", "dewpoint", "humidity", "pressure", "rainrate",
        "skybrightness", "skyquality", "skytemperature", "starfwhm",
        "temperature", "winddirection", "windgust", "windspeed",
    })

    @app.get(f"{base}/sensordescription", tags=["ObservingConditions"],
             summary="Human-readable description of a named sensor",
             response_model=AlpacaResponse[str], response_model_exclude_none=True)
    def get_sensordescription(
        SensorName: str = Query(..., description="Sensor name"),
        ClientTransactionID: int = Query(0),
        ClientID: int = Query(0),
    ):
        sensor = SensorName.lower().strip()
        if sensor not in _ALL_SENSORS:
            return _err(ALPACA_INVALID_VALUE, f"Unknown sensor name: {sensor!r}", ClientTransactionID)
        if sensor in _SENSOR_DESCRIPTIONS:
            return _ok(_SENSOR_DESCRIPTIONS[sensor], client_tx=ClientTransactionID)
        return _not_implemented(ClientTransactionID)

    # -----------------------------------------------------------------------
    # ObservingConditions – timesincelastupdate
    # -----------------------------------------------------------------------

    @app.get(f"{base}/timesincelastupdate", tags=["ObservingConditions"],
             summary="Seconds since last sensor update for a named sensor",
             response_model=AlpacaResponse[float], response_model_exclude_none=True)
    def get_timesincelastupdate(
        SensorName: str = Query(..., description="Sensor name"),
        ClientTransactionID: int = Query(0),
        ClientID: int = Query(0),
    ):
        sensor = SensorName.lower().strip()
        if sensor not in _ALL_SENSORS:
            return _err(ALPACA_INVALID_VALUE, f"Unknown sensor name: {sensor!r}", ClientTransactionID)
        if sensor not in _SUPPORTED_SENSORS:
            return _not_implemented(ClientTransactionID)
        reading = reader.latest
        if reading is None:
            return _err(ALPACA_VALUE_NOT_SET, _ERR_MSG_NO_DATA, ClientTransactionID)
        return _ok(reading.age_seconds(), client_tx=ClientTransactionID)

    # -----------------------------------------------------------------------
    # ObservingConditions – refresh
    # -----------------------------------------------------------------------

    @app.put(f"{base}/refresh", tags=["ObservingConditions"],
             summary="Request sensor refresh",
             description="The DHT-22 is polled continuously; this is a no-op that returns OK.",
             response_model_exclude_none=True)
    def put_refresh(
        ClientTransactionID: int = Form(0),
        ClientID: int = Form(0),
    ):
        logger.info("Refresh requested by client")
        return _ok(client_tx=ClientTransactionID)

    logger.info("FastAPI application configured with %d routes", len(app.routes))
    return app


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="ASCOM Alpaca ObservingConditions server backed by DHT-22",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host",        default="0.0.0.0",  help="Bind address")
    parser.add_argument("--port",        type=int, default=11111, help="HTTP port")
    parser.add_argument("--gpio",        type=int, default=4,     help="BCM GPIO pin for DHT-22 data line")
    parser.add_argument("--period",      type=int, default=5000,  help="Sensor read period (ms)")
    parser.add_argument("--device",      type=int, default=0,     help="ASCOM Alpaca device number")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    configure_logging(args.log_level)

    logger.info("=" * 60)
    logger.info("DHT-22 ASCOM Alpaca ObservingConditions Server (FastAPI)")
    logger.info("=" * 60)
    logger.info("  HTTP bind:    %s:%d", args.host, args.port)
    logger.info("  GPIO pin:     BCM %d", args.gpio)
    logger.info("  Read period:  %d ms", args.period)
    logger.info("  Device #:     %d", args.device)
    logger.info("  Log level:    %s", args.log_level)
    logger.info("=" * 60)

    local = args.host if args.host != "0.0.0.0" else "localhost"
    logger.info("Swagger UI:  http://%s:%d/docs", local, args.port)
    logger.info("OpenAPI JSON: http://%s:%d/openapi.json", local, args.port)

    reader = DHTReader(
        gpio_pin=args.gpio,
        period_ms=args.period,
    )
    discovery = AlpacaDiscoveryServer(alpaca_port=args.port)
    app = create_app(reader, discovery, device_number=args.device)

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
