"""
The automation engine: the one place where triggers fire and actions run.

Lives in recorder.py, as an asyncio task alongside the InfluxDB writer and the
BLE scanner. That is where the data already is -- the Zigbee state cache and
every BLE reading pass through this process -- so evaluating an automation
costs a few dict lookups and no database query. It is also the process that is
always running, which is what you want from the thing that is supposed to
switch your lights whether or not a browser is open.

Shape of a tick (default every 5 s)::

    reload config if the file changed   (one stat() call)
    for each enabled automation:
        did its trigger fire?           edge detection, see below
        if so, do its conditions hold?  level check against WorldState
        if so, dispatch its actions     Zigbee2MQTT .../set publishes
    write heartbeat

Triggers are edges, conditions are levels
----------------------------------------
That distinction is the whole model. A trigger is a *moment* -- the clock
passing 11:00, a window opening, a temperature crossing 24 degrees. A condition
is a *state* that is either true or false whenever you ask. So triggers need
memory of the previous tick and conditions do not.

Three consequences are handled explicitly here, because each one is a bug the
first time you meet it in the wild:

**A restart must not look like a world of changes.** The first time an
automation is seen, its trigger state is *primed* from the current values and
nothing fires. Otherwise every recorder restart would look like every sensor
had just changed at once.

**A missed time window must not fire late.** If the recorder was down at 11:00
and starts at 14:00, running the 11:00 automation then is wrong -- the point of
"turn the light on at 11:00" is 11:00. Anything older than ``grace_sec`` is
dropped and reported, so it shows up in the UI as a skip with a reason rather
than vanishing.

**A threshold must not chatter.** A temperature hovering at 24.0 would fire on
every tick with a naive ``prev < x <= now`` test. Instead each threshold
trigger carries an *armed* flag: it arms only once the value has retreated past
``value -/+ hysteresis``, and disarms when it fires.

Unknown and stale values are fail-safe: a condition over a value the engine
cannot trust is false, and the reason is recorded. Not firing silently is the
worst thing a home automation can do, so every suppressed fire leaves a
sentence behind explaining itself.
"""

import asyncio
import json
import logging
import time

from app.automation import schema, store
from app.automation.state import OK

logger = logging.getLogger(__name__)

DEFAULT_TICK_SEC = 5.0
# A time trigger older than this is reported as missed instead of fired.
DEFAULT_GRACE_SEC = 300.0
# Queue backlog in recorder.py above which the cache may be lagging reality.
QUEUE_LAG_WARNING = 50


# ---------------------------------------------------------------------- #
#  Condition evaluation (shared with the webservice's live preview)      #
# ---------------------------------------------------------------------- #
def _label(device_config, device, field):
    cfg = (device_config or {}).get(device) or {}
    return f"{cfg.get('name', device)} · {field}"


