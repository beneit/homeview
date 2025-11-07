from dash import html, dcc, Output, Input, callback
import time
import subprocess
import os
import sys

def get_layout():
    uptime = subprocess.getoutput("uptime -p")
    return html.Div([
        html.H3("System Information"),
        html.P(f"System Uptime: {uptime}"),
        html.Button("Update System", id="update-btn", n_clicks=0),
        html.Div(id="update-status", style={"marginTop": "10px"})
    ])

@callback(
    Output("update-status", "children"),
    Input("update-btn", "n_clicks"),
    prevent_initial_call=True
)
def trigger_update(n_clicks):
    # Create the trigger file for the updater service
    trigger_file = os.path.join(os.path.dirname(sys.modules['__main__'].__file__), '.update_trigger')
    with open(trigger_file, "w") as f:
        f.write(str(time.time()))
    return "Update triggered — the system will restart shortly."