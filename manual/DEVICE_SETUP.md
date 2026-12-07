# Device Setup

How to physically install a device, pair it with the Pi, and register it in
`config/devices.json`.


---

## 1. How the pieces fit together

Understanding the data flow makes the config reference below obvious, and
explains why the app always shows the true state of a plug even when you never
touched the app.

```
                          ┌───────────────────────────┐
  Zigbee radio mesh       │  Raspberry Pi             │
                          │                           │
  ┌──────────┐            │  ┌─────────────────────┐  │
  │ plug     │◄──────────►│  │ Zigbee2MQTT         │  │
  │ remote   │  Zigbee    │  │ (USB coordinator)   │  │
  │ contact  │            │  └──────────┬──────────┘  │
  └──────────┘            │             │ MQTT        │
                          │        ┌────┴─────┐       │
                          │        │ mosquitto│       │
                          │        └────┬─────┘       │
                          │     ┌───────┴────────┐    │
                          │     │                │    │
                          │  recorder.py    webservice.py
                          │     │                │    │
                          │  InfluxDB      Actuators tab
                          └───────────────────────────┘
```

**State flows up.** Zigbee2MQTT publishes a device's *complete* state to
`zigbee2mqtt/<id>` every time anything changes — whether the change came from
the app, from the Zigbee remote, or from someone pressing the physical button
on the plug. Both `recorder.py` and `webservice.py` subscribe, so both always
see the truth. This is why the Actuators tab is correct without polling the
device and without knowing who caused the change.

**Commands flow down.** Anything that wants to switch a plug publishes to
`zigbee2mqtt/<id>/set`. The plug executes it and then publishes its new state
back up the path above, which closes the loop.

**Button presses are not commands.** A Tuya-family scene remote does not talk
to the plugs directly — it only reports `{"action": "2_double"}` to the
coordinator. `recorder.py` reads that action, looks it up in the remote's
`actions` block in `devices.json`, and publishes the corresponding `set`
commands. That indirection is what lets one button drive several plugs.

Consequence worth remembering: **the remote only works while `recorder.py` is
running.** If the recorder is stopped, the buttons do nothing.

---

## 1b. Upgrading an existing install

`config/*.json` is deliberately not in the repo — you keep the authoritative
copies on your workstation and copy them to the Pi. So `git pull` will not
deliver the renamed `devices.json`, and the recorder will exit with
`FileNotFoundError` until you put one there.

Edit your local `sensors.json` into a `devices.json` as follows, then copy it
to `config/devices.json` on the Pi:

1. add `"role": "sensor"` to every existing entry — nothing else about them changes
2. add one entry per smart plug (`"role": "actuator"`, section 4)
3. add one entry for the remote (`"role": "remote"`, sections 4 and 5)

```bash
sudo systemctl stop sensor-recorder sensor-dashboard
cd /path/to/homeview && git pull
pip install -r requirements.txt          # paho-mqtt is now declared
# copy your new config/devices.json into place, then:
sudo systemctl restart sensor-recorder sensor-dashboard
```

`config/sensors.json` on the Pi is ignored from here on and can be deleted once
the new config works.

### Upgrading to the device interfaces (December 2026)

`measurements` now says what to record in the app's terms (section 4), so two
things in an existing config change: a switch records `state_on` instead of
`state`, and DewPoint/AbsoluteHumidity are listed where you want them instead
of being added automatically. Automations and floorplan switches that refer to
a plug's `state` move to `state_on` (1 = on, 0 = off). One script does all of
it, on each machine that has a `config/` (the Pi has its own):

```bash
python3 util/migrate_devices_config.py            # shows what would change
python3 util/migrate_devices_config.py --write    # changes it, keeps .bak copies
```

Until it has run, the recorder logs an error for every plug that still lists
`state`, and automations that test a plug's `state` are rejected (the rest
run). Plug history continues without a break: `state_on` has been written as
a 1.0/0.0 number all along; only the string `state` series stops.

---

## 2. Prerequisites (one time)

### Zigbee2MQTT as a systemd service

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

