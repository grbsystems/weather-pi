"""
dht_reader.py - Background DHT-22 sensor reader with dew point calculation.

Reads temperature and humidity from a DHT-22 sensor on a configurable interval.
Falls back to simulated data when the adafruit_dht library is unavailable
(useful for development on non-Raspberry Pi hardware).
"""

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional hardware dependency
# ---------------------------------------------------------------------------
import adafruit_dht
import board

# ---------------------------------------------------------------------------
# Dew-point calculation (Magnus formula)
# ---------------------------------------------------------------------------

def calculate_dewpoint(temperature_c: float, humidity_pct: float) -> float:
    """Return dew point in °C using the Magnus formula.

    Args:
        temperature_c: Dry-bulb temperature in degrees Celsius.
        humidity_pct:  Relative humidity as a percentage (0–100).

    Returns:
        Dew point temperature in degrees Celsius.

    Raises:
        ValueError: If humidity_pct is not in the range (0, 100].
    """
    if not (0 < humidity_pct <= 100):
        raise ValueError(
            f"humidity_pct must be in (0, 100], got {humidity_pct}"
        )

    # Magnus coefficients (August–Roche–Magnus approximation)
    a = 17.625
    b = 243.04  # °C

    alpha = math.log(humidity_pct / 100.0) + (a * temperature_c) / (b + temperature_c)
    dewpoint = (b * alpha) / (a - alpha)

    logger.debug(
        "Dew point calculated: T=%.2f°C RH=%.1f%% Td=%.2f°C",
        temperature_c,
        humidity_pct,
        dewpoint,
    )
    return dewpoint


# ---------------------------------------------------------------------------
# Data container
# ---------------------------------------------------------------------------

@dataclass
class SensorReading:
    """One complete reading from the DHT-22."""
    temperature_c: float
    humidity_pct: float
    dewpoint_c: float
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def age_seconds(self) -> float:
        """Seconds since this reading was taken."""
        return (datetime.now(timezone.utc) - self.timestamp).total_seconds()

    def __repr__(self) -> str:
        return (
            f"SensorReading(T={self.temperature_c:.2f} C "
            f"RH={self.humidity_pct:.1f}% "
            f"Td={self.dewpoint_c:.2f} C "
            f"age={self.age_seconds():.1f}s)"
        )



# ---------------------------------------------------------------------------
# Reader thread
# ---------------------------------------------------------------------------

