"""
Sensors tab: status overview for all configured sensors.

Shows a table with one row per sensor (key, name, type, last signal, battery).
Clicking a row reveals a detail panel with the latest value for every
measurement defined in devices.json for that sensor.
"""

import logging
from datetime import datetime, timezone, timedelta

import pytz
from dash import html, dcc, Input, Output, State, dash_table, no_update

from app.automation.schema import bool_labels
from app.util.influxdb import get_latest_reading

logger = logging.getLogger(__name__)

# How far back to look for the "last seen" timestamp and latest values.
LOOKBACK = "-24h"
# Sensors not heard from in this many minutes are shown as inactive.
STALE_MINUTES = 15


def _battery_value(readings, measurements):
    """
    Return the battery reading (value, unit) or (None, None).
    Handles both BLE ("Battery") and zigbee ("battery") naming.
    """
    for field, unit in measurements.items():
        if field.lower() == "battery":
            entry = readings.get(field)
            if entry:
                return entry["value"], unit
    return None, None


def _format_time(iso_str, local_tz):
    """ISO-8601 UTC string -> human-friendly local time string, or '—'."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        local = dt.astimezone(local_tz)
        return local.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return iso_str


def _is_stale(iso_str):
    """Return True if iso_str is older than STALE_MINUTES or missing."""
    if not iso_str:
        return True
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt) > timedelta(minutes=STALE_MINUTES)
    except Exception:
        return True


def get_layout():
    return html.Div(
        [
            html.H2("📡 Sensors", style={"textAlign": "center", "marginBottom": "0.5em"}),
            dcc.Interval(id="sensors-interval", interval=30_000, n_intervals=0),

            # Main status table
            dash_table.DataTable(
                id="sensors-table",
                columns=[
                    {"name": "Key",     "id": "key"},
                    {"name": "Name",    "id": "name"},
                    {"name": "Type",    "id": "type"},
                    {"name": "Last",    "id": "last"},
                    {"name": "Battery", "id": "battery"},
                ],
                data=[],
                row_selectable="single",
                selected_rows=[],
                style_table={"overflowX": "auto"},
                style_cell={
                    "backgroundColor": "transparent",
                    "color": "inherit",
                    "border": "1px solid #444",
                    "padding": "8px 12px",
                    "fontFamily": "inherit",
                    "fontSize": "0.9em",
                },
                style_header={
                    "backgroundColor": "#222",
                    "fontWeight": "bold",
                    "border": "1px solid #555",
                },
                style_data_conditional=[
                    # Active rows
                    {
                        "if": {"filter_query": '{active} = "true"'},
                        "color": "#e0e0e0",
                    },
                    # Inactive / stale rows – dim them
                    {
                        "if": {"filter_query": '{active} = "false"'},
                        "color": "#888",
                    },
                    # Highlight selected row
                    {
                        "if": {"state": "selected"},
                        "backgroundColor": "#2a2a2a",
                        "border": "1px solid #888",
                    },
                ],
                # Hidden column used only for conditional styling
                hidden_columns=["active"],
            ),

            # Detail panel – shown when a row is selected
            html.Div(id="sensors-detail", style={"marginTop": "1.5em"}),
        ]
    )


def register_sensors_callbacks(app, client, sensor_config, influx_org, timezone_str="Europe/Berlin"):
    local_tz = pytz.timezone(timezone_str)

    # ------------------------------------------------------------------ #
    #  Callback 1: refresh the table rows on interval / tab load          #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output("sensors-table", "data"),
        Input("sensors-interval", "n_intervals"),
    )
    def refresh_table(_n):
        rows = []
        for key, cfg in sensor_config.items():
            fields = list(cfg.get("measurements", {}).keys())
            bucket = cfg.get("bucket")
            if not bucket or not fields:
                continue

            readings = get_latest_reading(client, influx_org, bucket, fields, LOOKBACK)

            # Latest timestamp across all fields
            times = [r["time"] for r in readings.values() if r.get("time")]
            latest_time = max(times) if times else None

            bat_val, bat_unit = _battery_value(readings, cfg.get("measurements", {}))
            battery_str = "—"
            if bat_val is not None:
                # BLE battery is raw 12-bit ADC; zigbee is already %; show raw for 12BitADC
                battery_str = f"{bat_val:.0f} {bat_unit}" if bat_unit != "12BitADC" else f"{bat_val:.0f}"

            rows.append({
                "key":     key,
                "name":    cfg.get("name", key),
                "type":    cfg.get("type", "—"),
                "last":    _format_time(latest_time, local_tz),
                "battery": battery_str,
                "active":  "false" if _is_stale(latest_time) else "true",
            })

        return rows

    # ------------------------------------------------------------------ #
    #  Callback 2: render detail panel for the selected row               #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output("sensors-detail", "children"),
        Input("sensors-table", "selected_rows"),
        State("sensors-table", "data"),
    )
    def show_detail(selected_rows, table_data):
        if not selected_rows or not table_data:
            return html.Div(
                "Select a sensor to see its latest measurements.",
                style={"color": "#888", "fontStyle": "italic"},
            )

        row = table_data[selected_rows[0]]
        key = row["key"]
        cfg = sensor_config.get(key, {})
        measurements = cfg.get("measurements", {})
        bucket = cfg.get("bucket")

        if not bucket or not measurements:
            return html.Div("No measurement config found for this sensor.", style={"color": "#888"})

        fields = list(measurements.keys())
        readings = get_latest_reading(client, influx_org, bucket, fields, LOOKBACK)

        cards = []
        for field, unit in measurements.items():
            entry = readings.get(field)
            if entry:
                value = entry["value"]
                time_str = _format_time(entry["time"], local_tz)
                # Format numeric values nicely
                if isinstance(value, float):
                    display_val = f"{value:.2f}"
                elif isinstance(value, bool):
                    # Not "closed" if value else "open": which boolean a
                    # contact sensor reports for a shut window depends on the
                    # device and on how its magnet was mounted, so the labels
                    # belong to the device. Hardcoding them here made this tab
                    # and the automations editor capable of disagreeing about
                    # the same reading, which is exactly what happened.
                    display_val = bool_labels(cfg, field)[value]
                else:
                    display_val = str(value)
                value_str = f"{display_val} {unit}" if unit not in ("bool", "count", "lqi", "12BitADC") else display_val
                sub = time_str
                color = "#e0e0e0"
            else:
                value_str = "—"
                sub = "no data"
                color = "#888"

            cards.append(
                html.Div(
                    [
                        html.Div(field, style={"fontSize": "0.75em", "color": "#aaa", "marginBottom": "2px"}),
                        html.Div(value_str, style={"fontSize": "1.3em", "fontWeight": "bold", "color": color}),
                        html.Div(sub, style={"fontSize": "0.7em", "color": "#666", "marginTop": "2px"}),
                    ],
                    style={
                        "backgroundColor": "#1e1e1e",
                        "border": "1px solid #333",
                        "borderRadius": "8px",
                        "padding": "12px 16px",
                        "minWidth": "130px",
                    },
                )
            )

        return html.Div(
            [
                html.H4(
                    f"{cfg.get('name', key)} — measurements",
                    style={"marginBottom": "0.75em"},
                ),
                html.Div(
                    cards,
                    style={
                        "display": "flex",
                        "flexWrap": "wrap",
                        "gap": "12px",
                    },
                ),
            ]
        )