Replace `User=pi` with your actual username (`whoami`).
Then enable and start it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now zigbee2mqtt
sudo systemctl status zigbee2mqtt
```

Verify it's running:

```bash
sudo systemctl status zigbee2mqtt
```

### Enable availability reporting

The Actuators tab greys out a device it believes is offline. That
online/offline signal comes from Zigbee2MQTT's *availability* feature, which is
off by default. Enable it in `/opt/zigbee2mqtt/data/configuration.yaml`:

```yaml
availability:
    enabled: true
```

Then `sudo systemctl restart zigbee2mqtt`. The block is top-level — same
indentation level as `mqtt:` and `serial:` — and its position in the file does
not matter.

Confirm it took effect:

```bash
mosquitto_sub -t 'zigbee2mqtt/+/availability' -v
```

Within a minute or two you should see one retained line per device.

Z2M now publishes `zigbee2mqtt/<id>/availability` with `{"state":"online"}` or
`{"state":"offline"}`. Mains-powered devices (the plugs) are pinged every 10
minutes; battery devices (contacts, the remote) are only expected to check in
every 25 hours, so do not read a battery device's "online" as real-time.

If you leave availability disabled, the tab falls back to "have we heard
anything in the last 15 minutes", which is a much blunter instrument.

### Keep friendly names equal to IEEE addresses

homeview addresses devices by the `id` field in `devices.json`, and uses it
verbatim as the MQTT topic segment. Zigbee2MQTT's *friendly name* defaults to
the device's IEEE address, which is why `id` is an IEEE address everywhere in
the current config.

If you rename a device in the Z2M frontend, its topic changes and homeview will
go deaf on it. Either don't rename, or set `id` to the new friendly name. Pick
one convention and stay with it.

---

## 3. Pairing a device

The procedure is the same for all Zigbee devices; only step 2 differs per
device. When you issue the `permit_join` command, Zigbee2MQTT opens a timed window (up to 254 seconds)
during which any Zigbee device that broadcasts a join request is accepted. Z2M interviews the
device (queries its type and capabilities) and permanently saves it by its IEEE address to
`/opt/zigbee2mqtt/data/devices.yaml`. On every restart, Z2M reloads that file and the device
reconnects automatically — no re-pairing needed.

### 1. Open the join window

```bash
mosquitto_pub -t zigbee2mqtt/bridge/request/permit_join -m '{"time": 254}'
```

> **Check for a leftover `permit_join: true` in `configuration.yaml`.** Z2M 2.0
> removed that setting and capped joining at 254 seconds; on 1.x it left the
> network permanently open to any joining device. Either way it should not be
> there — delete the line.

Z2M logs `Zigbee: allowing new devices to join.`

Watch the log in a second terminal so you catch the IEEE address:

```bash
journalctl -u zigbee2mqtt -f
```

### 2. Put the device into pairing mode

**SONOFF S60ZBTPF smart plug**

- Plug it into a socket.
- Press and hold the single button for **5 seconds**.
- The blue network LED starts **flashing slowly** — it now stays in pairing
  mode for 180 seconds.
- The same 5-second hold is also the factory reset, so if a plug was previously
  paired to an eWeLink gateway, this clears it.

LED reference: blue steady = connected; blue slow flash = pairing; blue fast
flash = connection trouble; blue flashing continuously and fast = overload
protection tripped; red = mains power present.

**Tuya ZS-SR4 12-scene 4-channel remote**

- Insert the batteries. **Use fresh, good-quality cells.** This
  device family is notorious for failing to complete the pairing interview on
  weak or cheap batteries — it is the single most common cause of "it won't
  pair".
- Press and hold **button 1** (bottom-left) for **5–10 seconds** until the
  indicator LED lights up. Some units of this family use a reset pinhole on the
  back instead; check the leaflet if the button hold does nothing.
- Keep the remote within a couple of metres of the Pi during the interview.

**Aqara door/window sensor (MCCGQ11LM)**

- Hold the small reset button for ~5 seconds until the LED blinks 3 times
  rapidly.

### 3. Wait for the interview

```
Device '0xXXXXXXXXXXXXXXXX' joined
Successfully interviewed '0xXXXXXXXXXXXXXXXX', device has successfully been paired
Device '0xXXXXXXXXXXXXXXXX' is supported, identified as: SONOFF Zigbee smart plug (S60ZBTPF)
```

Note the **IEEE address** — that is the `id` you put in `devices.json`.

The remote should identify as a `TS0044`-family device. If Z2M reports it as
unsupported, capture the `manufacturerName` from the log; that string is what a
Z2M external converter would key on.

### 4. Close the join window

```bash
mosquitto_pub -t zigbee2mqtt/bridge/request/permit_join -m '{"time": 0}'
```

Leaving it open is a mild security hole and invites accidental joins.

### 5. Check what the device actually sends

Before editing config, watch the raw traffic:

```bash
python util/zigbee_test.py
```

Press each button on the remote and note the exact `action` strings. Toggle a
plug by hand and note the field names. **Trust this output over this manual** —
firmware revisions differ, and the field names you see here are the ones the
config must use.

For a plug you should see something like:

```json
{"state": "ON", "power": 41.2, "current": 0.19, "voltage": 231,
 "energy": 3.61, "linkquality": 120}
