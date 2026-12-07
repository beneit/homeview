# Floorplan

The main dashboard view: a drawing of your apartment with live readings,
switches, lamps and mode buttons on top of it.

Setting it up is three jobs:

1. **Draw the apartment** and export it as `static/widgets/floorplan.svg`.
2. **Fit the drawing** into a centimetre grid — two numbers, measured once.
3. **List what goes on top** in `config/floorplan.json` — one entry per badge,
   window, door, switch, lamp and group of mode buttons.

Edits to `config/floorplan.json` take effect within one poll. No restart, no
browser refresh.

The drawing and the config never refer to each other, so you can redraw the
apartment without re-placing anything, and add a sensor without touching the
drawing.

---

## 1. Draw the apartment

Use any online floorplan tool and export **SVG** to `static/widgets/floorplan.svg`.

Three things the drawing must do:

- **Be vector.** Open the file and search for `<image`. If you find one with a
  `data:image/png;base64,...` payload, the tool exported a picture wrapped in
  an SVG — it will blur, and nothing will line up. Use a different tool.
- **Keep walls continuous.** Do not leave gaps where windows and doors go. The
  renderer cuts its own openings, so a gap in the drawing would just be a hole
  nothing fills.
- **Give every room a floor colour, corridors included.** What you see through
  an open doorway is the floor, so a hallway with no floor shows through to the
  page behind it.

Furniture, colours and labels in the drawing are kept exactly as exported.
Nothing recolours the drawing.

---

## 2. Fit the drawing

Everything in the config is measured in **centimetres**, with the origin at the
top-left of the drawing, x to the right and y **downwards**. So a 110 cm window
is `"length": 110`, and you can place most things with a tape measure and
arithmetic.

Your export will be in whatever units the tool used, so three values tell the
renderer how to place it:

```json
"viewbox": [0, 0, 931, 671],
"backdrop": { "src": "floorplan.svg", "scale": 100, "offset": [-267, 43] }
```

A point `p` in the export lands at `scale × p + offset` centimetres.

### Finding the numbers

**`scale`** — find something in the export whose real size you know; the
longest wall is easiest. Open the SVG in a text editor and read its
coordinates.

In the drawing shipped here, the living-room south wall is
`<line x1="6.1" y1="3.6" x2="11.65" y2="3.6">`, so it is `11.65 − 6.1 = 5.55`
units long. That wall is 555 cm:

```
scale = 555 cm / 5.55 units = 100
```

**`offset`** — decide how much margin you want around the building, then put
that corner at zero. Here the outer walls run from 2.67 to 11.98 and from
−0.43 to 6.28 once a 25 cm margin is added:

```
offset_x = -100 × 2.67  = -267
offset_y = -100 × -0.43 =   43
```

**`viewbox`** — whatever the far corner comes to:

```
100 × 11.98 - 267 = 931
100 ×  6.28 +  43 = 671
```

Leave a real margin: an opening on an outer wall paints slightly past the wall
face, and a label outside the building needs somewhere to sit.

### Checking it

Drop a `label` element at a wall corner you know and see where it lands. If the
whole overlay is shifted by the same amount everywhere, `offset` is wrong. If
it drifts further out the further you get from the top-left, `scale` is wrong.

Getting `scale` right also makes `"wall": 16` actually 16 cm on screen.

### Redrawing later

Overwrite `static/widgets/floorplan.svg` and reload — the browser is not allowed to
cache it. If the new export uses a different frame, redo `offset` and
`viewbox`. Every element stays where it was.

---

## 3. The config file

```json
{
  "version": 1,
  "viewbox": [0, 0, 931, 671],
  "backdrop": { "src": "floorplan.svg", "scale": 100, "offset": [-267, 43] },
  "defaults": { ... },
  "color_scale": { ... },
  "elements": [ ... ]
}
```

### `defaults`

Fallbacks for element keys of the same name, so you only state the exceptions.

| key | default | meaning |
|---|---|---|
| `wall` | `16` | wall thickness in cm |
| `opening_fill` | `#efe9df` | the **floor** colour — what shows through an opening |
| `wall_stroke` | `#535e51` | the **wall** colour — closes the cut ends and draws door leaves |
| `stale_after_sec` | `300` | how old a reading may be before it is shown as stale; `0` for no limit |

**`opening_fill` and `wall_stroke` are the two colours that live in your
drawing.** The renderer cuts a hole in a wall, fills it with the floor and caps
the cut ends with the wall, and it cannot know either colour. Open
`floorplan.svg`, find the `fill` of a room rectangle and the `stroke` of a wall
line, and paste them here. If you get them wrong the openings simply look
wrong — a pale smear where the floor should be, or caps in a colour that is not
your wall — so you will see it immediately. If rooms differ enough to notice,
set `opening_fill` on the individual openings that need it.

