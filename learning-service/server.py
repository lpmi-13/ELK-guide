"""Learning-session HTTP/WebSocket service for the adaptive incident lab."""

import base64
import hashlib
import json
import logging
import math
import os
import re
import secrets
import struct
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

from engine.evaluator import IGNORED_ACTIONS, OUTCOME_ACTIONS, OUTCOME_COMMANDS, SEARCH_ACTIONS, TIME_WINDOW_TOLERANCE_MINUTES, answer_phrases, current_goal, evaluate_action, guided_feedback, incident_moments, incident_timing, parse_instant, playbook_goals, recommended_window_start, relative_window, reveals_answer, score_session, scope_complete, window_miss, window_reaches_incident, window_reference, window_start, with_pinned_evidence
from engine.contracts import assert_catalog_valid, insert_goals
from engine.kql import view_query

PORT = int(os.getenv("PORT", "8091"))
CONTROLLER_URL = os.getenv("SCENARIO_CONTROLLER_URL", "http://scenario-controller:8092").rstrip("/")
ELASTICSEARCH_URL = os.getenv("ELASTICSEARCH_URL", "http://elasticsearch:9200").rstrip("/")
LEARNING_DIR = Path(os.getenv("LEARNING_DIR", "/app/learning"))
LOG_FILE = Path(os.getenv("LOG_DIR", "/tmp")) / "learning-service.json"
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
_log_writer = logging.getLogger("learning-service")
_log_writer.setLevel(logging.INFO)
_log_writer.propagate = False
_log_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=1, encoding="utf-8", delay=True
)
_log_handler.setFormatter(logging.Formatter("%(message)s"))
_log_writer.addHandler(_log_handler)
ALLOWED_ORIGINS = {value.rstrip("/") for value in os.getenv("ALLOWED_ORIGINS", "http://localhost:5601,http://127.0.0.1:5601,http://localhost:8090").split(",")}

sessions = {}
sessions_lock = threading.RLock()
# A session nobody has used for this long (no request, no coach connected) is dropped, so a service
# that runs for days does not hold every session it ever served. A tab that comes back to one is told
# the session has ended and offered the launcher. Matches the lab's data retention (LAB_RETENTION).
SESSION_RETENTION_SECONDS = float(os.getenv("SESSION_RETENTION_SECONDS", str(8 * 3600)))
write_lock = threading.Lock()

# Runs the launcher prepares while the learner is still choosing (the selected card and key), so Start
# only attaches a session. A run's incident is timed from when it was created, so one left waiting goes
# stale: past PREPARED_RUN_MAX_AGE_SECONDS it is no longer handed out, and the sweeper deletes it. At most
# MAX_PREPARED_RUNS wait at once (the oldest goes first), so a launcher left open can't pile them up.
PREPARED_RUN_MAX_AGE_SECONDS = float(os.getenv("PREPARED_RUN_MAX_AGE_SECONDS", "180"))
MAX_PREPARED_RUNS = int(os.getenv("MAX_PREPARED_RUNS", "2"))
# Only scenarios that write nothing shared can be prepared unasked: their own seeded data and saved
# objects. A live fault or a managed resource (an alert rule) would touch what other runs see.
PREPARABLE_STRATEGIES = {"seeded-events", "saved-objects"}
prepared_runs = {}
prepared_lock = threading.Lock()

MODE_POLICIES = {
    "demonstration": {"action_actor": "tutorial", "show_narration": True, "highlight_target": True, "validate_timing": "immediate", "allow_demonstrate_step": True},
    "guided": {"action_actor": "learner", "show_narration": True, "highlight_target": True, "validate_timing": "immediate", "allow_demonstrate_step": True},
    "challenge": {"action_actor": "learner", "show_narration": False, "highlight_target": False, "validate_timing": "debrief", "allow_demonstrate_step": False, "allow_hints": False},
}


# Guided step clock: active seconds a step may take before the coach gently checks in. Flat per
# reference command (never scaled by difficulty); a playbook step may override it with
# ``pace.expected_seconds``, but no budget is ever below MINIMUM_PACE_SECONDS.
MINIMUM_PACE_SECONDS = 45
PACE_DEFAULTS = {
    "set_time_range": 45,
    "open_field_statistics": 45,
    "inspect_field": 45,
    "add_filter": 60,
    "filter_top_value": 45,
    "set_filter_inclusion": 45,
    "filter_field_present": 45,
    "show_field_statistics": 45,
    "open_surrounding_documents": 60,
    "enter_kql": 60,
    "expand_document": 45,
}


def pace_seconds(step):
    override = (step.get("pace") or {}).get("expected_seconds")
    command = step.get("reference_action", {}).get("command")
    budget = override if isinstance(override, (int, float)) else PACE_DEFAULTS.get(command, MINIMUM_PACE_SECONDS)
    return int(max(MINIMUM_PACE_SECONDS, budget))


def now_iso():
    return datetime.now(timezone.utc).isoformat()


PARAM_TOKEN = re.compile(r"\$\{param\.([A-Za-z0-9_.]+)\}")


def _param_lookup(parameters, dotted):
    current = parameters
    for part in dotted.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


def resolve_parameters(value, parameters):
    """Resolve ``${param.<path>}`` tokens using the run's chosen parameters.

    Playbook and rubric templates are expanded from a pack's static ``variables``,
    but those variables can reference per-run parameters (for example the KQL that
    isolates the run's decisive signal). Resolving them here keeps the demonstrated
    query, accepted filters, validators, and hints aligned with the seeded data.
    """
    if not parameters:
        return value
    if isinstance(value, str):
        whole = PARAM_TOKEN.fullmatch(value)
        if whole:
            resolved = _param_lookup(parameters, whole.group(1))
            return resolved if resolved is not None else value

        def replace(match):
            resolved = _param_lookup(parameters, match.group(1))
            return match.group(0) if resolved is None else str(resolved)

        return PARAM_TOKEN.sub(replace, value)
    if isinstance(value, dict):
        return {key: resolve_parameters(item, parameters) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_parameters(item, parameters) for item in value]
    return value


def load_definition(folder, identifier):
    path = LEARNING_DIR / folder / f"{identifier}.json"
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def load_manifest_definition(manifest, kind):
    parameters = manifest.get("parameters", {})
    identifier = manifest[kind]
    if manifest.get("schema_version") == 2:
        path = LEARNING_DIR / "scenarios" / identifier
        if path.is_file():
            with path.open(encoding="utf-8") as stream:
                definition = json.load(stream)
            if definition.get("extends"):
                template_path = LEARNING_DIR / "templates" / f"{kind}s" / definition["extends"]
                with template_path.open(encoding="utf-8") as stream:
                    template = json.load(stream)
                variables = definition.get("variables", {})

                def expand(value):
                    if isinstance(value, str):
                        for key, item in variables.items():
                            value = value.replace(f"${{var.{key}}}", str(item))
                        return value
                    if isinstance(value, list):
                        return [expand(item) for item in value]
                    if isinstance(value, dict):
                        return {key: expand(item) for key, item in value.items()}
                    return value

                result = expand(template)
                goal_overrides = {goal_id: expand(patch) for goal_id, patch in definition.get("goal_overrides", {}).items()}
                for goal in result.get("goals", []):
                    if goal["id"] in goal_overrides:
                        goal.update(goal_overrides[goal["id"]])
                insert_goals(result, definition.get("goal_inserts", []), expand)
                result.update(expand(definition.get("overrides", {})))
                result["id"] = definition.get("id", result["id"])
                return resolve_parameters(result, parameters)
            return resolve_parameters(definition, parameters)
    return resolve_parameters(load_definition(f"{kind}s", identifier), parameters)


def http_json(url, method="GET", payload=None, timeout=10):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else {"error": str(error)}


def preparable(scenario):
    """Whether a scenario can be prepared before the learner asks for it (see PREPARABLE_STRATEGIES)."""
    try:
        catalog = json.loads((LEARNING_DIR / "catalog.json").read_text())
        entry = next(item for item in catalog["scenarios"] if item["id"] == scenario)
        template = json.loads((LEARNING_DIR / entry["pack"] / "scenario.json").read_text())
    except (OSError, ValueError, KeyError, StopIteration):
        return False
    return set(template.get("provisioning", {}).get("strategies", [])) <= PREPARABLE_STRATEGIES


def discard_runs(run_ids):
    """Delete prepared runs nobody claimed (their Space and data), off the request path."""
    for run_id in run_ids:
        threading.Thread(target=http_json, args=(f"{CONTROLLER_URL}/api/runs/{run_id}", "DELETE"), kwargs={"timeout": 30}, daemon=True).start()


def remember_prepared(run, scenario, scenario_key):
    """Keep a just-created run for a later Start; returns the runs pushed out by the cap."""
    with prepared_lock:
        prepared_runs[run["run_id"]] = {"run": run, "scenario": scenario, "scenario_key": scenario_key, "at": time.monotonic()}
        oldest = sorted(prepared_runs, key=lambda run_id: prepared_runs[run_id]["at"])
        evicted = oldest[:max(0, len(oldest) - MAX_PREPARED_RUNS)]
        for run_id in evicted:
            del prepared_runs[run_id]
    return evicted


def claim_prepared(run_id, scenario, scenario_key):
    """The prepared run for exactly this scenario and key, taken out of the pool, or None. A run that
    has gone stale or failed is discarded instead, and Start prepares a fresh one as before."""
    with prepared_lock:
        entry = prepared_runs.pop(run_id, None)
    if not entry:
        return None
    fresh = time.monotonic() - entry["at"] <= PREPARED_RUN_MAX_AGE_SECONDS
    if not fresh or entry["scenario"] != scenario or entry["scenario_key"] != scenario_key:
        discard_runs([run_id])
        return None
    status, state = http_json(f"{CONTROLLER_URL}/api/runs/{run_id}")
    if status >= 400 or state.get("state") in {"FAILED", "ABORTED", "COMPLETED"}:
        discard_runs([run_id])
        return None
    return entry["run"]


def forget_prepared(run_id):
    """Drop a prepared run from the pool; True when it was waiting there (unclaimed)."""
    with prepared_lock:
        return prepared_runs.pop(run_id, None) is not None


def expired_prepared(now=None):
    """Take every prepared run past its age out of the pool and return their ids."""
    now = time.monotonic() if now is None else now
    with prepared_lock:
        expired = [run_id for run_id, entry in prepared_runs.items() if now - entry["at"] > PREPARED_RUN_MAX_AGE_SECONDS]
        for run_id in expired:
            del prepared_runs[run_id]
    return expired


def sweep_prepared_runs(interval=15):
    while True:
        time.sleep(interval)
        discard_runs(expired_prepared())


