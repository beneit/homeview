"""
config/variables/<id>.json: one formula variable per file, hand-editable
(designs/variables-design.md, "Config file").

Writes are atomic (the model store's ``write_json``). Nothing is kept in
memory between calls. A variable has no versions: editing it changes it in
place, and the data sets that use it keep their frozen copy.
"""

import json
import os
import threading

from app.models.store import read_json, slug, write_json

ORDER = ("id", "name", "created", "inputs", "params", "outputs")


class VariableStore:
    def __init__(self, directory):
        self.directory = directory
        self._lock = threading.RLock()

    def path(self, var_id):
        return os.path.join(self.directory, f"{var_id}.json")

    def ids(self):
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return []
        return sorted(n[:-5] for n in names if n.endswith(".json") and not n.startswith("."))

    def load(self, var_id):
        """``(doc, error)``: doc None when the file is missing or not JSON."""
        try:
            doc = read_json(self.path(var_id))
        except json.JSONDecodeError as e:
            return None, f"not valid JSON: {e}"
        except OSError as e:
            return None, str(e)
        if doc is None:
            return None, f"no variable {var_id!r}"
        if not isinstance(doc, dict):
            return None, "must be a JSON object"
        return doc, None

    def get(self, var_id):
        return self.load(var_id)[0]

    def all(self):
        """``{id: doc}`` of every readable file (unreadable ones left out)."""
        out = {}
        for var_id in self.ids():
            doc, _ = self.load(var_id)
            if doc is not None:
                out[var_id] = doc
        return out

    def unreadable(self):
        return {v: e for v, e in ((v, self.load(v)[1]) for v in self.ids()) if e}

    def new_id(self, name, taken=()):
        base = slug(name, "variable")
        used = set(self.ids()) | set(taken)
        if base not in used:
            return base
        n = 2
        while f"{base}_{n}" in used:
            n += 1
        return f"{base}_{n}"

    def write(self, doc):
        with self._lock:
            ordered = {k: doc[k] for k in ORDER if k in doc}
            ordered.update({k: v for k, v in doc.items() if k not in ordered})
            write_json(self.path(doc["id"]), ordered)
            return ordered

    def delete(self, var_id):
        with self._lock:
            os.remove(self.path(var_id))

    @property
    def lock(self):
        return self._lock