### `color_scale`

Optional. Colours the temperature on the badges:

```json
"color_scale": {
  "temperature": [
    {"max": 0,    "color": "#e8eef3"},
    {"max": 18,   "color": "#4a90d9"},
    {"max": 22,   "color": "#e8932a"},
    {"max": 25,   "color": "#e8602a"},
    {"max": 30,   "color": "#d32f2f"},
    {"max": null, "color": "#8a1c1c"}
  ]
}
```

The first stop the value does not exceed wins, so `"max": null` is the
open-ended last one. **Stops must be listed in ascending order.** Leave the
block out and temperatures are drawn in plain ink. Humidity is not coloured.

---

## 4. Elements

Every element has a `kind` and an `at: [x, y]` in centimetres. `id` is optional
and only used to name the element in an error message.

### `climate` — a temperature and humidity badge

```json
{
  "kind": "climate",
  "at": [470, 243],
  "bind": {
    "temperature": { "node": "nRF52_3", "field": "Temperature" },
    "humidity":    { "node": "nRF52_3", "field": "Humidity" }
  }
}
```

| key | required | meaning |
|---|---|---|
| `at` | yes | centre of the badge |
| `bind.temperature` | — | a `{node, field}` from `devices.json` |
| `bind.humidity` | — | likewise |
| `label` | no | defaults to the device's `name` |
| `stale_after_sec` | no | override the default for this badge |

At least one of the two slots is required; either may be left out. They are
independent, so a contact sensor's `device_temperature` or the outdoor node can
fill one of them, and a temperature-only badge is fine. Units come from
`devices.json`.

### `window` and `door` — openings in a wall

```json
{ "kind": "window", "at": [143, 33], "angle": 0, "length": 110,
  "bind": { "node": "aqara_door_2", "field": "contact" } },

{ "kind": "door", "at": [213, 458], "angle": 90, "length": 80,
  "hinge": "left", "swing": "in" }
```

| key | required | meaning |
|---|---|---|
| `at` | yes | centre of the opening, on the centreline of the wall |
| `angle` | yes | `0` for a horizontal wall, `90` for a vertical one |
| `length` | yes | clear width in cm |
| `wall` | no | wall thickness here, if it differs |
| `hinge` | door | `left` or `right` |
| `swing` | door | `in` or `out` |
| `opening_fill`, `wall_stroke` | no | override the drawing colours for this one |
| `bind` | no | a contact sensor. Leave it out for an uninstrumented opening |

The renderer cuts the hole, caps the ends and draws the symbol from these
numbers alone, so moving a window is one edit to `at`.

**`hinge` and `swing` are quickest to get right by trying.** Four
combinations, one reload each. Together they decide which way the leaf swings.

Two openings may share one sensor — bind both windows of a room to the same
contact if only one of them is instrumented.

### What the symbols mean

| state | when | door | window |
|---|---|---|---|
| closed | the sensor says shut | leaf across the opening | lines fill the frame |
| open | the sensor says open | leaf swung out, green | frame empty, green |
| no sensor | no `bind` | the plain architectural symbol | plain, neutral |
| unknown | there is a sensor but no fresh value | leaf at 45°, amber | amber, dashed |

An uninstrumented door is drawn the way a floorplan normally draws one — it is
not a warning. Amber means a sensor that should be answering is not.

A tilted window reads as open; a magnetic contact cannot tell the two apart.

**Which boolean means "open" is not set here.** It comes from the sensor's
entry in `devices.json`, which is also what the Sensors tab and the automations
editor use. See *Which boolean means "open"?* in `manual/AUTOMATIONS.md` if a
window reads backwards.

### `switch` — a clickable actuator

```json
{
  "kind": "switch",
  "at": [473, 83],
  "icon": "tv",
  "bind": { "node": "plug_1" }
}
```

| key | required | meaning |
|---|---|---|
| `at` | yes | centre of the icon |
| `bind.node` | yes | an actuator in `devices.json`; `bind.field` defaults to `state_on` |
| `label` | no | defaults to the device's `name` |
| `icon` | no | `plug` (default), `lamp`, `led`, `tv`, `fan`, `heater` |
| `command` | no | `toggle` (default), `on` or `off` |

Clicking sends the command through the same path the Zigbee remote's buttons
use. The icon shows a ring until the plug confirms the change, about a second
later.

Only what the floorplan shows can be commanded from it: the device of a
`switch`, the bulbs of a `light`, the group of a `modes` element.

### `light` — a lamp of one or more smart bulbs

```json
{
  "kind": "light",
  "at": [862, 150],
  "label": "Corner light",
  "bind": { "nodes": ["bulb_1", "bulb_2"] }
}
```

