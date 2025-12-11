import logging

import board
import adafruit_dht


class DHTSensor:
    def __init__(self, pin=board.D4):
        self.sensor = adafruit_dht.DHT11(pin)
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
    def __init__(self, pin=board.D4):
        self.sensor = adafruit_dht.DHT11(pin)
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
