"""
Signals: sensors, formula variables and model outputs, referenced the same
way (designs/variables-design.md).

    refs.py      signal references, their text form, defaults (fill, gap, unit)
    formula.py   the formula language: parser, whitelist, numpy evaluator
    store.py     config/variables/<id>.json
    catalog.py   every signal of the three kinds; "uses" and "used by"
    graph.py     cycle checks, expansion of a variable into a frozen program
    schema.py    validation and resolve() for variable documents
    live.py      current values and the 24 h preview over a data source
    views.py     the documents the Variables tab shows
"""
