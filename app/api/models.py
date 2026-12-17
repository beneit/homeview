"""
The Models tab's routes, part 1: exclusions, data sets, the data set form
and jobs (designs/model-design.md, "Frontend and API", build step 6).

    GET    api/models/exclusions                   the global exclusions
    POST   api/models/exclusions                   add {start, end, nodes, note}
    PUT    api/models/exclusions/<id>              edit
    DELETE api/models/exclusions/<id>
    GET    api/models/datasets                     grouped by lineage, with state and flags
    GET    api/models/datasets/<id>                config, build summary, coverage strip, models
    POST   api/models/datasets/resolve             the form helper: defaults, errors, hints
    POST   api/models/datasets                     save a new data set {draft, as, from, build?}
    PUT    api/models/datasets/<id>                replace a draft {draft, build?}
    PATCH  api/models/datasets/<id>                behaviour fields only {name, live_half_life}
    POST   api/models/datasets/<id>/build          queue a build (a draft)
    POST   api/models/datasets/<id>/rebuild        queue a rebuild (a built data set)
    POST   api/models/datasets/<id>/revert         undo a hand edit of the data fields
    POST   api/models/datasets/<id>/edits-as-version   keep a hand edit as a new version
    DELETE api/models/datasets/<id>/data           delete the built data only
    DELETE api/models/datasets/<id>                only when no model is on it
    GET    api/models/jobs?scope=data|models       a tab's job strip (builds | training, porting)
    POST   api/models/jobs/<id>/restart            a failed or interrupted job, again
    POST   api/models/jobs/<id>/dismiss            take a finished job off the board

The Models tab's routes (build step 8):

    GET    api/models/registry                     model types, availability, parameters
    GET    api/models/models?dataset=<id>          the table for one data set, display-ready
    GET    api/models/models/<id>                  config, state, history, cell grid, actions
    POST   api/models/models/resolve               the model form's helper
    POST   api/models/models                       create {as: "new", dataset, draft, train?}
    PUT    api/models/models/<id>                  edit {draft}
    GET    api/models/models/<id>/dependents   what deleting it affects (the confirmation)
    DELETE api/models/models/<id>               never refused for dependents: deletes its
                                                predictions too, strands the data sets that
                                                read them, deactivates their models
    GET    api/models/models/<id>/compat?dataset=<id>   port and retrain check
    POST   api/models/models/<id>/train            queue a train / retrain on its data set
    POST   api/models/models/<id>/retrain          the same; {to: <id>} fits on another
                                                   version and moves the model there
    POST   api/models/models/<id>/port             {to: <id>}: move, weights untouched
    POST   api/models/models/<id>/duplicate        {name?}: immediate, a new uid

Execution (build step 11):

    POST   api/models/models/<id>/active           {active: true|false}; activating is
                                                   refused for an untrained model, a
                                                   stranded data set or a cycle
    GET    api/models/forecast?dataset=<id>&channel=<key>   the last 24 h of actuals and
                                                   every active model's latest prediction
                                                   with error bars, physical units
    GET    api/models/all                          every model: data set, state, active,
                                                   last run (the read-only list)

train, retrain and port take ``delete_when_empty: <data set id>`` (the port
dialog's "delete the old version once no models are left on it").

Thin on purpose: every route calls one function of ``app/models/`` (mostly
``app.models.views`` and the store) and returns the result. Refusals from the
store come back as 400 with ``errors``: ``{path: message}``, the paths the
form shows them next to.
"""

import logging

from flask import Blueprint, request

from app.api.common import body_json, fail, ok, requires, services
from app.models import views
from app.models.store import StoreError

logger = logging.getLogger(__name__)

bp = Blueprint("models", __name__, url_prefix="/models")


def _store():
    """The ModelStore, or the 503 to answer when the webservice has none."""
    store = services().model_store
    if store is None:
        return None, fail("models are not configured", 503, feature="models_runtime")
    return store, None


def _refused(e):
    return fail(str(e), 400, errors=e.errors)


def _active_job(store, ds_id):
    return any(j.get("dataset") == ds_id and j.get("state") in ("queued", "running")
               for j in services().model_jobs.list()) if services().model_jobs else False