def emit(session, action, evaluation=None, evidence=None):
    event = {
        "@timestamp": now_iso(),
        "log": {"level": "INFO"},
        "message": "semantic tutorial action",
        "service": {"name": "learning-service", "environment": "demo"},
        "event": {"dataset": "learning.tutorial", "action": action.get("type", "unknown"), "sequence": action.get("sequence")},
        "scenario": {"id": session["run_id"]},
        "session": {"id": session["id"]},
        "tutorial": {"id": session["playbook"]["id"], "mode": session["mode"], "outcome": (evaluation or {}).get("outcome", "observed")},
        "actor": {"type": action.get("actor", "learner")},
        "action": action,
        "validation": evaluation or {},
    }
    if evidence:
        # Whether the assertions were checked inside the learner's view, and what they found.
        event["evidence"] = {"view_scoped": bool(evidence.get("view_scoped")), "assertions": evidence.get("assertions", {}),
                             "esql_rows": len((evidence.get("esql_result") or {}).get("values") or []) if "esql_result" in evidence else None}
    line = json.dumps(event, separators=(",", ":"))
    with write_lock:
        _log_writer.info(line)
    print(line, flush=True)


def create_session(run_response, mode):
    manifest = run_response["manifest"]
    # Decide when the incident was noticed. Its clock time, the window the coach recommends and the
    # graded truth all derive from that one moment (see incident_clock).
    detected_offset_minutes = select_detected_offset(manifest)
    playbook = load_manifest_definition(manifest, "playbook")
    if mode == "guided":
        # Guided practice finishes a "check one event" step the way the demonstration does: with the
        # evidence fields pinned side by side, not by opening any event.
        playbook = with_pinned_evidence(playbook)
    rubric = load_manifest_definition(manifest, "rubric")
    session_id = f"session-{uuid.uuid4().hex[:12]}"
    session = {
        "id": session_id,
        "run_id": manifest["run_id"],
        "manifest": manifest,
        "mode": mode,
        "policy": MODE_POLICIES[mode],
        "playbook": playbook,
        "rubric": rubric,
        "controller_token": secrets.token_urlsafe(24),
        "last_action_sequence": 0,
        "last_command_sequence": 0,
        "completed_goals": set(),
        "actions": [],
        "assistance": {"hints": 0, "demonstrated_steps": 0},
        "hint_level": {},
        # Steps whose served hint named the answer (scored like Show me).
        "hint_revealed": {},
        # Per-step drift notes still open (cleared when the step completes) and the permanent
        # per-step record behind the debrief: active time, check-ins, dead ends and drift.
        "drift": {},
        "step_log": {},
        "answer": None,
        "feedback": None,
        "pending_command": None,
        "detected_offset_minutes": detected_offset_minutes,
        "incident_onset_minutes": incident_timing(manifest).get("onset"),
        "briefing_acknowledged": False,
        "paused": False,
        "run_ready": False,
        "created_at": now_iso(),
        "last_active": time.monotonic(),
        "open_sockets": 0,
    }
    prune_sessions()
    with sessions_lock:
        sessions[session_id] = session
    return session


def lookup_session(session_id):
    """The session with this id, marked as just used, or None."""
    with sessions_lock:
        session = sessions.get(session_id)
        if session:
            session["last_active"] = time.monotonic()
        return session


def prune_sessions():
    """Drop sessions idle longer than SESSION_RETENTION_SECONDS with no coach connected; return their ids."""
    cutoff = time.monotonic() - SESSION_RETENTION_SECONDS
    with sessions_lock:
        idle = [session_id for session_id, session in sessions.items()
                if not session.get("open_sockets") and session.get("last_active", float("inf")) < cutoff]
        for session_id in idle:
            del sessions[session_id]
    return idle


def session_public(session, include_connection=False):
    scenario = session["manifest"]["scenario"]
    result = {
        "session_id": session["id"],
        "run_id": session["run_id"],
        "mode": session["mode"],
        "policy": session["policy"],
        "brief": scenario["brief"],
        "scenario": {key: scenario.get(key) for key in ("id", "title", "type", "difficulty", "estimated_minutes", "skills")},
        "answer_schema": scenario.get("answer_schema", {"type": "diagnosis", "fields": []}),
        "investigation_url": run_investigation_url(session["manifest"]),
        "completed_goals": sorted(session["completed_goals"]),
        "step": current_step_index(session),
        "step_count": len(playbook_goals(session)),
    }
    if include_connection:
        result["connection_token"] = session["controller_token"]
        result["websocket_path"] = f"/api/sessions/{session['id']}/events"
    return result


def current_step_index(session):
    for index, goal in enumerate(playbook_goals(session)):
        if goal["id"] not in session["completed_goals"]:
            return index
    return len(playbook_goals(session))


def guided_practice_complete(session):
    """Every guided investigation goal before the answer card is complete."""
    goals = playbook_goals(session)
    return (
        session["mode"] == "guided"
        and bool(goals)
        and goals[-1].get("reference_action", {}).get("command") in {"request_answer", "request_diagnosis"}
        and all(goal["id"] in session["completed_goals"] for goal in goals[:-1])
    )


def run_investigation_url(manifest):
    space_id = manifest.get("space_id")
    starting = manifest["scenario"].get("starting_view", {})
    path = starting.get("path") or f"/app/{starting.get('app', 'discover')}"
    path = path.replace("${run_id}", manifest["run_id"]).replace("${space_id}", space_id or "")
    if starting.get("app") == "apm" and "environment=" not in path:
        separator = "&" if "?" in path else "?"
        path = f"{path}{separator}environment={quote(manifest['run_id'], safe='')}&rangeFrom=now-1h&rangeTo=now"
    prefix = f"/s/{space_id}" if space_id else ""
    return f"{os.getenv('PUBLIC_KIBANA_URL', 'http://localhost:5601').rstrip('/')}{prefix}{path}"


def substitute(value, session):
    trace_id = next(
        (
            str((item["action"].get("details") or {}).get("trace_id") or (item["action"].get("state_after") or {}).get("trace_id"))
            for item in reversed(session["actions"])
            if (item["action"].get("details") or {}).get("trace_id") or (item["action"].get("state_after") or {}).get("trace_id")
        ),
        "the selected trace",
    )
    expected = session["manifest"].get("expected", {})
    scenario = session["manifest"]["scenario"]
    truth = scenario.get("truth", {})
    replacements = {
        "${run_id}": session["run_id"],
        "${space_id}": session["manifest"].get("space_id", ""),
        "${scenario.title}": scenario.get("title", ""),
        "${scenario.brief}": scenario.get("brief", ""),
        "${scenario.type}": scenario.get("type", ""),
        "${expected_service}": expected.get("service", ""),
        "${expected_fault_type}": expected.get("fault_type", ""),
        "${expected_route}": expected.get("route", ""),
        "${minimum_duration_ns}": expected.get("minimum_duration_ns", 0),
        "${trace_id}": trace_id,
        "${detected_offset_minutes}": session.get("detected_offset_minutes", ""),
        **incident_clock(session),
    }
    # Truth answers go first, so a clock token inside one ("${incident.first_clock}") is resolved too.
    replacements = {**{f"${{truth.{key}}}": item for key, item in truth.get("answers", {}).items()}, **replacements}
    if isinstance(value, str):
        for source, replacement in replacements.items():
            value = value.replace(source, str(replacement))
        return value
    if isinstance(value, dict):
        return {key: substitute(item, session) for key, item in value.items()}
    if isinstance(value, list):
        return [substitute(item, session) for item in value]
    return value


def stable_briefing_choice(values, session, field):
    """Pick a briefing variant reproducibly for a seeded scenario run."""
    if not values:
        raise ValueError(f"incident briefing has no {field} choices")
    manifest = session["manifest"]
    identity = f"{manifest.get('seed', 0)}:{manifest.get('template_id', '')}:{field}"
    digest = hashlib.sha256(f"incident-briefing:v1:{identity}".encode()).digest()
    return values[int.from_bytes(digest[:8], "big") % len(values)]


def load_incident_briefings():
    with (LEARNING_DIR / "incident-briefings.json").open(encoding="utf-8") as stream:
        return json.load(stream)


def select_detected_offset(manifest):
    """Pick, reproducibly, how many minutes ago this run's incident was first noticed.

    This is the ``Noticed N minutes ago`` fact the intake modal shows, and it is chosen
    here (once, at session creation) so the recommended investigation window can be derived
    from the same value the learner reads in the briefing.
    """
    timing = incident_timing(manifest)
    if "noticed" in timing:
        return int(timing["noticed"])
    definitions = load_incident_briefings()
    profile = definitions.get("scenarios", {}).get(manifest["scenario"]["id"], {})
    values = profile.get("observed_minutes_ago") or [8, 10, 12]
    return stable_briefing_choice(values, {"manifest": manifest}, "observed_minutes_ago")


def clock_text(moment, session):
    """A moment as the learner's clock shows it ("14:03"), as Discover's times do. The coach reports the
    browser's UTC offset when it connects; until it has, the time is given in UTC and says so."""
    offset = session.get("utc_offset_minutes")
    if offset is None:
        return f"{moment:%H:%M} UTC"
    return f"{moment - timedelta(minutes=offset):%H:%M}"


def typed_start(moment, session):
    """A start a learner can type into Kibana's date picker as is ("Nov 7 14:00"); a bare time is not
    accepted there (verified 9.5.2: "14:00 to now" leaves the window unchanged)."""
    local = moment - timedelta(minutes=session.get("utc_offset_minutes") or 0)
    return f"{local:%b} {local.day} {local:%H:%M}"


def ago_text(moment, now=None):
    """How long ago a moment was, as the briefing says it: "12 minutes ago"."""
    minutes = round(((now or datetime.now(timezone.utc)) - moment).total_seconds() / 60)
    if minutes < 1:
        return "just now"
    return "1 minute ago" if minutes == 1 else f"{minutes} minutes ago"


