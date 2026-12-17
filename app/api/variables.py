"""
The Variables tab's routes (designs/variables-design.md, "Frontend and API").

    GET    api/variables                   formula variables, display-ready: outputs with
                                           current values or invalid reasons, uses, used by
    GET    api/variables/<id>              config and the same details
    POST   api/variables/resolve           the form helper: {as, from, draft, touched,
                                           options?, preview?} -> {resolved, errors, hints,
                                           preview}
    POST   api/variables                   create {as: new | duplicate, from?, draft}
    PUT    api/variables/<id>              edit {draft}
    GET    api/variables/<id>/dependents   what deleting it affects (the confirmation)
    DELETE api/variables/<id>              always allowed; dependents go stale
    GET    api/variables/model-outputs     every model's outputs, read-only
    GET    api/signals                     every signal of the three kinds: the source of
                                           every channel picker

Thin on purpose: every route calls one function of ``app/signals/views.py``.
The values are read through the data source (InfluxDB live); without one
they are missing, with the reason, and nothing else is affected.
"""

import logging

from flask import Blueprint, request

from app.api.common import body_json, fail, ok, requires, services
from app.models.store import StoreError
from app.signals import views

logger = logging.getLogger(__name__)

bp = Blueprint("variables", __name__)


def _store():
    store = services().model_store
    if store is None:
        return None, fail("variables are not configured", 503, feature="models_runtime")
    return store, None


def _refused(e):
    return fail(str(e), 400, errors=e.errors)


def signal_source():
    """The data source values are read from, or None (InfluxDB down)."""
    svc = services()
    source = getattr(svc, "signal_source", None)
    if source is not None:
        return source
    if svc.influx_client is None or not svc.influx_ok():
        return None
    from app.models.source import InfluxSource
    prefix = (svc.dashboard_config.get("influx") or {}).get("bucket")
    if not prefix:
        return None
    return InfluxSource(svc.influx_client, svc.influx_org, prefix)


@bp.route("/variables")
def variables():
    store, error = _store()
    if error:
        return error
    return ok(**views.variables_doc(store, signal_source()))


@bp.route("/variables/model-outputs")
def model_outputs():
    store, error = _store()
    if error:
        return error
    return ok(**views.model_outputs_doc(store, signal_source()))


@bp.route("/variables/<var_id>")
def variable(var_id):
    store, error = _store()
    if error:
        return error
    try:
        return ok(**views.variable_detail(store, var_id, signal_source()))
    except StoreError as e:
        return fail(str(e), 404)


@bp.route("/variables/<var_id>/dependents")
def variable_dependents(var_id):
    store, error = _store()
    if error:
        return error
    if var_id not in store.variables.ids():
        return fail(f"no variable {var_id!r}", 404)
    return ok(**views.dependents(store, var_id))


@bp.route("/variables/resolve", methods=["POST"])
def variable_resolve():
    store, error = _store()
    if error:
        return error
    body = body_json()
    try:
        source = signal_source() if body.get("preview", True) and body.get("draft") is not None \
            else None
        return ok(**views.resolve_form(store, body, source))
    except StoreError as e:
        return _refused(e)


@bp.route("/variables", methods=["POST"])
@requires("write_config")
def variable_create():
    store, error = _store()
    if error:
        return error
    body = body_json()
    if body.get("as") not in (None, "new", "duplicate"):
        return fail("as: new or duplicate", 400)
    try:
        doc = views.save_variable(store, dict(body, **{"as": body.get("as") or "new"}))
    except StoreError as e:
        return _refused(e)
    return ok(variable=doc, message=f"Saved {doc['id']}.")


@bp.route("/variables/<var_id>", methods=["PUT"])
@requires("write_config")
def variable_update(var_id):
    store, error = _store()
    if error:
        return error
    if var_id not in store.variables.ids():
        return fail(f"no variable {var_id!r}", 404)
    try:
        doc = views.save_variable(store, dict(body_json(), **{"as": "edit", "from": var_id}))
    except StoreError as e:
        return _refused(e)
    return ok(variable=doc, message=f"Saved {var_id}.")


@bp.route("/variables/<var_id>", methods=["DELETE"])
@requires("write_config")
def variable_delete(var_id):
    store, error = _store()
    if error:
        return error
    if var_id not in store.variables.ids():
        return fail(f"no variable {var_id!r}", 404)
    try:
        info = views.delete_variable(store, var_id)
    except StoreError as e:
        return _refused(e)
    return ok(message=" ".join([f"Variable {var_id} deleted."] + info["lines"]),
              used_by=info["used_by"])


@bp.route("/signals")
def signals():
    store, error = _store()
    if error:
        return error
    kinds = [k for k in (request.args.get("kinds") or "").split(",") if k] or None
    return ok(**views.signals_doc(store, kinds=tuple(kinds) if kinds else ("sensor", "var", "model")))