```

For the remote, one message per press:

```json
{"action": "2_double", "battery": 100, "linkquality": 87}
```

### 6. Register it in `config/devices.json`, then restart

```bash
sudo systemctl restart sensor-recorder sensor-dashboard
```

Both services read the config once at startup.

---

## 4. `config/devices.json` reference

One file, one entry per device — sensors and actuators alike. The top-level key
is the device's internal name; it is also the InfluxDB bucket suffix, so
**renaming a key orphans its history** (use `python main.py rename-bucket` if
you must).

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | Human-readable label shown in the app |
| `type` | yes | **Transport**: `zigbee`, `BLE`, or `DHT11` |
| `role` | no | **Purpose**: `sensor` (default), `actuator`, `remote` |
| `id` | yes | BLE node id (int) or Zigbee friendly name / IEEE address |
| `enabled` | no | `false` hides the device from both services; defaults `true` |
| `device_class` | zigbee | What kind of Zigbee device: `plug`, `contact`, `scene_switch`. Picks the device's interface (below); anything else gets the generic Zigbee one |
| `measurements` | yes | What to record: `{field: unit}` in the app's names and units (below). Must not be empty |
| `read_interval_sec` | polled only | Poll period for `DHT11`-style pull sensors |
| `actions` | remotes | Button-press → command mapping (section 5) |

### `measurements`: what to record

Each device kind has an interface in `app/devices/` that knows the device's
own payloads and translates them. `measurements` says what you want from the
device, in the app's terms:

- **A listed field is recorded**, under the name and with the unit you give.
  A field that is not listed is never recorded, even if the device sends it.
- **A listed field the device does not report is computed**, if it can be:
  `DewPoint` (C) and `AbsoluteHumidity` (g/m3) from Temperature and Humidity,
  and Humidity from Temperature and AbsoluteHumidity. Nothing is computed that
  is not listed.
- **A listed field that is neither reported nor computable** is reported as a
  config error when the recorder or the web service starts (with the device's
  key). So is an empty `measurements`: list what you want.
- **Switches record `state_on`** (unit `onoff`), stored as 1.0 / 0.0, never the
  `"ON"`/`"OFF"` string. Automations test `state_on` (1 = on, 0 = off).

The unit also says what kind of value a field is: `bool`, `onoff`, `event`
(a remote's `action`), `string`; anything else is a number.

What each kind of device can deliver:

| `type` / `device_class` | Interface | Fields it reports |
|---|---|---|
| `BLE` | `app/devices/ble/nrf.py` | `Temperature`, `Humidity`, `Battery` (raw ADC) |
| `DHT11` | `app/devices/dht.py` | `Temperature`, `Humidity` (recalibrated) |
| `zigbee` / `plug` | `app/devices/zigbee/plug.py` | `state_on`, plus whatever the plug sends (`power`, `current`, `voltage`, `energy`, `linkquality`, ...) |
| `zigbee` / `contact` | `app/devices/zigbee/contact.py` | whatever the sensor sends (`contact`, `battery`, ...) |
| `zigbee` / `scene_switch` | `app/devices/zigbee/remote.py` | `action` (empty actions are dropped), `battery`, `linkquality` |
| `tapo` / `light` | `app/devices/tapo/bulb.py` | `state_on`, `brightness`, `color_mode`, `color_temp`, `hue`, `saturation`, `power` (derived), plus `reachable` (always) |

For Zigbee devices the field names are the ones Zigbee2MQTT shows (step 5 of
section 3), except `state`, which is `state_on`.

### A BLE climate node

```json
"nRF52_3": {
    "name": "Living Room",
    "role": "sensor",
    "type": "BLE",
    "id": 3,
    "read_interval_sec": 5,
    "measurements": {
        "Temperature": "C",
        "Humidity": "%RH",
        "DewPoint": "C",
        "AbsoluteHumidity": "g/m3",
        "Battery": "12BitADC"
    }
}
```

`id` is the node number the nRF52 broadcasts. `read_interval_sec` is how
often it sends; it decides when a value counts as stale.

### A DHT11 on the Pi's GPIO

```json
"dht11_hall": {
    "name": "Hall",
    "role": "sensor",
    "type": "DHT11",
    "id": "dht11_1",
    "read_interval_sec": 10,
    "measurements": {"Temperature": "C", "Humidity": "%RH", "DewPoint": "C"}
}
```

Wired to GPIO 4 (`board.D4`). Polled every `read_interval_sec`.

### Why `type` and `role` are separate

`type` says *how the Pi talks to the device*; `role` says *what the device is
for*. `recorder.py` dispatches on `type` (open a BLE scanner, or subscribe to
an MQTT topic), while the UI dispatches on `role` (plot it, or give it a
button). Folding these into one field — a `zigbee_plug` type — would force both
halves of the codebase to parse the string and would need a new type for every
future combination. Keeping them orthogonal means a Zigbee dimmer is
`type: zigbee, role: actuator` with no code change at all.

### A Smart sensor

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


### A smart plug

```json
"plug_desk": {
    "name": "Desk Lamp",
    "role": "actuator",
    "type": "zigbee",
    "device_class": "plug",
    "id": "0x00124b00297a1f3e",
    "measurements": {
        "state_on": "onoff",
        "power": "W",
        "current": "A",
        "voltage": "V",
        "energy": "kWh",
        "linkquality": "lqi"
    }
}
```

The plug sends `"state": "ON"`; the interface records it as `state_on` 1.0 /
0.0, so that "how many hours was this plug on last week" is an ordinary
InfluxDB query.

> **A quirk worth knowing about.** The plugs report whole numbers as integers
> (`"power": 0` when idle) and fractions as floats (`"power": 41.2` under load).
> InfluxDB fixes a field's type on the first write and then drops — with a 422 —
> every later point that disagrees, so an idle plug's first message would
> otherwise cost you every real reading after it. The plug's interface pins the
> metering fields to float; the list is `ACTUATOR_FLOAT_FIELDS` in
> `app/devices/zigbee/plug.py`. It applies to `device_class: plug` only. If a
> future device shows the same habit, its interface gets the same treatment.

Be aware this makes the plugs the chattiest devices on the system: they report
power changes continuously, so a plug under a varying load can write several
points a minute. If that becomes too much, drop `current`/`voltage` from
`measurements` (the recorder discards anything not listed, so nothing else
changes) or set a `debounce` on the device in Zigbee2MQTT's config.

Energy is recorded from day one — `power` on every report, `energy` as the
plug's own cumulative kWh counter. Nothing more is needed to start charting
consumption later.

### A remote

```json
"remote_1": {
    "name": "4-Button Remote",
    "role": "remote",
    "type": "zigbee",
    "device_class": "scene_switch",
    "id": "0x00124b00297a44c1",
    "measurements": {"action": "event", "battery": "%", "linkquality": "lqi"},
    "actions": { ... see section 5 ... }
}
```

### A Tapo smart bulb (L430C)

Tapo bulbs are on Wi-Fi, not Zigbee. homeview talks to them over the local
network with python-kasa, with your TP-Link (Tapo app) account.

1. **Set the bulb up in the Tapo app** as usual (it needs the app once to
   join your Wi-Fi).
2. **Fix its IP in the router** (DHCP reservation). The IP is the bulb's `id`.
3. **Install python-kasa** on the Pi: `pip install -r requirements-optional.txt`.
4. **Add the account** to `config/dashboard.json` (the template has
   placeholders):

   ```json
   "tapo": {"username": "you@example.com", "password": "..."}
   ```

5. **Find the bulb and its device id**: `python util/tapo_test.py 192.168.178.41`
   prints the model, `device_id`, state and capabilities.
6. **Add the entry** to `config/devices.json` and restart both services:

```json
"bath_back_right": {
    "name": "Bad hinten rechts",
    "role": "actuator",
    "type": "tapo",
    "device_class": "light",
    "id": "192.168.178.41",
    "device_id": "8023B3C3C253FE85A4978AD78598F7BF25BDB91C",
    "read_interval_sec": 10,
    "measurements": {
        "state_on": "onoff",
        "brightness": "%",
        "color_mode": "category",
        "color_temp": "K",
        "hue": "deg",
        "saturation": "%",
        "power": "W"
    },
    "light": {"brightness": true, "color_temp": [2500, 6500], "color": true},
    "device_settings": {
        "auto_update": false,
        "power_on": "last_state",
        "circadian": false,
        "dynamic_effects": false
    }
}
```

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | The bulb's IP |
| `device_id` | no | Checked on every connect: if the IP now belongs to another bulb, that is reported instead of switching the wrong lamp |
| `read_interval_sec` | no | Poll period, default 10 s |
| `light` | no | What may be controlled. `brightness: false` = on/off only; `color_temp: [min, max]` limits the white range (e.g. `[2700, 4000]`); `color: false` = no colour. Missing keys follow what the bulb can do |
| `device_settings` | no | Written to the bulb on every connect when it differs. `auto_update: false` is the default for every bulb. `circadian` and `dynamic_effects` are shown, not enforced (the L430C ignores the write): switch them off in the Tapo app |

**What is recorded.** The bulb is polled every `read_interval_sec`, and read
back right after every command. A record is written only when something
changed (and once at startup), so a bulb switched 15 times a day writes about
15 points; plots draw these fields as steps. `color_mode` is `white` or
`color`: in white mode `color_temp` is recorded, in colour mode `hue` and
`saturation` (the other mode's fields are left out, and the plot breaks the
line). `reachable` (1/0) is always recorded without being listed, and can be
plotted and used in automations like any other field.

**Switched off at the wall** is normal: the bulb is unreachable, and for the
app that is an off bulb (`state_on` 0, `power` 0, `reachable` 0), written once.
After a power cut the bulb answers again about 3 s after the light comes on.
**Reachable but not usable** (wrong account, unsupported firmware, an IP that
now belongs to another bulb) is logged as an error and shown on the bulb in
the Actuators tab with a hint.

**Power** has no meter: it is computed from the state by a per-model table
(`app/devices/tapo/power.py`, measured with `util/bulb_power_calibration.py`).
For the L430C: 0 W unreachable, 0.47 W off, and when on
`0.615 W + slope × brightness %`, the slope depending on the colour
temperature (0.027–0.035 W/%, highest at 3500 K) or, in colour mode, the
saturation (0.026 W/% at 0 % down to 0.020 W/% at 100 %). At 100 % that is
3.3–4.1 W in white, 2.6–3.2 W in colour. A model without a table records no
power.

**Cloud and firmware.** Block the bulbs' internet access in the router once
they work: they keep reaching TP-Link's cloud otherwise, and this cannot be
switched off on the bulb. Firmware is updated deliberately: the Actuators tab
has a "Check firmware" button per bulb, which needs the bulb's internet access
(greyed out with "no internet access" while it is blocked). During an update
the bulb restarts and shows "updating" instead of "unreachable".

---

## 5. Mapping remote buttons to plugs

The ZS-SR4 emits twelve distinct actions — four buttons × three gestures:

```
1_single  1_double  1_hold
2_single  2_double  2_hold
3_single  3_double  3_hold
4_single  4_double  4_hold
```

(`hold` is the long press. Confirm the exact strings with `util/zigbee_test.py`
— some firmware variants use different gesture names.)

Each action maps to a **list of command specs**. Each spec names one or more
targets and one command, so a single button press can drive any number of
actuators:

```json
"actions": {
    "1_single": [{"target": "plug_desk", "command": "toggle"}],
    "1_double": [{"target": "plug_desk", "command": "on"}],
    "1_hold":   [{"target": "plug_desk", "command": "off"}],

    "4_hold": [
        {"targets": ["plug_1", "plug_2", "plug_3", "plug_4"], "command": "off"}
    ],

    "3_double": [
        {"target": "plug_tv", "command": "on"},
        {"target": "plug_lamp", "command": "off"}
    ]
}
```

**Spec fields**

| Field | Meaning |
|---|---|
| `target` | One device key from `devices.json` |
| `targets` | A list of device keys — same command to all of them |
| `command` | `on`, `off`, or `toggle` |
| `set` | A generic command, used instead of `command`: `{"state_on": 1}`, or for a bulb `{"state_on": 1, "brightness": 40, "color_temp": 2700}` |
| `payload` | Raw Zigbee2MQTT payload, used instead of `command`, sent as it is |
| `group` | A group of `config/modes.json` (section 5b), with `mode` or `command` |
| `mode` | With `group`: switch the group to this mode |
| `command` (with `group`) | `next` / `previous` (cycle through the group's modes) or `off` (all its devices off) |

`command` and `set` go through the target's interface, which checks them
against what the device can do (a sensor cannot be switched) and translates
them into the device's own format.

`payload` is the escape hatch for anything the three friendly commands don't
cover, e.g. changing the plug's behaviour after a power cut:

```json
{"target": "plug_desk", "payload": {"power_on_behavior": "previous"}}
```

An unmapped action is harmless — it is logged and ignored, so you can leave
gestures free.

Bulbs are targets like plugs: `toggle` switches a Tapo bulb on or off and
keeps its brightness and colour. A button can also switch a group of lamps
between its modes (section 5b):

```json
"3_single": [{"target": "bulb_1", "command": "toggle"}],
"4_single": [{"group": "corner", "command": "next"}],
"4_double": [{"group": "corner", "command": "previous"}],
"4_hold":   [{"group": "corner", "mode": "off"}]
```

`next` continues from the mode the lamps show right now, whoever set it (the
app, the floorplan, the wall switch), and starts at the first mode when they
show none of them. The remote's card in the Actuators tab lists what each
button does.

### Example default mapping

The example mapping below gives each button its own plug, plus an
all-plugs scene on button 4:

- buttons 1–3: `single` = toggle, `double` = force on, `hold` = force off
- button 4: `single` = toggle plug 4, `double` = **all plugs on**,
  `hold` = **all plugs off**

Change it to whatever suits the room; only `devices.json` and a recorder
restart are involved.

```json
"remote_1": {
        "name": "4-Button Remote",
        "role": "remote",
        "type": "zigbee",
        "device_class": "scene_switch",
        "id": "REPLACE_WITH_IEEE_ADDRESS",
        "enabled": false,
        "measurements": {
            "action": "event",
            "battery": "%",
            "linkquality": "lqi"
        },
        "actions": {
            "1_single": [{"target": "plug_1", "command": "toggle"}],
            "1_double": [{"target": "plug_1", "command": "on"}],
            "1_hold":   [{"target": "plug_1", "command": "off"}],

            "2_single": [{"target": "plug_2", "command": "toggle"}],
            "2_double": [{"target": "plug_2", "command": "on"}],
            "2_hold":   [{"target": "plug_2", "command": "off"}],

            "3_single": [{"target": "plug_3", "command": "toggle"}],
            "3_double": [{"target": "plug_3", "command": "on"}],
            "3_hold":   [{"target": "plug_3", "command": "off"}],

            "4_single": [{"target": "plug_4", "command": "toggle"}],
            "4_double": [{"targets": ["plug_1", "plug_2", "plug_3", "plug_4"], "command": "on"}],
            "4_hold":   [{"targets": ["plug_1", "plug_2", "plug_3", "plug_4"], "command": "off"}]
        }
    }
