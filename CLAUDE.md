# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Raspberry Pi service that reads a DHT-22 temperature/humidity sensor and exposes the data as an **ASCOM Alpaca ObservingConditions** device over HTTP. Astronomy clients (e.g. Sequence Generator Pro, N.I.N.A.) can discover it automatically via UDP and query temperature, humidity, and calculated dew point.

## Running the server

```bash
# Install dependencies (Raspberry Pi only — requires GPIO hardware)
pip install -r requirements.txt

# Run with defaults (0.0.0.0:11111, GPIO pin 4, 5 s poll interval)
python server.py

# Common overrides
python server.py --gpio 17 --port 11111 --period 3000 --log-level DEBUG
```

Interactive API docs are served at `http://localhost:11111/docs` (Swagger UI).

## Systemd deployment (Raspberry Pi)

```bash
# Install and enable the service (adjust paths in dht-22.service first if needed)
bash install.sh

# Useful service commands
sudo systemctl status dht-22.service
sudo journalctl -u dht-22.service -f
```

The service file (`dht-22.service`) hardcodes paths to `/home/jeremy/Source/weatherpi/` — update before deploying to a different machine.

## Architecture

Two modules, one clean separation:

**`dht_reader.py`** — hardware layer, runs entirely in a daemon thread:
- `DHTReader` polls `adafruit_dht.DHT22` on a configurable interval (`period_ms`, default 5000 ms; DHT-22 hardware minimum is 2000 ms)
- Validates raw readings (temperature −40–80 °C, humidity 0–100 %) and discards out-of-range values
- On `OSError` (lost GPIO queue), it calls `dht.exit()`, sleeps 2 s, and re-initialises the sensor object — this is the main hardware recovery path
- Calculates dew point via the Magnus formula in `calculate_dewpoint()`
- Stores the latest `SensorReading` dataclass under a `threading.Lock`; exposes it via `reader.latest`

**`server.py`** — HTTP/Alpaca layer, single-threaded FastAPI app:
- `create_app()` is the application factory; it takes a `DHTReader` and `AlpacaDiscoveryServer` and wires up all routes
- Base path for all device endpoints: `/api/v1/observingconditions/{device_number}` (default device 0)
- `AlpacaDiscoveryServer` listens on UDP port 32227 for the `alpacadiscovery1` broadcast and replies with `{"AlpacaPort": <port>}` — this is how clients auto-discover the server on the LAN
- All Alpaca responses use the `_ok()` / `_err()` helpers which inject `ServerTransactionID` from a thread-safe counter
- Unsupported ObservingConditions properties (`cloudcover`, `pressure`, `rainrate`, etc.) return `ErrorNumber` 1024 (not implemented) via a loop that registers them all with `app.add_api_route`

## Key behaviours to preserve

- `DHTReader.start()` hardcodes `board.D4` (BCM GPIO 4) — the `--gpio` CLI arg is accepted but not yet threaded through to the hardware init. If adding multi-pin support, pass the pin through to `start()`.
- `adafruit_dht` and `board` are imported at module top-level in `dht_reader.py`; the server will fail to import on non-Pi hardware. The original code had a simulated-data fallback — this was removed. Restore it if dev/test on non-Pi is needed.
- Alpaca `PUT /connected` is intentionally a no-op — the reader is always running while the server is up; the endpoint exists for protocol compliance only.
