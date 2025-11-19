import time
import board
import busio
import adafruit_sht31d

# Initialize I2C bus
i2c = busio.I2C(board.SCL, board.SDA)

# Initialize sensor (default address 0x44)
sht = adafruit_sht31d.SHT31D(i2c)

while True:
    temperature = sht.temperature
    humidity = sht.relative_humidity
    print(f"Temperature: {temperature:.2f} °C | Humidity: {humidity:.2f} %")
    time.sleep(1)