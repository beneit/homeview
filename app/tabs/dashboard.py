import pytz
import logging
from dash import html, dcc, Input, Output
import plotly.graph_objects as go
import pandas as pd


local_tz = pytz.timezone("Europe/Berlin")


def get_layout(theme, client, sensors, org):
    return html.Div(
        [
            html.H2("🌡️ Environment Dashboard", style={"textAlign": "center"}),
            html.Label("Select time range:"),
            dcc.Dropdown(
                id="time-range",
                options=[
                    {"label": "Last 10 minutes", "value": "-10m"},
                    {"label": "Last 1 hour", "value": "-1h"},
                    {"label": "Last 24 hours", "value": "-24h"},
                    {"label": "Last 7 days", "value": "-168h"},
                ],
                value="-24h",
                clearable=False,
                style={"width": "200px", "color": "#000000"},
            ),
            dcc.Graph(id="temperature-graph"),
            dcc.Graph(id="humidity-graph"),
            dcc.Interval(id="update-interval", interval=300000, n_intervals=0),
        ]
    )


def register_dashboard_callbacks(app, client, sensors, org, theme):
    query_api = client.query_api()

    @app.callback(
        Output("temperature-graph", "figure"),
        Output("humidity-graph", "figure"),
        Input("update-interval", "n_intervals"),
        Input("time-range", "value"),
    )
    def update_graphs(_, time_range):
        temp_fig = go.Figure()
        hum_fig = go.Figure()

        try:
            for node, cfg in sensors.items():
                name = cfg["name"]
                bucket = cfg["bucket"]

                query = f"""
                from(bucket: "{bucket}")
                  |> range(start: {time_range})
                  |> filter(fn: (r) => r._field == "Temperature" or r._field == "Humidity")
                """

                df = query_api.query_data_frame(org=org, query=query)
                if isinstance(df, list):
                    if not df:  # Handle case of an empty list
                        continue
                    df = pd.concat(df)
                if df.empty:
                    continue

                df["_time"] = pd.to_datetime(df["_time"]).dt.tz_convert(local_tz)

                if "Temperature" in df['_field'].values:
                    temp_df = df[df["_field"] == "Temperature"]
                    temp_fig.add_trace(
                        go.Scatter(
                            x=temp_df["_time"],
                            y=temp_df["_value"],
                            mode="lines+markers",
                            name=name,
                        )
                    )
                
                if "Humidity" in df['_field'].values:
                    hum_df = df[df["_field"] == "Humidity"]
                    hum_fig.add_trace(
                        go.Scatter(
                            x=hum_df["_time"],
                            y=hum_df["_value"],
                            mode="lines+markers",
                            name=name,
                        )
                    )

            temp_fig.update_layout(
                title="Temperature (°C)",
                xaxis_title="Time",
                yaxis_title="°C",
                template=theme,
                height=400,
            )
            hum_fig.update_layout(
                title="Humidity (%)",
                xaxis_title="Time",
                yaxis_title="%",
                template=theme,
                height=400,
            )

        except Exception as e:
            logging.error(f"Error in update_graphs callback: {e}")
            temp_fig.add_annotation(text=f"Error loading temperature data: {e}", showarrow=False)
            hum_fig.add_annotation(text=f"Error loading humidity data: {e}", showarrow=False)

        return temp_fig, hum_fig
