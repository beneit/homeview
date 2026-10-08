# Floorplan

The primary dashboard view: a drawing of the apartment with live readings and
controls laid over it. Configured in `config/floorplan.json`, drawn by
`assets/floorplan.html`, served by `/api/floorplan` in `webservice.py`.

Edits to `config/floorplan.json` take effect within one poll. No restart, no
browser refresh.

---

## 1. How the pieces fit together

```
   assets/floorplan.svg        the drawing. No IDs. Owned by the drawing tool.
           │                   Edited by *drawing*, never by typing.
           ▼
   config/floorplan.json       what sits on top of it, and what each thing is
           │                   bound to. Edited by *typing*, never by drawing.
           ▼
   /api/floorplan              both of the above, plus the current value of
           │                   every bound field and how old it is
           ▼
   assets/floorplan.html       draws it. Knows nothing about your apartment.
```

Three files, three jobs, and the split is the point:

**Moving a wall is a drawing job.** Re-export the SVG over the old one and the
overlay still lands where it did, because nothing in the config refers to
anything *inside* the drawing — no IDs, no layer names, no `#room-kitchen`
selectors. The only thing the two share is a coordinate frame.

**Adding a sensor is a typing job.** One object in `elements`. The drawing is
not touched, because the drawing does not know that sensors exist.

**The renderer is dumb.** Every colour, every symbol, every threshold comes
from the config or the stylesheet. There is nothing about *this* apartment in
`floorplan.html`, which is why a second apartment would need a new SVG and a
new JSON and no new code.

---

## 2. Coordinates: 1 unit = 1 cm

`viewbox` in the config declares the drawing frame, in centimetres:

```json
"viewbox": [0, 0, 931, 671]
```

That is a 9.31 m × 6.71 m bounding box, origin at its top-left, x to the
right and y **downwards** (SVG convention — y grows as you go south).

Every coordinate in the config is in those centimetres, so they are real
measurements. A window 1.10 m wide is `"length": 110`. A 16 cm wall is
`"wall": 16`. Most elements can be placed by arithmetic off a wall you have
measured, rather than by nudging numbers until they look right.

This frame is authoritative. The drawing is fitted *into* it (next section),
not the other way round, so element coordinates never depend on what units
your drawing tool happened to export.

---

## 3. The drawing, and fitting it into the frame

### What to produce

Draw the apartment in whatever online floorplan tool you like and export
**SVG**. Save it as `assets/floorplan.svg`.

Two requirements:

- **It must be vector.** Open the file and look for `<image`. If you find one
  with a `data:image/png;base64,...` payload, the tool exported a bitmap
  wrapped in an SVG and the whole approach is defeated — it will blur when the
  panel is wide and the overlay will not line up with anything. Export again,
  or use a different tool.
- **Walls must be continuous.** Do not leave gaps where windows and doors go.
  The renderer cuts its own openings, from the same numbers that draw the
  window or the door, so the two cannot drift apart. A gap left in the drawing
  would be a second place that has to be edited whenever a window moves.

Furniture, floor colours and labels in the drawing are all fine and are left
exactly as exported. Nothing recolours the drawing.

**Give every room a floor, corridors included.** What shows through an opening
is the floor (section 4), so a doorway into a hallway the drawing left blank
has nothing to show but the page behind it, and the cut reads as a hole rather
than as a threshold. One filled rectangle in the drawing tool fixes it.

### Fitting it

The export will not be in centimetres. It will be in pixels, millimetres, or
the tool's own arbitrary frame, and it will carry its own `viewBox`. Rather
than fighting that, the config says how to place it:

```json
"backdrop": { "src": "floorplan.svg", "scale": 100, "offset": [-267, 43] }
```

The renderer wraps the whole imported drawing in
`<g transform="translate(offset) scale(scale)">`, so a point `p` in the
export's own units lands at `scale × p + offset` centimetres.

**Finding the two numbers takes one measurement and two subtractions.**

