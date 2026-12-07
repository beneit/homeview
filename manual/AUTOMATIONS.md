# Automations

Rules that switch actuators by themselves: at a time of day, at an interval, or
when a sensor changes. Configured in `config/automations.json`, executed by
`recorder.py`.

The Actuators tab in the webservice will edit this file; until that UI exists,
edit it by hand. Either way the recorder picks up changes within about five
seconds — there is no restart.

---

## 1. How the pieces fit together

```
   webservice.py                             recorder.py
   ───────────                               ──────────
   edits  config/automations.json  ───────►  watches it (mtime), reloads
                                             evaluates triggers + conditions
                                             publishes zigbee2mqtt/<id>/set
   reads  logs/automations_status.json ◄───  writes fires, skips, heartbeat
```

**The recorder executes.** It already holds the Zigbee state cache and sees
every BLE reading, so checking a rule costs a few dict lookups and no InfluxDB
query. It is also the process that is always running — which is what you want
from the thing that switches your lights.

**The webservice only edits.** It needs no connection to the engine: its own
Zigbee client can read device state for a live preview and send a "Run now"
command directly.

**Consequence worth remembering: automations only run while `recorder.py` is
running** — the same caveat that already applies to the Zigbee remote. The
heartbeat in the status file exists so the UI can say so out loud, because
otherwise a dead recorder is indistinguishable from "nothing happened to
trigger anything".

---

## 2. Triggers are moments, conditions are states

That distinction is the whole model.

A **trigger** is a moment: the clock passing 11:00, a window opening, a
temperature crossing 24 °C. It happens once, at an instant.

A **condition** is a state that is either true or false whenever you ask: the
TV is on, it is after 15:00, it is a weekday.

An automation runs when its trigger fires *and* its conditions hold. So
"turn the corner light on at 11:00 if the TV is on" has a time trigger and a
device condition — not two triggers.

Every automation has exactly one trigger. Conditions are a list, currently of
length zero or one; the format already allows more.

---

## 3. File format

```json
{
  "version": 1,
  "automations": [
    {
      "id": "auto_7fc3a1",
      "name": "Corner light when the TV is on",
      "enabled": true,
      "notes": "",
      "min_interval_sec": 0,
      "trigger":    { "kind": "time_of_day", "at": "11:00", "days": ["mon", "sat"] },
      "conditions": [ { "kind": "device", "device": "plug_1",
                        "field": "state_on", "op": "==", "value": 1 } ],
      "actions":    [ { "target": "plug_2", "command": "on" } ]
    }
  ]
}
```

| field | meaning |
|---|---|
| `id` | short unique identifier; the webservice assigns one, you may invent one |
| `name` | shown in the UI and in every log line |
| `enabled` | the on/off switch. A disabled automation is never evaluated |
| `notes` | free text, ignored by the engine |
| `min_interval_sec` | cooldown: refuse to fire again this soon after firing. `0` = off |

A rule that fails validation is dropped with an explanation in the log; the
rest of the file still loads. A file that fails to parse at all leaves whatever
was already armed untouched — a typo costs you a log line, not your
installation.

### Triggers

**`time_of_day`** — when the local clock passes `at` on one of `days`.

```json
{ "kind": "time_of_day", "at": "23:30", "days": ["mon","tue","wed","thu","fri"] }
```

Omit `days` for every day. A window missed by more than five minutes (the
recorder was not running) is reported as a skip rather than fired late: the
point of "at 11:00" is 11:00.

**`interval`** — every `every_sec` seconds, between 10 and 86400.

```json
{ "kind": "interval", "every_sec": 900, "days": ["sat","sun"] }
```

Counting starts when the automation is loaded, so adding one does not fire it
immediately and a restart does not fire everything at once. After a long pause
the next due time is one interval from now, not a backlog to work through.

**`state_change`** — when a discrete value changes *into* `to`.

```json
{ "kind": "state_change", "device": "aqara_door_1", "field": "contact", "to": false }
```

Add `"from": true` to require a specific previous value. For a contact sensor
`true` means closed, so the example above fires when the window opens. Numeric
fields are rejected here — use a threshold.

**`threshold`** — when a number crosses `value`.

```json
{ "kind": "threshold", "device": "nRF52_3", "field": "Temperature",
  "direction": "above", "value": 24, "hysteresis": 0.5 }
```

`direction` is `above` or `below`. `hysteresis` is the deadband: with `0.5`,
after firing at 24 the value must drop below 23.5 before another crossing
counts. Without it, a temperature hovering at 24.0 would fire on every tick.

### Conditions

**`device`** — compare a device field against a value.

```json
{ "kind": "device", "device": "nRF52_4", "field": "Temperature", "op": "<", "value": 5 }
```

`op` is one of `==`, `!=`, `>`, `<`, `>=`, `<=`. The ordered operators need a
numeric field; switch and contact fields take `==` and `!=` only. Add
`"max_age_sec": 120` to override the staleness rule below for this condition.

**`time_range`** — local clock between two times. Ranges may span midnight.