| key | required | meaning |
|---|---|---|
| `at` | yes | centre of the icon |
| `bind.nodes` | yes | the bulbs of the lamp (`device_class: light`); `{"node": "bulb_1"}` for one |
| `label` | no | defaults to the first bulb's `name` |

The bulb is filled with the colour the lamp shows and glows with its
brightness. **Click** switches the whole lamp: off if any bulb is on, on
otherwise. **Right-click** (or Shift+Enter) opens brightness, white and colour
controls, limited to what all its bulbs can do; a change goes to all of them.
Dashed: no bulb can be reached (off at the wall).

### `modes` — buttons for a group's modes

```json
{ "kind": "modes", "at": [650, 212], "group": "corner", "layout": "row" }
```

| key | required | meaning |
|---|---|---|
| `at` | yes | top-left corner of the buttons |
| `group` | yes | a group id from `config/modes.json` (`manual/DEVICE_SETUP.md`, section 5b) |
| `layout` | no | `column` (default) or `row` |
| `label` | no | the title above the buttons; defaults to the group's `name` |

One button per mode, in the file's order; the mode the devices are in is
lit, and none is lit when they show none of the modes. A click switches the
group to that mode. A renamed or added mode appears without a reload.

### `label` — static text

```json
{ "kind": "label", "at": [345, 455], "text": "Hall", "size": 20 }
```

`at` is the centre of the text and `size` is in cm (default `18`); `anchor` is
`start`, `middle` (default) or `end`. Useful for rooms that have no badge, and
as a throwaway marker while you check the backdrop fit.

---

## 5. When something is wrong

A bad element is dropped and the rest still draw. Problems appear as a red
banner across the top of the floorplan, naming the element and what is wrong
with it:

```
element #4 (climate): "bind.temperature" references unknown or disabled device 'nRF52_9'
```

A file that is not valid JSON at all leaves the last good version on screen and
says so — a stray comma costs you a banner, not your dashboard.

The checks are: every device exists and is enabled, every bound field is one
that device actually reports, every `at` is inside the `viewbox`, every `kind`
and required key is present, and a `switch` points at an actuator. By far the
commonest mistake is a renamed device key.

From outside the browser:

```
curl -s localhost:5000/api/floorplan | python3 -m json.tool | head -40
```

And with no browser, broker or database at all:

```
python3 util/floorplan_test.py
```

which validates your real `config/floorplan.json` against your real
`devices.json` as its last step.

---

## 6. Placing elements

1. Open `static/widgets/floorplan.svg` in a text editor and find the wall you want —
   room rectangles and wall lines carry their coordinates in plain text.
2. Convert: `cm = scale × export + offset`, per axis.
3. That gives `at`. `angle` is `0` for a horizontal wall, `90` for a vertical
   one. `length` you measure in the real apartment.
4. Save and look. The change appears within one poll.

For badges and switches, skip the arithmetic — put it roughly in the middle of
the room, look, and nudge. Twenty centimetres is a small visible step.

A `label` element is the cheapest measuring tool there is: drop one at a
coordinate you are unsure about, see where it lands, delete it.

---

## 7. Putting it on the dashboard

In `config/dashboard.json`:

```json
"sections": ["floorplan", "advisor", "plots"],
"components": {
  "floorplan": { "src": "floorplan.html", "height": 660, "refresh_sec": 10 }
}
```

`src` is a page in `static/widgets/`, shown in an iframe. `refresh_sec` is
the poll interval and `height` the panel height in pixels. The
drawing scales to fit and keeps its aspect ratio, so with a `viewbox` of
931 × 671 a 660 px panel suits a 900 px-wide column. Too tall and the drawing
is centred in empty space; too short and it shrinks. Nothing breaks either way.

The floorplan replaces `overview.html`, which is simply dropped from
`sections`.

---

## 8. A complete example

Every kind, with the optional keys shown. `config/floorplan.json` is the same
thing with every room filled in — start from that rather than from this.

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
    "wall_stroke": "#535e51",
    "stale_after_sec": 300
  },

  "color_scale": {
    "temperature": [
      {"max": 18,   "color": "#4a90d9"},
      {"max": 25,   "color": "#e8932a"},
      {"max": null, "color": "#d32f2f"}
    ]
  },

  "elements": [
    {
      "id": "label_hall",
      "kind": "label",
      "at": [345, 455],
      "text": "Hall",
      "size": 20,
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
      "wall_stroke": "#535e51",
      "bind": { "node": "aqara_door_2", "field": "contact" }
    },
    {
      "id": "door_bath",
      "kind": "door",
      "at": [213, 458],
      "angle": 90,
      "length": 80,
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
      "bind": { "node": "plug_1", "field": "state_on" }
    }
  ]
}
```

---

The reasoning behind how this is put together — why the drawing carries no ids,
why openings are computed rather than drawn, why staleness is shown rather than
hidden — is in `designs/floorplan-design.md`, not here.
