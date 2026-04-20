# WeatherPi

A Raspberry Pi service that reads a **DHT-22** temperature/humidity sensor and exposes the data as an **ASCOM Alpaca ObservingConditions** device. Astronomy clients such as N.I.N.A., Sequence Generator Pro, and Cartes du Ciel can discover and query it automatically over the local network.

Provides: **temperature**, **relative humidity**, and **dew point** (calculated via the Magnus formula).

---

## Requirements

- Raspberry Pi (any model with GPIO)
- DHT-22 sensor wired to BCM GPIO pin 4 (configurable)
- Python 3.9+
- Raspbian / Raspberry Pi OS

---

## Installation

```bash
git clone <repo-url>
cd weatherpi
pip install -r requirements.txt
```

### Run manually

```bash
python server.py
```

Interactive API docs are available at `http://<pi-ip>:11111/docs`.

### Run as a systemd service

Edit `dht-22.service` and update the paths if your username or directory differs, then:

```bash
bash install.sh
```

Check status and logs:

```bash
sudo systemctl status dht-22.service
sudo journalctl -u dht-22.service -f
```

---

## Configuration

All options have sensible defaults and can be overridden on the command line:

| Flag          | Default   | Description                            |
|---------------|-----------|----------------------------------------|
| `--host`      | `0.0.0.0` | Bind address                           |
| `--port`      | `11111`   | HTTP port                              |
| `--gpio`      | `4`       | BCM GPIO pin for DHT-22 data line      |
| `--period`    | `5000`    | Sensor poll interval (ms)              |
| `--log-level` | `INFO`    | `DEBUG` / `INFO` / `WARNING` / `ERROR` |

Example:

```bash
python server.py --gpio 17 --period 3000 --log-level DEBUG
```

> The DHT-22 hardware requires at least 2000 ms between reads. Values below this will work but may produce occasional read errors that are automatically retried.

---

## Alpaca Discovery

The server listens on **UDP port 32227** for the standard Alpaca discovery broadcast. Any compliant client on the same network will find the device automatically — no manual IP entry required.

Device type: `ObservingConditions`, device number `0`.

---

## Supported Properties

| Property                               | Supported        |
|----------------------------------------|------------------|
| Temperature (°C)                       | Yes              |
| Humidity (%)                           | Yes              |
| Dew Point (°C)                         | Yes (calculated) |
| Cloud Cover                            | No               |
| Pressure                               | No               |
| Rain Rate                              | No               |
| Sky Brightness / Quality / Temperature | No               |
| Wind Direction / Gust / Speed          | No               |

Unsupported properties return Alpaca error `1024` (not implemented), which is the correct protocol behaviour.

---

## API

Full interactive documentation is served by FastAPI at `/docs` (Swagger UI) and `/redoc`.

Base path: `/api/v1/observingconditions/0`

Management endpoints follow the standard Alpaca management API at `/management/apiversions`, `/management/v1/description`, and `/management/v1/configureddevices`.