def iso_instant(moment):
    """A UTC moment the way Kibana writes a time range's absolute ends ('2026-11-07T14:00:00.000Z')."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def incident_clock(session):
    """Copy tokens for the incident's moments, worked out when the copy is used.

    Each named moment (``noticed``, and a pack's ``onset``, ``end``, ``rollout``, ``first``) gives
    ``${incident.<name>_clock}`` ("14:03", the learner's local time) and ``${incident.<name>_ago}``
    ("12 minutes ago", as of now), and ``${incident.<name>_at}`` is the instant itself for an evidence
    query. The recommended window starts at ``${incident.window_start}`` (the
    instant the coach sets), read as ``${incident.window_start_clock}`` and typed as
    ``${incident.window_start_typed}``. Because the start is a fixed time, it reaches the incident
    however long the learner takes, where "the last 15 minutes" slid off it.
    """
    moments = incident_moments(session.get("manifest", {}), session.get("detected_offset_minutes"))
    tokens = {}
    for key, moment in moments.items():
        tokens[f"${{incident.{key}_at}}"] = iso_instant(moment)
        tokens[f"${{incident.{key}_clock}}"] = clock_text(moment, session)
        tokens[f"${{incident.{key}_ago}}"] = ago_text(moment)
    start = recommended_window_start(moments)
    if start is not None:
        tokens["${incident.window_start}"] = iso_instant(start)
        tokens["${incident.window_start_clock}"] = clock_text(start, session)
        tokens["${incident.window_start_typed}"] = typed_start(start, session)
    return tokens


def judged_window(session, details, now=None):
    """A window in absolute time: when it starts and the moment it must reach, as instants on the
    service's clock, and their ages now. A start date stays put; a "now-15m" start is counted back
    from ``now``. The evaluator reads the ages; the instants say which moments were compared."""
    now = now or datetime.now(timezone.utc)
    details = dict(details or {})
    start = window_start(details, now)
    end = parse_instant(details.get("to"))
    reference = window_reference(incident_moments(session["manifest"], session.get("detected_offset_minutes")))
    if start is not None:
        details["window_start_at"] = iso_instant(start)
        details["from_minutes"] = round((now - start).total_seconds() / 60, 2)
    if end is not None:
        details["window_end_at"] = iso_instant(end)
    if reference is not None:
        details["incident_reference"] = reference["key"]
        details["incident_reference_at"] = iso_instant(reference["at"])
        details["incident_offset_minutes"] = round((now - reference["at"]).total_seconds() / 60, 2)
    return details


def judge_window(session, action, now=None):
    """Put a window change in absolute time before it is judged, as of when it arrived."""
    action["details"] = judged_window(session, action.get("details"), now)


# How feedback names the moment a window has to reach: as a noun, and as a sentence opening.
WINDOW_MOMENTS = {
    "noticed": ("the report", "The report came in"),
    "rollout": ("the rollout", "The rollout began"),
    "onset": ("the rise in failures", "The failures began rising"),
}
RELATIVE_UNITS = {"s": "second", "m": "minute", "h": "hour", "d": "day", "w": "week", "M": "month", "y": "year"}


def relative_window_name(time_from):
    """A start counted back from now as Kibana's picker names it ("now-15m" is "the last 15 minutes"),
    or None for any other start."""
    match = re.fullmatch(r"now-(\d+)([smhdwMy])(?:/[smhdwMy])?", str(time_from or "").strip())
    if not match:
        return None
    amount, unit = int(match.group(1)), RELATIVE_UNITS[match.group(2)]
    return f"the last {unit}" if amount == 1 else f"the last {amount} {unit}s"


def minutes_text(minutes):
    minutes = round(float(minutes))
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def window_feedback(session, reason):
    """What a window that misses the incident says, in the learner's own clock time.

    ``headline`` and ``detail`` are the guided coach's card; ``note`` is the challenge debrief's line,
    shown only at the end. Three cases: a scope step's window that doesn't reach the moment
    (``window_misses_incident``; a relative window picked from a briefing read minutes ago, say), a
    later change that leaves it out (``window_excludes_incident``), and a relative window that has
    since moved past it (``window_slid_past_incident``). The latter two put back a fixed start,
    ``restore_time``. On a scope step whose moment is the onset, finding the rise is the lesson, so
    the card doesn't date it.
    """
    code = reason.get("reason_code")
    moment = parse_instant(reason.get("incident_reference_at"))
    start, end = parse_instant(reason.get("window_start_at")), parse_instant(reason.get("window_end_at"))
    if moment is None:
        return {}
    name, opening = WINDOW_MOMENTS.get(reason.get("incident_reference"), ("the incident", "The incident began"))
    clock = clock_text(moment, session)
    dated = "" if code == "window_misses_incident" and reason.get("incident_reference") == "onset" else f" at {clock}"
    relative = relative_window_name(reason.get("from")) if reason.get("relative") else None
    window = f"Your window, {relative}," if relative else "Your window"
    restart = recommended_window_start(incident_moments(session["manifest"], session.get("detected_offset_minutes")))
    feedback = {}
    if code == "window_too_wide":
        return too_wide_feedback(session, reason, name, clock, window, start, restart)
    if code != "window_misses_incident" and restart is not None:
        feedback["restore_time"] = {"from": iso_instant(restart), "to": "now"}
    put_back = f"I'll set the window to start at {clock_text(restart, session)}, before it." if restart is not None else "I'll put the window back."
    if end is not None and end < moment:
        feedback["headline"] = f"Your window ends at {clock_text(end, session)}, before {name}{dated}."
        feedback["detail"] = ("End it at now, or later." if code == "window_misses_incident"
                              else f"{put_back} Or change it yourself, and I'll stop.")
        feedback["note"] = f"Your window ended at {clock_text(end, session)}, before {name} at {clock}."
        return feedback
    started = clock_text(start, session) if start is not None else None
    if code == "window_slid_past_incident":
        fixed = clock_text(restart, session) if restart is not None else None
        feedback["headline"] = f"{window} now starts at {started}, after {name} at {clock}."
        # Kibana re-reads "now" when the search runs, so the screen still shows the last search's window.
        feedback["detail"] = (f"A window counted back from now moves with the clock, so your next search leaves {name} out. "
                              + (f"I'll set a fixed start of {fixed} so it stays put." if fixed else "I'll put the window back.")
                              + " Or change it yourself, and I'll stop.")
        feedback["note"] = (f"{window} moved with the clock while you investigated, and moved past {name} at {clock}."
                            + (f" A fixed start, such as {fixed}, would have kept it in view." if fixed else ""))
        return feedback
    feedback["headline"] = f"{window} starts at {started}, after {name}{dated}."
    elapsed = minutes_text(reason["incident_offset_minutes"]) if reason.get("incident_offset_minutes") is not None else None
    # Say time moved on only when it did: the same window would have reached the moment when the
    # learner finished reading the briefing.
    read_at = parse_instant(session.get("briefing_read_at"))
    look_back = reason.get("from_minutes")
    drifted = bool(relative and read_at and look_back is not None
                   and float(look_back) + TIME_WINDOW_TOLERANCE_MINUTES >= (read_at - moment).total_seconds() / 60)
    moved = ": time kept moving while you read" if drifted else ""
    if code == "window_misses_incident":
        if relative and dated and elapsed:
            feedback["detail"] = (f"{opening} {elapsed} ago{moved}. "
                                  f"Choose a longer window, or type a start before {clock} so it stays put.")
        elif dated:
            feedback["detail"] = f"Start it before {clock}."
        else:
            feedback["detail"] = "Find where the histogram rises, and start the window before it."
        if relative and elapsed:
            feedback["note"] = (f"{window} started at {started} when you chose it, after {name} at {clock}, {elapsed} earlier by then{moved}. "
                                f"A longer window, or a fixed start before {clock}, would have reached it.")
        else:
            feedback["note"] = f"Your window started at {started}, after {name} at {clock}. A start before {clock} would have reached it."
        return feedback
    feedback["detail"] = f"{put_back} Or make it wider yourself, and I'll stop."
    feedback["note"] = f"You changed the window to start at {started}, after {name} at {clock}, so the evidence was out of view."
    return feedback


def span_text(minutes):
    """A long stretch of time as a reader rounds it: "about 50 minutes", "about 3 hours", "about 2 days"."""
    minutes = max(0, float(minutes))
    if minutes < 90:
        return f"about {round(minutes)} minutes"
    if minutes < 36 * 60:
        hours = round(minutes / 60)
        return "about an hour" if hours == 1 else f"about {hours} hours"
    days = round(minutes / 1440)
    return "about a day" if days == 1 else f"about {days} days"


def too_wide_feedback(session, reason, name, clock, window, start, restart):
    """A window that starts far earlier than it needs to: so much older, normal traffic that the incident
    is a sliver of every count. On the scope step the learner chooses again; after it, the coach types the
    recommended start back."""
    moment = parse_instant(reason.get("incident_reference_at"))
    span = span_text((moment - start).total_seconds() / 60) if start is not None and moment is not None else "far"
    suggested = clock_text(restart, session) if restart is not None else None
    feedback = {"headline": f"{window} starts {span} before {name} at {clock}. That's far wider than this investigation needs."}
    if reason.get("on_scope_step"):
        feedback["detail"] = ("Hours of older, normal traffic would outweigh the incident in every count you read. "
                              + (f"Choose a window that starts a little before {clock}, such as {suggested}." if suggested else f"Choose a window that starts a little before {clock}."))
    else:
        if restart is not None:
            feedback["restore_time"] = {"from": iso_instant(restart), "to": "now"}
        feedback["detail"] = ("All that older, normal traffic outweighs the incident in every count you read. "
                              + (f"I'll set the window to start at {suggested}. " if suggested else "I'll put the window back. ")
                              + "Or narrow it yourself, and I'll stop.")
    feedback["note"] = f"Your window started {span} before {name} at {clock}, so older, normal traffic outweighed the incident in every count."
    return feedback


def practice_remaining(session):
    """Whether any investigation step (not the answer) is still open, so the view still matters."""
    return any(goal["id"] not in session["completed_goals"]
               and goal.get("reference_action", {}).get("command") not in {"request_diagnosis", "request_answer"}
               for goal in playbook_goals(session))


def slid_window(session, now=None):
    """The learner's relative window, judged now, once it no longer reaches the incident: it moved with
    the clock after it was set. Reported once per window (``slid_window``)."""
    view = session.get("view") or {}
    time_from = view.get("time_from")
    if not str(time_from or "").strip().lower().startswith("now"):
        return None
    if session.get("slid_window") == time_from:
        return None
    details = judged_window(session, {"from": time_from, "to": view.get("time_to")}, now)
    if window_reaches_incident(details) is not False:
        return None
    return window_miss("window_slid_past_incident", {"details": details}, "The window has moved past the incident.")


def window_watch(session, action):
    """When a guided learner's relative window will slide past the incident, so the coach can say so
    then rather than at their next action. None for a fixed start, or once the view no longer matters."""
    if session["mode"] != "guided" or action.get("type") != "time_range_changed" or not relative_window(action):
        return None
    details = action.get("details") or {}
    moment, look_back = parse_instant(details.get("incident_reference_at")), details.get("from_minutes")
    if moment is None or look_back is None or window_reaches_incident(details) is not True:
        return None
    if not scope_complete(session) or not practice_remaining(session):
        return None
    return {"from": details.get("from"), "slides_at": iso_instant(moment + timedelta(minutes=float(look_back) + TIME_WINDOW_TOLERANCE_MINUTES))}


def window_check_reply(session):
    """The coach's watch on a relative window went off: if it has slid past the incident, record the dead
    end and say what happened (the coach puts back a fixed start)."""
    if session["mode"] != "guided" or not scope_complete(session) or not practice_remaining(session):
        return None
    slid = slid_window(session)
    if not slid:
        return None
    session["slid_window"] = slid["from"]
    goal = current_goal(session)
    evaluation = {"outcome": "dead_end", "goals_progressed": [], "meaningful": False, "step_id": goal["id"] if goal else None,
                  **slid, **window_feedback(session, slid)}
    log_dead_end(session, evaluation)
    return {"message_type": "window_slid", "evaluation": evaluation}


def build_incident_briefing(session):
    """Build the non-spoiler incident intake shown before every assistance mode."""
    definitions = load_incident_briefings()
    scenario = session["manifest"]["scenario"]
    raw_profile = definitions.get("scenarios", {}).get(scenario["id"], {})
    fallback = {
        "severity": "SEV-3",
        "owner": "Service Operations",
        "environment": "Production",
        "observed_minutes_ago": [8, 10, 12],
        "channels": ["monitoring", "pager", "support"],
        "headline": scenario["title"],
        "summary": scenario["brief"],
        "impact": "Something in production is not working as expected. Find out what is affected and collect clear evidence before choosing a fix.",
        "signals": [{"label": "Triage request", "value": scenario["brief"]}],
    }
    profile = {**fallback, **raw_profile}
    profile = resolve_parameters(profile, session["manifest"].get("parameters", {}))
    profile = substitute(profile, session)
    channel_key = stable_briefing_choice(profile.pop("channels"), session, "channel")
    # Reuse the offset chosen at session creation so the modal's "Noticed N minutes ago" and the
    # window the coach recommends are guaranteed to agree; recompute only if it was never stored.
    observed_minutes_ago = session.get("detected_offset_minutes")
    if observed_minutes_ago is None:
        observed_minutes_ago = stable_briefing_choice(profile["observed_minutes_ago"], session, "observed_minutes_ago")
    profile.pop("observed_minutes_ago", None)
    # The briefing states each moment as a clock time beside how long ago it was, so the report stays
    # true however long it is read (the coach formats both in the learner's own time).
    moments = incident_moments(session["manifest"], observed_minutes_ago)
    timed_facts = [{"text": fact["text"], "at": iso_instant(moments[fact["at"]])}
                   for fact in profile.pop("timed_facts", []) if fact.get("at") in moments]
    source = dict(definitions["sources"][channel_key])
    source["key"] = channel_key
    source["detail"] = source["detail"].replace("${owner}", profile["owner"]).replace("${channel_slug}", scenario["id"])
    return {
        "protocol_version": 2,
        "message_type": "incident_briefing",
        "briefing_id": f"{session['id']}-intake",
        "scenario_id": scenario["id"],
        "scenario_title": scenario["title"],
        "mode": session["mode"],
        "duration_ms": 30_000,
        "detected_offset_minutes": observed_minutes_ago,
        "noticed_at": iso_instant(moments["noticed"]) if "noticed" in moments else None,
        "timed_facts": timed_facts,
        "source": source,
        "graphic": "/incident-coach/assets/assets/incident-signal.webp",
        **profile,
    }


def opening_time(session):
    """The window the scenario's starting view opens on (``_g=(time:...)`` in its path), or None."""
    starting_path = session["manifest"]["scenario"].get("starting_view", {}).get("path", "")
    opening = re.search(r"time:\(from:([^,)]+),to:([^,)]+)\)", starting_path)
    return {"from": opening.group(1).strip("'"), "to": opening.group(2).strip("'")} if opening else None


def typed_filters(pills, url_filters):
    """The pills the browser read, each with the kind and parameters Kibana keeps for it in the URL
    (a range's bounds, an "is one of" list) when the URL holds the same filter. A pill read off the page
    names its field and shows its value as text ("500 to 599"), which a search can't use as it is."""
    typed = [item for item in url_filters or [] if isinstance(item, dict) and item.get("type") in {"range", "phrases", "exists"}]
    result = []
    for pill in pills:
        match = next((item for item in typed
                      if re.sub(r"\.(keyword|text)$", "", str(item.get("field") or "")) == re.sub(r"\.(keyword|text)$", "", str(pill.get("field") or ""))
                      and bool(item.get("negate")) == bool(pill.get("negate")) and bool(item.get("disabled")) == bool(pill.get("disabled"))), None)
        result.append({**pill, "type": match["type"], "value": match["value"]} if match else pill)
    return result


def track_view(session, action):
    """The search on the learner's screen after this action: time range, query and its language,
    and filter pills. The coach reports it with each action (read from Kibana's URL state, so a
    restore or a reload is covered too); without that report the service carries the last view
    forward. Either way the action's own facts win — the window it set, the query it ran, the
    pills it read — since the URL can lag the action by a moment."""
    opening = opening_time(session) or {}
    previous = session.get("view") or {"time_from": opening.get("from"), "time_to": opening.get("to"), "language": "kql", "query": "", "filters": []}
    reported = action.get("view") if isinstance(action.get("view"), dict) else {}
    view = {**previous, **{key: reported[key] for key in ("time_from", "time_to", "language", "query", "filters") if key in reported}}
    details, after = action.get("details") or {}, action.get("state_after") or {}
    kind = action.get("type")
    if kind == "time_range_changed":
        view["time_from"] = details.get("from") or after.get("time_from") or view.get("time_from")
        view["time_to"] = details.get("to") or after.get("time_to") or view.get("time_to")
    language = after.get("query_language") or (details.get("language") if kind in {"query_submitted", "esql_submitted", "query_language_changed"} else None)
    if language:
        view["language"] = "esql" if str(language).casefold() == "esql" else "kql"
    if kind in {"query_submitted", "esql_submitted"}:
        view["query"] = details.get("query", after.get("query", view.get("query", "")))
    if isinstance(after.get("filters"), list):
        view["filters"] = typed_filters(after["filters"], reported.get("filters"))
    elif kind == "filter_added" and details.get("field") and not reported.get("filters"):
        view["filters"] = [*(view.get("filters") or []), details]
    session["view"] = view
    return view


def restore_state(session):
    """The search state the investigation should hold before the current step.

    Replays the reference action of every completed goal that shapes the result set (time window,
    filter pills, query) on top of the scenario's opening window. The guided coach applies it when
    the learner's own input leaves Discover with no results, so they are put back on the path they
    had already earned instead of being stranded in an empty view.
    """
    state = {
        "baseline_time": opening_time(session),
        "time": None,
        "filters": [],
        "query": None,
    }
    for goal in playbook_goals(session):
        if goal["id"] not in session["completed_goals"]:
            continue
        apply_reference(state, goal, session)
    return state


def apply_reference(state, goal, session):
    """Apply one goal's reference action to a search state (restore_state's shape), as the coach would."""
    reference = goal.get("reference_action", {})
    command = reference.get("command")
    value = substitute(reference.get("arguments"), session)
    if command == "set_time_range" and isinstance(value, dict):
        state["time"] = {"from": value.get("from"), "to": value.get("to", "now")}
    elif command in {"add_filter", "filter_top_value"} and isinstance(value, dict) and value.get("field"):
        operator = str(value.get("operator", "is")).lower()
        earned = {
            "field": value["field"],
            "value": value.get("value"),
            "negate": operator in {"is not", "not", "is not one of"} or bool(value.get("negate")),
        }
        # "is one of" (Kibana's phrases filter) keeps any of several values of the field.
        if isinstance(earned["value"], list):
            earned["type"] = "phrases"
        state["filters"].append(earned)
    elif command == "filter_field_present" and isinstance(value, dict) and value.get("field"):
        state["filters"].append({"field": value["field"], "value": "exists", "negate": False, "type": "exists"})
    elif command == "set_filter_inclusion" and isinstance(value, dict) and value.get("field"):
        # The same pill, turned to keep (include) or leave out its value: it replaces the earlier one.
        negate = value.get("include") is False
        state["filters"] = [item for item in state["filters"]
                            if not (item["field"] == value["field"] and str(item.get("value")) == str(value.get("value")))]
        state["filters"].append({"field": value["field"], "value": value.get("value"), "negate": negate})
    elif command in {"enter_kql", "enter_query"}:
        state["query"] = value.get("query", "") if isinstance(value, dict) else str(value or "")
    return state


def expected_search(session, goal):
    """The search a step's reference action leaves: what the earlier steps established, with the step's
    own query or pill applied."""
    return apply_reference(restore_state(session), goal, session)


def outcome_evidence(session, action):
    """Whether the learner's search holds exactly the records the current step's reference search would,
    both in the learner's own window: {goal, match, learner, expected, both}, or None when that can't be
    told (another kind of step or action, a view or reference that isn't KQL this service can read, or a
    step whose answer is an empty search, where every empty search would "match")."""
    if action.get("type") not in OUTCOME_ACTIONS or action.get("actor") == "tutorial" or session["mode"] == "demonstration":
        return None
    goal = current_goal(session)
    if not goal or goal.get("empty_result_expected") or goal.get("reference_action", {}).get("command") not in OUTCOME_COMMANDS:
        return None
    view = session.get("view") or {}
    if str(view.get("language") or "kql").casefold() not in {"kql", "kuery"}:
        return None
    expected = expected_search(session, goal)
    reference_view = {"time_from": view.get("time_from"), "time_to": view.get("time_to"), "language": "kql",
                      "query": expected.get("query") or "", "filters": expected.get("filters") or []}
    learner, reference = view_query(view), view_query(reference_view)
    if learner is None or reference is None:
        return None
    index = f"lab-{session['run_id']}"
    body = "".join(json.dumps(line) + "\n" for query in (learner, reference, {"bool": {"filter": [learner, reference]}})
                   for line in ({"index": index, "allow_no_indices": True}, {"size": 0, "track_total_hits": True, "query": query}))
    try:
        request = Request(f"{ELASTICSEARCH_URL}/_msearch", data=body.encode(), method="POST", headers={"Content-Type": "application/x-ndjson"})
        with urlopen(request, timeout=10) as response:
            responses = json.loads(response.read()).get("responses", [])
    except (OSError, ValueError):
        return None
    if len(responses) != 3 or any(item.get("error") for item in responses):
        return None
    counts = [hit_total(item) for item in responses]
    learner_count, expected_count, both = counts
    return {"goal": goal["id"], "learner": learner_count, "expected": expected_count, "both": both,
            "match": expected_count > 0 and learner_count == expected_count == both}


# A challenge (the launcher's solo practice) has no answer form and scores no route. The learner presses
# "I finished" when they have found the problem, and it is solved if their own Discover then holds the
# incident's evidence, however they got there: every record in view matches the search the reference route
# reads at its evidence step, their window cuts none of the incident's records off, and a field that shows
# the evidence is pinned in the document viewer.

def _field_base(field):
    return re.sub(r"\.(keyword|text)$", "", str(field or ""))


def solo_target(session):
    """What a challenge must reach: the reference route's evidence step, the search that step is read in
    (every earlier step's reference action, replayed), and the fields that count as its evidence when
    pinned. A step that pins a document's fields counts any of them; a Field statistics step counts the
    field that carries the answer (its ``primary_field``)."""
    if session.get("solo_target"):
        return session["solo_target"]
    goals = [goal for goal in playbook_goals(session) if goal.get("reference_action", {}).get("command") not in {"request_answer", "request_diagnosis"}]
    focused = [goal for goal in goals if (goal.get("demonstration") or {}).get("evidence_focus", {}).get("kind") in {"document", "field_cardinality"}]
    evidence = next((goal for goal in goals if goal["id"] == "inspect"), None) or (focused[-1] if focused else None)
    search = {"baseline_time": opening_time(session), "time": None, "filters": [], "query": None}
    for goal in goals:
        if goal is evidence:
            break
        apply_reference(search, goal, session)
    focus = substitute((evidence or {}).get("demonstration", {}).get("evidence_focus") or {}, session)
    reference_fields = [field for field in focus.get("fields") or [] if isinstance(field, str) and field]
    fields = [focus["primary_field"]] if focus.get("kind") == "field_cardinality" and focus.get("primary_field") else reference_fields
    target = {"goal": evidence["id"] if evidence else None, "search": search, "fields": fields, "reference_fields": reference_fields}
    session["solo_target"] = target
    return target


def solo_supported(session):
    """Whether this challenge finishes by itself (solo_target): a Discover investigation whose evidence is
    a narrowed KQL search with fields to pin. Other surfaces (dashboards, APM, ES|QL...) keep the answer form."""
    target = solo_target(session)
    search = target["search"]
    app = session["manifest"]["scenario"].get("starting_view", {}).get("app", "discover")
    return app == "discover" and bool(target["fields"]) and bool(search.get("filters") or search.get("query"))


def track_pins(session, action):
    """The fields pinned in the document viewer, as the coach last reported them."""
    for source in (action.get("details") or {}, action.get("state_after") or {}):
        if isinstance(source.get("pinned"), list):
            session["pinned"] = [field for field in source["pinned"] if isinstance(field, str)]
            return


def solo_period(session, search):
    """The incident's own stretch, as (from, to): from the moment a scope window must reach (the onset, a
    rollout, or when it was noticed) to its end if it has one, else now, each a minute inside to forgive
    a window rounded to the histogram's bars. Without a known moment, the evidence step's own window."""
    moments = incident_moments(session["manifest"], session.get("detected_offset_minutes"))
    reference = window_reference(moments)
    time = search.get("time") or search.get("baseline_time") or {}
    if reference is None:
        return time.get("from"), time.get("to") or "now"
    grace = timedelta(minutes=TIME_WINDOW_TOLERANCE_MINUTES)
    ends = iso_instant(moments["end"] - grace) if "end" in moments else "now"
    return iso_instant(reference["at"] + grace), ends


def solo_counts(session, view, search):
    """[in view, in view and the evidence search, the evidence in the incident's stretch, the same in
    view] record counts, or None when that can't be told (a view or search this service can't read as
    KQL, or Elasticsearch didn't answer). The first pair says whether everything in view belongs to the
    evidence; the second whether the view holds all of it."""
    learner = view_query(view)
    evidence = view_query({"language": "kql", "query": search.get("query") or "", "filters": search.get("filters") or []})
    start, end = solo_period(session, search)
    period = {"range": {"@timestamp": {key: value for key, value in (("gte", start), ("lte", end)) if value}}}
    if learner is None or evidence is None:
        return None
    counts = []
    for query in (learner, {"bool": {"filter": [learner, evidence]}}, {"bool": {"filter": [evidence, period]}},
                  {"bool": {"filter": [learner, evidence, period]}}):
        try:
            status, result = http_json(f"{ELASTICSEARCH_URL}/lab-{session['run_id']}/_count?allow_no_indices=true", "POST", {"query": query})
        except (OSError, ValueError):
            return None
        if status != 200:
            return None
        counts.append(int((result or {}).get("count", 0)))
    return counts


def solo_progress(session):
    """How the learner's investigation stands as they finish: {solved, missing, pinned, counts}. Each
    line in ``missing`` says what was still wrong without naming the answer."""
    target = solo_target(session)
    pinned = {_field_base(field) for field in session.get("pinned") or []}
    shown = [field for field in target["fields"] if _field_base(field) in pinned]
    view = session.get("view") or {}
    counts = None
    if str(view.get("language") or "kql").casefold() in {"kql", "kuery"}:
        counts = solo_counts(session, view, target["search"])
    missing = []
    if counts is None:
        missing.append("Your search couldn't be checked. Use a KQL search or filter pills in Discover.")
    else:
        if counts[0] == 0:
            missing.append("Your search showed no events.")
        elif counts[0] != counts[1]:
            missing.append("Your search also kept events that don't show the problem.")
        if counts[0] and counts[3] < counts[2]:
            missing.append("Some of the incident's events were not in view. Check the time window and the search.")
    if target["fields"] and not shown:
        missing.append("No field that explains the problem was pinned in an open event.")
    return {"solved": not missing, "missing": missing, "pinned": shown, "counts": counts}


def finish_solo(session, payload):
    """The learner pressed I finished: judge the view and pins the coach reports with it, and complete the
    run either way. A second press gets the same debrief."""
    if session["feedback"]:
        return session["feedback"]
    details = {"pinned": payload["pinned"]} if isinstance(payload.get("pinned"), list) else {}
    synthetic = {"protocol_version": 2, "run_id": session["run_id"], "session_id": session["id"], "sequence": session["last_action_sequence"] + 1,
                 "type": "answer_submitted", "actor": "learner", "observed_at": now_iso(), "details": details}
    if isinstance(payload.get("view"), dict):
        synthetic["view"] = payload["view"]
    session["answer"] = {"finished": True}
    record_action(session, synthetic)
    session["feedback"] = solo_feedback(session, solo_progress(session))
    transition_run(session, "COMPLETED")
    return session["feedback"]


def solo_feedback(session, progress):
    """A finished challenge's debrief: solved or not, what was still missing, what the learner's view held,
    the evidence they pinned, how long it took, and the problem the evidence shows. The route taken is not
    judged (no detours: the reference route is there to compare)."""
    scenario = session["manifest"]["scenario"]
    target = solo_target(session)
    summary = substitute(session["playbook"].get("demonstration_summary") or {}, session)
    answer = summary.get("answer") or substitute(scenario.get("truth", {}).get("answers", {}), session)
    read_at = parse_instant(session.get("briefing_read_at"))
    events = (progress.get("counts") or [0])[0]
    pinned = {_field_base(field) for field in session.get("pinned") or []}
    return {
        "scored": True,
        "solo": True,
        "solved": progress["solved"],
        "missing": progress["missing"],
        "title": str(scenario.get("title") or "Challenge"),
        "total": 100 if progress["solved"] else 0,
        "summary": ("Solved. Your search kept only the events that show the problem, with none of them missing, and you pinned the evidence in one of them."
                    if progress["solved"] else "Not solved. This is what was still missing when you finished."),
        "events": events,
        "pinned": [field for field in target["reference_fields"] if _field_base(field) in pinned] or progress.get("pinned") or [],
        "reference_pinned": target["reference_fields"],
        "problem": str(answer.get("conclusion") or answer.get("finding") or ""),
        "seconds_active": int((datetime.now(timezone.utc) - read_at).total_seconds()) if read_at else None,
        "reference_steps": [goal.get("title", goal["id"]) for goal in playbook_goals(session)
                            if goal.get("reference_action", {}).get("command") not in {"request_answer", "request_diagnosis"}],
    }


def next_command(session, *, reconnect=False):
    if not session["run_ready"] or (session["paused"] and not reconnect):
        return None
    index = current_step_index(session)
    goals = playbook_goals(session)
    if session["mode"] == "challenge" and index < len(goals):
        # A challenge is the learner's own investigation: the answer form is open from the start, and
        # nothing the coach sends reveals the reference route's steps or which of them are done.
        index = next((position for position, goal in enumerate(goals)
                      if goal.get("reference_action", {}).get("command") in {"request_diagnosis", "request_answer"}), index)
    if index >= len(goals):
        return None
    if session["pending_command"] and session["pending_command"]["step_index"] == index:
        pending = session["pending_command"]
        # Sent again (a reconnect, a resume): with the hints seen since and its times as of now.
        if "hints_used" in pending:
            pending["hints_used"] = min(session["hint_level"].get(pending["step_id"], 0), pending.get("hint_count", 0))
        pending["moments"] = moment_clocks(session)
        return pending
    step = goals[index]
    session["last_command_sequence"] += 1
    reference = step.get("reference_action", {})
    command_type = reference.get("command", step.get("action"))
    command_value = substitute(reference.get("arguments", step.get("value")), session)
    if session["mode"] == "demonstration" and command_type in {"request_diagnosis", "request_answer"}:
        command_type = "show_debrief"
        command_value = substitute(session["playbook"]["demonstration_summary"], session)
    if session["mode"] == "challenge" and solo_supported(session):
        # No answer form: the coach only says how the investigation ends (see solo_target).
        command_type = "investigate"
        command_value = None
    elif session["mode"] == "challenge" and command_type not in {"request_diagnosis", "request_answer"}:
        command_type = "orient"
        command_value = None
    explanation = step.get("demonstration", {}) if session["mode"] == "demonstration" else {}

    def explanation_text(field, default=""):
        return substitute(explanation.get(field, step.get(field, default)), session)

    command = {
        "protocol_version": 2,
        "message_type": "command",
        "command_id": f"{session['id']}-{step['id']}-{session['last_command_sequence']}",
        "run_id": session["run_id"],
        "session_id": session["id"],
        "sequence": session["last_command_sequence"],
        "step_id": step["id"],
        # What the coach shows as the step's heading (the id is internal).
        "step_title": substitute(step.get("title", step["id"]), session),
        "step_index": index,
        "step_count": len(goals),
        "type": command_type,
        "target": reference.get("target", step.get("target", "coach.answer")),
        "value": command_value,
        "expected_page": session["manifest"]["scenario"].get("starting_view", {}).get("app", "discover"),
        "mode": session["mode"],
        "narration": explanation_text("narration", step.get("title", "")) if session["policy"]["show_narration"] else session["manifest"]["scenario"]["brief"],
        "reasoning": explanation_text("reasoning") if session["mode"] == "demonstration" else "",
        "evidence": explanation_text("evidence") if session["mode"] == "demonstration" else "",
        "learning_focus": substitute(explanation.get("learning_focus", []), session) if session["mode"] == "demonstration" else [],
        # What the demonstration's "What this shows" beat rings on the page once the action is done
        # (a Top values row, document fields...). Absent, the coach derives it from the command type.
        "evidence_focus": substitute(explanation.get("evidence_focus"), session) if session["mode"] == "demonstration" else None,
        # What the opening goal card rings before the action, when the step starts by reading the
        # page (e.g. where the histogram rises) rather than from a fact in the brief.
        "goal_focus": substitute(explanation.get("goal_focus"), session) if session["mode"] == "demonstration" else None,
        "concept": explanation_text("concept") if session["mode"] == "demonstration" else "",
        "answer_schema": session["manifest"]["scenario"].get("answer_schema", {}),
    }
    if step.get("empty_result_expected"):
        # The step's answer is an empty search (a boolean query for what must not exist), so the coach
        # must not treat "No results" as a dead end and put the search back.
        command["empty_result_expected"] = True
    if session["mode"] == "guided" and command_type not in {"request_diagnosis", "request_answer"}:
        # "Show me" performs this step immediately, then explains its scenario-specific reasoning
        # and result (e.g. why the range reaches back N minutes).
        walkthrough = step.get("demonstration", {})
        # Absent, a focus is null and the learning focus empty, as on a demonstration's command — not "".
        defaults = {"narration": "", "reasoning": "", "evidence": "", "learning_focus": [], "evidence_focus": None}
        command["walkthrough"] = {
            field: substitute(walkthrough.get(field, step.get(field, default)), session)
            for field, default in defaults.items()
        }
    if session["mode"] in {"guided", "demonstration"} and command_type != "show_debrief":
        # A demonstration can be interrupted by learner changes while its card is up. Give the
        # browser the same earned search as Guided so it can restore the view before acting.
        command["restore_state"] = restore_state(session)
        if command_type not in {"request_diagnosis", "request_answer"}:
            # A learner can also change the search while the coach acts. Check the state the action
            # should leave before its result card claims that evidence is on screen.
            command["result_state"] = expected_search(session, step)
    if session["mode"] == "guided":
        if command_type not in {"request_diagnosis", "request_answer"}:
            command["pace_seconds"] = pace_seconds(step)
            # The Hint button shows how many of the step's hints are used and how many are left.
            command["hint_count"] = len(step.get("hints", []))
            command["hints_used"] = min(session["hint_level"].get(step["id"], 0), command["hint_count"])
    command["moments"] = moment_clocks(session)
    session["pending_command"] = command
    return command


def moment_clocks(session):
    """The instant behind each clock time the coach's copy can name ("12:18" → ISO), so it can say how
    long ago each was as time passes rather than as of when the card was sent."""
    moments = incident_moments(session.get("manifest", {}), session.get("detected_offset_minutes"))
    clocks = {clock_text(moment, session): iso_instant(moment) for moment in moments.values()}
    start = recommended_window_start(moments)
    if start is not None:
        clocks.setdefault(clock_text(start, session), iso_instant(start))
    return clocks


def next_hint(session):
    """The current step's next hint, one level deeper each time. A hint that names the step's answer
    (the bottom-out level usually does) is recorded, so the step scores like Show me."""
    if not session["policy"].get("allow_hints", True):
        return {"message_type": "hint", "step_id": None, "level": 0, "total": 0, "text": "Hints are off in challenge mode. The debrief shows the reference route afterwards."}
    index = current_step_index(session)
    goals = playbook_goals(session)
    if index >= len(goals):
        return None
    step = goals[index]
    hints = step.get("hints", [])
    if not hints:
        return {"message_type": "hint", "step_id": step["id"], "level": 0, "total": 0, "text": "No additional hint is available for this goal."}
    level = min(session["hint_level"].get(step["id"], 0), len(hints) - 1)
    session["hint_level"][step["id"]] = level + 1
    session["assistance"]["hints"] += 1
    text = substitute(hints[level], session)
    truth = substitute(session["manifest"]["scenario"].get("truth", {}), session)
    arguments = substitute(step.get("reference_action", {}).get("arguments"), session)
    phrases = answer_phrases(truth, arguments)
    # A window's answer is its start time, which hint copy reads as a clock time.
    start = parse_instant(arguments.get("from")) if isinstance(arguments, dict) else None
    if start is not None:
        phrases += [clock_text(start, session), typed_start(start, session)]
    if reveals_answer(text, phrases):
        session["hint_revealed"][step["id"]] = True
    return {"message_type": "hint", "step_id": step["id"], "level": level + 1, "total": len(hints), "text": text}


def learner_evaluation(session, evaluation):
    """The evaluation as the coach may show it. A challenge is scored in its debrief, so mid-run the
    coach learns only that an action was recorded — not which step it completed or missed."""
    if session["policy"]["validate_timing"] != "debrief":
        return evaluation
    return {"outcome": "recorded", "goals_progressed": [], "meaningful": False}


def learner_session(session):
    """session_public for replies to the learner's own actions, without a challenge's progress."""
    public = session_public(session)
    if session["policy"]["validate_timing"] == "debrief":
        for key in ("completed_goals", "step", "step_count"):
            public.pop(key, None)
    return public


TERMINAL_RUN_STATES = {"FAILED", "ABORTED", "MISSING"}


def refresh_run_ready(session):
    """Whether the session's run can be investigated (or, once it has feedback, reviewed). Records the
    run's state as ``run_state``; MISSING when the controller no longer knows the run."""
    try:
        status, run = http_json(f"{CONTROLLER_URL}/api/runs/{session['run_id']}")
    except (OSError, ValueError):
        status, run = 503, {}
    if status == 200:
        session["run_state"] = run.get("state")
        session["run_error"] = run.get("error")
        session["run_reclaim_at"] = run.get("reclaim_at")
    elif status == 404:
        session["run_state"] = "MISSING"
    state = session.get("run_state")
    # A completed session stays reviewable after its run is replayed (ABORTED) or forgotten (MISSING).
    session["run_ready"] = (status == 200 and state in {"READY", "INVESTIGATING"}) or (
        bool(session["feedback"]) and state in {"COMPLETED", "ABORTED", "MISSING"})
    return session["run_ready"]


def run_unavailable(session):
    """Why the run can no longer be investigated ("failed", "aborted", "missing"), or None while it can
    still become ready."""
    state = session.get("run_state")
    if session["run_ready"] or state not in TERMINAL_RUN_STATES:
        return None
    return state.lower()


def transition_run(session, state):
    status, result = http_json(f"{CONTROLLER_URL}/api/runs/{session['run_id']}/state", "POST", {"state": state})
    if status not in {200, 409}:
        raise RuntimeError(result.get("error", f"run transition failed ({status})"))
    return result


def wait_run_ready(session):
    """Wait for the run to become ready. Returns None when it is, else why not: "failed", "aborted" or
    "missing" as soon as the controller says so, "timeout" when readiness never came."""
    validators = session["manifest"]["scenario"].get("provisioning", {}).get("readiness_validators", [])
    deadline = time.monotonic() + max([int(item.get("timeout_seconds", 90)) for item in validators] or [90]) + 30
    while time.monotonic() < deadline:
        if refresh_run_ready(session):
            return None
        reason = run_unavailable(session)
        if reason:
            return reason
        time.sleep(2)
    return "timeout"


LAUNCHER_URL = os.getenv("LAUNCHER_URL", "http://localhost:8090/").rstrip("/") + "/"
FAILURE_TEXT = {
    "failed": "This investigation could not be prepared.",
    "aborted": "This investigation has ended: its run was stopped or replaced.",
    "missing": "This investigation is no longer available.",
    "timeout": "The evidence for this investigation did not become ready.",
}


# Messages the service sends the coach over the session's WebSocket besides commands, briefings, hints,
# check-ins and window slides (built where their logic lives). kibana-coach/protocol/protocol.d.ts
# declares every variant; scripts/generate-protocol-samples.py samples each from these builders.
def action_result_message(session, action, evaluation):
    reply = {"message_type": "action_result", "evaluation": learner_evaluation(session, evaluation), "session": learner_session(session),
             "action": {"type": action.get("type"), "sequence": action.get("sequence")}}
    if action.get("type") == "time_range_changed":
        reply["window_watch"] = window_watch(session, action)
    return reply


def exploration(session):
    """How long a finished investigation stays open to explore: the controller reclaims a completed run's
    Space and data a fixed time after it completes. None until the session has its feedback (or when the
    run doesn't say); 0 once the run is gone (reclaimed, closed, replaced or forgotten)."""
    if not session["feedback"]:
        return None
    state = session.get("run_state")
    if state in {"ABORTED", "MISSING"}:
        return {"ends_in_seconds": 0}
    reclaim_at = session.get("run_reclaim_at")
    if state != "COMPLETED" or not reclaim_at:
        return None
    remaining = (datetime.fromisoformat(reclaim_at) - datetime.now(timezone.utc)).total_seconds()
    return {"ends_in_seconds": max(0, int(remaining))}


def session_status(session):
    """GET /api/sessions/<id>: whether the session can still be investigated or reviewed, and for how long
    a finished one can still be explored."""
    return {"session": learner_session(session), "run_state": session.get("run_state"), "available": run_unavailable(session) is None,
            "feedback_available": bool(session["feedback"]), "exploration": exploration(session), "launcher_url": LAUNCHER_URL}


def complete_message(session):
    return {"message_type": "complete", "session_id": session["id"]}


def failed_message(session, reason):
    """The run can't be investigated: a terminal state, with the way back to the launcher."""
    detail = session.get("run_error") if reason == "failed" else None
    return {"message_type": "failed", "session_id": session["id"], "reason": reason,
            "error": FAILURE_TEXT[reason] + (f" {detail}" if detail else ""), "launcher_url": LAUNCHER_URL}


def error_message(error):
    """A message the service could not act on. The connection stays open."""
    return {"message_type": "error", "error": str(error)}


def status_message(paused):
    return {"message_type": "status", "paused": paused}


def acknowledged_message(command_id):
    return {"message_type": "acknowledged", "command_id": command_id}


def elastic_search(query, index="microservices-*"):
    status, result = http_json(f"{ELASTICSEARCH_URL}/{index}/_search?allow_no_indices=true", "POST", query)
    return result if status < 400 else {}


def hit_total(result):
    total = (result or {}).get("hits", {}).get("total", 0)
    return total.get("value", 0) if isinstance(total, dict) else total


# ES|QL the service runs for the learner must read this run's lab data, nothing else.
ESQL_SOURCE = re.compile(r"^\s*FROM\s+([^|]+?)(?:\s+METADATA\b[^|]*)?\s*(?:\||$)", re.IGNORECASE)


def esql_result(session, query, view):
    """The table an ES|QL query shows the learner: its rows, run over the view's time range. A query
    Elasticsearch rejects shows the learner an error, not a table, so it comes back empty. None —
    unknown — when the query reads anything but lab data or Elasticsearch can't be reached."""
    match = ESQL_SOURCE.match(str(query or ""))
    sources = [item.strip().strip('"') for item in match.group(1).split(",")] if match else []
    if not sources or not all(source.startswith("lab-") for source in sources):
        return None
    payload = {"query": query}
    bounds = {key: value for key, value in (("gte", (view or {}).get("time_from")), ("lte", (view or {}).get("time_to"))) if value}
    if bounds:
        payload["filter"] = {"range": {"@timestamp": bounds}}
    try:
        status, result = http_json(f"{ELASTICSEARCH_URL}/_query", "POST", payload, timeout=15)
    except (OSError, ValueError):
        return None
    if status >= 400:
        return {"columns": [], "values": [], "rejected": True}
    if not isinstance(result.get("values"), list):
        return None
    return {"columns": [column.get("name") for column in result.get("columns", [])], "values": result["values"][:1000]}


def action_evidence(session, action):
    """What the evidence assertions say for this action. In guided practice and challenges a count
    assertion is checked inside the learner's own view (window, query, pills) when that view is known
    and translatable — the evidence has to be on their screen, not merely somewhere in the run — and
    against the whole run otherwise. An ES|QL search also returns the result table it showed."""
    evidence = {"assertions": {}, "trace_services": 0, "view_scoped": False}
    details = action.get("details") or {}
    trace_id = details.get("trace_id") or (action.get("state_after") or {}).get("trace_id")
    view = session.get("view")
    # A demonstration is the coach performing the reference route, which it is trusted to do, and so
    # is a guided "Show me" (refusing it would leave the learner with no coach on screen); the
    # learner's view only matters where the learner's own work is judged.
    learner_judged = session["mode"] != "demonstration"
    scope = view_query(view) if view and learner_judged and action.get("actor") != "tutorial" else None
    # What is on screen, whoever acted: a claim that something is absent from the view ("no successful
    # request left", an empty boolean check) can only be judged there.
    on_screen = view_query(view) if view else None
    if action.get("type") in SEARCH_ACTIONS and on_screen is not None:
        status, result = http_json(f"{ELASTICSEARCH_URL}/lab-{session['run_id']}/_search?allow_no_indices=true", "POST",
                                   {"size": 0, "track_total_hits": True, "query": on_screen})
        if status < 400:
            evidence["view_count"] = hit_total(result)
    if action.get("type") == "esql_submitted" and learner_judged:
        evidence["esql_result"] = esql_result(session, details.get("query") or (view or {}).get("query"), view)
    for assertion in session["manifest"]["scenario"].get("truth", {}).get("assertions", []):
        kind = assertion.get("kind")
        index = substitute(assertion.get("index", f"lab-{session['run_id']}"), session)
        if kind == "es_count" and "maximum" in assertion:
            # At most this many such records on screen (usually none): judged only inside the view.
            assertion_query = substitute(assertion.get("query", {"match_all": {}}), session)
            held = None
            if on_screen is not None:
                status, result = http_json(f"{ELASTICSEARCH_URL}/{index}/_search?allow_no_indices=true", "POST",
                                           {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": [assertion_query, on_screen]}}})
                if status < 400:
                    held = hit_total(result)
            evidence["assertions"][assertion["id"]] = held is not None and held <= assertion["maximum"]
            continue
        if kind in {"es_count", "es_cardinality"}:
            assertion_query = substitute(assertion.get("query", {"match_all": {}}), session)
            query = {"size": 0, "query": assertion_query}
            if kind == "es_cardinality":
                query["aggs"] = {"value": {"cardinality": {"field": assertion["field"]}}}
                value = elastic_search(query, index).get("aggregations", {}).get("value", {}).get("value", 0)
            else:
                value = None
                # A pack's minimum says how much the whole run holds. A learner's window can rightly
                # hold less (the last 5 minutes of a 10-minute incident), so inside a view the question
                # is only whether the evidence is on their screen at all.
                minimum = assertion.get("minimum", 1)
                if scope is not None:
                    status, result = http_json(f"{ELASTICSEARCH_URL}/{index}/_search?allow_no_indices=true", "POST",
                                               {"size": 0, "query": {"bool": {"filter": [assertion_query, scope]}}})
                    if status < 400:
                        value, evidence["view_scoped"], minimum = hit_total(result), True, 1
                if value is None:
                    value = hit_total(elastic_search(query, index))
                evidence["assertions"][assertion["id"]] = value >= minimum
                continue
            evidence["assertions"][assertion["id"]] = value >= assertion.get("minimum", 1)
        elif kind == "trace_from_action" and trace_id:
            trace_filter = [{"match_phrase": {"trace.id": str(trace_id)}}]
            if index.startswith("microservices"):
                trace_filter.append({"match_phrase": {"scenario.id": session["run_id"]}})
            trace_query = {"size": 0, "query": {"bool": {"filter": trace_filter}}, "aggs": {"services": {"cardinality": {"field": "service.name.keyword"}}}}
            count = elastic_search(trace_query, index).get("aggregations", {}).get("services", {}).get("value", 0)
            evidence["trace_services"] = count
            evidence["assertions"][assertion["id"]] = count >= assertion.get("minimum", 1)
        elif kind == "resource_isolated":
            evidence["assertions"][assertion["id"]] = bool(session["manifest"].get("space_id"))
    evidence.update(evidence["assertions"])
    outcome = outcome_evidence(session, action)
    if outcome is not None:
        evidence["outcome"] = outcome
    return evidence


def step_log(session, step_id):
    return session.setdefault("step_log", {}).setdefault(step_id, {"seconds_active": None, "check_ins": [], "dead_ends": [], "drift": []})


def record_step_clock(session, clock):
    """Keep the browser's active-time reading for a step (it only grows while the step is open)."""
    if not isinstance(clock, dict) or not clock.get("step_id"):
        return
    try:
        seconds = round(float(clock.get("seconds_active")), 1)
    except (TypeError, ValueError):
        return
    log = step_log(session, clock["step_id"])
    log["seconds_active"] = max(seconds, log["seconds_active"] or 0)


def record_drift(session, step_id, note):
    """Note a drift for the step, de-duplicated, in both the open log and the step's record."""
    if not note:
        return
    for notes in (session.setdefault("drift", {}).setdefault(step_id, []), step_log(session, step_id)["drift"]):
        if note in notes:
            notes.remove(note)
        notes.append(note)  # most recent last


def record_check_in_answer(session, details):
    check_ins = step_log(session, details.get("step_id", ""))["check_ins"]
    if check_ins and check_ins[-1].get("choice") is None:
        check_ins[-1]["choice"] = details.get("choice")


def log_dead_end(session, evaluation):
    """Keep a dead end in its step's record, with the explanation a challenge debrief shows."""
    entry = {"reason_code": evaluation["reason_code"], "at": now_iso()}
    if evaluation.get("note"):
        entry["note"] = evaluation["note"]
    step_log(session, evaluation["step_id"])["dead_ends"].append(entry)


def record_recovery(session, message):
    """The coach showed a recovery card. Annotate the dead end the service already recorded with the
    browser's diagnosis (e.g. missing_colon), or record one the browser found on its own."""
    step_id = message.get("step_id")
    if not step_id:
        return
    dead_ends = step_log(session, step_id)["dead_ends"]
    reason_code = message.get("reason_code") or "empty_result"
    diagnosis = message.get("diagnosis")
    entry = next((item for item in reversed(dead_ends) if item["reason_code"] == reason_code and not item.get("shown")), None)
    if entry is None:
        entry = {"reason_code": reason_code, "at": now_iso()}
        dead_ends.append(entry)
    entry["shown"] = True
    if diagnosis:
        entry["diagnosis"] = diagnosis


def check_in_reply(session, step_id):
    """The gentle check-in for the learner's current step, or None if they have moved on."""
    goal = current_goal(session)
    if not goal or goal["id"] != step_id or session["mode"] != "guided":
        return None
    step_log(session, step_id)["check_ins"].append({"at": now_iso(), "choice": None})
    return {
        "message_type": "check_in",
        "step_id": step_id,
        "step_title": goal.get("title", step_id),
        "drift": list(session.get("drift", {}).get(step_id, [])),
    }


def record_action(session, action):
    sequence = int(action.get("sequence", 0))
    if sequence <= session["last_action_sequence"]:
        raise ValueError("action sequence must increase monotonically")
    if action.get("run_id") != session["run_id"] or action.get("session_id") != session["id"]:
        raise ValueError("action run_id and session_id must match the connected session")
    if int(action.get("protocol_version", 0)) not in {1, 2}:
        raise ValueError("unsupported protocol version")
    session["last_action_sequence"] = sequence
    if action.get("type") == "hint_requested":
        session["assistance"]["hints"] += 1
    if action.get("type") == "step_demonstrated":
        session["assistance"]["demonstrated_steps"] += 1
    record_step_clock(session, action.get("step_clock"))
    if action.get("type") == "time_range_changed":
        judge_window(session, action)
        session.pop("slid_window", None)
    if action.get("type") == "check_in_answered":
        record_check_in_answer(session, action.get("details") or {})
    if action.get("type") not in IGNORED_ACTIONS:
        track_view(session, action)
    evidence = action_evidence(session, action)
    earned = restore_state(session) if session["mode"] in {"guided", "challenge"} else None
    evaluation = evaluate_action(session, action, evidence, earned_state=earned)
    # An action that found nothing while a relative window had moved past the incident: say why.
    if (evaluation["outcome"] == "observed" and action.get("actor") != "tutorial"
            and action.get("type") not in IGNORED_ACTIONS | {"time_range_changed"}
            and scope_complete(session) and practice_remaining(session)):
        slid = slid_window(session)
        if slid:
            session["slid_window"] = slid["from"]
            goal = current_goal(session)
            evaluation = {"outcome": "dead_end", "goals_progressed": [], "meaningful": False, "step_id": goal["id"] if goal else None, **slid}
    if str(evaluation.get("reason_code") or "").startswith("window_"):
        evaluation.update(window_feedback(session, evaluation))
    if evaluation["outcome"] == "dead_end" and evaluation.get("step_id"):
        log_dead_end(session, evaluation)
    elif evaluation["outcome"] == "drift":
        record_drift(session, evaluation["step_id"], evaluation["note"])
    for goal_id in evaluation["goals_progressed"]:
        session.setdefault("drift", {}).pop(goal_id, None)
    # The command on screen is spent once its own step completes. A challenge's answer form stays
    # put while the investigation behind it progresses, so a reconnect doesn't reset it.
    if (session["pending_command"] or {}).get("step_id") in evaluation["goals_progressed"]:
        session["pending_command"] = None
    session["actions"].append({"action": action, "evaluation": evaluation})
    emit(session, action, evaluation, evidence)
    if guided_practice_complete(session) and not session["feedback"]:
        # The answer goal is a terminal marker in guided practice. Close it without recording an
        # answer that the learner never submitted.
        session["completed_goals"].add(playbook_goals(session)[-1]["id"])
        session["pending_command"] = None
        session["feedback"] = guided_feedback(session)
        transition_run(session, "COMPLETED")
    if session["mode"] == "challenge" and action.get("actor") != "tutorial":
        # Solo practice is judged when the learner presses I finished (finish_solo), on these pins.
        track_pins(session, action)
    return evaluation


def submit_answer(session, payload):
    """Score a challenge's (or a demonstration's reference) answer and complete the run. A demonstration's
    feedback carries its summary, so a reloaded tab can show it again. Solo practice (a Discover challenge)
    sends no answer: I finished sends its view and pins (finish_solo)."""
    if session["mode"] == "challenge" and solo_supported(session):
        return finish_solo(session, payload)
    session["answer"] = payload
    actor = "tutorial" if session["mode"] == "demonstration" else "learner"
    synthetic = {"protocol_version": 2, "run_id": session["run_id"], "session_id": session["id"], "sequence": session["last_action_sequence"] + 1, "type": "answer_submitted", "actor": actor, "observed_at": now_iso(), "details": payload}
    record_action(session, synthetic)
    answer_evidence = action_evidence(session, {"details": {"trace_id": payload.get("trace_id")}})
    trace_valid = answer_evidence["trace_services"] >= 3
    feedback = score_session(session, trace_is_valid=trace_valid, evidence=answer_evidence)
    if session["mode"] == "demonstration" and session["playbook"].get("demonstration_summary"):
        feedback["demonstration_summary"] = substitute(session["playbook"]["demonstration_summary"], session)
    session["feedback"] = feedback
    transition_run(session, "COMPLETED")
    return feedback


def authorized(handler, session, query=None):
    header = handler.headers.get("Authorization", "")
    token = header.removeprefix("Bearer ") if header.startswith("Bearer ") else (query or {}).get("token", [""])[0]
    return bool(session.get("controller_token") and secrets.compare_digest(token, session["controller_token"]))


def send_frame(connection, payload, opcode=1):
    data = payload.encode() if isinstance(payload, str) else payload
    prefix = bytes([0x80 | opcode])
    if len(data) < 126:
        header = prefix + bytes([len(data)])
    elif len(data) <= 65535:
        header = prefix + bytes([126]) + struct.pack("!H", len(data))
    else:
        header = prefix + bytes([127]) + struct.pack("!Q", len(data))
    connection.sendall(header + data)


def read_exact(connection, length):
    data = bytearray()
    while len(data) < length:
        chunk = connection.recv(length - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


def read_frame(connection):
    header = read_exact(connection, 2)
    if not header:
        return None, None
    opcode = header[0] & 0x0F
    masked = bool(header[1] & 0x80)
    length = header[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", read_exact(connection, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", read_exact(connection, 8))[0]
    if length > 256 * 1024:
        raise ValueError("WebSocket message too large")
    mask = read_exact(connection, 4) if masked else b""
    payload = read_exact(connection, length)
    if payload is None:
        return None, None
    if masked:
        payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    return opcode, payload


class Handler(BaseHTTPRequestHandler):
    server_version = "learning-service/1"

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self.respond(200, {"status": "ok", "sessions": len(sessions)})
            return
        if parsed.path in {"/api/catalog", "/api/capabilities"}:
            status, result = http_json(f"{CONTROLLER_URL}{parsed.path}")
            self.respond(status, result)
            return
        parts = parsed.path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            status, run = http_json(f"{CONTROLLER_URL}/api/runs/{parts[2]}")
            self.respond(status, run)
            return
        if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            # The coach asks this when its socket won't reconnect: 404 means the session is gone (the
            # service restarted, say), so it offers the way back to the launcher instead of retrying.
            with sessions_lock:
                session = lookup_session(parts[2])
                if not session:
                    self.respond(404, {"error": "session not found", "launcher_url": LAUNCHER_URL})
                elif not authorized(self, session, parse_qs(parsed.query)):
                    self.respond(401, {"error": "invalid controller token"})
                else:
                    refresh_run_ready(session)
                    self.respond(200, session_status(session))
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "feedback":
            with sessions_lock:
                session = lookup_session(parts[2])
                if not session:
                    self.respond(404, {"error": "session not found"})
                elif not session["feedback"]:
                    self.respond(409, {"error": "feedback is not available yet"})
                else:
                    self.respond(200, session["feedback"])
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "events" and self.headers.get("Upgrade", "").lower() == "websocket":
            self.websocket(parts[2], parse_qs(parsed.query))
            return
        self.respond(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        try:
            payload = self.read_json()
        except (ValueError, json.JSONDecodeError) as error:
            self.respond(400, {"error": str(error)})
            return

        if parsed.path == "/api/runs":
            scenario = payload.get("scenario", "slow-payments")
            if payload.get("prepare"):
                # The launcher's card and key, prepared ahead of Start: a run without a session yet.
                if not preparable(scenario) or not isinstance(payload.get("scenario_key"), str):
                    self.respond(422, {"error": "this scenario can only be prepared when it is started"})
                    return
                status, run = http_json(f"{CONTROLLER_URL}/api/runs", "POST", {"scenario": scenario, "scenario_key": payload["scenario_key"]}, timeout=20)
                if status >= 400:
                    self.respond(status, run)
                    return
                discard_runs(remember_prepared(run, scenario, payload["scenario_key"]))
                self.respond(202, {"run": {key: value for key, value in run.items() if key != "manifest"}, "prepared": True})
                return
            mode = payload.get("mode", "guided")
            if mode not in MODE_POLICIES:
                self.respond(400, {"error": "mode must be demonstration, guided, or challenge"})
                return
            run = None
            if payload.get("prepared_run_id"):
                run = claim_prepared(str(payload["prepared_run_id"]), scenario, payload.get("scenario_key"))
            prepared = run is not None
            if run is None:
                run_request = {"scenario": scenario}
                if "scenario_key" in payload:
                    run_request["scenario_key"] = payload["scenario_key"]
                elif "seed" in payload:
                    run_request["seed"] = payload["seed"]
                status, run = http_json(f"{CONTROLLER_URL}/api/runs", "POST", run_request, timeout=20)
                if status >= 400:
                    self.respond(status, run)
                    return
            session = create_session(run, mode)
            public_run = {key: value for key, value in run.items() if key != "manifest"}
            self.respond(202, {"run": public_run, "session": session_public(session, include_connection=True), "prepared": prepared})
            return

        if parsed.path == "/api/scenario-keys":
            # The launcher's next key for a card: one whose incident differs in every value from the
            # learner's last run of that scenario (the controller draws it).
            status, result = http_json(f"{CONTROLLER_URL}/api/keys", "POST", {"scenario": payload.get("scenario"), "after": payload.get("after") or []}, timeout=10)
            self.respond(status, result)
            return

        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "discard":
            # The launcher let go of a run it prepared (another card, another key, the tab closed). Only a
            # run still waiting unclaimed can be discarded this way, never one a session is using.
            if forget_prepared(parts[2]):
                discard_runs([parts[2]])
                self.respond(202, {"discarded": True})
            else:
                self.respond(404, {"error": "no prepared run with that id"})
            return

        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "reset":
            # Validate before the controller stops the run being replayed: a rejected replay must not cost
            # the learner the run (and debrief) they already have.
            mode = payload.get("mode", "guided")
            if mode not in MODE_POLICIES:
                self.respond(400, {"error": "mode must be demonstration, guided, or challenge"})
                return
            status, run = http_json(f"{CONTROLLER_URL}/api/runs/{parts[2]}/reset", "POST", payload, timeout=20)
            if status >= 400:
                self.respond(status, run)
                return
            session = create_session(run, mode)
            self.respond(202, {"run": {key: value for key, value in run.items() if key != "manifest"}, "session": session_public(session, include_connection=True)})
            return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"]:
            with sessions_lock:
                session = lookup_session(parts[2])
                if not session:
                    self.respond(404, {"error": "session not found"})
                    return
                action = parts[3]
                if not authorized(self, session):
                    self.respond(401, {"error": "invalid controller token"})
                    return
                if action == "actions":
                    if not session["run_ready"] and not refresh_run_ready(session):
                        self.respond(409, {"error": "run evidence is not ready"})
                        return
                    transition_run(session, "INVESTIGATING")
                    try:
                        evaluation = record_action(session, payload)
                    except ValueError as error:
                        self.respond(409, {"error": str(error)})
                        return
                    self.respond(202, {"evaluation": learner_evaluation(session, evaluation), "session": learner_session(session)})
                    return
                if action == "answer":
                    if not session["run_ready"] and not refresh_run_ready(session):
                        self.respond(409, {"error": "run evidence is not ready"})
                        return
                    if session["mode"] == "guided":
                        if session["feedback"]:
                            self.respond(200, session["feedback"])
                        else:
                            self.respond(409, {"error": "finish the guided investigation steps first"})
                        return
                    self.respond(200, submit_answer(session, payload))
                    return
        self.respond(404, {"error": "not found"})

    def do_DELETE(self):
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            forget_prepared(parts[2])
            status, result = http_json(f"{CONTROLLER_URL}/api/runs/{parts[2]}", "DELETE", timeout=30)
            self.respond(status, result)
            return
        self.respond(404, {"error": "not found"})

    def websocket(self, session_id, query):
        with sessions_lock:
            session = lookup_session(session_id)
            if not session:
                self.respond(404, {"error": "session not found"})
                return
            if not authorized(self, session, query):
                self.respond(401, {"error": "invalid controller token"})
                return
            # A session with a coach connected is in use however long the learner reads.
            session["open_sockets"] = session.get("open_sockets", 0) + 1
        try:
            self.serve_socket(session, query)
        finally:
            with sessions_lock:
                session["open_sockets"] -= 1
                session["last_active"] = time.monotonic()

    def serve_socket(self, session, query):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.respond(400, {"error": "missing WebSocket key"})
            return
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        connection = self.connection
        connection.settimeout(60)
        # The browser's UTC offset (minutes, as getTimezoneOffset gives it), so clock times in the coach's
        # copy read as Discover shows them.
        try:
            offset = int((query.get("utc_offset") or [""])[0])
            if -840 <= offset <= 840:
                session["utc_offset_minutes"] = offset
        except ValueError:
            pass
        unavailable = wait_run_ready(session)
        if unavailable:
            send_frame(connection, json.dumps(failed_message(session, unavailable)))
            return
        if session["feedback"]:
            # Finished: a reload (or a replay elsewhere) keeps the debrief reviewable, not a fresh step.
            send_frame(connection, json.dumps(complete_message(session)))
        elif session["briefing_acknowledged"]:
            transition_run(session, "INVESTIGATING")
            # A reload can arrive while Pause is active, including a pause caused by the old page
            # becoming hidden. Show the current card with Resume; no action runs until it is pressed.
            if session["paused"]:
                send_frame(connection, json.dumps(status_message(True)))
            initial = next_command(session, reconnect=True)
            send_frame(connection, json.dumps(initial or complete_message(session)))
        else:
            send_frame(connection, json.dumps(build_incident_briefing(session)))
        try:
            while True:
                opcode, data = read_frame(connection)
                if opcode in (None, 8):
                    break
                if opcode == 9:
                    send_frame(connection, data, 10)
                    continue
                if opcode != 1:
                    continue
                message = json.loads(data)
                message_type = message.get("message_type")
                if message_type == "action":
                    # A query observer can report its last event after the learner submits an answer.
                    # Feedback already contains the final state, so that late event is no longer useful.
                    if session["feedback"]:
                        continue
                    try:
                        evaluation = record_action(session, message["action"])
                    except ValueError as error:
                        # A rejected action (a stale sequence from a duplicated tab, say) is reported, and the
                        # session carries on; closing the socket would only make the coach reconnect and resend.
                        send_frame(connection, json.dumps(error_message(error)))
                        continue
                    send_frame(connection, json.dumps(action_result_message(session, message["action"], evaluation)))
                    # A challenge's card stays as it is while the investigation behind it progresses.
                    if evaluation["goals_progressed"] and not session["paused"] and session["mode"] != "challenge":
                        command = next_command(session)
                        if command:
                            send_frame(connection, json.dumps(command))
                        elif session["mode"] == "guided" and session["feedback"]:
                            send_frame(connection, json.dumps(complete_message(session)))
                elif message_type == "check_in":
                    reply = check_in_reply(session, message.get("step_id"))
                    if reply:
                        send_frame(connection, json.dumps(reply))
                elif message_type == "recovery_shown":
                    record_recovery(session, message)
                elif message_type == "window_check":
                    reply = window_check_reply(session)
                    if reply:
                        send_frame(connection, json.dumps(reply))
                elif message_type == "ack":
                    send_frame(connection, json.dumps(acknowledged_message(message.get("command_id"))))
                elif message_type == "briefing_ack":
                    if session["briefing_acknowledged"]:
                        continue
                    session["briefing_acknowledged"] = True
                    # When the learner finished reading it: a window that reached the moment then, but
                    # not when it was set, missed it because time kept moving.
                    session["briefing_read_at"] = now_iso()
                    transition_run(session, "INVESTIGATING")
                    command = next_command(session)
                    send_frame(connection, json.dumps(command or complete_message(session)))
                elif message_type == "hint":
                    hint = next_hint(session)
                    if hint:
                        send_frame(connection, json.dumps(hint))
                elif message_type == "pause":
                    session["paused"] = True
                    send_frame(connection, json.dumps(status_message(True)))
                elif message_type == "resume":
                    session["paused"] = False
                    send_frame(connection, json.dumps(status_message(False)))
                    command = next_command(session)
                    if command:
                        send_frame(connection, json.dumps(command))
        except (OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError):
            pass

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length > 256 * 1024:
            raise ValueError("request body is too large")
        return json.loads(self.rfile.read(length) or b"{}")

    def cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def respond(self, status, payload):
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


if __name__ == "__main__":
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    assert_catalog_valid(LEARNING_DIR)
    threading.Thread(target=sweep_prepared_runs, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