def _submit(kind, ds_id):
    """Queue a build or rebuild and wake the runtime; returns the job row."""
    svc = services()
    job = svc.model_jobs.submit(kind, dataset=ds_id)
    if svc.model_runtime is not None:
        svc.model_runtime.wake()
    return views.job_row(svc.model_store, job)


def _queue_build(store, ds_id, kind):
    """Checks shared by build and rebuild; returns (job, error response)."""
    cfg, errors = store.load_dataset(ds_id)
    if cfg is None:
        return None, fail(f"no data set {ds_id!r}", 404)
    frozen = store.is_frozen(ds_id)
    if kind == "build" and frozen:
        return None, fail(f"{ds_id} is built already; rebuild it instead", 409)
    if kind == "rebuild" and not frozen:
        return None, fail(f"{ds_id} has never been built", 409)
    if errors:
        return None, fail("the config is not valid", 400, errors=errors)
    if kind == "rebuild" and store.edited_after_build(ds_id):
        return None, fail(f"{ds_id} was edited after its build; revert it, or save the "
                          f"edits as a new version", 409)
    from app.models.dataset import unresolved_models
    from app.signals.catalog import Catalog
    missing = unresolved_models(cfg, Catalog(store))
    if missing:
        return None, fail(f"{ds_id}: " + "; ".join(missing) + (
            f": it is {views.STRANDED}" if kind == "rebuild" else
            ": remove or replace the channel first"), 409)
    if _active_job(store, ds_id):
        return None, fail(f"a job for {ds_id} is queued or running already", 409)
    return _submit(kind, ds_id), None


# ---------------------------------------------------------------------- #
#  Exclusions                                                            #
# ---------------------------------------------------------------------- #
@bp.route("/exclusions")
def exclusions():
    store, error = _store()
    if error:
        return error
    return ok(**views.exclusions_doc(store))


@bp.route("/exclusions", methods=["POST"])
@requires("write_config")
def exclusion_add():
    store, error = _store()
    if error:
        return error
    try:
        item = store.add_exclusion(views.exclusion_input(body_json(), store.tz))
    except StoreError as e:
        return _refused(e)
    return ok(exclusion=views.exclusion_row(store, item))


@bp.route("/exclusions/<ex_id>", methods=["PUT"])
@requires("write_config")
def exclusion_update(ex_id):
    store, error = _store()
    if error:
        return error
    try:
        item = store.update_exclusion(ex_id, views.exclusion_input(body_json(), store.tz))
    except StoreError as e:
        return _refused(e)
    return ok(exclusion=views.exclusion_row(store, item))


@bp.route("/exclusions/<ex_id>", methods=["DELETE"])
@requires("write_config")
def exclusion_delete(ex_id):
    store, error = _store()
    if error:
        return error
    try:
        store.delete_exclusion(ex_id)
    except StoreError as e:
        return _refused(e)
    return ok(message=f"Exclusion {ex_id} deleted. Data sets that copied it keep their copy.")


# ---------------------------------------------------------------------- #
#  Data sets                                                             #
# ---------------------------------------------------------------------- #
@bp.route("/datasets")
def datasets():
    store, error = _store()
    if error:
        return error
    return ok(**views.datasets_doc(store))


@bp.route("/datasets/<ds_id>")
def dataset(ds_id):
    store, error = _store()
    if error:
        return error
    try:
        return ok(**views.dataset_detail(store, ds_id))
    except StoreError as e:
        return fail(str(e), 404)


@bp.route("/datasets/resolve", methods=["POST"])
def dataset_resolve():
    store, error = _store()
    if error:
        return error
    try:
        return ok(**views.resolve_form(store, body_json()))
    except StoreError as e:
        return _refused(e)


def _after_save(store, cfg, body, created):
    """Answer a save, queueing the build first when the form asked for it."""
    out = {"dataset": cfg}
    if body.get("build"):
        if not services().feature_ok("models_runtime"):
            out["message"] = (f"Saved {cfg['id']} as a draft; it could not be built: "
                              f"the models runtime is not running")
        else:
            out["job"] = _submit("build", cfg["id"])
            out["message"] = f"Saved {cfg['id']}; the build is queued."
    else:
        _, problems = store.load_dataset(cfg["id"])
        out["message"] = (f"Saved {cfg['id']} as a draft." if created else f"Saved {cfg['id']}.") + (
            f" It has {len(problems)} problem{'' if len(problems) == 1 else 's'} to fix before "
            f"it can be built." if problems else "")
    return ok(**out)


