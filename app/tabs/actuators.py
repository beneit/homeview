"""
Actuators tab: live control and status for switchable Zigbee devices.

Every row is one actuator from ``config/devices.json`` (``"role": "actuator"``)
rendered as a switch-style button:

    green  "ON"       -> powered, click to turn off
    grey   "OFF"      -> not powered, click to turn on
    dimmed "OFFLINE"  -> unreachable, button disabled

State comes from the shared :class:`~app.util.zigbee.ZigbeeClient` cache, which
is fed by Zigbee2MQTT. Because Zigbee2MQTT republishes a device's state on
*every* change, the display is correct no matter what caused the change -- this
tab, the Zigbee remote, or someone pressing the button on the plug itself.

Below the actuators, a small read-only panel lists the configured remotes and
the last button press seen from each, which makes it easy to check that a new
mapping in devices.json actually fires.
"""

import logging
import time
from datetime import datetime

import pytz
from dash import html, dcc, Input, Output, State, ALL, ctx, no_update

logger = logging.getLogger(__name__)

# The cache is in memory, so polling it is nearly free -- refresh briskly.
REFRESH_MS = 2000
# If Zigbee2MQTT's availability feature is off, treat silence this long as offline.
STALE_AFTER_SECONDS = 15 * 60

_CARD_STYLE = {
    "display": "flex",
    "alignItems": "center",
    "justifyContent": "space-between",
    "gap": "16px",
    "backgroundColor": "#1e1e1e",
    "border": "1px solid #333",
    "borderRadius": "10px",
    "padding": "14px 18px",
    "marginBottom": "10px",
}

_BTN_BASE = {
    "minWidth": "110px",
    "padding": "10px 18px",
    "borderRadius": "999px",
    "fontWeight": "bold",
    "fontSize": "0.95em",
    "letterSpacing": "0.05em",
    "transition": "background-color 120ms ease, border-color 120ms ease",
}

_BTN_ON = _BTN_BASE | {
    "backgroundColor": "#1d6b42",
    "border": "1px solid #34a866",
    "color": "#eafff2",
    "cursor": "pointer",
}
_BTN_OFF = _BTN_BASE | {
    "backgroundColor": "transparent",
    "border": "1px solid #555",
    "color": "#b0b0b0",
    "cursor": "pointer",
}
_BTN_OFFLINE = _BTN_BASE | {
    "backgroundColor": "#161616",
    "border": "1px dashed #3a3a3a",
    "color": "#5f5f5f",
    "cursor": "not-allowed",
}
_BTN_UNKNOWN = _BTN_BASE | {
    "backgroundColor": "transparent",
    "border": "1px solid #444",
    "color": "#777",
    "cursor": "pointer",
}


def _actuators(device_config):
    return [(k, c) for k, c in device_config.items()
            if c.get("role") == "actuator" and c.get("enabled", True)]


def _remotes(device_config):
    return [(k, c) for k, c in device_config.items()
            if c.get("role") == "remote" and c.get("enabled", True)]


def _ago(ts, local_tz):
    if not ts:
        return "never"
    delta = time.time() - ts
    if delta < 60:
        return f"{int(delta)}s ago"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    stamp = datetime.fromtimestamp(ts, local_tz)
    return stamp.strftime("%d.%m. %H:%M")


def get_layout(device_config):
    actuators = _actuators(device_config)
    remotes = _remotes(device_config)

    if not actuators and not remotes:
        return html.Div(
            [
                html.H2("🔌 Actuators", style={"textAlign": "center", "marginBottom": "0.5em"}),
                html.P(
                    "No actuators configured yet. Pair a smart plug and add it to "
                    "config/devices.json with \"role\": \"actuator\" — see manual/DEVICE_SETUP.md.",
                    style={"color": "#888", "fontStyle": "italic", "textAlign": "center"},
                ),
            ]
        )

    rows = []
    for key, cfg in actuators:
        rows.append(
            html.Div(
                [
                    html.Div(
                        [
                            html.Div(cfg.get("name", key),
                                     style={"fontSize": "1.05em", "fontWeight": "600"}),
                            html.Div(id={"type": "act-meta", "index": key},
                                     style={"fontSize": "0.78em", "color": "#888", "marginTop": "3px"}),
                        ]
                    ),
                    html.Button(
                        "…",
                        id={"type": "act-btn", "index": key},
                        n_clicks=0,
                        style=_BTN_UNKNOWN,
                    ),
                ],
                style=_CARD_STYLE,
            )
        )

    children = [
        html.H2("🔌 Actuators", style={"textAlign": "center", "marginBottom": "0.5em"}),
        dcc.Interval(id="actuators-interval", interval=REFRESH_MS, n_intervals=0),
        dcc.Store(id="act-tick", data=0),
        html.Div(id="actuators-connection",
                 style={"textAlign": "center", "fontSize": "0.8em", "marginBottom": "1em"}),
        html.Div(rows),
    ]

    if remotes:
        children += [
            html.H4("Remotes", style={"marginTop": "2em", "marginBottom": "0.5em", "color": "#aaa"}),
            html.Div(
                "Read-only. Button mappings live on each remote's \"actions\" block in devices.json "
                "and are executed by recorder.py.",
                style={"fontSize": "0.78em", "color": "#666", "marginBottom": "0.8em"},
            ),
            html.Div(id="remotes-panel"),
        ]

    return html.Div(children)


