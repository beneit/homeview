"""
Zigbee sensor test script.

Subscribes to all Zigbee2MQTT topics and pretty-prints every message.
Run this while Zigbee2MQTT is running to see raw sensor data.

Usage:
    python util/zigbee_test.py
    python util/zigbee_test.py --host 192.168.x.x   # if MQTT is on a different host
    python util/zigbee_test.py --topic zigbee2mqtt/# # custom topic filter
"""

import argparse
import json
from datetime import datetime
import paho.mqtt.client as mqtt


DEFAULT_HOST = "localhost"
DEFAULT_PORT = 1883
DEFAULT_TOPIC = "zigbee2mqtt/#"


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        print(f"[{now()}] Connected to MQTT broker at {userdata['host']}:{userdata['port']}")
        client.subscribe(userdata["topic"])
        print(f"[{now()}] Subscribed to: {userdata['topic']}")
        print("-" * 60)
    else:
        print(f"[{now()}] Connection failed with code {rc}")


def on_message(client, userdata, msg):
    topic = msg.topic
    raw = msg.payload.decode("utf-8", errors="replace")

    # Skip Zigbee2MQTT bridge internals (noisy) — comment out to see everything
    if "/bridge/" in topic:
        return

    print(f"[{now()}] TOPIC: {topic}")
    try:
        data = json.loads(raw)
        print(json.dumps(data, indent=2))
    except json.JSONDecodeError:
        print(f"  RAW: {raw}")
    print()


def now():
    return datetime.now().strftime("%H:%M:%S")


def main():
    parser = argparse.ArgumentParser(description="Zigbee2MQTT sensor data printer")
    parser.add_argument("--host", default=DEFAULT_HOST, help="MQTT broker host")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="MQTT broker port")
    parser.add_argument("--topic", default=DEFAULT_TOPIC, help="MQTT topic filter")
    args = parser.parse_args()

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        userdata={"host": args.host, "port": args.port, "topic": args.topic},
    )
    client.on_connect = on_connect
    client.on_message = on_message

    print(f"Connecting to {args.host}:{args.port} ...")
    client.connect(args.host, args.port, keepalive=60)

    try:
        client.loop_forever()
    except KeyboardInterrupt:
        print(f"\n[{now()}] Stopped.")


if __name__ == "__main__":
    main()
