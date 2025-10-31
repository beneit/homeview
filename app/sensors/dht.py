import board
import adafruit_dht


class DHTSensor:
    def __init__(self, pin=board.D4):
        self.sensor = adafruit_dht.DHT11(pin)
        self.temperature = None
        self.humidity = None

    def read(self):
        try:
            self.temperature = self.sensor.temperature
            self.humidity = self.sensor.humidity
        except Exception as e:
            print(f"Sensor read error: {e}")
        return {
            "Temperature": self.temperature,
            "Humidity": self.humidity
        }