class DHTReader:
    """Continuously reads the DHT-22 sensor in a background thread.

    Thread-safe access to the latest :class:`SensorReading` is provided via
    :pyattr:`latest`.  ``None`` is returned until at least one successful
    read has occurred.

    Args:
        gpio_pin:        BCM GPIO pin number the DHT-22 data line is connected
                         to (default 4).
        period_ms:       Milliseconds between read attempts (default 1000).
                         The DHT-22 hardware requires  between reads;
                         values below 2000 ms may produce occasional read
                         errors which are automatically retried on the next
                         cycle.
    """

    _MIN_HW_PERIOD_MS = 2000  # DHT-22 datasheet minimum

    def __init__(
        self,
        gpio_pin: int = 4,
        period_ms: int = 5000
    ) -> None:
        self._gpio_pin = gpio_pin
        self._period_ms = period_ms

        self._lock = threading.Lock()
        self._latest: Optional[SensorReading] = None
        self._consecutive_errors = 0
        self._total_reads = 0
        self._total_errors = 0
        self._running = False
        self._thread: Optional[threading.Thread] = None

        logger.info(
            "DHTReader created: gpio_pin=%d period_ms=%d",
            gpio_pin,
            period_ms
        )

        if period_ms < self._MIN_HW_PERIOD_MS:
            logger.warning(
                "period_ms=%d is below the DHT-22 minimum of %d ms      "
                "occasional read errors are expected and will be retried",
                period_ms,
                self._MIN_HW_PERIOD_MS,
            )

    # ------------------------------------------------------------------
    # Public properties
    # ------------------------------------------------------------------

    @property
    def period_ms(self) -> int:
        """Current read period in milliseconds."""
        return self._period_ms

    @period_ms.setter
    def period_ms(self, value: int) -> None:
        if value <= 0:
            raise ValueError(f"period_ms must be positive, got {value}")
        logger.info("DHTReader period changed: %d ms %d ms", self._period_ms, value)
        self._period_ms = value

    @property
    def latest(self) -> Optional[SensorReading]:
        """Most recent successful :class:`SensorReading`, or ``None``."""
        with self._lock:
            return self._latest

    @property
    def is_running(self) -> bool:
        """``True`` if the background thread is alive."""
        return self._running and (
            self._thread is not None and self._thread.is_alive()
        )

    @property
    def stats(self) -> dict:
        """Diagnostic counters (reads, errors, consecutive errors)."""
        return {
            "total_reads": self._total_reads,
            "total_errors": self._total_errors,
            "consecutive_errors": self._consecutive_errors,
            "error_rate_pct": (
                100.0 * self._total_errors / self._total_reads
                if self._total_reads else 0.0
            ),
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Initialise the sensor hardware and start the background thread."""
        if self._running:
            logger.warning("DHTReader.start() called but reader is already running")
            return

        self._dht = adafruit_dht.DHT22(board.D4)

        logger.info("DHTReader starting initialising sensor hardware")
        self._running = True
        self._thread = threading.Thread(
            target=self._run,
            name="dht-reader",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "DHTReader background thread started (tid=%d)", self._thread.ident
        )

    def stop(self) -> None:
        """Signal the background thread to stop and wait for it to exit."""
        if not self._running:
            logger.debug("DHTReader.stop() called but reader is not running")
            return

        logger.info("DHTReader stopping")
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=max(5.0, self._period_ms / 1000.0 * 2))
            if self._thread.is_alive():
                logger.warning("DHTReader thread did not exit cleanly within timeout")
            else:
                logger.info("DHTReader thread stopped cleanly")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _run(self) -> None:
        """Main loop executed in the background thread."""
        logger.debug("DHTReader thread entering main loop")
        while self._running:
            loop_start = time.monotonic()
            self._attempt_read()
            elapsed_ms = (time.monotonic() - loop_start) * 1000.0
            sleep_ms = max(0.0, self._period_ms - elapsed_ms)
            logger.debug("DHTReader sleeping %.1f ms until next read", sleep_ms)
            time.sleep(sleep_ms / 1000.0)
        logger.debug("DHTReader thread exiting main loop")

    def _attempt_read(self) -> None:
        """Attempt one sensor read; update internal state accordingly."""
        self._total_reads += 1
        read_num = self._total_reads
        logger.debug("DHT-22 read attempt #%d", read_num)

        try:
            #humidity,temperature = dht.read_retry(dht.DHT22, 4)
            temperature = self._dht.temperature
            humidity = self._dht.humidity

            if temperature is None or humidity is None:
                self._total_errors += 1
                self._consecutive_errors += 1
                logger.warning(
                    "DHT-22 read #%d returned None values: T=%s RH=%s  "
                    "[consecutive=%d]",
                    read_num,
                    temperature,
                    humidity,
                    self._consecutive_errors,
                )
                return

            # Sanity-check the values
            if not (-40.0 <= temperature <= 80.0):
                logger.warning(
                    "DHT-22 read #%d temperature out of sensor range: %.2f°C discarding",
                    read_num,
                    temperature,
                )
                self._total_errors += 1
                self._consecutive_errors += 1
                return
            if not (0.0 < humidity <= 100.0):
                logger.warning(
                    "DHT-22 read #%d humidity out of range: %.1f%% discarding",
                    read_num,
                    humidity,
                )
                self._total_errors += 1
                self._consecutive_errors += 1
                return
        except RuntimeError as exc:
            logger.error("Dew point calculation failed: %s", exc)
            return
        except OSError:
            logger.error("OSError - likely lost the queue")
            try:
                self._dht.exit()
            except Exception as e:
                # swallow IPC cleanup errors
                print(f"DHT cleanup warning: {e}")

            time.sleep(2)
            self._dht = adafruit_dht.DHT22(board.D4)
            return

        try:
            dewpoint = calculate_dewpoint(temperature, humidity)
        except ValueError as exc:
            logger.error("Runtime Error", exc)
            self._total_errors += 1
            self._consecutive_errors += 1
            return

        reading = SensorReading(
            temperature_c=temperature,
            humidity_pct=humidity,
            dewpoint_c=dewpoint,
        )

        prev_consecutive = self._consecutive_errors
        self._consecutive_errors = 0

        with self._lock:
            self._latest = reading

        if prev_consecutive > 0:
            logger.info(
                "DHT-22 read #%d recovered after %d consecutive errors: %s",
                read_num,
                prev_consecutive,
                reading,
            )
        else:
            logger.info("DHT-22 read #%d OK: %s", read_num, reading)

        # Periodic stats log (every 60 reads)
        if read_num % 60 == 0:
            stats = self.stats
            logger.info(
                "DHTReader stats: reads=%d errors=%d error_rate=%.1f%%",
                stats["total_reads"],
                stats["total_errors"],
                stats["error_rate_pct"],
            )
