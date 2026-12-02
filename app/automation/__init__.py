"""
Automations: time- and sensor-driven rules that switch actuators.

The package is deliberately free of web framework imports, because it is used from two
processes with different jobs:

    recorder.py    owns :class:`~app.automation.engine.AutomationEngine`. It is
                   the only process that evaluates triggers and fires actions.
                   It already holds the Zigbee state cache and sees every BLE
                   reading, so evaluation needs no database round trip.

    webservice.py  owns :class:`~app.automation.store.AutomationStore`. It
                   edits config/automations.json and reads the recorder's
                   status file to display what happened. It never evaluates
                   anything -- except "Run now", which is just a direct Zigbee
                   command and needs no engine at all.

The two processes communicate through two files and nothing else:

    config/automations.json        configuration, hand-editable, written by the
                                  webservice, watched by the recorder (mtime)
    logs/automations_status.json   runtime state, written by the recorder,
                                  read by the webservice, never hand-edited

See manual/AUTOMATIONS.md for the user-facing reference.
"""
