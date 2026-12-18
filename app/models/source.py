"""
Where sensor history comes from (designs/model-design.md, "Data source").

The builder, the training jobs and execution never talk to InfluxDB
themselves. They ask a :class:`BinnedSource` for binned frames, and the
caller decides which source that is:

    InfluxSource   the live installation (aggregateWindow in InfluxDB)
    FileSource     raw observations from files (the demo, the tests),
                   binned with pandas the same way

Both answer on the same grid with the same window semantics, so the same
code builds the same data set from either. ``util/models_test.py`` checks
that.

Model outputs (designs/variables-design.md, "Reading model outputs") come
through :meth:`model_output`: the predictions a model wrote to
``<prefix>_models`` (measurement = model id, tags ``horizon`` -- the
canonical duration, "1h" -- and ``generation``, one field per target
channel), on the same grid. A point stamped ``t`` is placed in the bin
labelled ``t`` (it is shifted by -1 ns first), in the target view (the
prediction made at ``t - h`` for ``t``) or the issued view (the prediction
made at ``t`` for ``t + h``, the stored series shifted back by ``h``).
Nothing after the reader's ``stop`` is read: the issued view at ``t`` was
issued at ``t``.

The grid
--------
For ``start``, ``stop`` on the ``every`` grid, the windows are
``[start, start+every), ..., [stop-every, stop)``, each **labelled at its
end**: the labels are ``start+every, ..., stop``. The value at ``t`` only
holds observations from ``[t-every, t)``, never from ``t`` itself or later.
"""

import glob
import os
from typing import Protocol

import numpy as np
import pandas as pd

from app.models.schema import epoch, parse_duration, parse_time


class BinnedSource(Protocol):
    def binned(self, node: str, fields: list, start, stop,
               every, fn: str) -> pd.DataFrame:
        """One column per field on the regular UTC grid over [start, stop)
        at ``every``, each bin labelled at its end, NaN for empty bins.
        ``fn`` is "mean" (linear channels) or "last" (step channels)."""

    def model_output(self, model: str, output: str, view: str, start, stop,
                     every) -> pd.DataFrame:
        """A model output on the same grid: column ``value``, NaN for
        empty bins, and ``frame.attrs["generations"]``: the generations
        present (sorted ints)."""


def output_parts(output):
    """'nRF52_3.Temperature+1h.std' -> ('nRF52_3.Temperature_std', 3600)."""
    from app.signals.refs import output_field, parse_output
    _, horizon, _ = parse_output(output)
    return output_field(output), horizon


def horizon_tag(seconds):
    """The ``horizon`` tag of a prediction: the canonical duration ("1h")."""
    from app.models.schema import format_duration
    return format_duration(seconds)


def _place(times, values, labels, step):
    """Points stamped ``t`` into the bin labelled ``t`` (last one wins)."""
    frame = pd.DataFrame(index=labels)
    if len(times) == 0:
        frame["value"] = np.nan
        return frame
    series = pd.Series(np.asarray(values, dtype=float),
                       index=pd.DatetimeIndex(times) - pd.Timedelta(1, "ns"))
    series = series.sort_index(kind="stable").dropna()
    if series.empty:
        frame["value"] = np.nan
        return frame
    binned = series.resample(f"{step}s", closed="left", label="right", origin="epoch").last()
    frame["value"] = binned.reindex(labels)
    return frame.astype(float)


def _every_seconds(every):
    return every if isinstance(every, int) else parse_duration(every)


def grid_labels(start, stop, every):
    """The bin labels (window ends) for [start, stop) at ``every``."""
    step = _every_seconds(every)
    start, stop = parse_time(start), parse_time(stop)
    for name, ts in (("start", start), ("stop", stop)):
        if epoch(ts) % step:
            raise ValueError(f"{name} {ts} is not on the {step}s grid")
    if stop <= start:
        return pd.DatetimeIndex([], tz="UTC", name="time")
    return pd.date_range(start + pd.Timedelta(seconds=step), stop,
                         freq=f"{step}s", tz="UTC", name="time")


def _check_fn(fn):
    if fn not in ("mean", "last"):
        raise ValueError(f"fn must be mean or last, not {fn!r}")


