# Models

Forecasts from your own sensor history: "what will the living room
temperature be in 15 minutes, in an hour, in 8 hours?" You choose the data,
train a model in the browser, switch it on, and it keeps predicting, scores
itself against what actually happened, and offers its predictions as signals
that formulas and other models can use.

Everything here runs inside `webservice.py`. There is no extra service and
nothing in `recorder.py`.

---

## 1. The three tabs

The navigation has three tabs after Actuators: **Variables**, **Data** and
**Models**. They follow the order you work in.

| Tab | What you do there |
|---|---|
| **Variables** | Write formula variables (`living − outside`, a dew point margin, "window open and cold outside"), see their current values, and see every model's outputs with their current values (read-only). |
| **Data** | Define and build **data sets**: which channels, which time range, which horizons to predict, which past values (lags) a model may look at. Also the global **exclusions** (time spans with bad data) and the job strip for builds. |
| **Models** | Add models to a built data set, train them, compare them in one table, switch them on, and watch their forecast. |

### A first forecast, step by step

1. **Data → Build new data set.** Pick a name, a time range (a few weeks is a
   good start), the horizons (`15min, 1h, 6h`), and the channels: the ones to
   predict get role `target` (or `both` if they are also inputs), the others
   `input`. Defaults for gaps, fill and scaling are filled in for you. **Save
   and build.** The build runs as a background job; the job strip shows it.
2. **Models → + Add model.** Start with **Persistence** ("in an hour it will be
   what it is now"). It needs nothing installed and is the yardstick every
   real model has to beat. **Save and train.**
3. Add a **Ridge** or **Gradient boosting** model the same way (needs
   scikit-learn, see section 9). The table now compares them cell by cell.
4. Open the best one and click **⏵ Activate**. From its next tick it predicts
   live. The **Forecast** section below the table shows the last 24 hours and
   every active model's latest prediction at each horizon, with error bars.
   The table's *live* numbers fill in as the predictions come true.

### Reading the table

Every model on a data set predicts the same **cells**: each target channel
at each horizon. The numbers are a **scaled RMS**: the root mean squared
error divided by that channel's standard deviation in the data set, so
channels in different units compare, and **1.0 is about as good as always
guessing the average**. Lower is better.

Each number is shown as `test / live`:

- **test**: on the data set's test part (its most recent stretch, never used
  for fitting). Computed when the model is trained or ported.
- **live**: on the model's real predictions since it was activated or last
  retrained, as soon as the first one has come true. It is a decaying
  average: an error counts half after `live_half_life` (7 days by default,
  set per data set).

*Overall* weights every cell equally; the toggle switches the extra columns
between *per horizon* and *per channel*. A `*` next to a test value means
the test part overlaps the period the model was fitted on (it was ported):
that number is optimistic.

---

## 2. What lives where

```
config/models/                      you may edit these (see section 3)
├── exclusions.json                 global bad-data spans
├── datasets/<lineage>-v<n>.json    one file per data set version
└── models/<id>.json                one file per model
config/variables/<id>.json          formula variables

data/models/                        machine-written: never edit by hand
├── datasets/<id>/                  segments.parquet | segments.pkl.gz, build.json
├── models/<id>/                    model.joblib | model.pkl, meta.json, live.json
├── jobs/<job>.json                 build and training jobs (the last 50)
└── runtime.lock                    held while the webservice runs the models
```

`config/models/`, `config/variables/` and `data/` are in `.gitignore`.

**Configuration** (`config/`) says what you want. **State** (`data/`) is what
was made from it. The state of a data set (draft, built, data deleted,
building, failed) or a model (untrained, trained, ported) is always worked
out from which files exist; it is never stored in the config.

---

## 3. Editing the config files by hand

The tabs write these files, but they are plain JSON and meant to be readable
and editable. The tabs show what they find on the next refresh; there is
nothing to restart. The rules:

**Data sets**

- A **draft** (saved, never built) is freely editable, in the tab or by hand.
- A **built data set is frozen.** It records its absolute start and end and
  never changes, so every model on it is scored on exactly the same data and
  always knows what it learned from.
- **Edits make a new version** (`living_climate-v2` → `-v3`, with `parent`
  pointing back). Use *Edit as new version* or *Refresh to now* in the Data
  tab. The old version stays as it was; once the new one is built, a dialog
  offers to **port** (move, weights untouched), **retrain** or **leave** each
  model, and to delete the old version once it is empty.
