from dash import html


def get_models_layout():
    return html.Div(
        [
            html.H2("📈 Models", style={"textAlign": "center"}),
            html.P("This section will host model training, evaluation, and live predictions."),
        ],
        style={"margin": "2em"},
    )