```json
{ "kind": "time_range", "after": "22:00", "before": "06:00" }
```

**`weekday`** — today is one of these days.

```json
{ "kind": "weekday", "days": ["sat","sun"] }
```

### Actions

Exactly the command-spec format that remote buttons use in `devices.json`, so
one automation can drive several actuators:

```json
"actions": [
  { "target": "plug_1", "command": "off" },
  { "targets": ["plug_2","plug_3"], "command": "on" },
  { "target": "plug_2", "payload": { "state": "ON", "power_on_behavior": "on" } }
]
```

`command` is `on`, `off` or `toggle`; it goes through the target's device
interface (`app/devices/`), which refuses what the device cannot do. Use
`payload` for anything else Zigbee2MQTT accepts; it is sent as it is.

A group of `config/modes.json` (`manual/DEVICE_SETUP.md`, section 5b) is
switched between its modes the same way:

```json
"actions": [
  { "group": "corner", "mode": "evening" },
  { "group": "bathroom", "command": "off" }
]
```

`mode` switches the group to that mode; `command` is `next`, `previous` or
`off` (every device of the group off). In the editor: **+ Add mode action**.
Saving refuses a group or mode that does not exist; one deleted later is
logged when the automation runs.

### Letter case does not matter

Commands are normalised to lowercase when the file is validated, and string
comparisons ignore case. A switch value may be written `1`/`0`, `true`/`false`
or `"ON"`/`"OFF"` in any case; it is stored as `1` or `0`. A `state` inside a
raw `payload` is uppercased, since that is the one key Zigbee2MQTT wants in a
fixed spelling. Field names match case-insensitively as well, so
`temperature` and `Temperature` both work.

### Field names

Exactly the fields a device lists under `measurements` in `devices.json`,
including derived ones such as `DewPoint` when they are listed there. Field
names match case-insensitively, so `temperature` and `Temperature` both work.