# ---------------------------------------------------------------------- #
#  InfluxDB                                                              #
# ---------------------------------------------------------------------- #
class InfluxSource:
    """
    Args:
        client: an ``InfluxDBClient``.
        org (str): the InfluxDB org.
        bucket_prefix (str): dashboard.json's ``influx.bucket``; the bucket of
            a node is ``<prefix>_<node>``.
        chunk: the longest stretch asked for in one query ("7d"). A data
            set spanning months is queried a week at a time: each query
            stays small enough for a Pi to answer well inside the client's
            timeout, and memory stays bounded. The pieces start and end on
            the bin grid, so every window lies wholly in one piece and the
            result is the same as one big query.
    """

    QUERY_TIMEOUT_SEC = 300     # a job's client; the library's default is 10 s
    CHUNK = "7d"

    def __init__(self, client, org, bucket_prefix, chunk=CHUNK):
        self.client = client
        self.org = org
        self.bucket_prefix = bucket_prefix
        self.chunk = _every_seconds(chunk)

    @classmethod
    def from_dashboard(cls, path=os.path.join("config", "dashboard.json")):
        """A source with its own client, from dashboard.json (for a job's
        child process, which must not share the webservice's client)."""
        import json
        from influxdb_client import InfluxDBClient
        with open(path) as f:
            dashboard = json.load(f)
        influx = dashboard["influx"]
        models = dashboard.get("models") or {}
        # Builds query long ranges; the library's default read timeout
        # (10 s) is meant for dashboard requests, not for these.
        timeout = float(models.get("query_timeout_sec", cls.QUERY_TIMEOUT_SEC))
        client = InfluxDBClient(url=influx["url"], token=influx["token"],
                                org=influx["org"], timeout=int(timeout * 1000))
        return cls(client, influx["org"], influx["bucket"],
                   chunk=models.get("query_chunk", cls.CHUNK))

    def bucket(self, node):
        return f"{self.bucket_prefix}_{node}"

    @property
    def models_bucket(self):
        return f"{self.bucket_prefix}_models"

    def model_output(self, model, output, view, start, stop, every):
        from app.util.influxdb import query_model_output
        labels = grid_labels(start, stop, every)
        step = _every_seconds(every)
        field, horizon = output_parts(output)
        start, stop = parse_time(start), parse_time(stop)
        points, generations = query_model_output(
            self.client, self.org, self.models_bucket, model, field, horizon_tag(horizon),
            horizon if view == "issued" else 0,
            start.to_pydatetime(), stop.to_pydatetime(), step)
        frame = pd.DataFrame(index=labels)
        if points:
            times = pd.DatetimeIndex([pd.Timestamp(t) for t, _ in points])
            times = times.tz_convert("UTC") if times.tz is not None else times.tz_localize("UTC")
            values = pd.Series([np.nan if v is None else float(v) for _, v in points], index=times)
            values = values[~values.index.duplicated(keep="last")]
            frame["value"] = values.reindex(labels)
        else:
            frame["value"] = np.nan
        frame = frame.astype(float)
        frame.attrs["generations"] = sorted(generations)
        return frame

    def binned(self, node, fields, start, stop, every, fn):
        from app.util.influxdb import query_binned
        _check_fn(fn)
        labels = grid_labels(start, stop, every)
        step = _every_seconds(every)
        piece = max(step, self.chunk - self.chunk % step)     # a whole number of bins
        start, stop = parse_time(start), parse_time(stop)
        raw = {f: [] for f in fields}
        a = start
        while a < stop:
            b = min(a + pd.Timedelta(seconds=piece), stop)
            part = query_binned(self.client, self.org, self.bucket(node), list(fields),
                                a.to_pydatetime(), b.to_pydatetime(), step, fn)
            for field, points in part.items():
                raw[field].extend(points)
            a = b
        frame = pd.DataFrame(index=labels)
        for field in fields:
            points = raw.get(field) or []
            if points:
                times = pd.DatetimeIndex([pd.Timestamp(t) for t, _ in points])
                times = times.tz_convert("UTC") if times.tz is not None \
                    else times.tz_localize("UTC")
                values = pd.Series([np.nan if v is None else float(v) for _, v in points],
                                   index=times)
                values = values[~values.index.duplicated(keep="last")]
                frame[field] = values.reindex(labels)
            else:
                frame[field] = np.nan
        return frame.astype(float)


# ---------------------------------------------------------------------- #
#  Files                                                                 #
# ---------------------------------------------------------------------- #
def _to_number(series):
    """Values as floats; "true"/"false" (a contact sensor) as 1.0/0.0."""
    if series.dtype == object:
        lowered = series.astype(str).str.strip().str.lower()
        mapped = lowered.map({"true": 1.0, "false": 0.0, "on": 1.0, "off": 0.0})
        numeric = pd.to_numeric(series, errors="coerce")
        return numeric.where(mapped.isna(), mapped).astype(float)
    if series.dtype == bool:
        return series.astype(float)
    return pd.to_numeric(series, errors="coerce").astype(float)


