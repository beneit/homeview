"""
The floorplan dashboard: a drawing of the apartment with live values on it.

Three artefacts, three owners, and the separation is the whole design:

    static/widgets/floorplan.svg
                              the drawing. Exported by whatever tool drew it,
                              carries no IDs, and is never read by Python. It
                              is maintained by *drawing*.
    config/floorplan.json     what is overlaid and what it is bound to. Owned
                              by this package. It is maintained by *typing*.
    static/widgets/floorplan.html
                              the renderer. Knows nothing about any particular
                              apartment; it is handed geometry and values.

Nothing in the config refers to anything inside the SVG -- no element ids, no
layer names. The two files share a coordinate frame and nothing else, so
re-exporting the drawing cannot silently unbind a sensor, and binding a sensor
cannot require touching the drawing.

The package is deliberately free of Flask and of I/O in :mod:`schema`, for the
same reason :mod:`app.automation.schema` is: the rules about what a valid
floorplan *is* should be testable without a browser, a broker or a database.

Unlike automations, this configuration is read-only to the application --
webservice.py serves it, nothing writes it. :class:`store.FloorplanStore`
therefore has no mutators, only a reload that the endpoint calls on every
request so that a hand edit takes effect without a restart.

See manual/FLOORPLAN.md for the user-facing reference.
"""
