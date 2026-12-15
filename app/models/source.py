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
    """

    def __init__(self, observations):
        self._loader = observations if callable(observations) else observations.get
        self._cache = {}

    @classmethod
    def from_dir(cls, directory):
        """``<directory>/<node>.csv`` or ``.csv.gz``: the demo's data/raw layout."""
        def load(node):
            for pattern in (f"{node}.csv.gz", f"{node}.csv"):
                paths = glob.glob(os.path.join(directory, pattern))
                if paths:
                    return pd.read_csv(paths[0])
            return None
        return cls(load)

    def _node(self, node):
        if node not in self._cache:
            df = self._loader(node)
            if df is None or len(df) == 0:
                self._cache[node] = None
            else:
                df = df[["time", "field", "value"]].copy()
                df["time"] = pd.to_datetime(df["time"], utc=True)
                df["value"] = _to_number(df["value"])
                self._cache[node] = df.sort_values("time", kind="stable")
        return self._cache[node]

    def binned(self, node, fields, start, stop, every, fn):
        _check_fn(fn)
        step = _every_seconds(every)
        labels = grid_labels(start, stop, every)
        start, stop = parse_time(start), parse_time(stop)
        frame = pd.DataFrame(index=labels)
        df = self._node(node)
        for field in fields:
            if df is None:
                frame[field] = np.nan
                continue
            rows = df[(df["field"] == field) & (df["time"] >= start) & (df["time"] < stop)]
            series = rows.set_index("time")["value"].dropna()
            if series.empty:
                frame[field] = np.nan
                continue
            # Windows [t - every, t) labelled at t: Flux's aggregateWindow.
            binned = series.resample(f"{step}s", closed="left", label="right",
                                     origin="epoch").agg(fn)
            frame[field] = binned.reindex(labels)
        return frame.astype(float)