- **Targets and horizons define a data set.** Changing either is not a new
  version but a new data set: *New data set from template*. Models never move
  between such lineages (but *Add model → copy settings from* copies a
  model's type and parameters across).
- Two fields are **behaviour fields**, editable at any time without a
  version: `name` and `live_half_life`.
- If you edit any other field of a built data set by hand, its stored data
  hash no longer matches. The Data tab then says **edited after build** and
  offers to revert the file or to keep the change as a new version. Training
  refuses such a data set until you choose.
- Defaults are written into the file when it is saved: what you read is
  exactly what was built.

**Models**

- Everything in `config/models/models/<id>.json` can be edited. Changing the
  type, parameters, target mode, inputs or options marks the model **changed
  since training**; it keeps predicting with its fitted weights until you
  retrain. `name` and `every` never need a retrain.
- `active` is the on/off switch (section 6). The `uid` is set when the model
  is created and identifies it to everything that reads its outputs; do not
  copy it to another model. A hand-written model without one gets one the
  first time the tab lists it.
- **Retrain overwrites.** To keep the current fit, **Duplicate** first (the
  copy gets the artifact and a new uid).

**Variables**

- Formula variables are **edited in place**: there are no versions, and their
  live values (the Variables tab) change at once.
- A data set that uses a variable keeps a **frozen copy** of its fully
  expanded formula, so editing or deleting the variable never changes what a
  trained model sees. The data set is flagged *variable changed* (or
  *variable deleted*) instead; *Edit as new version* takes up the new formula.
  If the variable is a target, that is a new data set from template.

**Exclusions**

- `config/models/exclusions.json` lists spans of bad data (`start`, `end`,
  `nodes`: empty for all, `note`). A new data set gets the overlapping ones
  copied in, and each can be removed before building. A data set built
  before an exclusion was added is flagged *global exclusion not applied*.

---

## 4. `data/models/`: what it holds, and deleting it

| Path | Holds | If deleted |
|---|---|---|
| `datasets/<id>/` | the built segments and `build.json` (coverage, split, scaler, fingerprint) | **Rebuild** in the Data tab recreates it from InfluxDB. If the stored data changed meanwhile, the tab warns that the rebuild differs from the original. |
| `models/<id>/model.*`, `meta.json` | the fitted model, its frozen copy of the data set config and scaler, test metrics, history | The model is untrained again: train it once more. |
| `models/<id>/live.json` | the live tally, pending predictions, the latest prediction, the last run | The live column starts over; nothing else is affected. |
| `jobs/` | job files for the job strips | Only the history of jobs is lost. |

*Delete data* in the Data tab removes a data set's segments but keeps
`build.json`; the models on it keep working live, and training needs a
rebuild. Everything in `data/` can be removed without breaking a config
file, but trained models and live metrics are only recreated by training
and running them again.

---

## 5. Formula variables

A variable binds short **aliases** to signals (a sensor, another variable, a
model output), optionally adds named **params**, and computes one or more
**outputs** from them. Each output is a signal of its own
(`var:living_dt.dt`) and can be used in a data set (input or target), in
another variable, or plotted in the dashboard (see "In the dashboard"
below).

```json
{
  "id": "living_dt",
  "name": "Living room vs outside",
  "inputs": {
    "living":  {"node": "nRF52_3", "field": "Temperature"},
    "outside": {"node": "nRF52_4", "field": "Temperature", "max_gap": "30min"},
    "rh":      {"node": "nRF52_3", "field": "Humidity"},
    "door":    {"node": "aqara_door_1", "field": "contact"}
  },
  "params": {"comfort": 21.5},
  "outputs": [
    {"name": "dt", "expr": "living - outside", "unit": "°C"},
    {"name": "dew_margin", "expr": "living - dewpoint(living, rh)", "unit": "°C"},
    {"name": "airing", "expr": "door == 0 and dt > 8", "unit": "bool"},
    {"name": "too_cold", "expr": "clamp(comfort - living, 0, 5)", "unit": "°C"}
  ]
}
```

Outputs are evaluated in order; each may use the ones above it. A formula
only sees **current values**: no history, no state. That is what lets it be
computed for any moment, with nothing stored.

### The language

A small, safe subset of Python expressions (parsed, checked against a
whitelist, never `eval`ed):

| | |
|---|---|
| names | aliases, params, earlier outputs, calendar names |
| arithmetic | `+ - * / ** %`, unary `-` |
| comparisons | `< <= > >= == !=`, chained (`0 < x < 5`); give 1 or 0 |
| logic | `and`, `or`, `not` (on 0/1 values) |
| conditional | `a if cond else b` |
| functions | `abs`, `min`, `max`, `clamp(x, lo, hi)`, `round`, `floor`, `ceil`, `sqrt`, `exp`, `log`, `log10`, `sin`, `cos` |
| missing data | `isvalid(x)` (1/0), `coalesce(a, b, …)` (the first valid one) |
| physics | `dewpoint(t, rh)`, `abs_humidity(t, rh)`, `rel_humidity(t, ah)` |
| calendar | `hour_local`, `hour_utc` (0–24, minutes as a fraction), `day_of_week` (Monday 0), `day_of_year` (1 = 1 January) |

**Missing is invalid.** An input with no value younger than its `max_gap`
(60 min for a sensor by default, overridable per alias) makes every output
that uses it invalid, and the tab says which input and for how long. Only
`isvalid`, `coalesce` and the branch not taken by `if … else` look past
that. A math error (`log` of a negative, a division by zero) is invalid too,
never a crash.

The unit is optional; it groups the variable with sensors of the same unit in
the pickers, and `bool` keeps it unscaled in a data set. The form suggests `bool` for a
comparison.

### Model outputs as signals

Every trained model offers its predictions as signals, named
`model:<id>.<target channel>+<horizon>` (for example
`model:living_gbm.nRF52_3.Temperature+1h`).

- **A prediction lives at the time it predicts.** The value of `…+1h` at
  14:00 is the forecast made at 13:00 for 14:00. So a residual is simply
  `actual - forecast`, with no time shifts.
- The **issued** view (`…+1h[issued]`) is the other way round: at 14:00, the
  forecast made at 14:00 for 15:00. Use it to feed one model's forecast into
  another (an outdoor forecast into an indoor model).
- A model never uses its own output, and the graph of models must have no
  cycles; the form and *Activate* both check this and name the path.
- **Deleting a model** deletes its predictions too. The data sets that read
  them are *stranded*: they keep their built data, but cannot be rebuilt and
  their models cannot be activated until a new version removes the channel
  or replaces it (*Replace with…* in the data set form).

### In the dashboard

Variables and model outputs are plotted like sensor fields, with nothing to
configure in `dashboard.json`:

- **Group by** (a `"by": "unit"` panel) adds them to the group of their
  unit: a variable in °C joins the temperature plot, a `bool` variable gets
  a *Yes/no* group of its own. Model outputs join in the target view only.
- The **series** picker (a `"by": "series"` panel) lists them after the
  sensors, marked **ƒ** (variables) and **◆** (model outputs), including the
  issued view and a model's `.std` output.

A **variable** is computed for the plot when it is drawn, from its inputs at
the plot's resolution, each held by its `max_gap`; nothing is stored. Editing
it redraws its whole history. On a coarse range (a month) a nonlinear formula
is applied to averaged inputs: the line is a picture, not the exact values.

A **model output** is drawn at its target time, in the colour of the device
it forecasts, so the forecast lies over the line it predicts. On a relative
range (*1D*, *1W* …) it runs **past now**: the x axis then reaches the last
forecast point and a dotted line marks now. A pause in the predictions (the
model was off) breaks the line. Untrained models are not listed; a model
that is off still shows what it predicted while it ran.

---

## 6. Running models live

**⏵ Activate** in a model's detail switches it on (`"active": true` in its
config). Activating needs a trained model, a data set that is not stranded,
and no cycle; deactivating is never refused.