1. Find something in the export whose real size you know — the longest wall is
   easiest. Open the SVG in a text editor and read its coordinates.

   In the drawing shipped with this project, the living-room south wall is
   `<line x1="6.1" y1="3.6" x2="11.65" y2="3.6">`, so it is `11.65 - 6.1 =
   5.55` units long. That room is 5.55 m = 555 cm across.

2. **`scale`** is centimetres per export unit:

   ```
   scale = 555 cm / 5.55 units = 100
   ```

   A tool exporting metres gives 100, millimetres gives 0.1, and pixels at
   96 dpi gives 2.54/96 × … — which is why it is worth measuring rather than
   assuming.

3. **`offset`** moves the top-left of the drawing to the origin. Read the
   outermost wall coordinates out of the export, add the margin you want
   around the building, and solve `scale × p + offset = 0` for the point you
   want at the top-left corner. Here the outer walls run from 2.92 to 11.73
   and from −0.18 to 6.03, and a 25 cm margin gives:

   ```
   want export x =  2.67 at cm 0  ->  offset_x = -100 ×  2.67 = -267
   want export y = -0.43 at cm 0  ->  offset_y = -100 × -0.43 =   43
   ```

4. **`viewbox`** is then whatever the far corner comes to:

   ```
   export x 11.98 -> 100 × 11.98 - 267 = 931
   export y  6.28 -> 100 ×  6.28 +  43 = 671
   ```

   Leave a real margin. An opening on an outer wall paints a little past the
   wall face, and a label outside the building needs somewhere to sit.

**Check it.** Put a temporary `label` element at a known wall corner and see
whether it sits on the corner. If the whole overlay is uniformly displaced,
`offset` is wrong. If it drifts further off the further you get from the
origin, `scale` is wrong.

Getting `scale` right matters beyond placement: it is what makes
`"wall": 16` actually 16 cm on screen, and what makes the drawn openings the
same thickness as the walls they cut through.

**Re-exporting the drawing.** Overwrite `assets/floorplan.svg` and reload.
`/api/floorplan` appends a `?v=<mtime>` cache-buster to `backdrop.src`, so you
do not need a hard refresh. If the new export has a different `viewBox`,
re-do step 3 — two numbers, and every element stays where it was.

---

## 4. File format

```json
{
  "version": 1,
  "viewbox": [0, 0, 931, 671],
  "backdrop": { "src": "floorplan.svg", "scale": 100, "offset": [-267, 43] },
  "defaults": {
    "wall": 16,
    "opening_fill": "#eee9df",
    "stale_after_sec": 300
  },
  "elements": [
    { "kind": "climate", "at": [470, 243], "bind": { ... } }
  ]
}
```

| key | meaning |
|---|---|
| `version` | document version; this build understands `1` |
| `viewbox` | `[min_x, min_y, width, height]` in cm. Usually `[0, 0, w, h]` |
| `backdrop` | the drawing and how it is fitted (section 3) |
| `defaults` | fallbacks for per-element keys of the same name |
| `elements` | everything drawn on top, in paint order — later elements are on top |

### Defaults

| key | default | meaning |
|---|---|---|
| `wall` | `16` | wall thickness in cm, used by every opening that does not state its own |
| `opening_fill` | `#eee9df` | what shows through a cut-open wall — see below |
| `stale_after_sec` | `300` | how old a climate reading may be before it is shown as stale; `0` for no extra bound |

**`opening_fill` is not the page background.** What you see through a window
or a door is the *floor*, whose colour lives in the drawing and may differ per
room. Nothing recolours the drawing, so this value has to be told to the
renderer. Open `floorplan.svg`, find the `fill` of the room rectangle, and
paste it here. If two rooms differ enough to notice, set `opening_fill` on the
individual elements that need it.

`stale_after_sec` only ever bounds a reading *further*. A device whose own
`max_age_sec` in `devices.json` is shorter still goes stale at that point —
the device's own rule knows how often it reports and this one does not — and a
Zigbee device the broker says is unreachable is never fresh regardless.