def evaluate_condition(world, condition, now=None, device_config=None):
    """
    Is this condition true right now?

    Pure apart from reading ``world``, and deliberately exported: the
    webservice's live preview in the editor calls exactly this function against
    its own WorldState, so what the editor shows you and what the engine
    decides can never drift apart.

    Args:
        world (WorldState): value source.
        condition (dict): a validated condition.
        now (datetime): aware local time; taken from ``world`` if omitted.
        device_config (dict): for display names in the explanation.

    Returns:
        tuple: ``(result, explanation)``. ``result`` is True, False, or None
        when the value is unusable (unknown/stale/offline) -- which the caller
        must treat as "do not run", but which reads differently in the UI.
    """
    now = world.now() if now is None else now
    kind = condition.get("kind")

    if kind == "device":
        device, field = condition.get("device"), condition.get("field")
        label = _label(device_config, device, field)
        if "max_age_sec" in condition:
            reading = world.read(device, field, condition["max_age_sec"])
        else:
            reading = world.read(device, field)
        if reading.status != OK:
            return None, f"{label}: {world.describe(device, field, reading)}"

        shown = world.describe(device, field, reading)
        op, want = condition.get("op", "=="), condition.get("value")

        if op in schema.EQUALITY_OPS:
            equal = schema.values_equal(reading.value, want)
            result = equal if op == "==" else not equal
        else:
            if not schema.is_number(reading.value):
                return None, (f"{label} is {reading.value!r}, which cannot be "
                              f"compared with {op}")
            left, right = float(reading.value), float(want)
            result = {">": left > right, "<": left < right,
                      ">=": left >= right, "<=": left <= right}[op]
        verdict = "holds" if result else "does not hold"
        return result, f"{label} is {shown} — {schema.describe_condition(condition, device_config)} {verdict}"

    if kind == "time_range":
        after = schema.parse_hhmm(condition.get("after"))
        before = schema.parse_hhmm(condition.get("before"))
        minutes = now.hour * 60 + now.minute
        if after is None or before is None:
            return None, "time range is not configured"
        if after <= before:
            result = after <= minutes < before
        else:
            # Spans midnight, e.g. 22:00 -> 06:00.
            result = minutes >= after or minutes < before
        return result, (f"local time is {now.strftime('%H:%M')}, window is "
                        f"{condition['after']}–{condition['before']}")

    if kind == "weekday":
        today = schema.DAYS[now.weekday()]
        days = condition.get("days") or []
        return today in days, (f"today is {today.capitalize()}, allowed: "
                               f"{', '.join(d.capitalize() for d in days)}")

    return None, f"unknown condition kind {kind!r}"


def evaluate_conditions(world, conditions, now=None, device_config=None):
    """
    Are all conditions satisfied?

    Returns:
        tuple: ``(ok, reason)``. ``reason`` explains the first failure, and is
        empty when everything holds. Conditions are ANDed; the list is at most
        one entry today, but the format and this loop already allow more.
    """
    for condition in conditions or []:
        result, explanation = evaluate_condition(world, condition, now, device_config)
        if result is None:
            return False, f"value not usable — {explanation}"
        if not result:
            return False, explanation
    return True, ""


# ---------------------------------------------------------------------- #
#  Per-automation trigger memory                                         #
# ---------------------------------------------------------------------- #
class _Runtime:
    """
    Everything the engine remembers about one automation between ticks.

    Keyed by automation id and discarded when the automation is deleted or its
    trigger is edited -- editing a threshold should re-arm it from scratch
    rather than inherit the old trigger's half-state.
    """

    __slots__ = ("signature", "fresh", "last_fired_ts", "fire_count",
                 "time_last_date", "interval_next_ts", "prev_value", "armed")

    def __init__(self, signature):
        self.signature = signature
        self.fresh = True            # not yet primed; nothing may fire
        self.last_fired_ts = None
        self.fire_count = 0
        self.time_last_date = None   # date whose time_of_day occurrence is done
        self.interval_next_ts = None
        self.prev_value = None       # last trusted value, for state_change
        self.armed = False           # threshold: has retreated past hysteresis


def _signature(trigger):
    return json.dumps(trigger or {}, sort_keys=True)