An active model runs on **aligned ticks**: at every multiple of its `every`
(15 min by default) counted from 00:00 UTC. All 15-minute models therefore
run together at :00, :15, :30 and :45, and the hourly ones join them at :00.
A tick runs a few seconds after its time (`tick_delay_sec`), so the last
minute's readings are in.

At each tick, per data set (once, however many models use it), the
webservice reads the recent history of its channels, resamples and validates
it exactly as the build did, and computes every feature. Then, per model:

- If an input the model uses has no valid value, it **skips** this tick and
  says why, for example *ble_out.Temperature: no data for 1h 3min*. A model
  that does not use that channel still runs. The reason is the table's
  *Last run* (hover it) and a notice in the detail.
- Otherwise it predicts, and the predictions go to InfluxDB (section 7).
- Earlier predictions whose time has come are compared with what happened,
  through the same resampling as the training data, and update the *live*
  metric.

Models that read another model's *issued* output run after it within the
same tick; everything else needs no ordering.

**No catching up.** Predictions only happen while the webservice runs. After
a restart (or if the machine was asleep), the models continue at the next
tick; missed ticks are not filled in. Predictions waiting to be scored are
kept in `live.json` and scored late, or dropped if their target time is more
than two days back.

**Training and builds** run as jobs, one at a time, in a separate low-priority
process, so a long fit never slows the dashboard. A job left running when the
webservice stops is marked *interrupted* and can be restarted from its strip.
A lock file makes sure only one webservice runs models and jobs.

### Error bars