Everything else about how the overlay looks is CSS, at the top of
`assets/floorplan.html`, where it can be retuned without touching any drawing
code. One value there is worth knowing about: `--wall` must match the wall
colour in `floorplan.svg`, because the jamb caps close a wall the renderer has
cut through and so belong to the architecture rather than to the overlay.

---

## 5. Elements

Every element has a `kind` and an `at: [x, y]` in cm. An `id` is optional —
one is derived from the kind and position if you leave it out — and is only
useful for talking about an element in a log line.

### `climate` — a temperature/humidity badge

```json
{
  "kind": "climate",
  "at": [470, 243],
  "label": "Living Room",
  "bind": {
    "temperature": { "node": "nRF52_3", "field": "Temperature" },
    "humidity":    { "node": "nRF52_3", "field": "Humidity" }
  }
}
```

`at` is the centre of the badge. `label` is optional; without it the bound
device's `name` from `devices.json` is used.

**The two slots are independent, and either may be omitted.** Usually both
come from the same BLE sensor, but nothing requires it: a contact sensor's
`device_temperature` can fill the temperature slot, the outdoor node can fill
one and an indoor node the other, and a temperature-only badge is valid. That
freedom is the reason this binds to *variables* rather than to a device.

Units come from `devices.json` — the config never repeats them.

### `window` and `door` — openings in a wall

```json
{
  "kind": "window",
  "at": [143, 33],
  "angle": 0,
  "length": 110,
  "bind": { "node": "aqara_door_2", "field": "contact" }
},
{
  "kind": "door",
  "at": [213, 458],
  "angle": 90,
  "length": 80,
  "hinge": "left",
  "swing": "in",
  "wall": 16
}
```

| key | required | meaning |
|---|---|---|
| `at` | yes | the **centre of the opening**, on the centreline of the wall |
| `angle` | yes | degrees clockwise. `0` = the opening runs east–west (a horizontal wall), `90` = north–south |
| `length` | yes | clear width of the opening in cm |
| `wall` | no | wall thickness, default `defaults.wall` |
| `hinge` | door only | `left` or `right`, looking along the wall in the `angle` direction |
| `swing` | door only | `in` or `out` — which side of the wall the leaf opens to |
| `opening_fill` | no | override the global floor colour for this one opening |
| `bind` | no | a contact sensor's boolean field. Omit for an uninstrumented opening |

`angle` is stated, not inferred. Snapping to the nearest wall would mean
parsing the drawing's geometry, which is exactly the coupling this design
refuses — a re-export would then silently re-snap your windows.

`length` has no default. Openings genuinely differ and a guessed 80 cm that
looks almost right is worse than an error.

**The erase and the symbol come from the same numbers.** The renderer cuts a
rectangle `length × (wall + a bit)` out of the wall, caps the two ends with
jamb lines, and then draws the leaf and the swing arc — all from `at`,
`angle`, `length` and `wall`. Move the window by changing `at` and the hole
moves with it. There is nothing to keep in sync.

**`hinge` and `swing` are easiest to get right by trying.** Four combinations,
one reload each. `hinge` says which end of the opening the leaf is fixed to
and `swing` which way it opens; together they decide which quadrant the arc
sweeps.

**Two elements may share one sensor.** Bind both windows of a room to the same
contact and both will show open when it does. That matches the real case —
one instrumented window in a room with two.

### The four opening states

| state | meaning | how to read it |
|---|---|---|
| `closed` | the sensor says shut | leaf in the frame, arc faint |
| `open` | the sensor says open | leaf swung out, arc at full strength |
| `unsensored` | no `bind` at all | the plain architectural symbol, neutral |
| `unknown` | there is a sensor, but no fresh value | leaf at 45°, amber |

