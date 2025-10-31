from dash import html, Input, Output


def register_models_tab(app):
    @app.callback(
        Output("tab-content", "children"),
        Input("tabs", "value"),
    )
    def render_tab(tab):
        if tab != "models":
            return []
        return html.Div(
            [
                html.H2("📈 Models", style={"text-align": "center"}),
                html.P("This section will host model training, evaluation, and live predictions."),
            ],
            style={"margin": "2em"},
        )