The forecast and the detail's *Latest predictions* show ±1 RMS in the
channel's own units: the RMS of that cell's live errors once one prediction
has come true, of its test errors before that. RMS rather than a standard
deviation on purpose: a model that is always 0.5 °C too warm gets a bar that
includes those 0.5 °C.

---

## 7. The predictions bucket

Live predictions are written to one InfluxDB bucket, `<prefix>_models`
(`<prefix>` is `influx.bucket` in `config/dashboard.json`), created on the
first write. One batch write per tick.

| | |
|---|---|
| measurement | the model id |
| tag `horizon` | the horizon, as in the config (`15min`, `1h`, `24h`) |
| tag `generation` | the model's training generation (it goes up with every retrain) |
| fields | one per target channel, named by its key (`nRF52_3.Temperature`, `var:living_dt.dt`); `<key>_std` for a model that writes its own standard error; `issued_at` (epoch seconds) |
| timestamp | the **target time** (`issued_at + horizon`) |

So `from(bucket: "home_models") |> filter(fn: (r) => r._measurement ==
"living_gbm" and r.horizon == "1h")` gives the one-hour forecast laid over
the actual temperature, point for point. Deleting a model deletes its
measurement (and nothing else) from this bucket.

---

## 8. `config/dashboard.json`: the `models` block

```json
"models": {
    "job_niceness": 10,
    "query_timeout_sec": 300,
    "query_chunk": "7d",
    "execution": true,
    "tick_delay_sec": 5
}
```

| Key | Default | Meaning |
|---|---|---|
| `job_niceness` | 10 | OS priority of the build and training process (higher is lower priority). |
| `query_timeout_sec` | 300 | InfluxDB read timeout for jobs; a build reads months of data. |
| `query_chunk` | `"7d"` | A build reads each sensor this much at a time, so a Pi answers well within the timeout. The result is identical to one big query. |
| `execution` | `true` | Run the active models. `false` keeps jobs running but makes no predictions. |
| `tick_delay_sec` | 5 | How long after a tick's time it runs, so the last readings are in. |

The whole block is optional; missing keys take the defaults. `query_timeout_sec`
and `query_chunk` apply from the next job; the others when the webservice
restarts.

---

## 9. Optional packages

The Models tab works without any extra package, with what numpy and pandas
can do:

| Installed | What you get |
|---|---|
| nothing extra | Persistence and Seasonal persistence (the yardsticks); data sets stored as `segments.pkl.gz` |
| `pip install scikit-learn` | **Ridge regression** and **Gradient boosting** (`hist_gbm`); artifacts saved with joblib |
| `pip install pyarrow` | data sets stored as `segments.parquet` (smaller, faster to load) |

Both are in `requirements-optional.txt`. Without scikit-learn, the two types
are shown greyed out in *Add model* with the install hint, an existing model
of such a type is marked *unavailable* and is skipped at every tick, and
nothing crashes. Restart the webservice after installing.

---

## 10. Tools and tests

```bash
# Look at real buckets before choosing gap settings: coverage and how the
# data falls apart into segments at several max_gap values
python -m app.models.dataset config/models/datasets/<id>.json --report
python -m app.models.dataset <draft.json> --report --gaps 5min,22.5min,1h

# Build from the command line (as the Data tab's job does)
python -m app.models.dataset <id> --build

# Offline checks, no database or hardware needed
python3 util/models_test.py        # data sets, training, metrics, routes
python3 util/variables_test.py     # formulas, variables, model outputs as signals
python3 util/execution_test.py     # ticks, skips, the live tally, the forecast,
                                   # variables and forecasts in the dashboard
```

---

## 11. Troubleshooting

**A model is active but *Last run* stays "—".** The models runtime is not
running: the *All models* list says so. Check the webservice log for
"Models runtime" (another webservice holding `data/models/runtime.lock`, or
`"execution": false`).

**It skips every tick.** Hover *Last run*. *no data for …* names the sensor:
the recorder is not getting it, or its `max_gap` is shorter than how often it
reports. *… not running* or *model … deleted* points at a model whose output
it reads.

**The live column stays "—".** A prediction has to come true first: the
shortest horizon after activation, plus one tick. The longest horizons fill
in last.

**A variable or a forecast is missing from the dashboard.** An untrained
model is not offered; Group by shows the target view only (the issued view
and `.std` are in the series picker); a variable over a deleted input shows
its reason above the plots. The list of signals is read when the tab opens:
switch tabs once after adding a variable or training a model.

**"Edited after build".** You changed a data field of a built data set by
hand. Revert it, or keep it as a new version (both in the Data tab).

**"Data set stranded".** A model whose output it reads was deleted. Make a
new version in the Data tab that removes or replaces that channel, port the
models there, and activate them again.