`unsensored` and `unknown` deliberately do not look alike. Most doors are
uninstrumented and should read as *correct* — this is simply what a floorplan
looks like. `unknown` means a sensor that should be answering is not, and
should read as *wrong*. If the two shared a rendering, a dead battery would be
indistinguishable from a door nobody ever put a sensor on.

**Tilted windows are `open`.** A magnetic contact cannot tell a tilted window
from a wide-open one, so there is no third state to render and the drawing
does not invent one.

**Which boolean means open is not configured here.** It is a property of the
sensor and of where its magnet was mounted, recorded once, in `devices.json`:

```json
"value_labels": { "contact": { "true": "open", "false": "closed" } }
```

`/api/floorplan` resolves the boolean to a state using that, exactly as the
automations editor does. Duplicating the polarity here would be a second place
to get it wrong, and the one that is wrong is never the one you check.

### `switch` — a clickable actuator

```json
{
  "kind": "switch",
  "at": [473, 83],
  "label": "TV",
  "icon": "tv",
  "bind": { "node": "plug_1" },
  "command": "toggle"
}
```

| key | required | meaning |
|---|---|---|
| `at` | yes | centre of the icon |
| `bind.node` | yes | an actuator in `devices.json`. `bind.field` defaults to `state` |
| `label` | no | defaults to the device's `name` |
| `icon` | no | `plug` (default), `lamp`, `led`, `tv`, `fan`, `heater` |
| `command` | no | what a click sends: `toggle` (default), `on` or `off` |

Clicking sends `{"target": <node>, "command": <command>}` to
`/api/floorplan/set`, which hands it to the same dispatcher that the Zigbee
remote's buttons and the automations engine use. There is one code path to the
broker and this is not a second one.

**A click shows a pending ring until the next poll confirms it.** Zigbee2MQTT
echoes the new state about a second later, and the icon settles then. Without
that interval being visible, every toggle looks broken for a second.

Only nodes that appear as a `switch` element in this config can be commanded
through `/api/floorplan/set`. The endpoint refuses anything else, so the
drawing cannot become a general-purpose remote control for the whole house by
way of a crafted request.

### `label` — static text

```json
{ "kind": "label", "at": [183, 73], "text": "Kitchen", "size": 22, "anchor": "middle" }
```

`size` is in cm and defaults to `18`; `anchor` is `start`, `middle` (default)
or `end`. Bound to nothing, polled for nothing. Room names, a note about which
radiator is which, a temporary marker while you check the backdrop fit.

`at` is the centre of the text, and a plate is drawn behind it, sized to the
text. That is so one ink colour works everywhere: a label in a room sits on
the drawing's light floor, one in a hallway may sit on nothing at all, and one
outside the building sits on the page, which is dark.

---

## 6. Stale and missing values

The failure this view exists to avoid is a confident `21.5 °C` from a sensor
that died at lunchtime. So:

- a value older than its device tolerates is drawn **desaturated, with its age
  next to it** (`21.5° · 14m`)
- a value that has never arrived is drawn as an explicit **dash**, never as a
  blank and never as a zero
- a Zigbee device the broker reports as unreachable is **offline**, whatever
  its last value was
- for windows and doors the same thing is the `unknown` state above

The thresholds are per field and come from `devices.json`, via the same rules
the automation engine uses — see *Stale and unknown values* in
`manual/AUTOMATIONS.md`. Nothing about staleness is configured twice.

---

## 7. Errors

The config is validated on every reload, against `devices.json`:

- every `node` exists and is enabled
- every bound `field` is one that device actually reports
- every `kind` is known, every required key is present
- every `at` is inside the `viewbox`
- a `switch` binds to something with `role: actuator`

**A bad element is dropped, not the file.** The others still draw, and the
problems appear as a red banner across the top of the floorplan and in
`load_errors` from `/api/floorplan`. A file that does not parse as JSON at all
leaves the previously loaded config in place — a stray comma costs you a
banner, not your dashboard.

Check from outside the browser with:

```
curl -s localhost:5000/api/floorplan | python3 -m json.tool | head -40
```

The commonest mistake by a wide margin is a renamed device key, which is
exactly what the node check catches.

---

## 8. Registering it on the dashboard

In `config/dashboard.json`:

```json
"sections": ["floorplan", "advisor", "plots"],
"components": {
  "floorplan": { "src": "floorplan.html", "height": 660, "refresh_sec": 10 }
}
```

`refresh_sec` is the poll interval. Ten seconds is a reasonable compromise:
contact sensors and plugs are read from an in-memory cache and cost nothing,
while climate readings are one InfluxDB query per bound field, cached for two
seconds on the server side.

`height` is the iframe height in pixels. The drawing scales to fit and keeps
its aspect ratio, so with a `viewbox` of 931 × 671 a 660 px-tall panel is
about right for a 900 px-wide column. Too tall and the drawing is centred in
empty space; too short and it shrinks to fit the height. Nothing breaks
either way — the layout is `xMidYMid meet`.

The floorplan replaces `assets/overview.html`, which is simply dropped from
`sections`. The file and `/api/overview` are left in place; nothing points at
them.

---

## 9. A complete template

Every kind, every field, with the optional ones shown explicitly. Copy, delete
what you do not need, and replace the device keys with your own. JSON has no
comments, so the annotations are in the sections above rather than inline.

```json
{
  "version": 1,
  "viewbox": [0, 0, 931, 671],

  "backdrop": {
    "src": "floorplan.svg",
    "scale": 100,
    "offset": [-267, 43]
  },

  "defaults": {
    "wall": 16,
    "opening_fill": "#eee9df",
    "stale_after_sec": 300
  },

  "elements": [
    {
      "id": "label_kitchen",
      "kind": "label",
      "at": [183, 73],
      "text": "Kitchen",
      "size": 22,
      "anchor": "middle"
    },
    {
      "id": "climate_kitchen",
      "kind": "climate",
      "at": [200, 205],
      "label": "Kitchen",
      "stale_after_sec": 300,
      "bind": {
        "temperature": { "node": "nRF52_1", "field": "Temperature" },
        "humidity":    { "node": "nRF52_1", "field": "Humidity" }
      }
    },
    {
      "id": "window_kitchen",
      "kind": "window",
      "at": [143, 33],
      "angle": 0,
      "length": 110,
      "wall": 16,
      "opening_fill": "#eee9df",
      "bind": { "node": "aqara_door_2", "field": "contact" }
    },
    {
      "id": "door_bath",
      "kind": "door",
      "at": [213, 458],
      "angle": 90,
      "length": 80,
      "wall": 16,
      "hinge": "left",
      "swing": "in",
      "opening_fill": "#d1d8d4"
    },
    {
      "id": "switch_tv",
      "kind": "switch",
      "at": [473, 83],
      "label": "TV",
      "icon": "tv",
      "command": "toggle",
      "bind": { "node": "plug_1", "field": "state" }
    }
  ]
}
```

The file shipped with this project, `config/floorplan.json`, is the same thing
with every room filled in — start from that rather than from this.

---

## 10. Placing elements by hand

Until the placement mode exists (`?place=1`, planned), this is the loop:

1. Open `assets/floorplan.svg` in a text editor and find the wall you want.
   Room rectangles and wall lines carry their coordinates in plain text.
2. Convert to centimetres: `cm = scale × export + offset`, per axis.
3. For an opening, that gives you `at`; `angle` is `0` for a horizontal wall
   and `90` for a vertical one; `length` you measure in the real apartment.
4. Save, and look. The poll picks the change up within `refresh_sec` — no
   restart, no refresh, no rebuild.

A `label` element is the cheapest measuring tool: drop one at a coordinate you
are unsure about, see where it lands, delete it.

For a climate badge or a switch, do not bother with arithmetic — put it
roughly in the middle of the room, look, and nudge. Twenty centimetres is a
small visible step.