@bp.route("/datasets", methods=["POST"])
@requires("write_config")
def dataset_create():
    store, error = _store()
    if error:
        return error
    body = body_json()
    try:
        cfg = views.save_dataset(store, body)
    except StoreError as e:
        return _refused(e)
    return _after_save(store, cfg, body, True)


@bp.route("/datasets/<ds_id>", methods=["PUT"])
@requires("write_config")
def dataset_update(ds_id):
    store, error = _store()
    if error:
        return error
    if _active_job(store, ds_id):
        return fail(f"a job for {ds_id} is queued or running", 409)
    body = body_json()
    try:
        cfg = views.update_draft(store, ds_id, body)
    except StoreError as e:
        return _refused(e)
    return _after_save(store, cfg, body, False)


@bp.route("/datasets/<ds_id>", methods=["PATCH"])
@requires("write_config")
def dataset_patch(ds_id):
    store, error = _store()
    if error:
        return error
    body = body_json()
    changes = {k: body[k] for k in body}
    try:
        cfg = store.patch_dataset(ds_id, changes)
    except StoreError as e:
        return _refused(e)
    return ok(dataset=cfg, message=f"Saved. {ds_id} keeps its data and its models.")


@bp.route("/datasets/<ds_id>/build", methods=["POST"])
@requires("models_runtime")
def dataset_build(ds_id):
    store, error = _store()
    if error:
        return error
    job, error = _queue_build(store, ds_id, "build")
    if error:
        return error
    return ok(job=job, message=f"The build of {ds_id} is queued.")


@bp.route("/datasets/<ds_id>/rebuild", methods=["POST"])
@requires("models_runtime")
def dataset_rebuild(ds_id):
    store, error = _store()
    if error:
        return error
    job, error = _queue_build(store, ds_id, "rebuild")
    if error:
        return error
    return ok(job=job, message=f"The rebuild of {ds_id} is queued.")


@bp.route("/datasets/<ds_id>/revert", methods=["POST"])
@requires("write_config")
def dataset_revert(ds_id):
    store, error = _store()
    if error:
        return error
    try:
        cfg = store.revert_dataset(ds_id)
    except StoreError as e:
        return _refused(e)
    return ok(dataset=cfg, message=f"{ds_id} is back to what was built.")


@bp.route("/datasets/<ds_id>/edits-as-version", methods=["POST"])
@requires("write_config")
def dataset_edits_as_version(ds_id):
    store, error = _store()
    if error:
        return error
    try:
        cfg = views.save_edits_as_version(store, ds_id)
    except StoreError as e:
        return _refused(e)
    return ok(dataset=cfg, message=f"The edits are saved as {cfg['id']} (a draft); "
                                   f"{ds_id} is back to what was built.")


@bp.route("/datasets/<ds_id>/data", methods=["DELETE"])
@requires("write_config")
def dataset_delete_data(ds_id):
    store, error = _store()
    if error:
        return error
    if _active_job(store, ds_id):
        return fail(f"a job for {ds_id} is queued or running", 409)
    try:
        store.dataset(ds_id)
    except StoreError as e:
        return fail(str(e), 404)
    removed = store.delete_data(ds_id)
    return ok(message=f"The data of {ds_id} is deleted; rebuild it to train on it again."
              if removed else f"{ds_id} had no data on disk.")


@bp.route("/datasets/<ds_id>", methods=["DELETE"])
@requires("write_config")
def dataset_delete(ds_id):
    store, error = _store()
    if error:
        return error
    if _active_job(store, ds_id):
        return fail(f"a job for {ds_id} is queued or running", 409)
    try:
        store.delete_dataset(ds_id)
    except StoreError as e:
        return _refused(e)
    return ok(message=f"Data set {ds_id} deleted.")


