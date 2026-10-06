"""
Shared look and feel for the tab modules.

The Actuators tab defines the project's visual vocabulary for "a thing with a
state you can switch": a card with a name on the left and a pill-shaped button
on the right, green when on, outlined when off, dashed when unreachable.
Automations are the same kind of object from the user's point of view, so they
get the same card and the same pill.

These constants started out private to ``actuators.py``. They live here because
``actuators.py`` imports ``automations.py`` to embed the automations section,
so ``automations.py`` cannot import back from it without a cycle.

Styles are plain dicts, combined with ``|`` as elsewhere in the project, so a
caller can always override one property without copying the whole thing.
"""

import time
from datetime import datetime

# ---------------------------------------------------------------------- #
#  Colours                                                               #
# ---------------------------------------------------------------------- #
COLOR_CARD_BG = "#1e1e1e"
COLOR_CARD_BORDER = "#333"
COLOR_TEXT = "#e0e0e0"
COLOR_MUTED = "#888"
COLOR_FAINT = "#666"
COLOR_GREEN = "#34a866"
COLOR_GREEN_DIM = "#1d6b42"
COLOR_AMBER = "#e08a5a"
COLOR_RED = "#c75450"

CARD_STYLE = {
    "display": "flex",
    "alignItems": "center",
    "justifyContent": "space-between",
    "gap": "16px",
    "backgroundColor": COLOR_CARD_BG,
    "border": f"1px solid {COLOR_CARD_BORDER}",
    "borderRadius": "10px",
    "padding": "14px 18px",
    "marginBottom": "10px",
}

BTN_BASE = {
    "minWidth": "110px",
    "padding": "10px 18px",
    "borderRadius": "999px",
    "fontWeight": "bold",
    "fontSize": "0.95em",
    "letterSpacing": "0.05em",
    "transition": "background-color 120ms ease, border-color 120ms ease",
}

BTN_ON = BTN_BASE | {
    "backgroundColor": COLOR_GREEN_DIM,
    "border": f"1px solid {COLOR_GREEN}",
    "color": "#eafff2",
    "cursor": "pointer",
}
BTN_OFF = BTN_BASE | {
    "backgroundColor": "transparent",
    "border": "1px solid #555",
    "color": "#b0b0b0",
    "cursor": "pointer",
}
BTN_OFFLINE = BTN_BASE | {
    "backgroundColor": "#161616",
    "border": "1px dashed #3a3a3a",
    "color": "#5f5f5f",
    "cursor": "not-allowed",
}
BTN_UNKNOWN = BTN_BASE | {
    "backgroundColor": "transparent",
    "border": "1px solid #444",
    "color": "#777",
    "cursor": "pointer",
}

# A quieter, square-ish button for secondary card actions (Run now, Edit).
BTN_SUBTLE = {
    "padding": "6px 12px",
    "borderRadius": "6px",
    "backgroundColor": "transparent",
    "border": "1px solid #3a3a3a",
    "color": COLOR_MUTED,
    "fontSize": "0.8em",
    "cursor": "pointer",
}
BTN_SUBTLE_DISABLED = BTN_SUBTLE | {
    "border": "1px dashed #2e2e2e",
    "color": "#4a4a4a",
    "cursor": "not-allowed",
}

# A small square button for the reorder arrows, stacked two high so the pair
# takes no more width than one of the other card buttons.
BTN_ARROW = {
    "padding": "0 6px",
    "lineHeight": "1.1",
    "fontSize": "0.7em",
    "backgroundColor": "transparent",
    "border": "1px solid #3a3a3a",
    "borderRadius": "4px",
    "color": COLOR_MUTED,
    "cursor": "pointer",
}
BTN_ARROW_DISABLED = BTN_ARROW | {
    "border": "1px solid #262626",
    "color": "#3a3a3a",
    "cursor": "default",
}

# Banner shown above a list when something is wrong with the whole section.
BANNER_HIDDEN = {"display": "none"}
BANNER_WARN = {
    "textAlign": "center",
    "fontSize": "0.8em",
    "color": COLOR_AMBER,
    "marginBottom": "1em",
}
BANNER_ERROR = BANNER_WARN | {
    "color": COLOR_RED,
    "textAlign": "left",
    "backgroundColor": "#2a1a1a",
    "border": f"1px solid {COLOR_RED}",
    "borderRadius": "8px",
    "padding": "10px 14px",
    "whiteSpace": "pre-wrap",
}

META_STYLE = {"fontSize": "0.78em", "color": COLOR_MUTED, "marginTop": "3px"}
NAME_STYLE = {"fontSize": "1.05em", "fontWeight": "600"}
SECTION_NOTE_STYLE = {"fontSize": "0.78em", "color": COLOR_FAINT,
                      "marginBottom": "0.8em"}


# ---------------------------------------------------------------------- #
#  Formatting                                                            #
# ---------------------------------------------------------------------- #
def ago(timestamp, local_tz=None, never="never"):
    """
    Render a unix timestamp as a short relative time.

    Recent times are relative ("40s ago", "12m ago") because that is what the
    reader is checking for; anything older becomes an absolute local stamp,
    because "just now or not" stops being the question after an hour.
    """
    if not timestamp:
        return never
    delta = time.time() - timestamp
    if delta < 0:
        delta = 0
    if delta < 60:
        return f"{int(delta)}s ago"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    stamp = datetime.fromtimestamp(timestamp, local_tz)
    if delta < 86400:
        return stamp.strftime("%H:%M")
    return stamp.strftime("%d.%m. %H:%M")