**Switches are `state_on`.** A plug's on/off state is the field `state_on`,
`1` for on and `0` for off (stored as 1.0/0.0, which is also what makes "how
many hours was this plug on today" an ordinary query). The editor offers it as
ON/OFF. There is no `state` field any more; an automation that still tests
`state` is rejected with "does not report 'state'" until it is changed
(`util/migrate_devices_config.py` does that).

### Which boolean means "open"?

A contact sensor reports a boolean, and which one means an open window depends
on the device and on where its magnet was mounted. Zigbee2MQTT's convention is
`contact: true` when the magnet is near, i.e. a *shut* window — but that is
only a convention, and getting it backwards means your automation fires at
exactly the wrong moment.

**Start by assuming the convention is right.** It usually is, and a
`contact`-class device follows it with nothing configured at all — most
installations never need an override.

Only a sensor that is genuinely mounted the other way round needs this, and
only after you have checked, not because the labels looked odd:

```json
"some_backwards_sensor": {
  "device_class": "contact",
  "value_labels": { "contact": { "true": "open", "false": "closed" } },
  ...
}
```

The override changes the labels everywhere at once: the editor's dropdown, the
summaries on the cards, the Sensors tab, the floorplan, and the engine's log
lines. So does getting it wrong — which is the good news, because a window
drawn backwards on the dashboard is how you find out.

**To check which way round a sensor is**, open the editor, pick that sensor's
`contact` field, and read the line underneath while you open the window:

```
currently open (contact = true, 2s ago)
```

If that says `open` while the window is shut, the labels are backwards. Fix
them here rather than anywhere downstream — every view reads this one place.

The raw value is shown next to the label precisely so this is a five-second
check rather than an inference from a trigger that fired at the wrong time.
Note that the labels are presentation only — the file always stores `true` or
`false`, so flipping them does not change what an existing automation does, it
changes how it is described. An automation that was fixed up under the wrong
labels needs its value re-picked once.

Because of this, `"open"` and `"closed"` are **not** accepted as boolean values
in the file itself; only `true` and `false` are. Writing `"value": "open"` is
rejected with an error rather than guessed at.

---

## 4. Stale and unknown values

A condition over a value the engine cannot trust is **false**, and the reason is
recorded. There is no single correct timeout, because the devices report
differently:

| kind of field | example | when it stops being trusted |
|---|---|---|
| polled numeric | `Temperature` on a BLE sensor | after `max(60, 10 × read_interval_sec)` — ten missed cycles means dead, not steady |
| latched discrete | `contact`, `state` | never by age. A window shut six hours ago is still shut; the Zigbee availability topic reports unreachable instead |
| periodic telemetry | `power`, `current` on a plug | after 30 minutes |
| slow-moving | `battery`, `linkquality`, `energy` | never by age |

Override per device with `"max_age_sec": 300` (or `null` for never) in
`devices.json`, or per condition with the same key.

Why fail-safe rather than "use the last value anyway": a sensor whose battery
died would otherwise freeze a condition at whatever it last said, and the
automation would keep running on a reading from last Tuesday. The skip reason
in the status file is what tells you the battery died.

---

## 5. In the webservice

The Actuators tab shows the automations below the actuator cards and the
remotes panel:

```
⚙ Automations                                    [ + New automation ]
┌──────────────────────────────────────────────────────────────────┐
│ TV light at 11:00                                ▶ Run now   ON  │
│ At 20:58 · if TV state is ON → Living Room LEDs ON               │
│ last fired 20:58 · 3 times · 20:58 reached                       │
└──────────────────────────────────────────────────────────────────┘
```

**The ON/OFF pill** is the same control as an actuator's, and does the same
kind of thing: it arms or disarms the automation. Clicking it writes
`enabled` to the file, which the engine picks up within a few seconds — so
the pill *is* the deploy button.

**▶ Run now** fires the actions immediately, ignoring the trigger *and* the
condition. It is there for checking that the actions do what you meant while
you are setting them up. It does not involve the engine at all (an action is
just a Zigbee command, and the webservice has its own connection), and it
does not disturb the engine's schedule.

**The arrows** on the left of each card move it up or down. The order in the
file is the display order — there is no separate sort key — and order has no
effect on behaviour: the engine evaluates every automation on every tick
regardless. The arrows are disabled at the ends of the list.

**The third line** is what the engine reported. A skip more recent than the
last fire replaces it, in amber, with the reason:

```
⚠ skipped 2m ago — Living Room Temperature stale, last seen 14m ago
```

**A banner above the list** appears when the engine is not reporting:

```
⚠ The automation engine stopped reporting 10m ago — is recorder.py running?
  Automations are not being evaluated.
```

That banner is the reason the status file exists. With the engine in a
separate process, a dead recorder looks exactly like "nothing happened to
trigger anything", so without it an automation that silently never runs is
indistinguishable from one that is working.

A second banner, in red, appears if the engine or the page rejected part of
`automations.json`, quoting the problem and saying which of the two
complained.

`GET /api/automations` returns the same information as JSON, including
`engine_alive`, for checking from outside the browser.

### The editor

`+ New automation`, or `✎ Edit` on a card, opens a form above the list:

```
Name    [ TV light in the morning              ]  (x) switched on
Notes   [ optional, ignored by the engine      ]

Trigger — the moment something happens
When    [ Living Room · Temperature        v ]
        [ rises above v ]  [ 24 ]  °C   deadband +/-  [ 0.5 ]
        currently 21.4 °C (3s ago) — below the threshold

Condition — must hold at that moment, or nothing runs
Only run if  [ TV · state                 v ]  [ is v ]  [ ON v ]
        currently OFF (2s ago) — condition does not hold right now

Actions — grouped, so one automation can switch several things at once
then    [ Living Room LEDs              ]  [ turn ON  v ]  X
and     [ TV                            ]  [ turn OFF v ]  X
+ Add action

[ Save ]  [ Cancel ]                                        [ Delete ]
```

**Both selectors are one searchable dropdown**, not a device dropdown followed
by a field dropdown. Typing "kitchen hum" finds *Kitchen · Humidity* among the
60-odd device fields. The two time-based conditions sit in the same list, below
the devices.

**You never choose a trigger "kind".** Pick what to watch and the rest
follows: a number gets a threshold with a deadband, anything else gets a state
change (`becomes open`, `becomes ON`). `state_change` and `threshold` are the
file's words, not the form's.

**The line under each row is live**, and comes from the same evaluator the
engine uses — so if the preview says the condition holds, the engine agrees. It
also warns when a threshold is already exceeded (it will fire on the next
crossing, not immediately) and when a value is too stale to use.

**An action row can address several devices at once**; several rows can do
different things in one automation. An empty row is ignored, a half-filled one
is reported rather than silently dropped.

**Save validates with exactly the same code the engine uses**, so the editor
cannot write a file the engine would reject. Problems are listed under the
form and nothing is written until they are fixed. **Delete** asks for a second
click rather than opening a dialog.

A newly created automation starts switched off, so nothing half-configured can
fire while you are still thinking about it. Hand-edited fields the form does
not show (`min_interval_sec`) are preserved when you save from the UI.

---

## 6. Testing a new automation

Set `"at"` to a minute or two in the future, set `"enabled": true`, save, and
watch:

```
journalctl -u sensor-recorder.service -f
```

A successful run logs the trigger, the actions and how many commands went out:

```
Automation 'Corner light when the TV is on' fired: 11:00 reached
    → Living Room Corner Light ON (1 command(s))
```

A suppressed run always says why:

```
Automation 'Corner light when the TV is on': 11:00 reached, but skipped —
    TV state is OFF (3s ago) — TV state is ON does not hold
```

The logic itself can be exercised with no hardware, no broker and no database:

```
python3 util/automations_test.py
```

That harness fakes the clock, the device values and the Zigbee client, and
covers the cases that are easy to get wrong and hard to notice in a house:
restart priming, missed time windows, threshold chatter, stale-value
fail-safes, and hot reload of a broken file.