# ---------------------------------------------------------------------- #
#  Jobs                                                                  #
# ---------------------------------------------------------------------- #
@bp.route("/jobs")
def jobs():
    store, error = _store()
    if error:
        return error
    queue = services().model_jobs
    try:
        doc = views.jobs_doc(store, queue.list() if queue else [],
                             scope=request.args.get("scope") or None)
    except StoreError as e:
        return _refused(e)
    return ok(**doc, runtime=services().feature_ok("models_runtime"))


@bp.route("/jobs/<job_id>/dismiss", methods=["POST"])
def job_dismiss(job_id):
    store, error = _store()
    if error:
        return error
    queue = services().model_jobs
    if queue is None:
        return fail("models are not configured", 503, feature="models_runtime")
    try:
        queue.dismiss(job_id)
    except ValueError as e:
        return fail(str(e), 400)
    return ok()


@bp.route("/jobs/<job_id>/restart", methods=["POST"])
@requires("models_runtime")
def job_restart(job_id):
    store, error = _store()
    if error:
        return error
    try:
        job = services().model_jobs.restart(job_id)
    except ValueError as e:
        return fail(str(e), 400)
    if services().model_runtime is not None:
        services().model_runtime.wake()
    return ok(job=views.job_row(store, job), message=f"{job['kind'].capitalize()} queued again.")


# ---------------------------------------------------------------------- #
#  Models (build step 8)                                                 #
# ---------------------------------------------------------------------- #
def _model_busy(model_id):
    queue = services().model_jobs
    return queue is not None and any(
        j.get("model") == model_id and j.get("state") in ("queued", "running")
        for j in queue.list())


def _known_model(store, model_id):
    """``(cfg, errors, response)``: the 404 when there is no such model."""
    cfg, errors = store.load_model(model_id)
    if cfg is None:
        return None, None, fail(f"no model {model_id!r}", 404)
    return cfg, errors, None


@bp.route("/registry")
def registry():
    return ok(**views.registry_doc())


@bp.route("/models")
def models_table():
    store, error = _store()
    if error:
        return error
    ds_id = request.args.get("dataset")
    if not ds_id:
        return fail("which data set? ?dataset=<id>", 400)
    try:
        return ok(**views.models_doc(store, ds_id))
    except StoreError as e:
        return fail(str(e), 404)


@bp.route("/models/<model_id>")
def model(model_id):
    store, error = _store()
    if error:
        return error
    try:
        return ok(**views.model_detail(store, model_id))
    except StoreError as e:
        return fail(str(e), 404)


@bp.route("/models/resolve", methods=["POST"])
def model_resolve():
    store, error = _store()
    if error:
        return error
    try:
        return ok(**views.model_form(store, body_json()))
    except StoreError as e:
        return _refused(e)


def _queue_model(store, model_id, kind, to=None, delete_when_empty=None):
    """
    Checks shared by train, retrain and port; queues the job. Returns
    ``(job row, error response)``.
    """
    cfg, errors, missing = _known_model(store, model_id)
    if missing:
        return None, missing
    if errors:
        return None, fail("the model's config is not valid", 400, errors=errors)
    if _model_busy(model_id):
        return None, fail(f"a job for {model_id} is queued or running already", 409)
    target = to or cfg.get("dataset")
    if kind == "port" and (not to or to == cfg.get("dataset")):
        return None, fail("port to which data set? {to: <id>}, another version", 400)
    try:
        result = views.model_compat(store, model_id, target)
    except StoreError as e:
        return None, fail(str(e), 404)
    part = result["port" if kind == "port" else "retrain"]
    if not part["ok"]:
        action = "port" if kind == "port" else "train"
        return None, fail(f"cannot {action}: " + "; ".join(part["blocked"]), 400,
                          blocked=part["blocked"])
    args = {}
    if to and to != cfg.get("dataset"):
        args["to"] = to
    if delete_when_empty:
        args["delete_when_empty"] = delete_when_empty
    svc = services()
    job = svc.model_jobs.submit(kind, model=model_id, **args)
    if svc.model_runtime is not None:
        svc.model_runtime.wake()
    return views.job_row(store, job), None