# ---------------------------------------------------------------------- #
#  The engine                                                            #
# ---------------------------------------------------------------------- #
class AutomationEngine:
    """
    Args:
        world (WorldState): value source and clock.
        dispatch (callable): ``fn(specs, source) -> int``, runs a list of
            devices.json-style command specs and returns how many commands went
            out. recorder.py passes a closure over its ZigbeeClient; the test
            harness passes a recorder. Injected rather than taking the client
            directly so the engine can be exercised with no hardware and no
            MQTT broker.
        path (str): config/automations.json.
        status (StatusWriter): optional; receives fires, skips and heartbeats.
        device_config (dict): for display names and the validation catalog.
        tick_sec (float): seconds between evaluations.
        grace_sec (float): how late a time trigger may fire.
        queue_depth (callable): optional ``fn() -> int`` reporting the recorder's
            InfluxDB queue depth, used only to warn that cached values may lag.
    """

    def __init__(self, world, dispatch, path=store.DEFAULT_PATH, status=None,
                 device_config=None, tick_sec=DEFAULT_TICK_SEC,
                 grace_sec=DEFAULT_GRACE_SEC, queue_depth=None):
        self.world = world
        self.dispatch = dispatch
        self.path = path
        self.status = status
        self.device_config = device_config if device_config is not None else getattr(
            world, "device_config", {})
        self.tick_sec = float(tick_sec)
        self.grace_sec = float(grace_sec)
        self.queue_depth = queue_depth

        self.catalog = getattr(world, "catalog", None)
        self.automations = []
        self.config_errors = []
        self._signature = None
        self._runtime = {}
        self._loaded_once = False
        self._warned_queue_at = 0.0

    # ------------------------------------------------------------------ #
    #  Configuration                                                     #
    # ------------------------------------------------------------------ #
    def reload_if_changed(self, force=False):
        """
        Re-read automations.json when its (mtime_ns, size) signature changes.

        One stat() per tick, which reads no file contents and costs
        microseconds. A file that fails to parse or validate leaves the
        currently armed set untouched -- a typo should cost you a log line, not
        your automations.
        """
        signature = store.file_signature(self.path)
        if not force and self._loaded_once and signature == self._signature:
            return False

        automations, errors, signature = store.load(self.path, self.catalog)
        self._signature = signature
        self._loaded_once = True

        if errors and not automations and self.automations:
            self.config_errors = errors
            message = "; ".join(errors)
            logger.error(f"Keeping {len(self.automations)} armed automation(s); "
                         f"{self.path} rejected: {message}")
            if self.status:
                self.status.set_config_error(message)
            return False

        for message in errors:
            logger.error(f"{self.path}: {message}")
        self.config_errors = errors
        self.automations = automations

        live = set()
        for automation in automations:
            auto_id = automation["id"]
            live.add(auto_id)
            signature_now = _signature(automation.get("trigger"))
            runtime = self._runtime.get(auto_id)
            if runtime is None or runtime.signature != signature_now:
                # New automation, or its trigger was edited: start clean so a
                # half-finished edge from the old definition cannot fire.
                self._runtime[auto_id] = _Runtime(signature_now)
        for stale_id in set(self._runtime) - live:
            del self._runtime[stale_id]

        enabled = sum(1 for a in automations if a.get("enabled"))
        logger.info(f"Automations loaded: {len(automations)} total, {enabled} enabled"
                    + (f", {len(errors)} problem(s)" if errors else ""))
        if self.status:
            self.status.set_config_error("; ".join(errors) if errors else None)
            self.status.set_loaded(enabled, live)
        return True

    # ------------------------------------------------------------------ #
    #  The tick                                                          #
    # ------------------------------------------------------------------ #
    async def run(self):
        """Run forever. recorder.py schedules this as an asyncio task."""
        logger.info(f"Automation engine starting (tick {self.tick_sec:g}s, "
                    f"config {self.path})")
        self.reload_if_changed(force=True)
        while True:
            try:
                self.tick()
            except Exception as e:
                logger.error(f"Automation tick failed: {e}", exc_info=True)
            await asyncio.sleep(self.tick_sec)

    def tick(self):
        """One evaluation pass. Separated from :meth:`run` so tests can step it."""
        self.reload_if_changed()
        self._check_queue_lag()

        now = self.world.now()
        for automation in self.automations:
            if not automation.get("enabled"):
                continue
            runtime = self._runtime.get(automation["id"])
            if runtime is None:
                runtime = self._runtime[automation["id"]] = _Runtime(
                    _signature(automation.get("trigger")))
            try:
                self._evaluate(automation, runtime, now)
            except Exception as e:
                logger.error(f"Automation {automation.get('name')!r} failed: {e}",
                             exc_info=True)
        # After a full pass every trigger has seen one sample, so edges from
        # here on are real changes rather than artefacts of starting up.
        for runtime in self._runtime.values():
            runtime.fresh = False

        if self.status:
            self.status.heartbeat()

    def _check_queue_lag(self):
        """Warn (at most every 5 min) if cached values may be behind reality."""
        if self.queue_depth is None:
            return
        try:
            depth = self.queue_depth()
        except Exception:
            return
        now = time.time()
        if depth > QUEUE_LAG_WARNING and (now - self._warned_queue_at) > 300:
            self._warned_queue_at = now
            logger.warning(f"InfluxDB queue depth {depth}: automation values for "
                           f"polled sensors may lag reality by several seconds")

    def _evaluate(self, automation, runtime, now):
        trigger = automation.get("trigger") or {}
        kind = trigger.get("kind")
        handler = {
            "time_of_day": self._trigger_time_of_day,
            "interval": self._trigger_interval,
            "state_change": self._trigger_state_change,
            "threshold": self._trigger_threshold,
        }.get(kind)
        if handler is None:
            logger.error(f"Automation {automation['name']!r}: unsupported trigger "
                         f"kind {kind!r}")
            return
        fired, detail = handler(automation, runtime, trigger, now)
        if fired:
            self._run(automation, runtime, now, detail)

    # ------------------------------------------------------------------ #
    #  Triggers                                                          #
    # ------------------------------------------------------------------ #
    def _day_allowed(self, trigger, now):
        days = trigger.get("days")
        if not days:
            return True
        return schema.DAYS[now.weekday()] in days

    def _trigger_time_of_day(self, automation, runtime, trigger, now):
        minutes = schema.parse_hhmm(trigger.get("at"))
        if minutes is None:
            return False, ""
        today = now.date()
        if runtime.time_last_date == today:
            return False, ""
        if not self._day_allowed(trigger, now):
            runtime.time_last_date = today
            return False, ""

        target = self.world.localize(
            now.replace(tzinfo=None).replace(hour=minutes // 60, minute=minutes % 60,
                                             second=0, microsecond=0))
        lateness = now.timestamp() - target.timestamp()
        if lateness < 0:
            return False, ""

        runtime.time_last_date = today
        if lateness <= self.grace_sec:
            return True, f"{trigger['at']} reached"

        # Too late to be what the user meant. Say so rather than firing or
        # staying silent -- this is almost always "the recorder was not running".
        reason = (f"missed the {trigger['at']} window by "
                  f"{_duration(lateness)}; not firing late")
        logger.warning(f"Automation {automation['name']!r}: {reason}")
        if runtime.fresh and self.status:
            self.status.record_skip(automation["id"], reason)
        return False, ""

    def _trigger_interval(self, automation, runtime, trigger, now):
        every = trigger.get("every_sec")
        if not every:
            return False, ""
        now_ts = now.timestamp()
        if runtime.interval_next_ts is None:
            # Start counting from now, so adding an automation does not fire it
            # immediately and a restart does not fire everything at once.
            runtime.interval_next_ts = now_ts + every
            return False, ""
        if now_ts < runtime.interval_next_ts:
            return False, ""

        # Re-base rather than accumulate: after a long pause we want the next
        # due time to be one interval from now, not a backlog to work through.
        runtime.interval_next_ts = now_ts + every
        if not self._day_allowed(trigger, now):
            return False, ""
        return True, f"every {_duration(every)} elapsed"

    def _trigger_state_change(self, automation, runtime, trigger, now):
        device, field = trigger.get("device"), trigger.get("field")
        reading = self.world.read(device, field)
        if reading.status != OK:
            # No trustworthy sample: hold the previous value so that a sensor
            # dropping out and coming back does not read as a change.
            if runtime.fresh:
                logger.info(f"Automation {automation['name']!r}: "
                            f"{_label(self.device_config, device, field)} is "
                            f"{reading.status} at startup; waiting for a value")
            return False, ""

        previous, current = runtime.prev_value, reading.value
        runtime.prev_value = current
        if runtime.fresh or previous is None:
            return False, ""          # priming pass
        if schema.values_equal(previous, current):
            return False, ""

        want_to = trigger.get("to")
        if not schema.values_equal(current, want_to):
            return False, ""
        if trigger.get("from") is not None and not schema.values_equal(
                previous, trigger["from"]):
            return False, ""

        label = _label(self.device_config, device, field)
        return True, (f"{label} changed "
                      f"{_short(previous)} → {_short(current)}")

    def _trigger_threshold(self, automation, runtime, trigger, now):
        device, field = trigger.get("device"), trigger.get("field")
        reading = self.world.read(device, field)
        if reading.status != OK or not schema.is_number(reading.value):
            return False, ""

        value = float(reading.value)
        threshold = float(trigger.get("value", 0.0))
        hysteresis = float(trigger.get("hysteresis", 0.0))
        above = trigger.get("direction") == "above"

        # Arming band: the value must come back past threshold -/+ hysteresis
        # before another crossing counts. With hysteresis 0 this degenerates to
        # the plain "was on the other side last tick" test.
        if above:
            rearm = value < threshold - hysteresis
            crossed = value >= threshold
        else:
            rearm = value > threshold + hysteresis
            crossed = value <= threshold

        if runtime.fresh:
            # Prime: arm only if currently waiting on the far side, so starting
            # up with the threshold already exceeded does not fire.
            runtime.armed = rearm
            return False, ""

        if rearm:
            runtime.armed = True
            return False, ""
        if crossed and runtime.armed:
            runtime.armed = False
            label = _label(self.device_config, device, field)
            verb = "rose above" if above else "fell below"
            return True, f"{label} {verb} {threshold:g} (now {value:g})"
        return False, ""

    # ------------------------------------------------------------------ #
    #  Firing                                                            #
    # ------------------------------------------------------------------ #
    def _run(self, automation, runtime, now, trigger_detail):
        auto_id, name = automation["id"], automation["name"]
        now_ts = now.timestamp()

        cooldown = automation.get("min_interval_sec") or 0
        if cooldown and runtime.last_fired_ts is not None:
            waited = now_ts - runtime.last_fired_ts
            if waited < cooldown:
                reason = (f"cooldown: fired {_duration(waited)} ago, "
                          f"minimum is {_duration(cooldown)}")
                logger.info(f"Automation {name!r}: {reason}")
                if self.status:
                    self.status.record_skip(auto_id, reason)
                return False

        ok, reason = evaluate_conditions(self.world, automation.get("conditions"),
                                         now, self.device_config)
        if not ok:
            logger.info(f"Automation {name!r}: {trigger_detail}, but skipped — {reason}")
            if self.status:
                self.status.record_skip(auto_id, reason)
            return False

        return self.fire_actions(automation, trigger_detail, runtime, now_ts)

    def fire_actions(self, automation, detail="manual", runtime=None, now_ts=None):
        """
        Run an automation's actions unconditionally.

        Also the path a future "Run now" would take from a process that owns an
        engine; the webservice does not need it, because dispatching a command
        spec needs nothing but a Zigbee client.
        """
        auto_id, name = automation["id"], automation["name"]
        actions = automation.get("actions") or []
        try:
            sent = self.dispatch(actions, f"automation {name!r}")
        except Exception as e:
            logger.error(f"Automation {name!r}: dispatch failed: {e}", exc_info=True)
            if self.status:
                self.status.record_skip(auto_id, f"dispatch failed: {e}")
            return False

        now_ts = time.time() if now_ts is None else now_ts
        if runtime is not None:
            runtime.last_fired_ts = now_ts
            runtime.fire_count += 1
        logger.info(f"Automation {name!r} fired: {detail} → "
                    f"{schema.describe_actions(actions, self.device_config)} "
                    f"({sent} command(s))")
        if self.status:
            self.status.record_fire(auto_id, detail, now_ts)
        return True

    # ------------------------------------------------------------------ #
    #  Introspection (used by tests and by log lines)                    #
    # ------------------------------------------------------------------ #
    def describe(self, automation):
        return schema.summary(automation, self.device_config)

    def runtime_of(self, auto_id):
        return self._runtime.get(auto_id)


def _duration(seconds):
    seconds = float(seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _short(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if schema.is_number(value):
        return f"{value:g}"
    return str(value)
