from flask import Flask, render_template_string
from app.sensors.dht import DHTSensor
import threading
import time

app = Flask(__name__)
sensor = DHTSensor()
latest_data = {"temperature": None, "humidity": None}


def update_loop():
    while True:
        latest_data.update(sensor.read())
        time.sleep(5)


@app.route("/")
def index():
    return render_template_string("""
        <html>
        <head><title>Home Sensor</title></head>
        <body>
            <h1>Temperature and Humidity</h1>
            <p>Temperature: {{ temp }} °C</p>
            <p>Humidity: {{ hum }} %</p>
        </body>
        </html>
    """, temp=latest_data["temperature"], hum=latest_data["humidity"])


if __name__ == "__main__":
    threading.Thread(target=update_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=5000)