def register_actuators_callbacks(app, zigbee_client, device_config, timezone_str="Europe/Berlin"):
    local_tz = pytz.timezone(timezone_str)

    # ------------------------------------------------------------------ #
    #  Callback 1: a click toggles the plug                              #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output("act-tick", "data"),
        Input({"type": "act-btn", "index": ALL}, "n_clicks"),
        State("act-tick", "data"),
        prevent_initial_call=True,
    )
    def toggle_actuator(_clicks, tick):
        trigger = ctx.triggered_id
        if not isinstance(trigger, dict):
            return no_update
        key = trigger.get("index")
        if key not in device_config:
            return no_update
        # Wait briefly for Zigbee2MQTT to confirm, so the re-render below shows
        # the real new state rather than an optimistic guess.
        zigbee_client.publish_set(node=key, payload={"state": "TOGGLE"}, wait_for_ack=1.0)
        return (tick or 0) + 1

    # ------------------------------------------------------------------ #
    #  Callback 2: re-render every button from the live state cache      #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output({"type": "act-btn", "index": ALL}, "children"),
        Output({"type": "act-btn", "index": ALL}, "style"),
        Output({"type": "act-btn", "index": ALL}, "disabled"),
        Output({"type": "act-meta", "index": ALL}, "children"),
        Output("actuators-connection", "children"),
        Output("actuators-connection", "style"),
        Input("actuators-interval", "n_intervals"),
        Input("act-tick", "data"),
    )
    def refresh_actuators(_n, _tick):
        # Output order follows the order Dash matched the components in, so read
        # the keys back out of the callback context instead of assuming config order.
        keys = [o["id"]["index"] for o in ctx.outputs_list[0]]

        labels, styles, disabled, metas = [], [], [], []
        for key in keys:
            snap = zigbee_client.snapshot(key)
            state = snap["state"]
            online = zigbee_client.is_online(key, stale_after=STALE_AFTER_SECONDS)
            raw_state = str(state.get("state", "")).upper()

            if online is False:
                labels.append("OFFLINE")
                styles.append(_BTN_OFFLINE)
                disabled.append(True)
            elif raw_state == "ON":
                labels.append("ON")
                styles.append(_BTN_ON)
                disabled.append(False)
            elif raw_state == "OFF":
                labels.append("OFF")
                styles.append(_BTN_OFF)
                disabled.append(False)
            else:
                labels.append("—")
                styles.append(_BTN_UNKNOWN)
                disabled.append(False)

            bits = []
            power = state.get("power")
            if isinstance(power, (int, float)):
                bits.append(f"{power:.1f} W")
            voltage = state.get("voltage")
            if isinstance(voltage, (int, float)):
                bits.append(f"{voltage:.0f} V")
            energy = state.get("energy")
            if isinstance(energy, (int, float)):
                bits.append(f"{energy:.2f} kWh")
            lqi = state.get("linkquality")
            if isinstance(lqi, (int, float)):
                bits.append(f"lqi {lqi:.0f}")
            bits.append(_ago(snap["last_seen"], local_tz))
            metas.append(" · ".join(bits))

        if zigbee_client.connected:
            conn_text = ""
            conn_style = {"display": "none"}
        else:
            conn_text = "⚠ Not connected to Zigbee2MQTT — control and status are unavailable."
            conn_style = {"textAlign": "center", "fontSize": "0.8em",
                          "color": "#e08a5a", "marginBottom": "1em"}

        return labels, styles, disabled, metas, conn_text, conn_style

    # ------------------------------------------------------------------ #
    #  Callback 3: remote panel (last seen button press per remote)      #
    # ------------------------------------------------------------------ #
    remotes = _remotes(device_config)
    if not remotes:
        return

    @app.callback(
        Output("remotes-panel", "children"),
        Input("actuators-interval", "n_intervals"),
    )
    def refresh_remotes(_n):
        cards = []
        for key, cfg in remotes:
            snap = zigbee_client.snapshot(key)
            state = snap["state"]
            action = state.get("action") or "—"
            battery = state.get("battery")
            battery_str = f"{battery:.0f} %" if isinstance(battery, (int, float)) else "—"
            n_mapped = len(cfg.get("actions", {}))
            online = zigbee_client.is_online(key)
            dot = "#34a866" if online is not False else "#7a4040"

            cards.append(
                html.Div(
                    [
                        html.Div(
                            [
                                html.Span("●", style={"color": dot, "marginRight": "8px"}),
                                html.Span(cfg.get("name", key), style={"fontWeight": "600"}),
                            ]
                        ),
                        html.Div(
                            f"last action: {action} · {_ago(snap['last_seen'], local_tz)} · "
                            f"battery {battery_str} · {n_mapped} mapped",
                            style={"fontSize": "0.78em", "color": "#888"},
                        ),
                    ],
                    style=_CARD_STYLE | {"display": "block"},
                )
            )
        return cards
