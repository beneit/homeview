"""
The documents the Models tab shows, and the form actions behind them
(designs/model-design.md, "Frontend and API").

``app/api/models.py`` is a thin blueprint: every route calls one function
here (or in the store) and returns the result as JSON. Everything the page
shows arrives finished: dates already in the installation's timezone and
written for reading, labels for devices and fields, the coverage strip as
fractions of the time range, which actions are possible and why not. The
page renders and collects input; it computes nothing.

Times typed into the forms may come without a UTC offset (an HTML
``datetime-local`` field has none). They are read as wall-clock time in the
installation's timezone here, so the page never works out an offset.
"""

import copy
import hashlib
import json

import pandas as pd

from app.models import metrics, schema
from app.models.jobs import ACTIVE, SCOPES, list_jobs
from app.models.store import StoreError, read_json, write_json

FORM_MODES = ("new", "template", "version", "refresh", "draft")

STATE_LABELS = {
    "draft": "draft",
    "built": "built",
    "data_deleted": "data deleted",
    "queued": "build queued",
    "building": "building",
    "failed": "build failed",
}
JOB_LABELS = {"build": "Build", "rebuild": "Rebuild", "train": "Train",
              "retrain": "Retrain", "port": "Port"}
CALENDAR_LABELS = {
    "hour_local": "hour of day (local)",
    "hour_utc": "hour of day (UTC)",
    "day_of_week": "day of week",
    "day_of_year": "day of year",
}
ROLE_LABELS = {"input": "input", "target": "target", "both": "both"}
FILL_LABELS = {"linear": "linear", "step": "step (hold)"}
DONE_SHOWN_SECONDS = 3600           # a successful job leaves the job board after an hour