```

## 5b. Groups and modes (`config/modes.json`)

A **group** is a set of devices (usually the bulbs of one lamp or room) and
the **modes** they can be in: "Bright", "Evening", "Night", "Off". Every mode
sets every device of its group, and a device belongs to at most one group.

The easy way: in the Actuators tab, **Modes → + New group**, tick the
devices, then set the lamps the way you want them (the **Light** button on a
bulb's card) and **Save as new mode**. **Update** stores the current state
into an existing mode again. Everything is written to `config/modes.json`,
which you can also edit by hand; both processes pick up a change within
seconds, without a restart. `config/modes_template.json` is an example.

```json
{
    "version": 1,
    "groups": [
        {
            "id": "corner",
            "name": "Corner light",
            "devices": ["bulb_1", "bulb_2"],
            "modes": [
                {"id": "bright", "name": "Bright", "settings": {
                    "bulb_1": {"state_on": 1, "brightness": 100, "color_temp": 4000},
                    "bulb_2": {"state_on": 1, "brightness": 100, "color_temp": 4000}}},
                {"id": "evening", "name": "Evening", "settings": {
                    "bulb_1": {"state_on": 1, "brightness": 30, "hue": 30, "saturation": 80},
                    "bulb_2": {"state_on": 1, "brightness": 20, "color_temp": 2500}}},
                {"id": "off", "name": "Off", "settings": {
                    "bulb_1": {"state_on": 0}, "bulb_2": {"state_on": 0}}}
            ]
        }
    ]
}
```

| Key | Meaning |
|---|---|
| `id` | group and mode ids: lowercase letters, digits, `_`. Remotes, automations and the floorplan refer to them, so renaming is done in `name` |
| `devices` | actuators from `devices.json` (bulbs, plugs) |
| `settings` | one entry per device of the group: `{"state_on": 0}` for off; on with `brightness` (1–100 %) and either `color_temp` (K, white) or `hue` (0–360°) + `saturation` (0–100 %), as far as the device can do it (its `light` block) |

**Which mode a group is in** is worked out from what the devices show, not
stored: the first mode whose settings they all show (brightness within 1 %,
colour temperature within 50 K, hue and saturation within 2). Dim one bulb by
hand and the group shows **custom**. A bulb switched off at the wall counts
as off.

**A device that cannot be reached misses the change.** A bulb that is off at
the wall when a mode is applied comes back, when switched on, with the state
it had before (`power_on: last_state`). Apply the mode again once it is on.

Modes are switched from the Actuators tab, from the floorplan (a `modes`
element, `manual/FLOORPLAN.md`), from a remote (section 5) and from
automations (`manual/AUTOMATIONS.md`, "Actions").

### Where automations will live

Button mappings stay in `devices.json` and are edited by hand — they are part
of what a device *is*. Time-based and sensor-triggered automations are a
different animal: they will get their own `config/automations.json`, written
and reloaded by the webservice so they can be edited from the app. Nothing in
the current rule engine blocks that; it already works on a generic
trigger → command-spec structure.

REPLACE THIS COMMENT WITH A SECTION DESCRIBING `config/automations.json` ONCE THIS FUNCTIONALITY IS IMPLEMENTED IN THE WEBAPP

---

## 6. Using the plugs

### In the app

The **Actuators** tab lists every `role: actuator` device as a switch-style
button:

- **green "ON"** — powered; click to switch off
- **grey "OFF"** — not powered; click to switch on
- **dimmed "OFFLINE"** — unreachable; the button is disabled
- **"—"** — online but no state received yet (usually the first second or two
  after a restart)

Under each name: live power draw, voltage, cumulative energy, link quality, and
how long ago the last message arrived. The tab refreshes every 2 seconds from
an in-memory cache, so it costs nothing.

A click waits up to one second for Zigbee2MQTT to confirm before re-rendering,
so the button snaps to its real new state rather than an optimistic guess.

The **Remotes** panel below shows the last action seen from each remote — the
quickest way to check that a new mapping actually fires.

### From the command line

```bash
# switch on
mosquitto_pub -t 'zigbee2mqtt/0x00124b00297a1f3e/set' -m '{"state":"ON"}'
# ask for current state
mosquitto_pub -t 'zigbee2mqtt/0x00124b00297a1f3e/get' -m '{"state":""}'
```

### Over HTTP

`GET /api/actuators` returns live state for every controllable device, for
scripts or a future standalone widget.

---

## 7. Notes on the hardware

**The plugs are routers.** Unlike the battery sensors, a mains-powered Zigbee
plug is a full router: it stays awake, relays traffic, and extends the mesh.
Four of them spread around the flat will measurably improve range and
reliability for the battery-powered contact sensors — so place them for
coverage, not just convenience. A device only picks its parent at join time,
though, so pair the plugs *first*, then re-pair a distant contact sensor if you
want it to route through one.

**The remote cannot drive the plugs by itself.** Tuya scene remotes report to
the coordinator and do not support direct binding to other devices, so there is
no configuration in which the remote works with the Pi switched off. The upside
is that every press passes through homeview, which is exactly what makes the
app's view of the world complete.

**Latency.** Press → recorder → MQTT → plug is a few tens of milliseconds on a
healthy mesh. If it feels sluggish, look at `linkquality` first.

---

## 8. Troubleshooting

**Device won't pair**
Fresh batteries (especially for the remote). Move it next to the Pi. Confirm
the join window is actually open in the Z2M log. Factory-reset the device and
retry.

**Paired, but nothing in the app**
Check `id` in `devices.json` against the Z2M friendly name — they must match
exactly. Then `python util/zigbee_test.py` to confirm messages are flowing, and
`journalctl -u sensor-recorder -f` to see whether the recorder subscribed.

**Plug shows OFFLINE but works**
Availability is probably not enabled in `configuration.yaml` (section 2), so
the tab is falling back to the 15-minute silence heuristic. A plug that is on
but idle reports rarely.

**Remote presses do nothing**
`journalctl -u sensor-recorder -f` and press a button. You should see
`Remote 'remote_1': action '1_single'`. If the action appears but nothing
happens, the action string doesn't match a key in `actions` — copy the exact
string from the log. If nothing appears at all, the recorder isn't subscribed:
check `id` and that `enabled` is not `false`.

**A plug's numbers stop updating, and the recorder log shows InfluxDB errors**
Almost certainly a field type conflict — the bucket holds one type and the plug
is now sending the other. `write_to_influx` catches the error so the service
keeps running, which means the only symptom is an error line and a field that
stopped moving. Check which fields the bucket actually has:

```bash
influx query 'import "influxdata/influxdb/schema"
  schema.fieldKeys(bucket: "sensor_data_plug_1")'
```

The fix is to add the offending field to `ACTUATOR_FLOAT_FIELDS`
(`app/devices/zigbee/plug.py`) and then drop
and recreate that plug's bucket, since an existing field's type cannot be
changed in place.

**Duplicate or double-firing presses**
The recorder debounces an identical repeat within 0.5 s and ignores actions in
the first 3 s after startup (which would otherwise replay a retained message).
If you enabled `retain` for the remote in Z2M, turn it off.

**Finding an IEEE address again**

Paired devices live under the `devices:` key of `configuration.yaml`, unless
that key points at a separate file (`devices: devices.yaml`), in which case
look there instead:

```bash
grep -A2 'devices:' /opt/zigbee2mqtt/data/configuration.yaml
```

Or ask the bridge, which always works regardless of layout:

```bash
mosquitto_sub -t "zigbee2mqtt/bridge/devices" -C 1 | python3 -m json.tool
```
