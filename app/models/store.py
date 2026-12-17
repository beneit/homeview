"""
Files of the Models tab: where they are, how they are written, and the
states that are derived from them (designs/model-design.md).

    config/models/exclusions.json            hand-editable
    config/models/datasets/<id>.json         hand-editable while a draft
    config/models/models/<id>.json           hand-editable
    data/models/datasets/<id>/               segments.parquet|.pkl.gz, build.json
    data/models/models/<id>/                 model.joblib|.pkl, meta.json, live.json
    data/models/jobs/<job>.json              one file per job

Configuration (config/) is what a person decides; data/ is machine-written
and can be deleted and rebuilt. No state is stored in a config: whether a
data set is a draft, built or has lost its data is read off the files every
time, so a hand edit or a deleted folder can never leave a stale flag behind.

Writes are atomic (temp file + ``os.replace``), as in
``app/automation/store.py``: a reader sees the whole old file or the whole
new one. The store keeps nothing in memory between calls; the API holds no
state between requests and the jobs run in another process.
"""

import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading

from app.models import schema

logger = logging.getLogger(__name__)

EXCLUSIONS_VERSION = 1
SEGMENT_FILES = ("segments.parquet", "segments.pkl.gz")
ARTIFACT_FILES = ("model.joblib", "model.pkl")


# ---------------------------------------------------------------------- #
#  File primitives                                                       #
# ---------------------------------------------------------------------- #
def write_json(path, doc):
    """Write ``doc`` as indented JSON, atomically."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default=None):
    """The parsed file, or ``default`` if it is absent. Raises on bad JSON."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def mtime_ns(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slug(text, fallback="item"):
    """'Living room climate' -> 'living_room_climate'."""
    s = _SLUG_RE.sub("_", str(text or "").lower()).strip("_")
    return s[:40] or fallback


def _unique(base, taken):
    if base not in taken:
        return base
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


_VERSION_RE = re.compile(r"^(?P<lineage>.+)-v(?P<n>\d+)$")


class StoreError(Exception):
    """A request the store refuses; ``errors`` is ``{path: message}``."""

    def __init__(self, errors):
        if isinstance(errors, str):
            errors = {"": errors}
        self.errors = errors
        super().__init__("; ".join(f"{k}: {v}" if k else v for k, v in errors.items()))


def _refuse(result, unfinished, lineage_base=None):
    """Raise for the errors a save cannot go ahead with (see create_dataset)."""
    errors = result["errors"]
    if not errors:
        return
    if not unfinished:
        raise StoreError(errors)
    blocking = {k: v for k, v in errors.items() if k == "name"}
    if lineage_base is not None:
        blocking.update(schema.lineage_errors(result["resolved"], lineage_base))
    if blocking:
        raise StoreError(blocking)


