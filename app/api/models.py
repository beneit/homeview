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
    GET    api/models/jobs                         the job strip
    POST   api/models/jobs/<id>/restart            a failed or interrupted job, again
    POST   api/models/jobs/<id>/dismiss            take a finished job off the board

Thin on purpose: every route calls one function of ``app/models/`` (mostly
``app.models.views`` and the store) and returns the result. Refusals from the
store come back as 400 with ``errors``: ``{path: message}``, the paths the
form shows them next to.
"""

import logging

from flask import Blueprint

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
    return ok(**views.jobs_doc(store, queue.list() if queue else []),
              runtime=services().feature_ok("models_runtime"))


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