@bp.route("/models", methods=["POST"])
@requires("write_config")
def model_create():
    store, error = _store()
    if error:
        return error
    body = body_json()
    try:
        cfg = views.save_model_form(store, dict(body, **{"as": "new"}))
    except StoreError as e:
        return _refused(e)
    out = {"model": cfg, "message": f"Saved {cfg['id']}."}
    if body.get("train"):
        if not services().feature_ok("models_runtime"):
            out["message"] = (f"Saved {cfg['id']}; it could not be trained: the models "
                              f"runtime is not running.")
        else:
            job, refusal = _queue_model(store, cfg["id"], "train")
            if refusal is not None:
                out["message"] = (f"Saved {cfg['id']}; it cannot be trained yet: "
                                  f"{refusal[0].get_json()['error']}")
            else:
                out["job"] = job
                out["message"] = f"Saved {cfg['id']}; training is queued."
    return ok(**out)


@bp.route("/models/<model_id>", methods=["PUT"])
@requires("write_config")
def model_update(model_id):
    store, error = _store()
    if error:
        return error
    _, _, missing = _known_model(store, model_id)
    if missing:
        return missing
    if _model_busy(model_id):
        return fail(f"a job for {model_id} is queued or running", 409)
    body = body_json()
    try:
        cfg = views.save_model_form(store, dict(body, **{"as": "edit", "from": model_id}))
    except StoreError as e:
        return _refused(e)
    changed = store.model_state(model_id).get("changed")
    return ok(model=cfg, message=f"Saved {model_id}."
              + (" It differs from what it was fitted with: retrain to apply it." if changed else ""))


@bp.route("/models/<model_id>/dependents")
def model_dependents(model_id):
    store, error = _store()
    if error:
        return error
    _, _, missing = _known_model(store, model_id)
    if missing:
        return missing
    return ok(**views.model_dependents(store, model_id))


def _prediction_deleter():
    """
    Deletes a model's measurement from ``<prefix>_models``, or None when
    there is no InfluxDB configured (nothing was ever written then).
    """
    svc = services()
    if svc.influx_client is None:
        return None
    prefix = (svc.dashboard_config.get("influx") or {}).get("bucket")
    if not prefix:
        return None

    def delete(model_id):
        from app.util.influxdb import delete_measurement
        delete_measurement(svc.influx_client, svc.influx_org, f"{prefix}_models", model_id)
    return delete


@bp.route("/models/<model_id>", methods=["DELETE"])
@requires("write_config")
def model_delete(model_id):
    """
    Never refused for having dependents: the confirmation lists them
    (``/dependents``). Its predictions go first; if InfluxDB cannot delete
    them, nothing is deleted (a later model with the same id would
    otherwise inherit them).
    """
    store, error = _store()
    if error:
        return error
    _, _, missing = _known_model(store, model_id)
    if missing:
        return missing
    if _model_busy(model_id):
        return fail(f"a job for {model_id} is queued or running", 409)
    deleter = _prediction_deleter()
    if deleter is not None and not services().influx_ok():
        return fail("InfluxDB is not reachable: the model's predictions cannot be deleted, so "
                    "the model is kept", 503, feature="influx")
    try:
        info = views.delete_model(store, model_id, deleter)
    except Exception as e:
        logger.error(f"deleting {model_id}: {e}", exc_info=True)
        return fail(f"could not delete {model_id}: {e}", 500)
    return ok(message=" ".join([f"Model {model_id} deleted."] + info["lines"][1:]),
              dependents=info)


@bp.route("/models/<model_id>/compat")
def model_compat(model_id):
    store, error = _store()
    if error:
        return error
    _, _, missing = _known_model(store, model_id)
    if missing:
        return missing
    ds_id = request.args.get("dataset")
    if not ds_id:
        return fail("which data set? ?dataset=<id>", 400)
    try:
        return ok(**views.model_compat(store, model_id, ds_id))
    except StoreError as e:
        return fail(str(e), 404)


def _model_job_route(model_id, kind):
    store, error = _store()
    if error:
        return error
    body = body_json()
    job, error = _queue_model(store, model_id, kind, to=body.get("to"),
                              delete_when_empty=body.get("delete_when_empty"))
    if error:
        return error
    return ok(job=job, message=f"{job['label']} is queued.")