# ---------------------------------------------------------------------- #
#  The store                                                             #
# ---------------------------------------------------------------------- #
class ModelStore:
    """
    Paths, reading and writing for everything under config/models/ and
    data/models/.

    Args:
        root (str): the project directory (or the demo's, or a test's).
        device_config (dict): enabled devices, for the channel catalog.
        tz (str): the dashboard's timezone; times are written in it.
    """

    def __init__(self, root=".", device_config=None, tz=schema.DEFAULT_TZ,
                 config_dir=None, data_dir=None, variables_dir=None):
        self.root = root
        self.config_dir = config_dir or os.path.join(root, "config", "models")
        self.data_dir = data_dir or os.path.join(root, "data", "models")
        self.variables_dir = variables_dir or os.path.join(root, "config", "variables")
        self._variables = None
        self.device_config = device_config or {}
        self.tz = tz
        self._catalog = None
        # Flask serves requests on several threads; id allocation must not
        # hand the same id to two of them.
        self._lock = threading.RLock()

    @property
    def variables(self):
        """config/variables/ (app.signals.store.VariableStore)."""
        if self._variables is None:
            from app.signals.store import VariableStore
            self._variables = VariableStore(self.variables_dir)
        return self._variables

    @property
    def catalog(self):
        if self._catalog is None:
            self._catalog = schema.channel_catalog(self.device_config)
        return self._catalog

    # -- paths ---------------------------------------------------------- #
    @property
    def exclusions_path(self):
        return os.path.join(self.config_dir, "exclusions.json")

    def dataset_path(self, ds_id):
        return os.path.join(self.config_dir, "datasets", f"{ds_id}.json")

    def dataset_dir(self, ds_id):
        return os.path.join(self.data_dir, "datasets", ds_id)

    def build_path(self, ds_id):
        return os.path.join(self.dataset_dir(ds_id), "build.json")

    def segments_path(self, ds_id):
        """The segment file that exists, or None."""
        for name in SEGMENT_FILES:
            path = os.path.join(self.dataset_dir(ds_id), name)
            if os.path.exists(path):
                return path
        return None

    def model_path(self, model_id):
        return os.path.join(self.config_dir, "models", f"{model_id}.json")

    def model_dir(self, model_id):
        return os.path.join(self.data_dir, "models", model_id)

    def meta_path(self, model_id):
        return os.path.join(self.model_dir(model_id), "meta.json")

    def live_path(self, model_id):
        return os.path.join(self.model_dir(model_id), "live.json")

    def artifact_path(self, model_id):
        """The artifact file that exists, or None."""
        for name in ARTIFACT_FILES:
            path = os.path.join(self.model_dir(model_id), name)
            if os.path.exists(path):
                return path
        return None

    @property
    def jobs_dir(self):
        return os.path.join(self.data_dir, "jobs")

    @property
    def lock_path(self):
        return os.path.join(self.data_dir, "runtime.lock")

    # ------------------------------------------------------------------ #
    #  Global exclusions                                                 #
    # ------------------------------------------------------------------ #
    def exclusions(self):
        """``(exclusions, errors)``. A missing file means none."""
        try:
            doc = read_json(self.exclusions_path,
                            {"version": EXCLUSIONS_VERSION, "exclusions": []})
        except json.JSONDecodeError as e:
            return [], {"": f"{self.exclusions_path} is not valid JSON: {e}"}
        return schema.validate_exclusions(doc, self.catalog, self.tz)

    def _write_exclusions(self, items):
        write_json(self.exclusions_path,
                   {"version": EXCLUSIONS_VERSION, "exclusions": items})

    def add_exclusion(self, ex):
        with self._lock:
            items, problems = self.exclusions()
            if problems:
                raise StoreError({"": "fix exclusions.json first: "
                                      + "; ".join(problems.values())})
            ex = dict(ex or {})
            if not ex.get("id"):
                ex["id"] = _unique("ex-" + slug(ex.get("note"), "exclusion").replace("_", "-"),
                                   {e["id"] for e in items})
            elif any(e["id"] == ex["id"] for e in items):
                raise StoreError({"id": f"an exclusion {ex['id']!r} exists"})
            item, errors = schema.validate_exclusion(ex, self.catalog, self.tz)
            if errors:
                raise StoreError(errors)
            items.append(item)
            self._write_exclusions(items)
            return item

    def update_exclusion(self, ex_id, ex):
        with self._lock:
            items, problems = self.exclusions()
            if problems:
                raise StoreError({"": "fix exclusions.json first: "
                                      + "; ".join(problems.values())})
            index = next((i for i, e in enumerate(items) if e["id"] == ex_id), None)
            if index is None:
                raise StoreError({"": f"no exclusion {ex_id!r}"})
            item, errors = schema.validate_exclusion(dict(ex or {}, id=ex_id),
                                                     self.catalog, self.tz)
            if errors:
                raise StoreError(errors)
            items[index] = item
            self._write_exclusions(items)
            return item

    def delete_exclusion(self, ex_id):
        with self._lock:
            items, problems = self.exclusions()
            if problems:
                raise StoreError({"": "fix exclusions.json first: "
                                      + "; ".join(problems.values())})
            kept = [e for e in items if e["id"] != ex_id]
            if len(kept) == len(items):
                raise StoreError({"": f"no exclusion {ex_id!r}"})
            self._write_exclusions(kept)

    # ------------------------------------------------------------------ #
    #  Data sets: reading                                                #
    # ------------------------------------------------------------------ #
    def dataset_ids(self):
        directory = os.path.join(self.config_dir, "datasets")
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            return []
        return sorted(n[:-5] for n in names
                      if n.endswith(".json") and not n.startswith("."))

    def load_dataset(self, ds_id):
        """
        ``(cfg, errors)``. The config as written; ``errors`` from validation
        (a hand edit may have broken it). ``cfg`` is None if there is no file.
        """
        try:
            cfg = read_json(self.dataset_path(ds_id))
        except json.JSONDecodeError as e:
            return None, {"": f"not valid JSON: {e}"}
        if cfg is None:
            return None, {"": f"no data set {ds_id!r}"}
        _, errors = schema.validate_dataset(cfg, self.catalog, self.tz)
        if cfg.get("id") != ds_id:
            errors["id"] = f"the file is {ds_id}.json but its id is {cfg.get('id')!r}"
        return cfg, errors

    def dataset(self, ds_id):
        """The config, or raise StoreError."""
        cfg, _ = self.load_dataset(ds_id)
        if cfg is None:
            raise StoreError({"": f"no data set {ds_id!r}"})
        return cfg

    def diagnosis(self, ds_id):
        """
        diagnosis.json: what the last failed build found in the data (per
        channel coverage, gaps, the stretches that were too short), or None.
        A successful build deletes it.
        """
        try:
            return read_json(os.path.join(self.dataset_dir(ds_id), "diagnosis.json"))
        except json.JSONDecodeError:
            return None

    def build_info(self, ds_id):
        """build.json, or None."""
        try:
            return read_json(self.build_path(ds_id))
        except json.JSONDecodeError:
            return None

    def lineages(self):
        """``{lineage: [ids, newest version first]}``."""
        out = {}
        for ds_id in self.dataset_ids():
            cfg, _ = self.load_dataset(ds_id)
            if cfg is None:
                continue
            out.setdefault(cfg.get("lineage") or ds_id, []).append(
                (int(cfg.get("version") or 0), ds_id))
        return {k: [i for _, i in sorted(v, reverse=True)] for k, v in sorted(out.items())}

    def dataset_state(self, ds_id, jobs=None):
        """
        draft | built | data_deleted, or building / queued / failed while a
        job for it is the most recent thing that happened.

        Args:
            jobs (list): job documents (``JobQueue.list()``), to spare the
                caller a second directory listing; read here if None.
        """
        if jobs is None:
            from app.models.jobs import list_jobs
            jobs = list_jobs(self.jobs_dir)
        mine = [j for j in jobs if j.get("dataset") == ds_id
                and j.get("kind") in ("build", "rebuild")]
        if mine:
            last = max(mine, key=lambda j: j.get("created") or "")
            if last.get("state") in ("queued", "running"):
                return "building" if last["state"] == "running" else "queued"
            if last.get("state") in ("failed", "interrupted") \
                    and not os.path.exists(self.build_path(ds_id)):
                return "failed"
        if not os.path.exists(self.build_path(ds_id)):
            return "draft"
        return "built" if self.segments_path(ds_id) else "data_deleted"

    def is_frozen(self, ds_id):
        """A data set is frozen once it has been built (data deleted or not)."""
        return os.path.exists(self.build_path(ds_id))

    def superseded(self, ds_id):
        """
        Is there a newer version of this lineage that has been built?
        (A draft of the next version does not supersede anything yet.)
        """
        cfg, _ = self.load_dataset(ds_id)
        if cfg is None:
            return False
        for other in self.lineages().get(cfg.get("lineage"), []):
            if other == ds_id:
                continue
            ocfg, _ = self.load_dataset(other)
            if ocfg and int(ocfg.get("version") or 0) > int(cfg.get("version") or 0) \
                    and self.is_frozen(other):
                return True
        return False

    def edited_after_build(self, ds_id):
        """A data field differs from what build.json says was built."""
        info = self.build_info(ds_id)
        if not info:
            return False
        cfg, _ = self.load_dataset(ds_id)
        return cfg is not None and info.get("data_hash") != schema.data_hash(cfg)

    def exclusion_flags(self, cfg, global_exclusions=None):
        """
        Global exclusions that apply to this data set but are not in it
        ("not applied"), or are in it with a different span ("changed").

        Returns:
            list: ``[{"id", "problem": "not_applied" | "changed", "message"}]``.
        """
        if global_exclusions is None:
            global_exclusions, _ = self.exclusions()
        try:
            start, end = cfg["start"], cfg["end"]
        except KeyError:
            return []
        nodes = schema.dataset_nodes(cfg)
        mine = {ex.get("source"): ex for ex in cfg.get("exclusions") or ()
                if isinstance(ex, dict) and ex.get("source")}
        flags = []
        for ex in global_exclusions:
            try:
                applies = schema.exclusion_applies(ex, start, end, nodes)
            except ValueError:
                continue
            if not applies:
                continue
            if ex["id"] not in mine:
                flags.append({"id": ex["id"], "problem": "not_applied",
                              "message": f"global exclusion {ex['id']} not applied"})
            elif not schema.same_span(ex, mine[ex["id"]]):
                flags.append({"id": ex["id"], "problem": "changed",
                              "message": f"global exclusion {ex['id']} has changed "
                                         f"since this data set copied it"})
        return flags

    # ------------------------------------------------------------------ #
    #  Data sets: writing                                                #
    # ------------------------------------------------------------------ #
    def resolve(self, draft, touched=None, base_id=None, as_=None, now=None):
        """:func:`schema.resolve` with this installation's catalog and exclusions."""
        from app.signals.catalog import Catalog
        base = self.dataset(base_id) if base_id else None
        globals_, _ = self.exclusions()
        return schema.resolve(draft, touched, base, as_, catalog=self.catalog,
                              global_exclusions=globals_, now=now, tz=self.tz,
                              signals=Catalog(self))

    def derive(self, base_id, as_, now=None, keep="start"):
        """The starting draft for "edit as new version", "template", "refresh"."""
        return schema.derive(self.dataset(base_id), as_, now=now, keep=keep, tz=self.tz)

    def create_dataset(self, draft, touched=None, as_=None, base_id=None, now=None,
                       unfinished=False):
        """
        Save a new data set: a new lineage (``as_`` None or ``"template"``) or
        a new version of ``base_id`` (``"version"``, ``"refresh"``).

        The draft is resolved once more, so what is saved is exactly what the
        form showed. Returns the saved config; raises StoreError.

        ``unfinished``: save it as a draft even with errors (it cannot be
        built until they are fixed, like a broken hand edit). Two things are
        still refused, because they are fixed at the first save: a missing
        name (the id is made from it) and, for a version, targets or horizons
        that differ from the lineage's.
        """
        with self._lock:
            result = self.resolve(draft, touched, base_id if as_ in ("version", "refresh") else None,
                                  as_, now=now)
            _refuse(result, unfinished,
                    self.dataset(base_id) if as_ in ("version", "refresh") else None)
            cfg = result["resolved"]
            created = schema.format_time(now if now is not None else schema.now_utc(), self.tz)
            if as_ in ("version", "refresh"):
                base = self.dataset(base_id)
                if schema.data_hash(cfg) == schema.data_hash(base):
                    raise StoreError({"": "nothing to version: no data field differs "
                                          f"from {base_id}"})
                lineage = base["lineage"]
                versions = [int((self.load_dataset(i)[0] or {}).get("version") or 0)
                            for i in self.lineages().get(lineage, [])]
                version = max(versions + [0]) + 1
                header = {"id": f"{lineage}-v{version}", "lineage": lineage,
                          "version": version, "parent": base_id,
                          "revision": "refresh" if as_ == "refresh" else "edit"}
            else:
                taken = set(self.lineages()) | {
                    m.group("lineage") for m in map(_VERSION_RE.match, self.dataset_ids()) if m}
                lineage = _unique(slug(cfg.get("name"), "dataset"), taken)
                header = {"id": f"{lineage}-v1", "lineage": lineage, "version": 1,
                          "parent": None, "revision": None}
            header["created"] = created
            cfg = schema._ordered(dict(cfg, **header), schema._DATASET_ORDER)
            if os.path.exists(self.dataset_path(cfg["id"])):
                raise StoreError({"": f"data set {cfg['id']} exists already"})
            write_json(self.dataset_path(cfg["id"]), cfg)
            return cfg

    def update_draft(self, ds_id, draft, touched=None, now=None, unfinished=False):
        """Replace a draft's content (never a built data set's); ``unfinished``
        as in :meth:`create_dataset`."""
        with self._lock:
            old = self.dataset(ds_id)
            if self.is_frozen(ds_id):
                raise StoreError({"": f"{ds_id} is built and frozen; edit it as a new version"})
            from app.signals.catalog import Catalog
            globals_, _ = self.exclusions()
            result = schema.resolve(draft, touched, old, None, catalog=self.catalog,
                                    global_exclusions=globals_, now=now, tz=self.tz,
                                    signals=Catalog(self))
            _refuse(result, unfinished)
            header = {k: old.get(k) for k in schema.BOOKKEEPING_FIELDS}
            cfg = schema._ordered(dict(result["resolved"], **header), schema._DATASET_ORDER)
            write_json(self.dataset_path(ds_id), cfg)
            return cfg

    def patch_dataset(self, ds_id, changes):
        """Edit the behaviour fields (``name``, ``live_half_life``) in place."""
        with self._lock:
            cfg = self.dataset(ds_id)
            unknown = [k for k in changes if k not in schema.BEHAVIOUR_FIELDS]
            if unknown:
                raise StoreError({k: "only name and live_half_life can be edited in place"
                                  for k in unknown})
            updated = dict(cfg, **changes)
            normalised, errors = schema.validate_dataset(updated, None, self.tz)
            errors = {k: v for k, v in errors.items() if k in changes}
            if errors:
                raise StoreError(errors)
            for k in changes:
                cfg[k] = normalised[k]
            write_json(self.dataset_path(ds_id), cfg)
            return cfg

    def revert_dataset(self, ds_id):
        """Undo a hand edit of the data fields, from build.json's copy."""
        with self._lock:
            info = self.build_info(ds_id)
            if not info or "config" not in info:
                raise StoreError({"": f"{ds_id} has no build to revert to"})
            cfg = self.dataset(ds_id)
            restored = dict(info["config"])
            for k in schema.BEHAVIOUR_FIELDS:
                if k in cfg:
                    restored[k] = cfg[k]
            write_json(self.dataset_path(ds_id), restored)
            return restored

    def delete_data(self, ds_id):
        """Delete the built segments; keep build.json (the data set stays frozen)."""
        with self._lock:
            removed = False
            for name in SEGMENT_FILES:
                path = os.path.join(self.dataset_dir(ds_id), name)
                if os.path.exists(path):
                    os.remove(path)
                    removed = True
            return removed

    def delete_dataset(self, ds_id):
        """Delete config and data; refused while a model is on it."""
        with self._lock:
            on_it = self.models_on(ds_id)
            if on_it:
                raise StoreError({"": f"{ds_id} still has models: {', '.join(on_it)}"})
            self.dataset(ds_id)
            os.remove(self.dataset_path(ds_id))
            shutil.rmtree(self.dataset_dir(ds_id), ignore_errors=True)

    # ------------------------------------------------------------------ #
    #  Models                                                            #
    # ------------------------------------------------------------------ #
    def model_ids(self):
        directory = os.path.join(self.config_dir, "models")
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            return []
        return sorted(n[:-5] for n in names
                      if n.endswith(".json") and not n.startswith("."))

    def load_model(self, model_id):
        """``(cfg, errors)``, ``cfg`` None if there is no file."""
        from app.models.registry import MODELS
        try:
            cfg = read_json(self.model_path(model_id))
        except json.JSONDecodeError as e:
            return None, {"": f"not valid JSON: {e}"}
        if cfg is None:
            return None, {"": f"no model {model_id!r}"}
        ds_cfg, _ = self.load_dataset(cfg.get("dataset") or "")
        _, errors = schema.validate_model(cfg, specs=MODELS, dataset_cfg=ds_cfg)
        if ds_cfg is None:
            errors["dataset"] = f"data set {cfg.get('dataset')!r} does not exist"
        if cfg.get("id") != model_id:
            errors["id"] = f"the file is {model_id}.json but its id is {cfg.get('id')!r}"
        return cfg, errors

    def model(self, model_id):
        cfg, _ = self.load_model(model_id)
        if cfg is None:
            raise StoreError({"": f"no model {model_id!r}"})
        return cfg

    def ensure_uid(self, model_id):
        """
        Give a model without a ``uid`` (one written by hand) its uid, once.
        Called by the tab's documents in the webservice only, never by a
        job, so one process assigns it. Returns the uid, or None if the
        file is missing or unreadable.
        """
        with self._lock:
            try:
                cfg = read_json(self.model_path(model_id))
            except json.JSONDecodeError:
                return None
            if not isinstance(cfg, dict):
                return None
            if cfg.get("uid"):
                return cfg["uid"]
            cfg["uid"] = new_uid()
            write_json(self.model_path(model_id), schema._ordered(cfg, schema._MODEL_ORDER))
            return cfg["uid"]

    def models_on(self, ds_id):
        return [m for m in self.model_ids()
                if (self.load_model(m)[0] or {}).get("dataset") == ds_id]

    def meta(self, model_id):
        try:
            return read_json(self.meta_path(model_id))
        except json.JSONDecodeError:
            return None

    def save_model(self, draft, model_id=None):
        """
        Create (``model_id`` None) or replace a model config. The draft is
        resolved against the registry and its data set first. A new model
        gets a new ``uid``; a replaced one keeps its own, whatever the
        draft says.
        """
        from app.models.registry import MODELS
        with self._lock:
            ds_cfg = self.dataset(draft.get("dataset") or "")
            result = schema.resolve_model({k: v for k, v in draft.items()
                                           if k not in ("id", "uid")},
                                          specs=MODELS, dataset_cfg=ds_cfg)
            if result["errors"]:
                raise StoreError(result["errors"])
            cfg = result["resolved"]
            if model_id is not None:
                from app.models.views import model_cycle_error
                cycle = model_cycle_error(self, model_id, cfg, ds_cfg)
                if cycle:
                    raise StoreError({"inputs.channels": cycle})
            if model_id is None:
                model_id = _unique(slug(cfg["name"], "model"), set(self.model_ids()))
                uid = new_uid()
            else:
                old = self.model(model_id)
                if old.get("dataset") != cfg.get("dataset"):
                    raise StoreError({"dataset": "a model moves to another data set "
                                                 "only by porting"})
                uid = old.get("uid") or new_uid()
            cfg = schema._ordered(dict(cfg, id=model_id, uid=uid), schema._MODEL_ORDER)
            write_json(self.model_path(model_id), cfg)
            return cfg

    def set_active(self, model_id, active):
        """
        Deactivating is never refused. Activating is, for a model whose
        inputs would close a cycle of models, whose data set is stranded
        (a model output it reads was deleted), or that is untrained.
        """
        with self._lock:
            cfg = self.model(model_id)
            if active:
                from app.models import views
                ds_cfg, _ = self.load_dataset(cfg.get("dataset") or "")
                cycle = views.model_cycle_error(self, model_id, cfg, ds_cfg)
                if cycle:
                    raise StoreError({"inputs.channels": cycle})
                if ds_cfg is not None:
                    from app.signals.catalog import Catalog
                    flags = views.signal_flags(self, ds_cfg, Catalog(self),
                                               self.build_info(cfg["dataset"]))
                    if views.is_stranded(self, cfg["dataset"], flags):
                        raise StoreError({"dataset": f"{cfg['dataset']} is {views.STRANDED}"})
                if self.artifact_path(model_id) is None:
                    raise StoreError({"active": "train it first: an untrained model has "
                                                "nothing to predict with"})
            cfg["active"] = bool(active)
            write_json(self.model_path(model_id), cfg)
            return cfg

    def duplicate_model(self, model_id, name=None):
        """Copy config and artifact under a new id (same data set)."""
        with self._lock:
            cfg = self.model(model_id)
            name = name or f"{cfg['name']} (copy)"
            new_id = _unique(slug(name, "model"), set(self.model_ids()))
            new = dict(cfg, id=new_id, uid=new_uid(), name=name, active=False)
            if os.path.isdir(self.model_dir(model_id)):
                shutil.copytree(self.model_dir(model_id), self.model_dir(new_id),
                                ignore=shutil.ignore_patterns("live.json", ".tmp-*"))
                meta = self.meta(new_id)
                if meta is not None:
                    meta.setdefault("history", []).append({
                        "action": "duplicate", "from": model_id,
                        "at": schema.format_time(schema.now_utc(), self.tz)})
                    write_json(self.meta_path(new_id), meta)
            new = schema._ordered(new, schema._MODEL_ORDER)
            write_json(self.model_path(new_id), new)
            return new

    def delete_model(self, model_id):
        with self._lock:
            self.model(model_id)
            os.remove(self.model_path(model_id))
            shutil.rmtree(self.model_dir(model_id), ignore_errors=True)

    def model_state(self, model_id):
        """
        ``{"state", "obsolete", "fitted_on", "generation", "reason",
        "changed"}`` with state one of untrained | trained | ported |
        unavailable. ``changed``: the config's type, parameters, target
        mode, inputs or options differ from what the artifact was fitted
        with ("changed since training": a retrain applies them).
        """
        from app.models.registry import MODELS
        cfg = self.model(model_id)
        spec = MODELS.get(cfg.get("model"))
        meta = self.meta(model_id) if self.artifact_path(model_id) else None
        out = {"state": "untrained", "obsolete": False, "fitted_on": None,
               "generation": 0, "reason": None, "changed": False}
        if meta:
            out["fitted_on"] = meta.get("fitted_on")
            out["generation"] = int(meta.get("generation") or 0)
            out["state"] = "trained" if meta.get("fitted_on") == cfg.get("dataset") else "ported"
            out["changed"] = fitted_config_differs(cfg, meta)
        if spec is None or not spec.is_available():
            out["state"] = "unavailable"
            out["reason"] = (spec.unavailable_reason() if spec is not None
                             else f"unknown model type {cfg.get('model')!r}")
        out["obsolete"] = self.superseded(cfg.get("dataset") or "")
        return out


def new_uid():
    """A model's identity: twelve random hex digits."""
    return secrets.token_hex(6)


# The fields of a model config a fit depends on (meta.json keeps them as
# "config"): editing one marks the model "changed since training".
FITTED_FIELDS = ("model", "params", "target_mode", "inputs", "options")


def fitted_config_differs(cfg, meta):
    fitted = meta.get("config")
    if fitted is None:           # fitted before meta.json recorded it
        fitted = {"model": meta.get("type"), "params": meta.get("params"),
                  "target_mode": meta.get("target_mode")}
    return any(cfg.get(k) != fitted.get(k) for k in FITTED_FIELDS if k in fitted)
