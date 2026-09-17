"""
Dashboard tab: the time-series plot panel.

Design
------
A single ``dcc.Store`` ("time-range-store") is the one source of the displayed time window. Three things write to it:

    * the preset buttons (1H / 1D / 3D / 1W / 1M / All)   -> relative window
    * the editable start/end fields + "Apply" button      -> absolute window
    * zooming/panning any graph (Plotly ``relayoutData``)  -> absolute window

Every plot reads from the store, so they stay in sync: zoom one, they all move.
On every change the aggregation window is recomputed from the displayed span
(span / target_max_points), so a 1-week view is coarse but zooming to the last
two hours re-queries InfluxDB at full resolution. To avoid hard coding, the panel list, presets, default range and
downsample target all come from ``config/dashboard.json`` ("dashboard.plots").
"""

import logging
import warnings
from datetime import datetime, timedelta, timezone

import pytz
import pandas as pd
import plotly.graph_objects as go
from dash import html, dcc, Input, Output, State, ctx, no_update
from influxdb_client.client.warnings import MissingPivotFunction

warnings.simplefilter("ignore", MissingPivotFunction)

logger = logging.getLogger(__name__)

_RANGE_BAR_STYLE = {
    "display": "flex",
    "flexWrap": "wrap",
    "alignItems": "center",
    "gap": "8px",
    "marginBottom": "1em",
}
_BTN_STYLE = {
    "padding": "6px 12px",
    "cursor": "pointer",
    "border": "1px solid #444",
    "borderRadius": "6px",
    "background": "transparent",
    "color": "inherit",
}
_INPUT_STYLE = {
    "padding": "5px",
    "borderRadius": "6px",
    "border": "1px solid #444",
    "background": "transparent",
    "color": "inherit",
}


def get_layout(theme, cfg):
    """
    Build the dashboard tab layout from the "dashboard.plots" config block.

    Args:
        theme (str): plotly template name.
        cfg (dict): the "plots" sub-config (presets, panels, default_range, ...).
    """
    presets = cfg["presets"]
    panels = cfg["panels"]
    available_fields = cfg.get("available_fields", [])
    default_range = cfg.get("default_range", "-24h")
    refresh_ms = int(cfg.get("refresh_sec", 300)) * 1000

    preset_buttons = [
        html.Button(p["label"], id=f"preset-{i}", n_clicks=0, style=_BTN_STYLE)
        for i, p in enumerate(presets)
    ]

    range_bar = html.Div(
        preset_buttons
        + [
            html.Span("From", style={"marginLeft": "12px", "fontSize": "0.85em"}),
            dcc.Input(type="text", id="range-start-input", placeholder="YYYY-MM-DDTHH:MM", debounce=True, style={**_INPUT_STYLE, "width": "180px"}),
            html.Span("to", style={"fontSize": "0.85em"}),
            dcc.Input(type="text", id="range-end-input", placeholder="YYYY-MM-DDTHH:MM", debounce=True, style={**_INPUT_STYLE, "width": "180px"}),
            html.Button("Apply", id="range-apply", n_clicks=0, style=_BTN_STYLE),
        ],
        style=_RANGE_BAR_STYLE,
    )

    graphs = []
    for i, p in enumerate(panels):
        if p.get("selectable"):
            graphs.append(
                html.Div(
                    [
                        html.Div(
                            [
                                html.Label("Field: ", style={"marginRight": "8px"}),
                                dcc.Dropdown(
                                    id="field-dropdown",
                                    options=[{"label": f, "value": f} for f in available_fields],
                                    value=p["field"],
                                    clearable=False,
                                    style={"width": "240px", "color": "#000000"},
                                ),
                            ],
                            style={"display": "flex", "alignItems": "center", "marginBottom": "4px"},
                        ),
                        dcc.Graph(id=f"plot-{i}"),
                    ]
                )
            )
        else:
            graphs.append(dcc.Graph(id=f"plot-{i}"))

    return html.Div(
        [
            html.H2("🌡️ Environment Dashboard", style={"textAlign": "center"}),
            range_bar,
            *graphs,
            dcc.Store(id="time-range-store", data={"mode": "relative", "value": default_range}),
            dcc.Interval(id="update-interval", interval=refresh_ms, n_intervals=0),
        ]
    )


def _parse_relative_seconds(value):
    """'-24h' -> 86400 (seconds). Supports m/h/d/w."""
    units = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
    value = value.strip().lstrip("-")
    return int(value[:-1]) * units[value[-1]]


