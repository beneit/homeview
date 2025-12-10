import logging

import board
import adafruit_dht


class DHTSensor:
    def __init__(self, pin=board.D4):
        self.sensor = adafruit_dht.DHT11(pin)
        self.temperature = None
        self.humidity = None

    async def read(self):
        self.temperature = self.sensor.temperature
        self.humidity = self.sensor.humidity
        return {
            "Temperature": self.temperature,
            "Humidity": self.humidity
        }