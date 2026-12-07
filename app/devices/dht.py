"""
DHT11 sensor wired to the Pi's GPIO: driver, recalibration, and the interface.

The Adafruit libraries are imported when the driver is created, so this module
loads on machines without them.
"""

import asyncio
import logging

from app.devices.base import Device

logger = logging.getLogger(__name__)


def _default_pin():
    import board
    return board.D4


class DHTSensor:
    def __init__(self, pin=None):
        import adafruit_dht
        self.sensor = adafruit_dht.DHT11(pin if pin is not None else _default_pin())
        self.raw_temperature = None
        self.raw_humidity = None

    def recalibrated_readings(self):
        return {
            "Temperature": self.raw_temperature - 1,
            "Humidity": self.raw_humidity - 10
        }

    def read(self):
        self.raw_temperature = self.sensor.temperature
        self.raw_humidity = self.sensor.humidity
        return self.recalibrated_readings()


class DHTSensorDebug:
    def __init__(self, pin=None):
        import adafruit_dht
        self.sensor = adafruit_dht.DHT11(pin if pin is not None else _default_pin())
        self.temperature = None
        self.humidity = None

    def read(self):
        logging.info("Attempting to read sensor temperature...")
        try:
            self.temperature = self.sensor.temperature
            logging.info(f"Temperature read: {self.temperature}")
            logging.info("Attempting to read sensor humidity...")
            self.humidity = self.sensor.humidity
            logging.info(f"Humidity read: {self.humidity}")
            return {
                "Temperature": self.temperature,
                "Humidity": self.humidity
            }
        except RuntimeError as e:
            # Catch the specific DHT error type internally to confirm location
            logging.error(f"RuntimeError inside DHTSensor.read(): {e}")
            raise # Re-raise so your polling task's except block still catches it
        except Exception as e:
            logging.error(f"General exception inside DHTSensor.read(): {e}")
            raise


class DhtDevice(Device):
    """A DHT11, polled every ``read_interval_sec``."""

    push = False
    REPORTS = ("Temperature", "Humidity")
    DEFAULT_INTERVAL = 5

    def __init__(self, node, cfg, hub=None, driver=None):
        super().__init__(node, cfg, hub)
        self.driver = driver
        self.interval = float(self.cfg.get("read_interval_sec") or self.DEFAULT_INTERVAL)
        self._task = None

    def reports(self):
        return self.REPORTS

    async def start(self):
        if self.driver is None:
            self.driver = DHTSensor()
        self._task = asyncio.create_task(self._poll(), name=f"poll {self.node}")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()

    async def _poll(self):
        while True:
            try:
                raw = await asyncio.to_thread(self.driver.read)
                self.emit(self.to_record(raw))
            except Exception as e:
                # A DHT11 fails a read every now and then; the next one usually works.
                logger.debug(f"Error polling {self.node}: {e}")
            await asyncio.sleep(self.interval)
