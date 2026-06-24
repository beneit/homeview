# Adding a New Zigbee Sensor

## Prerequisites

Zigbee2MQTT must be running as a systemd service. If not yet set up, do this once:

```bash
sudo nano /etc/systemd/system/zigbee2mqtt.service
```

Paste:

```ini
[Unit]
Description=Zigbee2MQTT
After=network.target mosquitto.service
Requires=mosquitto.service

[Service]
Type=simple
User=pi
WorkingDirectory=/opt/zigbee2mqtt
ExecStart=/usr/bin/node index.js
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Then enable and start it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable zigbee2mqtt
sudo systemctl start zigbee2mqtt
```

Verify it's running:

```bash
sudo systemctl status zigbee2mqtt
```

Replace `User=pi` with your actual username if different (`whoami` to check).

## How pairing works

When you issue the `permit_join` command, Zigbee2MQTT opens a timed window (up to 254 seconds)
during which any Zigbee device that broadcasts a join request is accepted. Z2M interviews the
device (queries its type and capabilities) and permanently saves it by its IEEE address to
`/opt/zigbee2mqtt/data/devices.yaml`. On every restart, Z2M reloads that file and the device
reconnects automatically — no re-pairing needed.

## Procedure

**1. Open the join window**

```bash
mosquitto_pub -t zigbee2mqtt/bridge/request/permit_join -m '{"time": 254}'
```

Z2M will log: `Zigbee: allowing new devices to join.`

**2. Put the sensor into pairing mode**

For Aqara door/window sensors (MCCGQ11LM):
- Hold the small reset button for ~5 seconds
- The LED blinks **3 times rapidly** → the sensor is broadcasting a join request

**3. Wait for the interview to complete**

Z2M logs will show:
```
Device '0xXXXXXXXXXXXXXXXX' joined
Successfully interviewed '0xXXXXXXXXXXXXXXXX', device has successfully been paired
Device '0xXXXXXXXXXXXXXXXX' is supported, identified as: Aqara Door and window sensor (MCCGQ11LM)
```

Note the **IEEE address** (e.g. `0x00158d008c81b79f`) — you'll need it in the next step.

**4. Close the join window**

```bash
mosquitto_pub -t zigbee2mqtt/bridge/request/permit_join -m '{"time": 0}'
```

**5. Add the sensor to `config/sensors.json`**

```json
"aqara_front_door": {
    "name": "Front Door",
    "type": "zigbee",
    "id": "0x00158d008c81b79f",
    "measurements": {
        "contact": "bool",
        "battery": "%",
        "linkquality": "lqi",
        "device_temperature": "C",
        "voltage": "mV",
        "power_outage_count": "count",
        "trigger_count": "count"
    }
}
```

- Use the IEEE address from step 3 as `id`
- `measurements` documents the known fields. Leave it as `{}` to record all fields Z2M sends
- Sporadic fields (e.g. `battery` only reported every few hours) are written when present;
  InfluxDB simply has no entry for those timestamps — this is normal and queries work fine

**6. Restart recorder.py**

The new sensor is now active.

## Finding the IEEE address later

If you forgot to note it, check:
```bash
cat /opt/zigbee2mqtt/data/devices.yaml
```

Or subscribe to the bridge device list:
```bash
mosquitto_sub -t "zigbee2mqtt/bridge/devices" -C 1 | python3 -m json.tool
```