def version_of(doc):
    """A short hash of a document: the page rebuilds only when it changes."""
    text = json.dumps(doc, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------- #
#  Times and names                                                       #
# ---------------------------------------------------------------------- #
def localize(value, tz):
    """
    A time from a form: with an offset it is kept as it is; without one
    ("2026-10-12T08:00") it is wall-clock time in ``tz``. Anything that is
    not a time is returned unchanged, for the validator to name.
    """
    if not isinstance(value, str) or not value.strip():
        return value
    try:
        ts = pd.Timestamp(value.strip())
    except (ValueError, TypeError):
        return value
    if ts is pd.NaT:
        return value
    if ts.tzinfo is not None:
        return value
    # The hour that occurs twice in October is read as the first (summer
    # time); the one that does not exist in March moves forward.
    ts = ts.tz_localize(tz, ambiguous=True, nonexistent="shift_forward")
    return ts.isoformat()


def localize_draft(draft, tz):
    """:func:`localize` on every time in a data set draft."""
    d = copy.deepcopy(draft) if isinstance(draft, dict) else {}
    for key in ("start", "end"):
        if key in d:
            d[key] = localize(d[key], tz)
    if isinstance(d.get("exclusions"), list):
        for ex in d["exclusions"]:
            if isinstance(ex, dict):
                for key in ("start", "end"):
                    if key in ex:
                        ex[key] = localize(ex[key], tz)
    return d


def when(value, tz, with_time=True):
    """'2026-10-12T00:00:00+02:00' -> '12.10.2026 00:00' (in ``tz``)."""
    if not value:
        return "—"
    try:
        ts = schema.parse_time(value).tz_convert(tz)
    except ValueError:
        return str(value)
    return ts.strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def span_text(start, end, tz):
    """'12.10.2026 00:00 – 19.10.2026 00:00 (7d)'."""
    try:
        seconds = int((schema.parse_time(end) - schema.parse_time(start)).total_seconds())
        length = f" ({schema.human_duration(seconds)})" if seconds > 0 else ""
    except ValueError:
        length = ""
    return f"{when(start, tz)} – {when(end, tz)}{length}"


def node_name(store, node):
    return (store.device_config.get(node) or {}).get("name", node)


def channel_label(store, node, field):
    """'Living Room · Temperature'."""
    return f"{node_name(store, node)} · {field}"


def channel_text(store, ch, catalog=None):
    """
    A channel of any kind for reading: ``(label, unit)``. Formula channels
    and model outputs are named through the signal catalog; a reference that
    no longer resolves keeps its text.
    """
    if not isinstance(ch, dict):
        return "?", ""
    kind = schema.channel_kind(ch)
    if kind == "sensor":
        return channel_label(store, ch.get("node"), ch.get("field")), \
            _unit(store, ch.get("node"), ch.get("field"))
    from app.signals.catalog import Catalog, display_unit, raw_unit
    catalog = catalog or Catalog(store)
    info = catalog.resolve(schema.ref_part(ch))
    prefix = "ƒ " if kind == "var" else "◆ "
    unit = info.get("unit") or ""
    return prefix + (info.get("label") or info.get("text") or "?"), \
        display_unit(raw_unit(unit)) or ("" if raw_unit(unit) in ("bool", "onoff") else unit)


def channel_labels(store, cfg, catalog=None):
    """``{key: label}`` for every channel of a data set config."""
    from app.signals.catalog import Catalog
    catalog = catalog or Catalog(store)
    out = {}
    for c in (cfg or {}).get("channels") or ():
        if not isinstance(c, dict):
            continue
        try:
            out[schema.channel_key(c)] = channel_text(store, c, catalog)[0]
        except KeyError:
            continue
    return out


def _unit(store, node, field):
    """The unit as the rest of the app shows it ("°C" for "C")."""
    from app.automation.schema import display_unit
    unit = ((store.catalog.get(node) or {}).get(field) or {}).get("unit") or ""
    return display_unit(unit) if unit else ""


def node_choices(store):
    """Every node that has a channel, for the exclusion editors."""
    return sorted(({"value": node, "label": node_name(store, node)}
                   for node in store.catalog),
                  key=lambda c: c["label"].lower())


# ---------------------------------------------------------------------- #
#  Exclusions                                                            #
# ---------------------------------------------------------------------- #
def exclusion_row(store, ex):
    """One exclusion with what the list shows of it."""
    nodes = ex.get("nodes") or []
    return dict(ex,
                span=span_text(ex.get("start"), ex.get("end"), store.tz),
                applies_to=("every data set" if not nodes else
                            "data sets using " + ", ".join(node_name(store, n) for n in nodes)))


def by_start(items):
    """Exclusions in the order of their start (unparsable ones last, as written)."""
    def key(ex):
        try:
            return (0, schema.parse_time(ex.get("start")).value)
        except (ValueError, TypeError):
            return (1, 0)
    return sorted(items, key=key)


def exclusions_doc(store):
    items, errors = store.exclusions()
    items = by_start(items)
    doc = {
        "exclusions": [exclusion_row(store, ex) for ex in items],
        "errors": [f"{k}: {v}" if k else v for k, v in errors.items()],
        "nodes": node_choices(store),
    }
    doc["version"] = version_of(doc)
    return doc


def exclusion_input(body, tz):
    """The add/edit body, with form times read in the local timezone."""
    ex = {k: body.get(k) for k in ("start", "end", "nodes", "note") if k in body}
    for key in ("start", "end"):
        if key in ex:
            ex[key] = localize(ex[key], tz)
    return ex


# ---------------------------------------------------------------------- #
#  Jobs                                                                  #
# ---------------------------------------------------------------------- #
def job_row(store, job):
    target = job.get("dataset") or job.get("model") or ""
    kind = job.get("kind") or ""
    progress = job.get("progress") or {}
    to = (job.get("args") or {}).get("to")
    label = f"{JOB_LABELS.get(kind, kind)} {target}".strip()
    if to:
        label += f" → {to}" if kind == "port" else f" on {to}"
    return {
        "id": job.get("id"),
        "kind": kind,
        "dataset": job.get("dataset"),
        "model": job.get("model"),
        "to": to,
        "label": label,
        "state": job.get("state"),
        "fraction": progress.get("fraction"),
        "message": progress.get("message"),
        "error": job.get("error"),
        "created": when(job.get("created"), store.tz),
        "finished": when(job.get("finished"), store.tz) if job.get("finished") else None,
        "restartable": job.get("state") in ("failed", "interrupted"),
        "dismissable": job.get("state") in ("done", "failed", "interrupted"),
    }


SCOPE_TABS = {"data": "Data", "models": "Models"}


def jobs_doc(store, jobs=None, now=None, scope=None):
    """
    The job board, newest first. ``scope`` ("data": builds, "models":
    training and porting) keeps one tab's jobs; ``elsewhere`` then says
    what the other tab's jobs are doing, since one queue runs them all one
    at a time and a queued job may be waiting for one of them.

    - queued and running jobs, always;
    - failed and interrupted ones until they are restarted (the new job
      takes their place) or dismissed: they need a decision;
    - successful ones for an hour, or until dismissed: a receipt.

    A job file's ``context`` (paths) and ``pid`` stay on the server.
    """
    jobs = list_jobs(store.jobs_dir) if jobs is None else jobs
    now = schema.parse_time(now) if now is not None else schema.now_utc()
    elsewhere = None
    if scope is not None:
        kinds = SCOPES.get(scope)
        if kinds is None:
            raise StoreError({"scope": f"unknown scope {scope!r}"})
        other = [j for j in jobs if j.get("kind") not in kinds and j.get("state") in ACTIVE]
        if other:
            running = next((j for j in other if j.get("state") == "running"), None)
            queued = sum(1 for j in other if j.get("state") == "queued")
            tab = next(SCOPE_TABS[k] for k, v in SCOPES.items() if k != scope)
            parts = [f"{job_row(store, running)['label']} is running"] if running else []
            if queued:
                parts.append(f"{queued} more queued")
            elsewhere = {"tab": tab, "running": bool(running), "queued": queued,
                         "text": f"{tab} tab: {', '.join(parts)}. Jobs run one at a time."}
        jobs = [j for j in jobs if j.get("kind") in kinds]
    shown = []
    for job in reversed(jobs):
        state = job.get("state")
        if state not in ACTIVE:
            if job.get("dismissed") or job.get("restarted_as"):
                continue
            if state == "done":
                try:
                    finished = schema.parse_time(job.get("finished") or job.get("created"))
                except ValueError:
                    continue
                if (now - finished).total_seconds() > DONE_SHOWN_SECONDS:
                    continue
        shown.append(job_row(store, job))
    return {"jobs": shown, "active": sum(1 for j in jobs if j.get("state") in ACTIVE),
            "elsewhere": elsewhere}


# ---------------------------------------------------------------------- #
#  Data sets: the list                                                   #
# ---------------------------------------------------------------------- #
def _models_by_dataset(store):
    """``{dataset id: [model config, ...]}``, read without validation."""
    out = {}
    for model_id in store.model_ids():
        try:
            cfg = read_json(store.model_path(model_id)) or {}
        except (json.JSONDecodeError, OSError):
            continue
        out.setdefault(cfg.get("dataset"), []).append(dict(cfg, id=model_id))
    return out


def _superseded_ids(store, configs):
    """Data sets with a newer *built* version in their lineage."""
    newest_built = {}
    for ds_id, cfg in configs.items():
        if store.is_frozen(ds_id):
            lineage = cfg.get("lineage") or ds_id
            newest_built[lineage] = max(newest_built.get(lineage, 0), int(cfg.get("version") or 0))
    return {ds_id for ds_id, cfg in configs.items()
            if int(cfg.get("version") or 0) < newest_built.get(cfg.get("lineage") or ds_id, 0)}


def datasets_doc(store, jobs=None):
    """
    ``api/models/datasets``: every data set, grouped by lineage, newest
    version first, with its state and flags.
    """
    jobs = list_jobs(store.jobs_dir) if jobs is None else jobs
    globals_, _ = store.exclusions()
    configs, problems = {}, {}
    for ds_id in store.dataset_ids():
        cfg, errors = store.load_dataset(ds_id)
        if cfg is None:
            problems[ds_id] = errors
            continue
        configs[ds_id] = cfg
        problems[ds_id] = errors
    superseded = _superseded_ids(store, configs)
    models = _models_by_dataset(store)
    from app.signals.catalog import Catalog
    catalog = Catalog(store)

    groups = {}
    for ds_id, cfg in configs.items():
        state = store.dataset_state(ds_id, jobs)
        sflags = signal_flags(store, cfg, catalog, store.build_info(ds_id))
        entry = {
            "id": ds_id,
            "version": int(cfg.get("version") or 0),
            "name": cfg.get("name") or ds_id,
            "state": state,
            "state_label": STATE_LABELS.get(state, state),
            "superseded": ds_id in superseded,
            "edited_after_build": store.edited_after_build(ds_id),
            "flags": [f["message"] for f in store.exclusion_flags(cfg, globals_)]
            + [f["message"] for f in sflags],
            "stranded": is_stranded(store, ds_id, sflags),
            "invalid": bool(problems.get(ds_id)),
            "models": len(models.get(ds_id, [])),
            "range": span_text(cfg.get("start"), cfg.get("end"), store.tz),
        }
        groups.setdefault(cfg.get("lineage") or ds_id, []).append(entry)

    lineages = []
    for lineage in sorted(groups):
        versions = sorted(groups[lineage], key=lambda e: e["version"], reverse=True)
        lineages.append({"lineage": lineage, "name": versions[0]["name"], "versions": versions})
    unreadable = [{"id": ds_id, "error": "; ".join(errors.values())}
                  for ds_id, errors in problems.items() if ds_id not in configs]
    doc = {"lineages": lineages, "unreadable": unreadable}
    doc["version"] = version_of(doc)
    return doc


# ---------------------------------------------------------------------- #
#  Data sets: one in detail                                              #
# ---------------------------------------------------------------------- #
def _fraction(ts, start, length):
    return round(min(1.0, max(0.0, (ts - start).total_seconds() / length)), 5)


def _gaps_between(cfg, pieces):
    """
    Gaps for a build from before build.json listed them: the stretches
    between the pieces and the edges of the range, without their causes.
    """
    bounds = []
    for p in pieces:
        try:
            bounds.append((schema.parse_time(p["start"]), schema.parse_time(p["end"])))
        except (KeyError, ValueError):
            continue
    bounds.sort()
    edges = [schema.parse_time(cfg["start"])]
    for a, b in bounds:
        edges += [a, b]
    edges.append(schema.parse_time(cfg["end"]))
    out = []
    for first, last in zip(edges[::2], edges[1::2]):
        seconds = int((last - first).total_seconds())
        if seconds > 0:
            out.append({"start": first.isoformat(), "end": last.isoformat(),
                        "length": schema.human_duration(seconds)})
    return out


def _gap_title(store, cfg, gap):
    """A gap's hover text: when, how long, and what caused it."""
    tz = store.tz
    lines = [f"gap: {when(gap['start'], tz)} – {when(gap['end'], tz)} · {gap.get('length', '')}"]
    causes = gap.get("causes")
    if causes is None:
        lines.append("rebuild to see which channels caused it")
    else:
        labels = channel_labels(store, cfg)
        if gap.get("excluded"):
            lines.append("excluded" + ("" if gap["excluded"] >= 1 else
                                       f" for {gap['excluded'] * 100:.0f} % of it"))
        for c in causes[:6]:
            share = c.get("share") or 0
            lines.append(f"{labels.get(c['key'], c['key'])}: "
                         + ("missing throughout" if share >= 1 else f"missing for {share * 100:.0f} % of it"))
        if len(causes) > 6:
            lines.append(f"and {len(causes) - 6} more channel{'' if len(causes) == 7 else 's'}")
    return "\n".join(lines)


def draft_signal_errors(cfg, catalog):
    """Errors for a draft's channels that name a signal that does not
    resolve (a deleted model or variable, an unknown output)."""
    errors = {}
    for i, ch in enumerate(cfg.get("channels") or ()):
        if not isinstance(ch, dict) or schema.channel_kind(ch) == "sensor":
            continue
        info = catalog.resolve(schema.ref_part(ch))
        if info["error"] and not (schema.channel_kind(ch) == "var"
                                  and isinstance(ch.get("program"), dict)):
            errors[f"channels.{i}"] = info["error"]
        for alias, leaf in schema.program_leaves(ch).items():
            if leaf.get("model") is not None and catalog.model_by_ref(leaf) is None:
                errors[f"channels.{i}.program.inputs.{alias}"] = f"model {leaf['model']} deleted"
    return errors


def coverage_strip(store, cfg, info, diagnosis=None):
    """
    The coverage strip: segments and exclusions as ``from``/``to`` fractions
    of the data set's time range, ready to be drawn as positioned boxes.
    ``short``: stretches where every channel had data, but too briefly to
    make a segment. With a ``diagnosis`` (a failed build) and no build, the
    stretches come from the diagnosis.
    """
    try:
        start, end = schema.parse_time(cfg["start"]), schema.parse_time(cfg["end"])
    except (KeyError, ValueError):
        return None
    length = (end - start).total_seconds()
    if length <= 0:
        return None
    tz = store.tz
    segments, short = [], []
    if info is not None:
        kept_list = info.get("segments") or ()
        short_list = info.get("short_pieces") or ()
        gap_list = info.get("gaps")
    elif diagnosis is not None:
        kept_list = [p for p in diagnosis.get("pieces") or () if not p.get("short")]
        short_list = [p for p in diagnosis.get("pieces") or () if p.get("short")]
        gap_list = diagnosis.get("gaps")
    else:
        kept_list = short_list = ()
        gap_list = []
    for seg in kept_list:
        try:
            a, b = schema.parse_time(seg["start"]), schema.parse_time(seg["end"])
        except (KeyError, ValueError):
            continue
        segments.append({"from": _fraction(a, start, length), "to": _fraction(b, start, length),
                         "title": f"{when(seg['start'], tz)} – {when(seg['end'], tz)} · "
                                  f"{seg.get('length', '')}"
                                  + (f" · {seg['samples']} samples" if "samples" in seg else "")})
    for seg in short_list:
        try:
            a, b = schema.parse_time(seg["start"]), schema.parse_time(seg["end"])
        except (KeyError, ValueError):
            continue
        short.append({"from": _fraction(a, start, length), "to": _fraction(b, start, length),
                      "title": f"too short: {when(seg['start'], tz)} – {when(seg['end'], tz)} · "
                               f"{seg.get('length', '')}"})
    if gap_list is None:
        gap_list = _gaps_between(cfg, list(kept_list) + list(short_list))
    gaps = [{"from": _fraction(schema.parse_time(g["start"]), start, length),
             "to": _fraction(schema.parse_time(g["end"]), start, length),
             "title": _gap_title(store, cfg, g)}
            for g in gap_list if g.get("start") and g.get("end")]
    exclusions = []
    for ex in cfg.get("exclusions") or ():
        try:
            a, b = schema.parse_time(ex["start"]), schema.parse_time(ex["end"])
        except (KeyError, ValueError, TypeError):
            continue
        if b <= start or a >= end:
            continue
        nodes = ex.get("nodes") or []
        exclusions.append({
            "from": _fraction(a, start, length), "to": _fraction(b, start, length),
            "title": f"excluded: {span_text(ex['start'], ex['end'], tz)}"
                     + (f" · {', '.join(node_name(store, n) for n in nodes)}" if nodes else "")
                     + (f" · {ex['note']}" if ex.get("note") else "")})
    split = None
    sp = (info or {}).get("split") or {}
    try:
        split = {"train_end": _fraction(schema.parse_time(sp["train_end"]), start, length),
                 "test_start": _fraction(schema.parse_time(sp["test_start"]), start, length)}
    except (KeyError, ValueError, TypeError):
        split = None
    return {
        "built": info is not None or diagnosis is not None,
        "segments": segments,
        "short": short,
        "gaps": gaps,
        "exclusions": exclusions,
        "split": split,
        "start": when(cfg["start"], tz, with_time=False),
        "end": when(cfg["end"], tz, with_time=False),
    }


def _config_facts(store, cfg):
    """The configuration summary, as ``[label, text]`` pairs."""
    tz = store.tz
    inputs = cfg.get("inputs") or {}
    split = cfg.get("split") or {}
    facts = [
        ["Id", cfg.get("id")],
        ["Time range", span_text(cfg.get("start"), cfg.get("end"), tz)],
        ["Horizons", ", ".join(cfg.get("horizons") or []) or "—"],
        ["Frequency", cfg.get("frequency") or "—"],
        ["Sample stride", cfg.get("sample_stride") or "—"],
        ["Lags", ", ".join(inputs.get("lags") or []) or "—"],
        ["Calendar", ", ".join(CALENDAR_LABELS.get(c, c) for c in inputs.get("calendar") or [])
         or "none"],
    ]
    try:
        facts.append(["Test set", f"the last {round(float(split['test_fraction']) * 100):g} % "
                                  f"of the samples, at most {int(split['test_max_samples']):,}"])
    except (KeyError, TypeError, ValueError):
        facts.append(["Test set", "—"])
    facts.append(["Live half-life", cfg.get("live_half_life") or "—"])
    revision = cfg.get("revision")
    if cfg.get("parent"):
        facts.append(["Derived from", f"{cfg['parent']} ({'refresh to now' if revision == 'refresh' else 'edited'})"])
    facts.append(["Created", when(cfg.get("created"), tz) if cfg.get("created") else "—"])
    return facts


def _pct(x):
    return None if x is None else f"{x * 100:.1f} %"


def _program_text(store, ch, catalog):
    """A formula channel's frozen program for reading: its inputs and steps."""
    program = ch.get("program") if isinstance(ch.get("program"), dict) else {}
    leaves = []
    for alias, leaf in (program.get("inputs") or {}).items():
        if not isinstance(leaf, dict):
            continue
        if leaf.get("model") is None:
            label = channel_label(store, leaf.get("node"), leaf.get("field"))
        else:
            label = catalog.resolve(leaf).get("label") or leaf.get("model")
        leaves.append(f"{alias} = {label} ({leaf.get('fill')}, max gap {leaf.get('max_gap')})")
    params = [f"{k} = {v}" for k, v in (program.get("params") or {}).items()]
    steps = [f"{st.get('name')} = {st.get('expr')}" for st in program.get("steps") or ()
             if isinstance(st, dict)]
    return {"inputs": leaves, "params": params, "steps": steps}


def _channel_rows(store, cfg, info, catalog=None):
    """The channel table; ``info`` is build.json or diagnosis.json (or None)."""
    from app.signals.catalog import Catalog
    catalog = catalog or Catalog(store)
    coverage = (info or {}).get("channels") or {}
    rows = []
    for ch in cfg.get("channels") or ():
        if not isinstance(ch, dict):
            continue
        try:
            key = schema.channel_key(ch)
        except KeyError:
            key = "?"
        kind = schema.channel_kind(ch)
        label, unit = channel_text(store, ch, catalog)
        cov = coverage.get(key) or {}
        gap = cov.get("longest_gap")
        row = {
            "key": key,
            "kind": kind,
            "label": label,
            "unit": unit,
            "role": ch.get("role"),
            "fill": ch.get("fill") if kind != "var" else "formula",
            "max_gap": ch.get("max_gap") if kind != "var" else "its inputs'",
            "scale": "yes" if ch.get("scale") else "no",
            "coverage": _pct(cov.get("coverage")),
            "gaps": None if "gaps" not in cov else f"{cov['gaps']:,}",
            "alone": _pct(cov.get("alone")),
            "longest_gap": ("no data in the range" if cov.get("observed_bins") == 0
                            else f"{gap['duration']} from {when(gap['start'], store.tz)}"
                            if gap else None),
            "program": _program_text(store, ch, catalog) if kind == "var" else None,
            "replaces": catalog.label(ch["replaces"]) if isinstance(ch.get("replaces"), dict)
            and ch["replaces"].get("node") is None
            else (channel_label(store, ch["replaces"].get("node"), ch["replaces"].get("field"))
                  if isinstance(ch.get("replaces"), dict) else None),
        }
        rows.append(row)
    return rows


def _attempt(store, cfg, diag):
    """
    A failed build's diagnosis, for reading: what was found, and which
    channels to look at first.
    """
    grid = diag.get("grid") or {}
    facts = [
        ["Attempted", when(diag.get("failed_at"), store.tz)],
        ["Error", diag.get("error") or "—"],
        ["All channels valid", f"{_pct(grid.get('usable') or 0)} of the range, in "
                               f"{grid.get('pieces', 0):,} stretch"
                               f"{'' if grid.get('pieces') == 1 else 'es'}"],
        ["Longest stretch", f"{grid.get('longest_piece') or 'none'}; a segment needs at least "
                            f"{grid.get('needed')} (longest lag + shortest horizon)"],
    ]
    culprits = []
    channels = diag.get("channels") or {}
    labels = channel_labels(store, cfg)
    for key, c in channels.items():
        if c.get("observed_bins") == 0:
            culprits.append(f"{labels.get(key, key)} has no data at all in the time range: "
                            f"check the sensor, or leave it out.")
    ranked = sorted(((c.get("alone") or 0, key) for key, c in channels.items()
                     if c.get("observed_bins")), reverse=True)
    for alone, key in ranked[:3]:
        if alone < 0.01:
            break
        c = channels[key]
        culprits.append(f"{labels.get(key, key)} alone is missing for {_pct(alone)} of the range "
                        f"({c.get('gaps', 0):,} gaps"
                        + (f", longest {c['longest_gap']['duration']}" if c.get("longest_gap") else "")
                        + "): raise its max gap, exclude those periods, or leave it out.")
    if not culprits and (grid.get("usable") or 0) < 0.5:
        culprits.append("No single channel stands out: several are missing at the same times. "
                        "Compare their coverage and gaps below.")
    return {"facts": facts, "culprits": culprits}


def _build_facts(store, info, has_data):
    """build.json, as ``[label, text]`` pairs, plus its warnings."""
    tz = store.tz
    rng, grid, sp = info.get("range") or {}, info.get("grid") or {}, info.get("split") or {}
    segments = info.get("segments") or []
    facts = [
        ["Built", when(info.get("built_at"), tz)],
        ["Data", f"{when(rng.get('first'), tz)} – {when(rng.get('last'), tz)}"
         if rng.get("first") else "no usable data"],
        ["Coverage", f"{(grid.get('coverage') or 0) * 100:.1f} % of the grid, "
                     f"in {len(segments)} segment{'' if len(segments) == 1 else 's'}"],
    ]
    dropped = info.get("dropped_segments") or {}
    if dropped.get("count"):
        facts.append(["Dropped", f"{dropped['count']} segment{'' if dropped['count'] == 1 else 's'} "
                                 f"shorter than {dropped.get('shorter_than')}"])
    if sp:
        facts.append(["Samples", f"{sp.get('samples', 0):,} (train {sp.get('train_samples', 0):,}"
                                 f" · test {sp.get('test_samples', 0):,})"])
        facts.append(["Training part", f"{when(sp.get('train_start'), tz)} – {when(sp.get('train_end'), tz)}"])
        facts.append(["Test part", f"{when(sp.get('test_start'), tz)} – {when(sp.get('test_end'), tz)}"
                                   f" (embargo {sp.get('embargo')})"])
        targets = sp.get("test_targets") or {}
        if targets:
            facts.append(["Test targets", " · ".join(f"+{h}: {n:,}" for h, n in targets.items())])
    facts.append(["Data on disk", info.get("segments_file") if has_data
                  else "deleted (rebuild to train on it)"])
    warnings = list(info.get("warnings") or [])
    rebuild = info.get("rebuild")
    if rebuild:
        if rebuild.get("fingerprint_matches"):
            facts.append(["Rebuilt", f"identical to the build of {when(rebuild.get('previous_built_at'), tz)}"])
        else:
            warnings.append("the rebuilt data differs from the original build of "
                            f"{when(rebuild.get('previous_built_at'), tz)}: InfluxDB holds different data "
                            f"for {', '.join(rebuild.get('differs') or []) or 'some channels'}")
    return facts, warnings


def signal_flags(store, cfg, catalog, info=None):
    """
    Flags from the signals a data set reads (designs/variables-design.md,
    "Variables in data sets", "Producer changes after a data set is built",
    "Deactivating and deleting"):

    - ``variable_changed`` / ``variable_deleted``: a formula channel's
      frozen copy differs from the variable's current formula, or the
      variable is gone (the copy is kept either way);
    - ``producer_retrained``: a model output read was produced by an older
      generation than the producer's current one;
    - ``producer_deleted``: a model output read belongs to a deleted model.
      A built data set with one is *stranded*.

    Returns:
        list: ``[{"problem", "message", "channel"}]``.
    """
    from app.signals.graph import ExpandError, expand, program_hash
    from app.signals.refs import text
    flags = []
    generations = (info or {}).get("generations") or {}
    seen_models = set()
    for ch in cfg.get("channels") or ():
        if not isinstance(ch, dict):
            continue
        try:
            key = schema.channel_key(ch)
        except KeyError:
            continue
        kind = schema.channel_kind(ch)
        if kind == "var":
            if ch.get("var") not in catalog.variables.ids():
                flags.append({"problem": "variable_deleted", "channel": key,
                              "message": f"variable {ch.get('var')} deleted: {key} keeps its "
                                         f"frozen formula"})
            else:
                try:
                    current = program_hash(expand({"var": ch["var"], "output": ch.get("output")},
                                                  catalog))
                except ExpandError as e:
                    current = f"error: {e}"
                if current != ch.get("source_hash"):
                    flags.append({"problem": "variable_changed", "channel": key,
                                  "message": f"variable {ch.get('var')} changed since {key} was "
                                             f"frozen" + (f" (it cannot be used now: {current[7:]})"
                                                          if current.startswith("error") else "")})
        refs_read = ([schema.ref_part(ch)] if kind == "model" else []) + \
            [leaf for leaf in schema.program_leaves(ch).values() if leaf.get("model") is not None]
        for ref in refs_read:
            m = catalog.model_by_ref(ref)
            if m is None:
                if ref.get("model") not in seen_models:
                    seen_models.add(ref.get("model"))
                    flags.append({"problem": "producer_deleted", "channel": key,
                                  "message": f"model {ref.get('model')} deleted: {key} has no "
                                             f"data any more"})
                continue
            recorded = generations.get(text(ref))
            if recorded is not None and m["generation"] and m["generation"] not in recorded:
                flags.append({"problem": "producer_retrained", "channel": key,
                              "message": f"model {ref.get('model')} was retrained (generation "
                                         f"{m['generation']}) since this data was built from "
                                         f"generation {', '.join(map(str, recorded)) or 'none'}: "
                                         f"refresh to a new version, then retrain"})
    return flags


def is_stranded(store, ds_id, flags):
    """A *built* data set whose model-output channel lost its producer."""
    return store.is_frozen(ds_id) and any(f["problem"] == "producer_deleted" for f in flags)


STRANDED = ("stranded: a model it reads was deleted. Edit it as a new version that removes "
            "or replaces the channel")


def _model_rows(store, configs):
    rows = []
    for cfg in configs:
        try:
            state = store.model_state(cfg["id"])
        except StoreError:
            state = {"state": "unknown", "obsolete": False}
        rows.append({"id": cfg["id"], "name": cfg.get("name") or cfg["id"],
                     "model": cfg.get("model"), "state": state.get("state"),
                     "obsolete": state.get("obsolete"), "active": bool(cfg.get("active"))})
    return rows


def _allowed(ok, reason=""):
    return {"ok": bool(ok), "reason": "" if ok else reason}


def dataset_detail(store, ds_id, jobs=None):
    """
    ``api/models/datasets/<id>``. Raises StoreError if there is no such data
    set.
    """
    jobs = list_jobs(store.jobs_dir) if jobs is None else jobs
    cfg, errors = store.load_dataset(ds_id)
    if cfg is None:
        raise StoreError(errors or {"": f"no data set {ds_id!r}"})
    from app.signals.catalog import Catalog
    catalog = Catalog(store)
    info = store.build_info(ds_id)
    state = store.dataset_state(ds_id, jobs)
    frozen = store.is_frozen(ds_id)
    sflags = signal_flags(store, cfg, catalog, info)
    stranded = is_stranded(store, ds_id, sflags)
    if not frozen:
        # A draft naming a signal that is gone just has an error, as any
        # unfinished draft does.
        errors = dict(errors, **draft_signal_errors(cfg, catalog))
    has_data = store.segments_path(ds_id) is not None
    edited = store.edited_after_build(ds_id)
    busy = any(j.get("dataset") == ds_id and j.get("state") in ACTIVE for j in jobs)
    by_dataset = _models_by_dataset(store)
    models = by_dataset.get(ds_id, [])
    configs = {}
    for other in store.lineages().get(cfg.get("lineage") or ds_id, []):
        ocfg, _ = store.load_dataset(other)
        if ocfg is not None:
            configs[other] = ocfg
    superseded = ds_id in _superseded_ids(store, configs)

    parent = None
    if cfg.get("parent"):
        pcfg, _ = store.load_dataset(cfg["parent"])
        if pcfg is not None:
            rows = _model_rows(store, by_dataset.get(cfg["parent"], []))
            if frozen and not errors:
                # The port dialog: can each one be ported here, or retrained here?
                for row in rows:
                    row["compat"] = model_compat(store, row["id"], ds_id)
                    row["busy"] = any(j.get("model") == row["id"] and j.get("state") in ACTIVE
                                      for j in jobs)
            parent = {"id": cfg["parent"], "name": pcfg.get("name") or cfg["parent"],
                      "models": rows}

    last_job = None
    mine = [j for j in jobs if j.get("dataset") == ds_id]
    if mine:
        last_job = job_row(store, max(mine, key=lambda j: j.get("created") or ""))

    build_facts, warnings = _build_facts(store, info, has_data) if info else ([], [])
    # A failed build left a diagnosis: shown while it is the latest attempt
    # and the config is still the one it was made for.
    diag = store.diagnosis(ds_id)
    if diag and (diag.get("data_hash") != schema.data_hash(cfg)
                 or (info and (info.get("built_at") or "") > (diag.get("failed_at") or ""))):
        diag = None
    invalid = "the config has errors: fix them in the file, or edit the draft" \
        if not frozen else "the config has errors"
    running = "a job for this data set is queued or running"
    actions = {
        "build": _allowed(not frozen and not errors and not busy,
                          running if busy else invalid if errors else "already built"),
        # (a draft that names a deleted model has an error, see above)
        "edit_draft": _allowed(not frozen and not busy,
                               running if busy else "built data sets are frozen: edit as a new version"),
        "rebuild": _allowed(frozen and not edited and not busy and not stranded,
                            "never built" if not frozen else running if busy
                            else STRANDED if stranded
                            else "edited after build: revert, or save the edits as a new version"),
        "delete_data": _allowed(has_data and not busy, running if busy else "no data on disk"),
        "delete": _allowed(not models and not busy,
                           running if busy else f"{len(models)} model"
                           f"{'' if len(models) == 1 else 's'} on it"),
        "version": _allowed(frozen and not edited and not errors,
                            "a draft is edited directly" if not frozen
                            else "edited after build: revert, or save the edits as a new version"
                            if edited else "the config has errors"),
        "refresh": _allowed(frozen and not edited and not errors,
                            "a draft is edited directly" if not frozen
                            else "edited after build: revert, or save the edits as a new version"
                            if edited else "the config has errors"),
        "template": _allowed(True),
        "behaviour": _allowed(True),
        "revert": _allowed(edited, "not edited after build"),
        "save_edits": _allowed(edited, "not edited after build"),
    }

    doc = {
        "id": ds_id,
        "name": cfg.get("name") or ds_id,
        "lineage": cfg.get("lineage") or ds_id,
        "version": int(cfg.get("version") or 0),
        "config": cfg,
        "errors": [f"{k}: {v}" if k else v for k, v in errors.items()],
        "state": state,
        "state_label": STATE_LABELS.get(state, state),
        "frozen": frozen,
        "superseded": superseded,
        "edited_after_build": edited,
        "flags": store.exclusion_flags(cfg) + sflags,
        "stranded": stranded,
        "facts": _config_facts(store, cfg),
        "channels": _channel_rows(store, cfg, info or diag, catalog),
        "exclusions": [dict(ex, span=span_text(ex.get("start"), ex.get("end"), store.tz),
                            applies_to=", ".join(node_name(store, n) for n in ex.get("nodes") or [])
                            or "all channels")
                       for ex in by_start([e for e in cfg.get("exclusions") or ()
                                           if isinstance(e, dict)])],
        "build": {"facts": build_facts, "warnings": warnings} if info else None,
        "strip": coverage_strip(store, cfg, info, diag),
        "attempt": _attempt(store, cfg, diag) if diag else None,
        "models": _model_rows(store, models),
        "parent": parent,
        "last_job": last_job,
        "actions": actions,
    }
    doc["page_version"] = version_of(doc)
    return doc


# ---------------------------------------------------------------------- #
#  The data set form                                                     #
# ---------------------------------------------------------------------- #
def unit_group_label(raw_unit):
    """What the dashboard's "Group by" calls a unit: "Temperature (°C)"."""
    from app.automation.schema import display_unit, quantity_label
    shown, quantity = display_unit(raw_unit), quantity_label(raw_unit)
    if not shown:
        return {"bool": "Yes/no"}.get(raw_unit, quantity or "no unit")
    return f"{quantity} ({shown})" if quantity and quantity != shown else shown


def form_options(store):
    """
    What the data set form's pickers offer. The channels are every signal
    of the three kinds (the same list as ``api/signals``): sensors, then
    formula variables, then model outputs in both views.
    """
    from app.signals.catalog import Catalog
    from app.signals.views import unit_groups
    entries = Catalog(store).signals()
    sensors = sorted((e for e in entries if e["kind"] == "sensor"), key=lambda e: e["label"].lower())
    others = [e for e in entries if e["kind"] != "sensor"]
    prefix = {"sensor": "", "var": "ƒ ", "model": "◆ "}
    channels = []
    for e in sensors + others:
        label = prefix[e["kind"]] + e["label"] + (f" ({e['unit_display']})" if e["unit_display"] else "")
        if e["kind"] == "model" and e.get("state") and e["state"] != "active":
            label += f" · {e['state']}"
        channels.append({"ref": e["ref"], "kind": e["kind"], "group": e["group"], "label": label,
                         "roles": ["input"] if e["kind"] == "model" else list(ROLE_LABELS)})
    return {
        "channels": channels,
        # Every unit once, as filters for the channel picker.
        "groups": unit_groups(entries),
        "nodes": node_choices(store),
        "roles": [{"value": k, "label": v} for k, v in ROLE_LABELS.items()],
        "fills": [{"value": k, "label": v} for k, v in FILL_LABELS.items()],
        "calendar": [{"value": k, "label": v} for k, v in CALENDAR_LABELS.items()],
        "timezone": store.tz,
    }


def _strip_bookkeeping(cfg):
    return {k: copy.deepcopy(v) for k, v in cfg.items() if k not in schema.BOOKKEEPING_FIELDS}


def _form_args(body):
    """``(mode, base_id)`` from a form request; raises StoreError."""
    mode = body.get("as") or "new"
    if mode not in FORM_MODES:
        raise StoreError({"": f"unknown form mode {mode!r}"})
    base_id = body.get("from")
    if mode != "new" and not base_id:
        raise StoreError({"": f"a {mode} form needs the data set it starts from"})
    return mode, (base_id if mode != "new" else None)


def starting_draft(store, mode, base_id, keep="start", now=None):
    """What the form opens with."""
    if mode == "new":
        return {}
    if mode == "draft":
        return _strip_bookkeeping(store.dataset(base_id))
    return store.derive(base_id, mode, now=now, keep=keep)


def resolve_form(store, body, now=None):
    """
    ``POST api/models/datasets/resolve``.

    Body: ``{"draft", "touched", "as", "from", "keep", "options"}``. Without
    a ``draft`` the form is opening: the starting draft (empty, the draft's
    content, or derived from ``from``) is resolved and returned, with
    nothing touched yet.

    A new data set without a touched ``exclusions`` gets every global
    exclusion that applies to its current range and nodes, recomputed as
    they change; once the user removes or adds one, the list is theirs.
    """
    mode, base_id = _form_args(body)
    draft = body.get("draft")
    touched = body.get("touched")
    if draft is None:
        draft = starting_draft(store, mode, base_id, keep=body.get("keep") or "start", now=now)
        touched = []
    elif not isinstance(draft, dict):
        raise StoreError({"": "the draft must be an object"})
    if touched is not None and not isinstance(touched, list):
        raise StoreError({"": "touched must be a list of paths, or null"})
    draft = localize_draft(draft, store.tz)
    if mode == "new" and touched is not None and not any(
            p == "exclusions" or str(p).startswith("exclusions.") for p in touched):
        draft.pop("exclusions", None)
    result = store.resolve(draft, touched, base_id,
                           None if mode in ("new", "draft") else mode, now=now)
    result["as"] = mode
    result["from"] = base_id
    if base_id:
        result["base"] = {"id": base_id, "name": store.dataset(base_id).get("name")}
    if body.get("options"):
        result["options"] = form_options(store)
    return result


def save_dataset(store, body, now=None):
    """
    ``POST api/models/datasets``: save a new data set from the form.

    The draft is what the form showed (resolved), so it is resolved again
    with every value counting as chosen (``touched`` None): what is saved is
    exactly what was shown. A draft may be saved unfinished (with errors);
    one that is to be built right away may not. Returns the saved config;
    raises StoreError.
    """
    mode, base_id = _form_args(body)
    if mode == "draft":
        raise StoreError({"": "a draft is changed with PUT api/models/datasets/<id>"})
    draft = localize_draft(body.get("draft") or {}, store.tz)
    unfinished = not body.get("build")
    if mode in ("version", "refresh"):
        return store.create_dataset(draft, None, mode, base_id, now=now, unfinished=unfinished)
    return store.create_dataset(draft, None, "template" if mode == "template" else None,
                                now=now, unfinished=unfinished)


def update_draft(store, ds_id, body, now=None):
    """``PUT api/models/datasets/<id>``: replace a draft's content."""
    draft = localize_draft(body.get("draft") or {}, store.tz)
    return store.update_draft(ds_id, draft, None, now=now, unfinished=not body.get("build"))


def save_edits_as_version(store, ds_id, now=None):
    """
    A built data set whose data fields were edited by hand: keep the edits
    as a new version and put the built version back as it was built.
    """
    with store._lock:
        edited = store.dataset(ds_id)
        if not store.edited_after_build(ds_id):
            raise StoreError({"": f"{ds_id} has not been edited since its build"})
        draft = _strip_bookkeeping(edited)
        store.revert_dataset(ds_id)
        try:
            return store.create_dataset(draft, None, "version", ds_id, now=now)
        except Exception:
            write_json(store.dataset_path(ds_id), edited)     # leave it as it was
            raise


# ---------------------------------------------------------------------- #
#  Models: the registry, the table, one model, the form                  #
# ---------------------------------------------------------------------- #
MODEL_STATE_LABELS = {
    "untrained": "untrained",
    "trained": "trained",
    "ported": "ported",
    "unavailable": "unavailable",
}
TARGET_MODE_LABELS = {"level": "level (predict the value)",
                      "delta": "delta (predict the change from now)"}
HISTORY_LABELS = {"train": "Trained", "retrain": "Retrained", "port": "Ported",
                  "duplicate": "Duplicated"}
MODEL_FORM_MODES = ("new", "edit")


def registry_doc():
    """``api/models/registry``: every model type, available or not."""
    from app.models.registry import describe_all
    return {"types": describe_all()}


def _type_label(type_key):
    from app.models.registry import MODELS
    spec = MODELS.get(type_key)
    return (spec.label or type_key) if spec is not None else f"{type_key} (unknown type)"


def _model_jobs(jobs, model_id):
    return [j for j in jobs if j.get("model") == model_id]


def _busy(jobs, model_id):
    return any(j.get("state") in ACTIVE for j in _model_jobs(jobs, model_id))


def _read_live(store, model_id, meta):
    """live.json's cells, if they belong to the current generation."""
    try:
        live = read_json(store.live_path(model_id)) or {}
    except (json.JSONDecodeError, OSError):
        return {}
    if meta is None or live.get("generation") != meta.get("generation"):
        return {}
    return live.get("cells") or {}


def _live_file(store, model_id):
    try:
        return read_json(store.live_path(model_id)) or {}
    except (json.JSONDecodeError, OSError):
        return {}


def last_run(store, model_id, live=None):
    """
    The last tick of a model, display-ready: ``{"at", "time", "ok",
    "reason", "text"}`` (``time`` is the clock time for the table), or None
    when it has not run yet.
    """
    live = _live_file(store, model_id) if live is None else live
    run = live.get("last_run")
    if not run:
        return None
    try:
        ts = schema.parse_time(run["at"]).tz_convert(store.tz)
    except (KeyError, ValueError):
        return None
    clock = ts.strftime("%H:%M")
    ok = bool(run.get("ok"))
    reason = run.get("reason")
    if ok and not reason:
        text = f"{clock} ✓"
    elif ok:
        text = f"{clock} ⚠"
    else:
        text = f"{clock} skipped"
    return {"at": when(run["at"], store.tz), "time": clock, "ok": ok, "reason": reason,
            "text": text, "predictions": int(run.get("predictions") or 0)}


def activation(store, cfg, ds_cfg, state, stranded, errors):
    """The Activate / Deactivate button: ``{ok, reason, label, active}``.
    Deactivating is never refused; activating needs a trained model on a data
    set that is not stranded, and no cycle (the store checks that again)."""
    if cfg.get("active"):
        return {"ok": True, "reason": "", "label": "Deactivate", "active": True}
    reason = None
    if errors:
        reason = "the model's config has errors"
    elif state["state"] == "untrained":
        reason = "train it first: an untrained model has nothing to predict with"
    elif ds_cfg is None:
        reason = f"its data set {cfg.get('dataset')} is missing or has errors"
    elif stranded:
        reason = f"its data set is {STRANDED}"
    else:
        cycle = model_cycle_error(store, cfg["id"], cfg, ds_cfg)
        if cycle:
            reason = cycle
    return {"ok": reason is None, "reason": reason or "", "label": "Activate", "active": False}


def _scaler_for(store, ds_id, meta):
    """The yardstick: the current data set's sigma (its build), else the model's own."""
    info = store.build_info(ds_id) or {}
    return info.get("scaler") or (meta or {}).get("scaler") or {}


def _metric_pairs(store, cfg, ds_cfg, meta):
    """
    ``metrics.test_live`` for a model on its current data set: overall, per
    horizon, per channel and every cell as ``{"test", "live"}``, scaled RMS,
    None for "—". None without a fit.
    """
    if meta is None or ds_cfg is None:
        return None
    channels = [schema.channel_key(c) for c in schema.target_channels(ds_cfg)]
    horizons = list(ds_cfg.get("horizons") or [])
    sigma = _scaler_for(store, cfg["dataset"], meta)
    test = metrics.summaries(metrics.test_mse((meta.get("test") or {}).get("cells")),
                             sigma, channels, horizons)
    live = metrics.summaries(metrics.live_mse(_read_live(store, cfg["id"], meta)),
                             sigma, channels, horizons)
    return metrics.test_live(test, live)


def _state_text(state, ds_id):
    label = MODEL_STATE_LABELS.get(state["state"], state["state"])
    if state["state"] == "ported" and state.get("fitted_on"):
        label += f" (fitted on {state['fitted_on']})"
    return label


def _job_text(jobs, model_id):
    active = [j for j in _model_jobs(jobs, model_id) if j.get("state") in ACTIVE]
    if not active:
        return None
    job = active[-1]
    kind = JOB_LABELS.get(job.get("kind"), job.get("kind"))
    return f"{kind} {'running' if job['state'] == 'running' else 'queued'}"


def _input_count(cfg, ds_cfg):
    from app.models.framing import feature_specs
    if ds_cfg is None:
        return None
    selection, problems = schema.resolve_inputs(cfg.get("inputs"), ds_cfg)
    if problems:
        return None
    return len(feature_specs(ds_cfg, selection))


def model_row(store, cfg, ds_cfg, jobs):
    """One row of the table."""
    model_id = cfg["id"]
    try:
        state = store.model_state(model_id)
    except StoreError:
        state = {"state": "unknown", "obsolete": False, "changed": False}
    meta = store.meta(model_id) if store.artifact_path(model_id) else None
    _, errors = store.load_model(model_id)
    test = (meta or {}).get("test") or {}
    return {
        "id": model_id,
        "name": cfg.get("name") or model_id,
        "type": cfg.get("model"),
        "type_label": _type_label(cfg.get("model")),
        "state": state["state"],
        "state_label": _state_text(state, cfg.get("dataset")),
        "obsolete": bool(state.get("obsolete")),
        "changed": bool(state.get("changed")),
        "reason": state.get("reason"),
        "invalid": bool(errors),
        "active": bool(cfg.get("active")),
        "inputs": _input_count(cfg, ds_cfg),
        "last_run": last_run(store, model_id),
        "job": _job_text(jobs, model_id),
        "overlaps": bool(test.get("overlaps_training")),
        "metrics": _metric_pairs(store, cfg, ds_cfg, meta),
    }


def _target_columns(store, ds_cfg):
    return {
        "horizons": list(ds_cfg.get("horizons") or []),
        "channels": [dict(zip(("label", "unit"), channel_text(store, c)),
                          key=schema.channel_key(c))
                     for c in schema.target_channels(ds_cfg)],
    }


def _add_allowed(store, ds_id, cfg, errors):
    if errors:
        return _allowed(False, "the data set's config has errors")
    if not store.is_frozen(ds_id):
        return _allowed(False, "models go on built data sets: build it first")
    return _allowed(True)


def models_doc(store, ds_id, jobs=None):
    """
    ``api/models/models?dataset=<id>``: the table of the models on one data
    set, display-ready (metrics scaled and summarised). Raises StoreError
    for an unknown data set.
    """
    jobs = list_jobs(store.jobs_dir) if jobs is None else jobs
    cfg, errors = store.load_dataset(ds_id)
    if cfg is None:
        raise StoreError(errors or {"": f"no data set {ds_id!r}"})
    rows = []
    for model_id in store.model_ids():
        store.ensure_uid(model_id)
        try:
            mcfg = read_json(store.model_path(model_id)) or {}
        except (json.JSONDecodeError, OSError):
            continue
        if mcfg.get("dataset") != ds_id:
            continue
        rows.append(model_row(store, dict(mcfg, id=model_id), None if errors else cfg, jobs))
    rows.sort(key=lambda r: r["name"].lower())
    state = store.dataset_state(ds_id, jobs)
    from app.signals.catalog import Catalog
    stranded = is_stranded(store, ds_id, signal_flags(store, cfg, Catalog(store),
                                                     store.build_info(ds_id)))
    for row in rows:
        row["stranded"] = stranded
    doc = {
        "dataset": {"id": ds_id, "name": cfg.get("name") or ds_id,
                    "lineage": cfg.get("lineage") or ds_id, "stranded": stranded,
                    "state": state, "state_label": STATE_LABELS.get(state, state)},
        "columns": _target_columns(store, cfg) if not errors else {"horizons": [], "channels": []},
        "rows": rows,
        "actions": {"add": _add_allowed(store, ds_id, cfg, errors)},
    }
    doc["version"] = version_of(doc)
    return doc


def model_compat(store, model_id, ds_id):
    """
    ``api/models/models/<id>/compat?dataset=<id>``: can the model be ported
    to that data set, or retrained on it? ``{"port", "retrain"}``, each
    ``{"ok", "blocked", "warnings"}``.
    """
    from app.models.compat import check
    cfg = store.model(model_id)
    ds_cfg, errors = store.load_dataset(ds_id)
    if ds_cfg is None:
        raise StoreError({"": f"no data set {ds_id!r}"})
    if errors:
        bad = {"ok": False, "blocked": [f"{ds_id}: the config has errors"], "warnings": []}
        return {"port": bad, "retrain": dict(bad)}
    meta = store.meta(model_id) if store.artifact_path(model_id) else None
    info = store.build_info(ds_id)
    test_period = None
    if info and info.get("split"):
        try:
            test_period = (schema.parse_time(info["split"]["test_start"]),
                           schema.parse_time(info["split"]["test_end"]))
        except (KeyError, ValueError):
            test_period = None
    has_data = store.segments_path(ds_id) is not None
    result = check(cfg, meta, ds_cfg, has_data=has_data, test_period=test_period)
    port = result["port"]
    if meta is None and not has_data:
        # An untrained model's port only changes its data set: no data needed.
        port["blocked"] = [b for b in port["blocked"] if "no data on disk" not in b]
        port["ok"] = not port["blocked"]
    if not store.is_frozen(ds_id):
        message = f"{ds_id} is not built yet"
        for part in (result["port"], result["retrain"]):
            part["blocked"].append(message)
            part["ok"] = False
    if store.edited_after_build(ds_id):
        message = f"{ds_id} was edited after its build"
        for part in (result["port"], result["retrain"]):
            part["blocked"].append(message)
            part["ok"] = False
    return result


def _history_rows(store, meta):
    rows = []
    for h in reversed((meta or {}).get("history") or []):
        action = h.get("action")
        text = HISTORY_LABELS.get(action, action or "?")
        if action == "port":
            text += f" from {h.get('from')} to {h.get('dataset')}"
        elif action == "duplicate":
            text += f" from {h.get('from')}"
        else:
            text += f" on {h.get('dataset')}" + (f" (moved from {h['from']})" if h.get("from") else "")
        if h.get("generation"):
            text += f" · generation {h['generation']}"
        rows.append({"at": when(h.get("at"), store.tz), "text": text,
                     "warnings": list(h.get("warnings") or [])})
    return rows


def _inputs_view(store, cfg, ds_cfg):
    """The input selection for reading: chosen and offered per part."""
    if ds_cfg is None:
        return None
    offered = schema.offered_features(ds_cfg)
    selection, problems = schema.resolve_inputs(cfg.get("inputs"), ds_cfg)
    labels = channel_labels(store, ds_cfg)
    raw = cfg.get("inputs") or {}
    return {
        "channels": {"all": raw.get("channels") == "all",
                     "chosen": [labels.get(k, k) for k in selection["channels"]],
                     "offered": len(offered["channels"])},
        "lags": {"all": raw.get("lags") == "all", "chosen": selection["lags"],
                 "offered": len(offered["lags"])},
        "calendar": {"all": raw.get("calendar") == "all",
                     "chosen": [CALENDAR_LABELS.get(c, c) for c in selection["calendar"]],
                     "offered": len(offered["calendar"])},
        "features": _input_count(cfg, ds_cfg),
        "errors": list(problems.values()),
    }


def _model_facts(store, cfg, meta):
    from app.models.registry import MODELS
    spec = MODELS.get(cfg.get("model"))
    params = cfg.get("params") or {}
    facts = [
        ["Id", cfg.get("id")],
        ["Uid", cfg.get("uid") or "—"],
        ["Type", _type_label(cfg.get("model"))],
        ["Parameters", ", ".join(f"{k} = {v}" for k, v in params.items()) or "none"],
        ["Target mode", TARGET_MODE_LABELS.get(cfg.get("target_mode"), cfg.get("target_mode"))],
        ["Options", ", ".join(f"{k} = {v}" for k, v in (cfg.get("options") or {}).items()) or "none"],
        ["Runs every", cfg.get("every") or "—"],
        ["Data set", cfg.get("dataset")],
    ]
    if spec is not None and spec.description:
        facts.insert(3, ["About the type", spec.description])
    return facts


def _fit_facts(store, meta):
    if meta is None:
        return []
    test = meta.get("test") or {}
    facts = [
        ["Fitted", f"{when(meta.get('fitted_at'), store.tz)} on {meta.get('fitted_on')}, "
                   f"generation {meta.get('generation')}"],
        ["Training rows", f"{int(meta.get('training_rows') or 0):,}"],
    ]
    period = meta.get("training_period") or []
    if len(period) == 2:
        facts.append(["Training part", f"{when(period[0], store.tz)} – {when(period[1], store.tz)}"])
    if test:
        facts.append(["Test part", f"{test.get('dataset')}: {when((test.get('period') or [None])[0], store.tz)}"
                                   f" – {when((test.get('period') or [None, None])[-1], store.tz)}, "
                                   f"{int(test.get('samples') or 0):,} samples"])
        facts.append(["Evaluated", when(test.get("evaluated_at"), store.tz)])
    lib = meta.get("versions") or {}
    if lib:
        facts.append(["Libraries", ", ".join(f"{k} {v}" for k, v in lib.items())])
    return facts


def model_detail(store, model_id, jobs=None):
    """
    ``api/models/models/<id>``: config, state, history, the full cell grid
    and what can be done with it. Raises StoreError for an unknown model.
    """
    jobs = list_jobs(store.jobs_dir) if jobs is None else jobs
    store.ensure_uid(model_id)
    cfg, errors = store.load_model(model_id)
    if cfg is None:
        raise StoreError(errors or {"": f"no model {model_id!r}"})
    cfg = dict(cfg, id=model_id)
    ds_id = cfg.get("dataset") or ""
    ds_cfg, ds_errors = store.load_dataset(ds_id)
    usable_ds = ds_cfg if ds_cfg is not None and not ds_errors else None
    state = store.model_state(model_id)
    meta = store.meta(model_id) if store.artifact_path(model_id) else None
    busy = _busy(jobs, model_id)
    running = "a job for this model is queued or running"

    # Train / retrain on the current data set.
    if usable_ds is not None:
        own = model_compat(store, model_id, ds_id)
    else:
        missing = f"data set {ds_id} " + ("does not exist" if ds_cfg is None else "has errors")
        own = {"port": {"ok": False, "blocked": [missing], "warnings": []},
               "retrain": {"ok": False, "blocked": [missing], "warnings": []}}
    retrain = own["retrain"]
    train_ok = retrain["ok"] and not busy and not errors
    train_reason = (running if busy else "the model's config has errors" if errors
                    else "; ".join(retrain["blocked"]))

    # Port / retrain on another version of the lineage.
    targets = []
    if ds_cfg is not None:
        for other in store.lineages().get(ds_cfg.get("lineage") or ds_id, []):
            if other == ds_id or not store.is_frozen(other):
                continue
            ocfg, _ = store.load_dataset(other)
            c = model_compat(store, model_id, other)
            targets.append({"id": other, "version": int((ocfg or {}).get("version") or 0),
                            "port": c["port"], "retrain": c["retrain"]})

    last_job = None
    mine = _model_jobs(jobs, model_id)
    if mine:
        last_job = job_row(store, max(mine, key=lambda j: j.get("created") or ""))

    pairs = _metric_pairs(store, cfg, usable_ds, meta)
    test = (meta or {}).get("test") or {}
    from app.signals.catalog import Catalog
    stranded = ds_cfg is not None and is_stranded(
        store, ds_id, signal_flags(store, ds_cfg, Catalog(store), store.build_info(ds_id)))
    actions = {
        "edit": _allowed(not busy, running),
        "train": {"ok": train_ok, "reason": "" if train_ok else train_reason,
                  "label": "Retrain" if meta else "Train",
                  "warnings": retrain["warnings"]},
        "port": _allowed(bool(targets) and not busy and not errors,
                         running if busy else "the model's config has errors" if errors
                         else "no other built version of this lineage"),
        "duplicate": _allowed(not errors, "the model's config has errors"),
        "delete": _allowed(not busy, running),
        "active": activation(store, cfg, usable_ds, state, stranded, errors),
    }
    doc = {
        "id": model_id,
        "uid": cfg.get("uid"),
        "name": cfg.get("name") or model_id,
        "config": cfg,
        "errors": [f"{k}: {v}" if k else v for k, v in errors.items()],
        "dataset": {"id": ds_id, "name": (ds_cfg or {}).get("name") or ds_id,
                    "exists": ds_cfg is not None},
        "state": state["state"],
        "state_label": _state_text(state, ds_id),
        "obsolete": bool(state.get("obsolete")),
        "changed": bool(state.get("changed")),
        "reason": state.get("reason"),
        "active": bool(cfg.get("active")),
        "stranded": stranded,
        "job": _job_text(jobs, model_id),
        "facts": _model_facts(store, cfg, meta),
        "fit": _fit_facts(store, meta),
        "inputs": _inputs_view(store, cfg, usable_ds),
        "columns": _target_columns(store, usable_ds) if usable_ds else {"horizons": [], "channels": []},
        "metrics": pairs,
        "overlaps": bool(test.get("overlaps_training")),
        "test_elsewhere": (test.get("dataset") if test and test.get("dataset") != ds_id else None),
        "history": _history_rows(store, meta),
        "last_run": last_run(store, model_id),
        "latest": latest_predictions(store, model_id, meta, usable_ds),
        "targets": targets,
        "last_job": last_job,
        "actions": actions,
    }
    doc["page_version"] = version_of(doc)
    return doc


def _model_form_args(store, body):
    """``(mode, model_id, ds_id)``; raises StoreError."""
    mode = body.get("as") or "new"
    if mode not in MODEL_FORM_MODES:
        raise StoreError({"": f"unknown form mode {mode!r}"})
    if mode == "edit":
        model_id = body.get("from")
        if not model_id:
            raise StoreError({"": "an edit form needs the model it edits"})
        return mode, model_id, store.model(model_id).get("dataset")
    ds_id = body.get("dataset")
    if not ds_id:
        raise StoreError({"dataset": "a new model needs a data set"})
    return mode, None, ds_id


def model_form_options(store, ds_cfg):
    """What the model form's pickers offer."""
    from app.models.registry import describe_all
    offered = schema.offered_features(ds_cfg)
    labels = channel_labels(store, ds_cfg)
    copyable = []
    for model_id in store.model_ids():
        try:
            mcfg = read_json(store.model_path(model_id)) or {}
        except (json.JSONDecodeError, OSError):
            continue
        copyable.append({"value": model_id,
                         "label": f"{mcfg.get('name') or model_id} · "
                                  f"{_type_label(mcfg.get('model'))} · {mcfg.get('dataset')}"})
    copyable.sort(key=lambda c: c["label"].lower())
    return {
        "types": describe_all(),
        "target_modes": [{"value": k, "label": v} for k, v in TARGET_MODE_LABELS.items()],
        "channels": [{"value": k, "label": labels.get(k, k)} for k in offered["channels"]],
        "lags": [{"value": k, "label": k} for k in offered["lags"]],
        "calendar": [{"value": k, "label": CALENDAR_LABELS.get(k, k)} for k in offered["calendar"]],
        "copyable": copyable,
    }


def _form_hints(store, mode, model_id, resolved, ds_cfg):
    """What the form says beyond errors: whether it can be trained, and what an edit does."""
    from app.models.compat import check
    hints = {}
    if all(resolved.get(k) is not None for k in ("model", "inputs", "params")):
        draft = dict(resolved, id=model_id or "new")
        try:
            blocked = check(draft, None, ds_cfg, has_data=True)["retrain"]["blocked"]
        except (ValueError, KeyError, TypeError):
            blocked = []            # a parameter error, already shown next to it
        blocked = [b for b in blocked if "unavailable" not in b and "unknown model type" not in b]
        if blocked:
            hints["inputs"] = "it can be saved, but not trained: " + "; ".join(blocked)
    if mode == "edit" and store.artifact_path(model_id):
        from app.models.store import fitted_config_differs
        meta = store.meta(model_id) or {}
        if fitted_config_differs(resolved, meta):
            hints[""] = ("these changes differ from what the model was fitted with: it is marked "
                         "“changed since training” until it is retrained")
    return hints


def model_cycle_error(store, model_id, model_cfg, ds_cfg):
    """
    The model graph must be acyclic, and a model never uses its own output
    (designs/variables-design.md, "Dependencies, cycles and timing"). A new
    model has no uid yet, so nothing can read it. Returns the error text,
    or None.
    """
    if not model_id:
        return None
    from app.signals import graph
    from app.signals.catalog import Catalog
    path = graph.model_cycle(model_id, Catalog(store), model_cfg=dict(model_cfg, id=model_id),
                             ds_cfg=ds_cfg)
    if not path:
        return None
    if len(path) == 3:
        return (f"a model never uses its own output, not even lagged: {path[1]} is selected. "
                f"The data set may offer it; deselect it here")
    return ("these inputs close a cycle: " + graph.cycle_text(path)
            + ". Deselect the channel that leads back to this model")


def model_dependents(store, model_id):
    """
    What deleting a model affects (designs/variables-design.md,
    "Deactivating and deleting"): the confirmation lists it all.

    Returns:
        dict: ``{"variables", "datasets", "stranded", "drafts", "deactivated",
        "lines"}``.
    """
    from app.signals.catalog import Catalog
    catalog = Catalog(store)
    used = catalog.used_by(model=model_id)
    stranded = [d for d in used["datasets"] if store.is_frozen(d)]
    drafts = [d for d in used["datasets"] if not store.is_frozen(d)]
    deactivated = sorted(m for m, info in catalog.models.items()
                         if info["dataset"] in stranded and info["active"] and m != model_id)
    lines = [f"Deleted: its config, its artifact and its predictions in the predictions "
             f"bucket (measurement {model_id})."]
    if used["variables"]:
        lines.append("Variables that read it become invalid until redefined: "
                     + ", ".join(used["variables"]) + ".")
    if stranded:
        lines.append("Data sets stranded (built data kept; no rebuild until a new version "
                     "removes or replaces the channel): " + ", ".join(stranded) + ".")
    if drafts:
        lines.append("Drafts that name it get an error: " + ", ".join(drafts) + ".")
    if deactivated:
        lines.append("Models deactivated (their data set is stranded): "
                     + ", ".join(deactivated) + ".")
    return {"variables": used["variables"], "datasets": used["datasets"], "stranded": stranded,
            "drafts": drafts, "deactivated": deactivated, "lines": lines}


def delete_model(store, model_id, delete_predictions=None):
    """
    Delete a model: its predictions (``delete_predictions(model_id)``, if
    given, first: a later model with the same id must start on an empty
    measurement), its config and artifact; then deactivate the models on
    the data sets it strands. Nothing else is deleted. Returns the
    dependents document.
    """
    info = model_dependents(store, model_id)
    if delete_predictions is not None:
        delete_predictions(model_id)
    store.delete_model(model_id)
    for other in info["deactivated"]:
        try:
            store.set_active(other, False)
        except StoreError:
            pass
    return info


def model_form(store, body):
    """
    ``POST api/models/models/resolve``: the model form's helper.

    Body: ``{"as": "new" | "edit", "dataset" (new), "from" (edit), "copy"
    (new: copy type, parameters, target mode, options and every from this
    model, never its inputs), "draft", "touched", "options"}``. Without a
    ``draft`` the form is opening: the starting draft is resolved and
    returned.
    """
    from app.models.registry import MODELS
    mode, model_id, ds_id = _model_form_args(store, body)
    ds_cfg, ds_errors = store.load_dataset(ds_id or "")
    if ds_cfg is None:
        raise StoreError({"dataset": f"no data set {ds_id!r}"})
    if ds_errors:
        raise StoreError({"dataset": f"{ds_id} has errors; fix it first"})
    draft = body.get("draft")
    touched = body.get("touched")
    if draft is None:
        touched = []
        if mode == "edit":
            draft = {k: copy.deepcopy(v) for k, v in store.model(model_id).items()
                     if k not in ("id", "uid")}
        else:
            draft = {"name": "", "dataset": ds_id}
            if body.get("copy"):
                draft.update(schema.copy_settings(store.model(body["copy"])))
                draft["active"] = False
    elif not isinstance(draft, dict):
        raise StoreError({"": "the draft must be an object"})
    if touched is not None and not isinstance(touched, list):
        raise StoreError({"": "touched must be a list of paths, or null"})
    draft = dict(draft, dataset=ds_id)
    result = schema.resolve_model(draft, touched, specs=MODELS, dataset_cfg=ds_cfg)
    if not body.get("draft") and not draft.get("name"):
        result["errors"].pop("name", None)      # a new form opens without complaining
    result["hints"].update(_form_hints(store, mode, model_id, result["resolved"], ds_cfg))
    cycle = model_cycle_error(store, model_id, result["resolved"], ds_cfg)
    if cycle:
        result["errors"].setdefault("inputs.channels", cycle)
    result.update({"as": mode, "from": model_id, "dataset": {"id": ds_id,
                   "name": ds_cfg.get("name") or ds_id}})
    if body.get("options"):
        result["options"] = model_form_options(store, ds_cfg)
    return result


def save_model_form(store, body):
    """
    ``POST api/models/models`` (new) and ``PUT api/models/models/<id>``
    (edit): save what the form showed. Returns the config; raises StoreError.
    """
    mode, model_id, ds_id = _model_form_args(store, body)
    draft = body.get("draft")
    if not isinstance(draft, dict):
        raise StoreError({"": "the draft must be an object"})
    if mode == "new":
        ds_cfg, errors = store.load_dataset(ds_id)
        if ds_cfg is None:
            raise StoreError({"dataset": f"no data set {ds_id!r}"})
        allowed = _add_allowed(store, ds_id, ds_cfg, errors)
        if not allowed["ok"]:
            raise StoreError({"dataset": allowed["reason"]})
    return store.save_model(dict(draft, dataset=ds_id), model_id)


# ---------------------------------------------------------------------- #
#  Execution (build step 11): latest predictions, forecast, all models   #
# ---------------------------------------------------------------------- #
FORECAST_HOURS = 24
LOCAL_FORMAT = "%Y-%m-%d %H:%M:%S"       # naive local time, as the dashboard plots it


def _local(ts, tz):
    return schema.parse_time(ts).tz_convert(tz).strftime(LOCAL_FORMAT)


def _error_bars(store, model_id, meta, live):
    """``{channel: {horizon: {"rms", "from"}}}``: ±1 RMS in physical units,
    live as soon as the cell has a matured prediction, test before."""
    test = metrics.test_mse((meta or {}).get("test", {}).get("cells"))
    cells = live.get("cells") if (meta and live.get("generation") == meta.get("generation")) else {}
    lv = metrics.live_mse(cells or {})
    out = {}
    for c in set(test) | set(lv):
        for h in set(test.get(c) or {}) | set(lv.get(c) or {}):
            out.setdefault(c, {})[h] = metrics.error_bar((test.get(c) or {}).get(h),
                                                         (lv.get(c) or {}).get(h))
    return out


def latest_predictions(store, model_id, meta, ds_cfg, live=None):
    """
    The model's latest tick, for the detail: issued when, and per target
    channel and horizon the value with its error bar. None before the first.
    """
    if meta is None or ds_cfg is None:
        return None
    live = _live_file(store, model_id) if live is None else live
    latest = live.get("latest")
    if not latest or live.get("generation") != meta.get("generation"):
        return None
    bars = _error_bars(store, model_id, meta, live)
    rows = []
    for ch in schema.target_channels(ds_cfg):
        key = schema.channel_key(ch)
        label, unit = channel_text(store, ch)
        cells = []
        for h in ds_cfg.get("horizons") or []:
            v = (latest.get("values") or {}).get(key, {}).get(h)
            own = (latest.get("std") or {}).get(key, {}).get(h)
            bar = {"rms": own, "from": "model"} if own is not None else \
                (bars.get(key) or {}).get(h) or {"rms": None, "from": None}
            cells.append({"horizon": h, "value": None if v is None else round(float(v), 4),
                          "error": None if bar["rms"] is None else round(float(bar["rms"]), 4),
                          "error_from": bar["from"]})
        rows.append({"key": key, "label": label, "unit": unit, "cells": cells})
    return {"issued_at": when(latest.get("issued_at"), store.tz), "rows": rows}


def forecast_doc(store, source, ds_id, channel=None, now=None, hours=FORECAST_HOURS):
    """
    ``api/models/forecast?dataset=<id>&channel=<key>``: the last ``hours`` of
    the channel's actuals (the data set's resampling) and, for every active
    model on the data set, its latest prediction at each horizon with its
    error bar (live RMS, else test RMS, or the model's own standard error),
    all in physical units. Models are offset slightly in time so their bars
    do not overlap (``x``; ``time`` is the true target time).
    """
    from app.models.execution import live_config
    from app.models.dataset import process, query_channels
    now = schema.parse_time(now) if now is not None else schema.now_utc()
    ds_cfg, errors = store.load_dataset(ds_id)
    if ds_cfg is None:
        raise StoreError({"": f"no data set {ds_id!r}"})
    if errors:
        raise StoreError({"": f"{ds_id} has errors"})
    targets = schema.target_channels(ds_cfg)
    options = []
    for ch in targets:
        label, unit = channel_text(store, ch)
        options.append({"value": schema.channel_key(ch), "label": label, "unit": unit})
    if not options:
        raise StoreError({"": f"{ds_id} has no target channel"})
    channel = channel if channel in [o["value"] for o in options] else options[0]["value"]
    option = next(o for o in options if o["value"] == channel)
    ch = next(c for c in targets if schema.channel_key(c) == channel)
    tz = store.tz
    doc = {"dataset": {"id": ds_id, "name": ds_cfg.get("name") or ds_id},
           "channels": options, "channel": channel, "label": option["label"],
           "unit": option["unit"], "now": _local(now, tz),
           "actual": {"t": [], "v": []}, "actual_error": None, "models": []}

    # Actuals: the data set's own resampling, target column (hold at the end,
    # where the interpolated value still waits for the next observation).
    freq = schema.parse_duration(ds_cfg["frequency"])
    stop = schema.floor_to_grid(now, freq)
    start = stop - pd.Timedelta(hours=hours)
    if source is None:
        doc["actual_error"] = "no live data: InfluxDB is not configured"
    else:
        try:
            cfg = live_config(ds_cfg)
            cfg["channels"] = [ch]
            labels, raw = query_channels(source, cfg, start, stop)
            grid = process(cfg, labels, raw, tz=tz)["grid"]
            values = grid[channel]
            hold = channel + "|hold"
            if hold in grid:
                values = values.fillna(grid[hold])
            doc["actual"] = {"t": [t.tz_convert(tz).strftime(LOCAL_FORMAT) for t in labels],
                             "v": [None if pd.isna(v) else round(float(v), 4) for v in values]}
        except Exception as e:
            doc["actual_error"] = f"could not read the data: {e}"

    shown = []
    for model_id in store.model_ids():
        try:
            mcfg = read_json(store.model_path(model_id)) or {}
        except (json.JSONDecodeError, OSError):
            continue
        if mcfg.get("dataset") != ds_id or not mcfg.get("active"):
            continue
        meta = store.meta(model_id) if store.artifact_path(model_id) else None
        live = _live_file(store, model_id)
        latest = live.get("latest")
        entry = {"id": model_id, "name": mcfg.get("name") or model_id, "issued_at": None,
                 "stale": False, "points": [], "note": None}
        if meta is None:
            entry["note"] = "untrained"
        elif not latest or live.get("generation") != meta.get("generation"):
            entry["note"] = "no prediction yet"
        else:
            issued = schema.parse_time(latest["issued_at"])
            every = schema.parse_duration(mcfg.get("every") or schema.DEFAULTS["every"])
            entry["issued_at"] = _local(issued, tz)
            entry["stale"] = (now - issued).total_seconds() > 2 * every + 60
            if entry["stale"]:
                run = last_run(store, model_id, live)
                entry["note"] = (f"latest prediction from {when(latest['issued_at'], tz)}"
                                 + (f"; last run: {run['reason']}" if run and run.get("reason") else ""))
            bars = _error_bars(store, model_id, meta, live)
            for h in ds_cfg.get("horizons") or []:
                v = (latest.get("values") or {}).get(channel, {}).get(h)
                if v is None:
                    continue
                own = (latest.get("std") or {}).get(channel, {}).get(h)
                bar = {"rms": own, "from": "model"} if own is not None else \
                    (bars.get(channel) or {}).get(h) or {"rms": None, "from": None}
                target = issued + pd.Timedelta(seconds=schema.parse_duration(h))
                entry["points"].append({"horizon": h, "time": _local(target, tz),
                                        "value": round(float(v), 4),
                                        "error": None if bar["rms"] is None else round(float(bar["rms"]), 4),
                                        "error_from": bar["from"], "target": target})
        shown.append(entry)
    shown.sort(key=lambda e: e["name"].lower())
    # Offsets: a few minutes apart, centred on the target time, so the bars
    # of several models at one horizon stand side by side.
    hz = [schema.parse_duration(h) for h in ds_cfg.get("horizons") or []]
    step = max(60, min(hz) // 15) if hz else 60
    n = len(shown)
    for i, entry in enumerate(shown):
        offset = pd.Timedelta(seconds=int((i - (n - 1) / 2) * step))
        for p in entry["points"]:
            p["x"] = _local(p.pop("target") + offset, tz)
    doc["models"] = shown
    doc["version"] = version_of(doc)
    return doc


def all_models_doc(store):
    """The read-only list at the bottom of the Models tab: every model with
    its data set, state, whether it is active and its last run."""
    rows = []
    for model_id in store.model_ids():
        try:
            cfg = read_json(store.model_path(model_id)) or {}
        except (json.JSONDecodeError, OSError):
            continue
        try:
            state = store.model_state(model_id)
        except Exception:
            state = {"state": "unknown"}
        rows.append({"id": model_id, "name": cfg.get("name") or model_id,
                     "dataset": cfg.get("dataset"), "type_label": _type_label(cfg.get("model")),
                     "state": state["state"], "state_label": _state_text(state, cfg.get("dataset")),
                     "active": bool(cfg.get("active")), "every": cfg.get("every"),
                     "last_run": last_run(store, model_id)})
    rows.sort(key=lambda r: r["name"].lower())
    doc = {"models": rows, "active": sum(1 for r in rows if r["active"])}
    doc["version"] = version_of(doc)
    return doc