class FileSource:
    """
    Raw observations in long format (``time, field, value``), one table per
    node, binned with pandas.

    Args:
        observations (dict): ``{node: DataFrame}`` with columns ``time``
            (UTC, or ISO strings), ``field`` and ``value``. Or a callable
            ``node -> DataFrame | None`` that loads a node on demand.
        predictions (dict): ``{model id: DataFrame}`` with columns ``time``
            (the target time), ``horizon`` (seconds or a duration),
            ``field``, ``value`` and optionally ``generation``: what a model
            wrote to ``<prefix>_models``. Or a callable, as above.
    """

    def __init__(self, observations, predictions=None):
        self._loader = observations if callable(observations) else observations.get
        predictions = predictions or {}
        self._predictions = predictions if callable(predictions) else predictions.get
        self._cache = {}
        self._pcache = {}

    @classmethod
    def from_dir(cls, directory, predictions_dir=None):
        """``<directory>/<node>.csv`` or ``.csv.gz``: the demo's data/raw
        layout; predictions from ``<predictions_dir>/<model>.csv(.gz)``
        (``<directory>/models`` by default)."""
        def finder(folder):
            def load(name):
                for pattern in (f"{name}.csv.gz", f"{name}.csv"):
                    paths = glob.glob(os.path.join(folder, pattern))
                    if paths:
                        return pd.read_csv(paths[0])
                return None
            return load
        return cls(finder(directory), finder(predictions_dir or os.path.join(directory, "models")))

    def _model(self, model):
        if model not in self._pcache:
            df = self._predictions(model)
            if df is None or len(df) == 0:
                self._pcache[model] = None
            else:
                df = df.copy()
                df["time"] = pd.to_datetime(df["time"], utc=True)
                df["horizon"] = [h if isinstance(h, (int, np.integer)) else parse_duration(h)
                                 for h in df["horizon"]]
                df["value"] = pd.to_numeric(df["value"], errors="coerce")
                if "generation" not in df:
                    df["generation"] = 0
                self._pcache[model] = df.sort_values("time", kind="stable")
        return self._pcache[model]

    def add_predictions(self, model, rows):
        """
        Append what a model wrote (the execution's MemorySink: tests, the
        demo backfill), so later reads see it as they would in InfluxDB.

        Args:
            rows (DataFrame): ``time, horizon, field, value, generation``.
        """
        old = self._model(model)
        rows = rows.copy()
        rows["time"] = pd.to_datetime(rows["time"], utc=True)
        rows["horizon"] = [h if isinstance(h, (int, np.integer)) else parse_duration(h)
                           for h in rows["horizon"]]
        rows["value"] = pd.to_numeric(rows["value"], errors="coerce")
        if "generation" not in rows:
            rows["generation"] = 0
        both = rows if old is None else pd.concat([old, rows], ignore_index=True)
        self._pcache[model] = both.sort_values("time", kind="stable")

    def model_output(self, model, output, view, start, stop, every):
        labels = grid_labels(start, stop, every)
        step = _every_seconds(every)
        field, horizon = output_parts(output)
        start, stop = parse_time(start), parse_time(stop)
        shift = pd.Timedelta(seconds=horizon if view == "issued" else 0)
        df = self._model(model)
        if df is None:
            frame = _place([], [], labels, step)
            frame.attrs["generations"] = []
            return frame
        rows = df[(df["field"] == field) & (df["horizon"] == horizon)
                  & (df["time"] > start + shift) & (df["time"] <= stop + shift)]
        rows = rows[rows["value"].notna()]
        frame = _place(rows["time"] - shift, rows["value"], labels, step)
        frame.attrs["generations"] = sorted({int(g) for g in rows["generation"]})
        return frame

    def _node(self, node):
        """``{field: Series}`` of a node's observations, each sorted by time
        (so a window is two binary searches, not a scan of every row:
        the demo backfill reads a few hours of weeks of data at every tick)."""
        if node not in self._cache:
            df = self._loader(node)
            if df is None or len(df) == 0:
                self._cache[node] = None
            else:
                df = df[["time", "field", "value"]].copy()
                df["time"] = pd.to_datetime(df["time"], utc=True)
                df["value"] = _to_number(df["value"])
                df = df.sort_values("time", kind="stable")
                self._cache[node] = {str(field): rows.set_index("time")["value"].dropna()
                                     for field, rows in df.groupby("field", sort=False)}
        return self._cache[node]

    def binned(self, node, fields, start, stop, every, fn):
        _check_fn(fn)
        step = _every_seconds(every)
        labels = grid_labels(start, stop, every)
        start, stop = parse_time(start), parse_time(stop)
        frame = pd.DataFrame(index=labels)
        columns = self._node(node)
        for field in fields:
            series = None if columns is None else columns.get(field)
            if series is None:
                frame[field] = np.nan
                continue
            a, b = series.index.searchsorted([start, stop], side="left")
            series = series.iloc[a:b]
            if series.empty:
                frame[field] = np.nan
                continue
            # Windows [t - every, t) labelled at t: Flux's aggregateWindow.
            binned = series.resample(f"{step}s", closed="left", label="right",
                                     origin="epoch").agg(fn)
            frame[field] = binned.reindex(labels)
        return frame.astype(float)
