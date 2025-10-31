from dash import html, dcc, Input, Output
import plotly.graph_objects as go
import pandas as pd


def register_dashboard_tab(app, client, sensors, org, bucket_prefix, theme):
    query_api = client.query_api()

    @app.callback(
        Output("tab-content", "children"),
        Input("tabs", "value"),
    )
    def render_tab(tab):
        if tab != "dashboard":
            return []

        return html.Div(
            [
                html.H2("🏠 Environment Dashboard", style={"text-align": "center"}),
                html.Label("Select time range:"),
                dcc.Dropdown(
                    id="time-range",
                    options=[
                        {"label": "Last 10 minutes", "value": "-10m"},
                        {"label": "Last 1 hour", "value": "-1h"},
                        {"label": "Last 6 hours", "value": "-6h"},
                        {"label": "Last 24 hours", "value": "-24h"},
                    ],
                    value="-1h",
                    clearable=False,
                    style={"width": "200px", "color": "#000000"},
                ),
                dcc.Graph(id="temperature-graph"),
                dcc.Graph(id="humidity-graph"),
                dcc.Interval(id="update-interval", interval=10_000, n_intervals=0),
            ],
            style={"margin": "2em"},
        )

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
            for key, sdata in sensors.items():
                s_name = sdata["name"]
                bucket = f"{bucket_prefix}_{s_name.replace(' ', '_')}"

                query = f"""
                from(bucket: "{bucket}")
                  |> range(start: {time_range})
                  |> filter(fn: (r) => r._measurement == "readings")
                  |> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value")
                """

                df = query_api.query_data_frame(org=org, query=query)
                if df.empty:
                    continue

                df["_time"] = pd.to_datetime(df["_time"])

                # Plot temperature if available
                if "Temperature" in df.columns:
                    temp_fig.add_trace(
                        go.Scatter(
                            x=df["_time"],
                            y=df["Temperature"],
                            mode="lines+markers",
                            name=s_name,
                        )
                    )

                # Plot humidity if available
                if "Humidity" in df.columns:
                    hum_fig.add_trace(
                        go.Scatter(
                            x=df["_time"],
                            y=df["Humidity"],
                            mode="lines+markers",
                            name=s_name,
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
            temp_fig.add_annotation(text=f"Error loading temperature data: {e}", showarrow=False)
            hum_fig.add_annotation(text=f"Error loading humidity data: {e}", showarrow=False)

        return temp_fig, hum_fig