@bp.route("/models/<model_id>/train", methods=["POST"])
@requires("models_runtime")
def model_train(model_id):
    store, error = _store()
    if error:
        return error
    kind = "retrain" if store.artifact_path(model_id) else "train"
    return _model_job_route(model_id, kind)


@bp.route("/models/<model_id>/retrain", methods=["POST"])
@requires("models_runtime")
def model_retrain(model_id):
    return _model_job_route(model_id, "retrain")


@bp.route("/models/<model_id>/port", methods=["POST"])
@requires("write_config")
def model_port(model_id):
    """
    An untrained model only changes its data set: done at once. A trained
    one is re-evaluated on the new version's test part: a job.
    """
    store, error = _store()
    if error:
        return error
    cfg, errors, missing = _known_model(store, model_id)
    if missing:
        return missing
    if store.artifact_path(model_id) is None and not errors and not _model_busy(model_id):
        body = body_json()
        to = body.get("to")
        if not to or to == cfg.get("dataset"):
            return fail("port to which data set? {to: <id>}, another version", 400)
        try:
            result = views.model_compat(store, model_id, to)
        except StoreError as e:
            return fail(str(e), 404)
        if not result["port"]["ok"]:
            return fail("cannot port: " + "; ".join(result["port"]["blocked"]), 400,
                        blocked=result["port"]["blocked"])
        from app.models import training
        from app.models.jobs import delete_if_empty
        training.port(store, model_id, to)
        message = f"{model_id} is on {to} now."
        if body.get("delete_when_empty") and delete_if_empty(store, body["delete_when_empty"]):
            message += f" {body['delete_when_empty']} had no models left and is deleted."
        return ok(message=message)
    if not services().feature_ok("models_runtime"):
        return fail("the models runtime is not running", 503, feature="models_runtime")
    return _model_job_route(model_id, "port")


@bp.route("/models/<model_id>/duplicate", methods=["POST"])
@requires("write_config")
def model_duplicate(model_id):
    store, error = _store()
    if error:
        return error
    _, errors, missing = _known_model(store, model_id)
    if missing:
        return missing
    if errors:
        return fail("the model's config is not valid", 400, errors=errors)
    name = (body_json().get("name") or "").strip() or None
    new = store.duplicate_model(model_id, name)
    return ok(model=new, message=f"Duplicated as {new['id']}.")


# ---------------------------------------------------------------------- #
#  Execution (build step 11)                                             #
# ---------------------------------------------------------------------- #
@bp.route("/models/<model_id>/active", methods=["POST"])
@requires("write_config")
def model_active(model_id):
    store, error = _store()
    if error:
        return error
    _, _, missing = _known_model(store, model_id)
    if missing:
        return missing
    body = body_json()
    active = body.get("active")
    if not isinstance(active, bool):
        return fail("active must be true or false", 400)
    try:
        cfg = store.set_active(model_id, active)
    except StoreError as e:
        return _refused(e)
    runtime = services().model_runtime
    if runtime is not None:
        runtime.wake()
    if active and not services().models_ok():
        message = (f"{model_id} is active, but the models runtime is not running: it "
                   f"predicts once the webservice runs it (see its log).")
    elif active:
        message = f"{model_id} is active: it predicts from its next tick ({cfg.get('every')})."
    else:
        message = f"{model_id} is no longer active."
    return ok(message=message, active=bool(cfg.get("active")))


@bp.route("/forecast")
def forecast():
    store, error = _store()
    if error:
        return error
    ds_id = request.args.get("dataset")
    if not ds_id:
        return fail("which data set? ?dataset=<id>", 400)
    from app.api.variables import signal_source
    try:
        return ok(**views.forecast_doc(store, signal_source(), ds_id,
                                       request.args.get("channel")))
    except StoreError as e:
        return fail(str(e), 404)


@bp.route("/all")
def all_models():
    store, error = _store()
    if error:
        return error
    doc = views.all_models_doc(store)
    runtime = services().model_runtime
    doc["runtime"] = runtime.status() if runtime is not None and hasattr(runtime, "status") \
        else {"executing": False}
    return ok(**doc)