def register_dashboard_callbacks(app, client, sensors, org, theme, cfg):
    """
    Wire up the dashboard callbacks.

    Args:
        app: the Dash app.
        client: InfluxDBClient.
        sensors (dict): the sensor-role subset of DEVICE_CONFIG; each value needs
                        'name', 'bucket', 'read_interval_sec'.
        org (str): InfluxDB org.
        theme (str): plotly template.
        cfg (dict): the "plots" sub-config.
    """
    query_api = client.query_api()
    local_tz = pytz.timezone(cfg.get("timezone", "Europe/Berlin"))

    presets = cfg["presets"]
    panels = cfg["panels"]
    default_range = cfg.get("default_range", "-24h")
    target_points = int(cfg.get("target_max_points", 1500))

    n_presets = len(presets)
    n_panels = len(panels)

    # ---------- range resolution helpers ----------
    def _query_earliest_utc():
        """Earliest timestamp across all sensor buckets (for the 'All' preset)."""
        earliest = None
        for _node, c in sensors.items():
            bucket = c.get("bucket")
            if not bucket:
                continue
            q = (
                f'from(bucket: "{bucket}") |> range(start: 0) |> first() '
                f'|> keep(columns: ["_time"])'
            )
            try:
                tables = query_api.query(q, org=org)
                times = [rec.get_time() for t in tables for rec in t.records]
                if times:
                    cand = min(times)
                    earliest = cand if earliest is None else min(earliest, cand)
            except Exception as e:
                logger.debug(f"earliest lookup failed for {bucket}: {e}")
        return earliest

    def _resolve_window(store, resolve_all=True):
        """
        Turn the store into concrete bounds.

        Returns dict with:
            flux_start / flux_stop : strings to drop straight into Flux range()
                                     (flux_stop None -> Flux defaults to now())
            abs_start / abs_stop   : tz-aware UTC datetimes (for axis pinning)
            span_seconds           : displayed span, drives aggregation
        """
        now = datetime.now(timezone.utc)
        store = store or {"mode": "relative", "value": default_range}

        if store.get("mode") == "absolute":
            start = datetime.strptime(store["start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            stop = datetime.strptime(store["stop"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            return {
                "flux_start": store["start"],
                "flux_stop": store["stop"],
                "abs_start": start,
                "abs_stop": stop,
                "span_seconds": max((stop - start).total_seconds(), 1.0),
            }

        value = store.get("value", default_range)
        if value in ("0", "all"):
            earliest = _query_earliest_utc() if resolve_all else None
            start = earliest if earliest is not None else now - timedelta(days=30)
            return {
                "flux_start": "0",
                "flux_stop": None,
                "abs_start": start,
                "abs_stop": now,
                "span_seconds": max((now - start).total_seconds(), 1.0),
            }

        span = _parse_relative_seconds(value)
        return {
            "flux_start": value,
            "flux_stop": None,
            "abs_start": now - timedelta(seconds=span),
            "abs_stop": now,
            "span_seconds": span,
        }

    # ---------- local <-> utc string helpers ----------
    def _local_input_to_utc_iso(s):
        """'2025-06-18T10:30' (local wall clock) -> '...Z' UTC iso."""
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                naive = datetime.strptime(s, fmt)
                break
            except ValueError:
                naive = None
        if naive is None:
            raise ValueError(f"unparseable datetime-local value: {s}")
        aware = local_tz.localize(naive)
        return aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _plotly_range_to_utc_iso(s):
        """Plotly relayout range value (naive local string) -> '...Z' UTC iso."""
        naive = pd.to_datetime(s).to_pydatetime().replace(tzinfo=None)
        aware = local_tz.localize(naive)
        return aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _utc_iso_to_local_input(iso):
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.astimezone(local_tz).strftime("%Y-%m-%dT%H:%M")

    def _approx_equal_iso(a, b, tol_seconds=2):
        try:
            da = datetime.strptime(a, "%Y-%m-%dT%H:%M:%SZ")
            db = datetime.strptime(b, "%Y-%m-%dT%H:%M:%SZ")
            return abs((da - db).total_seconds()) <= tol_seconds
        except (TypeError, ValueError):
            return False

    # ---------- callback 1: anything that changes the window -> store ----------
    @app.callback(
        Output("time-range-store", "data"),
        [Input(f"preset-{i}", "n_clicks") for i in range(n_presets)]
        + [Input(f"plot-{i}", "relayoutData") for i in range(n_panels)]
        + [Input("range-apply", "n_clicks")],
        State("range-start-input", "value"),
        State("range-end-input", "value"),
        State("time-range-store", "data"),
        prevent_initial_call=True,
    )
    def set_range(*args):
        trig = ctx.triggered_id
        start_in, end_in, current = args[-3], args[-2], args[-1]

        # preset button
        if isinstance(trig, str) and trig.startswith("preset-"):
            idx = int(trig.split("-")[1])
            return {"mode": "relative", "value": presets[idx]["value"]}

        # manual entry committed via Apply
        if trig == "range-apply":
            if not start_in or not end_in:
                return no_update
            try:
                return {
                    "mode": "absolute",
                    "start": _local_input_to_utc_iso(start_in),
                    "stop": _local_input_to_utc_iso(end_in),
                }
            except ValueError:
                return no_update

        # zoom / pan / reset on a graph
        if isinstance(trig, str) and trig.startswith("plot-"):
            relayout = ctx.triggered[0]["value"]
            if not relayout:
                return no_update
            # double-click autoscale -> back to the default preset
            if relayout.get("xaxis.autorange"):
                return {"mode": "relative", "value": default_range}
            r0 = relayout.get("xaxis.range[0]")
            r1 = relayout.get("xaxis.range[1]")
            if r0 is None or r1 is None:
                rng = relayout.get("xaxis.range")
                if rng:
                    r0, r1 = rng[0], rng[1]
            if r0 is None or r1 is None:
                return no_update
            try:
                start_iso = _plotly_range_to_utc_iso(r0)
                stop_iso = _plotly_range_to_utc_iso(r1)
            except (ValueError, TypeError):
                return no_update
            # guard against the echo from us re-pinning the axis
            if current and current.get("mode") == "absolute":
                if _approx_equal_iso(current.get("start"), start_iso) and _approx_equal_iso(
                    current.get("stop"), stop_iso
                ):
                    return no_update
            return {"mode": "absolute", "start": start_iso, "stop": stop_iso}

        return no_update

    # ---------- callback 2: store -> editable date fields (display) ----------
    @app.callback(
        Output("range-start-input", "value"),
        Output("range-end-input", "value"),
        Input("time-range-store", "data"),
    )
    def reflect_range(store):
        # cheap resolve: don't hit InfluxDB just to fill the boxes on 'All'
        win = _resolve_window(store, resolve_all=False)
        start_local = win["abs_start"].astimezone(local_tz).strftime("%Y-%m-%dT%H:%M")
        stop_local = win["abs_stop"].astimezone(local_tz).strftime("%Y-%m-%dT%H:%M")
        if store and store.get("mode") == "relative" and store.get("value") in ("0", "all"):
            start_local = ""  # earliest is unknown without a query
        return start_local, stop_local

    # ---------- query helper ----------
    def _query_bucket(bucket, fields_needed, win, read_interval):
        field_filter = " or ".join([f'r._field == "{f}"' for f in fields_needed])
        if win["flux_stop"]:
            rng = f'range(start: {win["flux_start"]}, stop: {win["flux_stop"]})'
        else:
            rng = f'range(start: {win["flux_start"]})'

        agg_seconds = int(win["span_seconds"] // target_points)
        query = (
            f'from(bucket: "{bucket}")\n'
            f'  |> {rng}\n'
            f'  |> filter(fn: (r) => {field_filter})'
        )
        if agg_seconds >= 1 and agg_seconds > 1.5 * read_interval:
            query += f'\n  |> aggregateWindow(every: {agg_seconds}s, fn: mean, createEmpty: false)'

        df = query_api.query_data_frame(org=org, query=query)
        if isinstance(df, list):
            if not df:
                return None
            df = pd.concat(df)
        if df is None or df.empty:
            return None
        # convert to naive local time so it lines up with the pinned axis range
        df["_time"] = pd.to_datetime(df["_time"]).dt.tz_convert(local_tz).dt.tz_localize(None)
        return df

    # ---------- callback 3: store / interval / field -> all figures ----------
    @app.callback(
        [Output(f"plot-{i}", "figure") for i in range(n_panels)],
        Input("time-range-store", "data"),
        Input("update-interval", "n_intervals"),
        Input("field-dropdown", "value"),
    )
    def render_plots(store, _n, picked_field):
        win = _resolve_window(store, resolve_all=True)

        # one query per bucket fetching every field any panel needs
        needed = set()
        for p in panels:
            needed.add(picked_field if p.get("selectable") else p["field"])
        needed.discard(None)

        per_bucket = {}
        for node, c in sensors.items():
            bucket = c.get("bucket")
            if not bucket:
                continue
            try:
                df = _query_bucket(bucket, needed, win, c.get("read_interval_sec", 5))
            except Exception as e:
                logger.error(f"query failed for {node}: {e}")
                df = None
            per_bucket[node] = (c.get("name", node), df)

        x_range = [
            win["abs_start"].astimezone(local_tz).replace(tzinfo=None),
            win["abs_stop"].astimezone(local_tz).replace(tzinfo=None),
        ]

        figures = []
        for p in panels:
            field = picked_field if p.get("selectable") else p["field"]
            fig = go.Figure()
            for _node, (name, df) in per_bucket.items():
                if df is None or "_field" not in df:
                    continue
                sub = df[df["_field"] == field]
                if sub.empty:
                    continue
                fig.add_trace(
                    go.Scattergl(
                        x=sub["_time"], y=sub["_value"], mode="lines", name=name
                    )
                )
            unit = p.get("unit", "")
            title = f'{p["title"]} ({unit})' if unit else p["title"]
            fig.update_layout(
                title=title,
                template=theme,
                height=320,
                margin={"l": 50, "r": 20, "t": 40, "b": 30},
                yaxis_title=unit,
                uirevision="keep",
            )
            fig.update_xaxes(range=x_range)
            figures.append(fig)

        return figures
