"""Catalog-driven lifecycle controller for isolated Kibana learning scenarios."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import random
import re
import secrets
import statistics
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

PORT = int(os.getenv("PORT", "8092"))
ELASTICSEARCH_URL = os.getenv("ELASTICSEARCH_URL", "http://elasticsearch:9200").rstrip("/")
KIBANA_URL = os.getenv("KIBANA_URL", "http://kibana:5601").rstrip("/")
PUBLIC_KIBANA_URL = os.getenv("PUBLIC_KIBANA_URL", "http://localhost:5601").rstrip("/")
SCENARIO_NAME = os.getenv("SCENARIO", "slow-payments")
SCENARIO_SEED = os.getenv("SCENARIO_SEED", "")
AUTO_START = os.getenv("SCENARIO_AUTO_START", "true").lower() in {"1", "true", "yes"}
LEARNING_DIR = Path(os.getenv("LEARNING_DIR", "/app/learning"))
LEGACY_SCENARIO_DIR = Path(os.getenv("SCENARIO_DIR", "/app/scenarios"))
MANIFEST_DIR = Path(os.getenv("MANIFEST_DIR", "/tmp/scenario-manifests"))
SAVED_OBJECTS_FILE = Path(os.getenv("KIBANA_SAVED_OBJECTS", "/app/kibana/saved-objects.ndjson"))
# Retention window for lab data. Sized to the ephemeral VM lifetime so daily
# accumulation cannot fill the disk; ILM expires whole hourly indices at this age.
LAB_RETENTION = os.getenv("LAB_RETENTION", "8h")
# A completed run stays browsable this long before its space and data are reclaimed, so the learner
# can read the debrief beside the evidence — and a final step that opens another page (Explore in
# Discover, a trace's logs) still finds it. DELETE /api/runs/<id> reclaims a run at once.
# The controller forgets any ended run (completed, aborted or failed) and its manifest file once this
# window has passed, so a long-lived controller does not hold every run it ever started.
COMPLETED_RETENTION_SECONDS = float(os.getenv("COMPLETED_RETENTION_SECONDS", "600"))
ENDED_STATES = {"COMPLETED", "ABORTED", "FAILED"}
METRIC_TAIL_SECONDS = int(os.getenv("METRIC_TAIL_SECONDS", str(3 * 3600)))
METRIC_TAIL_INTERVAL_SECONDS = 30
# How far a run's ordinary background requests reach on each side of the pack's own hour of seeded
# traffic (see _background_requests): back into the hours before it, and on after the run is provisioned,
# so a learner who comes back to an investigation hours later still sees traffic arriving.
BACKGROUND_SECONDS = int(os.getenv("BACKGROUND_SECONDS", str(6 * 3600)))
# APM compares its window with the same window a day earlier (see _day_before_requests), so an APM run's
# background also runs a day back: from this far before the run's creation (a day earlier) on.
DAY_SECONDS = 24 * 3600
DAY_BEFORE_LEAD_SECONDS = int(os.getenv("DAY_BEFORE_LEAD_SECONDS", "3600"))
LAB_ILM_POLICY = "lab-retention"
LAB_INDEX_TEMPLATE = "lab-lifecycle"
LAB_INDEX_PATTERNS = ["microservices-*", "tutorial-*", "scenario-*", "lab-*"]
# Kibana's own event log (background-task and rule runs; not lab data) keeps 90 days by default,
# about 0.5 GB on a machine that runs for months. Lab rules live for one run, so a week loses nothing
# a learner sees; only Kibana's rule and task history older than that. Set on the data stream, not
# Kibana's managed template, and re-applied each boot in case Kibana restores its default.
KIBANA_EVENT_LOG = ".kibana-event-log-ds"
KIBANA_EVENT_LOG_RETENTION = os.getenv("KIBANA_EVENT_LOG_RETENTION", "7d")
LOG_FILE = Path(os.getenv("LOG_DIR", "/tmp")) / "scenario-controller.json"
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
_log_writer = logging.getLogger("scenario-controller")
_log_writer.setLevel(logging.INFO)
_log_writer.propagate = False
_log_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=1, encoding="utf-8", delay=True
)
_log_handler.setFormatter(logging.Formatter("%(message)s"))
_log_writer.addHandler(_log_handler)
SERVICE_URLS = {
    "api-gateway": os.getenv("API_GATEWAY_URL", "http://api-gateway:8080").rstrip("/"),
    "auth": os.getenv("AUTH_URL", "http://auth:8081").rstrip("/"),
    "catalog": os.getenv("CATALOG_URL", "http://catalog:8082").rstrip("/"),
    "orders": os.getenv("ORDERS_URL", "http://orders:8083").rstrip("/"),
    "payments": os.getenv("PAYMENTS_URL", "http://payments:8084").rstrip("/"),
}

state_lock = threading.RLock()
write_lock = threading.Lock()
runs = {}
current_run_id = None
SCENARIO_KEY_MIN_LENGTH = 10
SCENARIO_KEY_MAX_LENGTH = 40
SCENARIO_KEY_UNSET = object()
PROHIBITED_LEARNER_TARGETS = {"shell", "terminal", "dev_tools", "elasticsearch_admin", "external_application"}
# The launcher and the "random" selection offer the MVP: the catalog entries tagged
# "track": "mvp" (the Discover log hunts, plus each pack that shows another part of
# Kibana once it is brought up to their standard). The other long-term lab packs stay
# in the catalog, still runnable by explicit id, but hidden. Tagging a pack exposes it.
MVP_TRACK = os.getenv("SCENARIO_TRACK", "mvp")


def in_mvp_track(entry):
    # SCENARIO_TRACK=all offers every pack (the catalog-wide browser sweep starts them from the launcher).
    return MVP_TRACK == "all" or entry.get("track") == MVP_TRACK


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def emit(message, level="INFO", run_id=None, **fields):
    event = {
        "@timestamp": now_iso(),
        "log": {"level": level},
        "message": message,
        "service": {"name": "scenario-controller", "environment": "demo"},
        "event": {"dataset": "scenario.control", "action": fields.pop("action", "lifecycle")},
        **fields,
    }
    if run_id:
        event["scenario"] = {"id": run_id, "phase": fields.get("state", "active")}
    line = json.dumps(event, separators=(",", ":"))
    with write_lock:
        _log_writer.info(line)
    print(line, flush=True)


def http_json(url, method="GET", payload=None, timeout=10, headers=None):
    body = json.dumps(payload).encode() if payload is not None else None
    request_headers = {"Content-Type": "application/json", **(headers or {})}
    request = Request(url, data=body, method=method, headers=request_headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            data = response.read()
            return response.status, json.loads(data) if data else {}
    except HTTPError as error:
        data = error.read()
        try:
            detail = json.loads(data) if data else {"error": str(error)}
        except json.JSONDecodeError:
            detail = {"error": data.decode(errors="replace") or str(error)}
        return error.code, detail


def kibana_json(path, method="GET", payload=None, timeout=20):
    return http_json(f"{KIBANA_URL}{path}", method, payload, timeout, {"kbn-xsrf": "kibana-scenario-controller"})


def load_catalog():
    path = LEARNING_DIR / "catalog.json"
    if not path.is_file():
        return {"schema_version": 2, "scenarios": []}
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def catalog_entry(identifier):
    return next((item for item in load_catalog().get("scenarios", []) if item["id"] == identifier), None)


def load_template(name):
    selected = name
    catalog = load_catalog().get("scenarios", [])
    if name == "random":
        available = [item for item in catalog if in_mvp_track(item) and scenario_availability(item)["available"]]
        if not available:
            raise ValueError("no enabled MVP scenarios are available")
        selected = random.SystemRandom().choice(available)["id"]
    pack_path = LEARNING_DIR / "scenarios" / selected / "scenario.json"
    path = pack_path if pack_path.is_file() else LEGACY_SCENARIO_DIR / f"{selected}.json"
    if not path.is_file():
        raise ValueError(f"unknown scenario: {name}")
    with path.open(encoding="utf-8") as stream:
        template = json.load(stream)
    if template.get("schema_version") == 2:
        required = {"id", "title", "type", "brief", "required_capabilities", "provisioning", "starting_view", "truth", "answer_schema", "playbook", "rubric"}
    else:
        required = {"id", "version", "fault", "traffic", "readiness", "truth", "playbook", "rubric"}
    missing = sorted(required - template.keys())
    if missing:
        raise ValueError(f"scenario is missing: {', '.join(missing)}")
    _validate_learner_scope(template)
    return template


def _validate_learner_scope(template):
    serialized = json.dumps(template).casefold()
    for target in PROHIBITED_LEARNER_TARGETS:
        if f'"target":"{target}"' in serialized.replace(" ", ""):
            raise ValueError(f"learner workflow targets prohibited surface: {target}")


def scenario_key_seed(value):
    if not isinstance(value, str) or not SCENARIO_KEY_MIN_LENGTH <= len(value) <= SCENARIO_KEY_MAX_LENGTH:
        raise ValueError("scenario key must be a string between 10 and 40 characters")
    digest = hashlib.sha256(f"scenario-key:v1:{value}".encode()).digest()
    return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1), value


def normalize_seed(value=None):
    selected = value
    if selected is None or selected == "":
        selected = SCENARIO_SEED or secrets.randbits(63)
    if isinstance(selected, bool):
        raise ValueError("seed must be a non-negative integer or a 10-40 character scenario key")
    if isinstance(selected, int):
        seed, scenario_key = selected, None
    elif isinstance(selected, float) and selected.is_integer():
        seed, scenario_key = int(selected), None
    else:
        candidate = str(selected).strip()
        if candidate.isdecimal():
            seed, scenario_key = int(candidate), None
        else:
            return scenario_key_seed(candidate)
    if seed < 0:
        raise ValueError("seed must be a non-negative integer")
    return seed, scenario_key


def _legacy_to_v2(scenario):
    fault, readiness, truth = scenario["fault"], scenario["readiness"], scenario["truth"]
    scenario.update({
        "schema_version": 2,
        "type": "investigation",
        "classification": "legacy",
        "difficulty": 1,
        "estimated_minutes": 12,
        "skills": ["discover", "kql", "trace-correlation"],
        "required_capabilities": ["discover", "spaces"],
        "provisioning": {
            "strategies": ["live-traffic", "saved-objects"],
            "live_traffic": {"fault": fault, "traffic": scenario["traffic"]},
            "readiness_validators": [{
                "id": "affected-traces", "kind": "es_cardinality", "index": "microservices-*", "field": "trace.id.keyword",
                "minimum": readiness["minimum_affected_traces"], "timeout_seconds": readiness["timeout_seconds"],
                "query": {"bool": {"filter": [
                    {"match_phrase": {"scenario.id": "${run_id}"}}, {"match_phrase": {"service.name": readiness["expected_service"]}},
                    {"match_phrase": {"event.type": "transaction"}}, {"range": {"event.duration": {"gte": readiness["minimum_duration_ms"] * 1_000_000}}},
                ]}},
            }],
        },
        "starting_view": {"app": "discover", "saved_object": "incident-investigation", "path": "/app/discover#/view/incident-investigation"},
        "truth": {
            "answers": {"service": truth["root_cause_service"], "fault_type": truth["fault_type"], "affected_route": truth["affected_route"]},
            "assertions": [
                {"id": "slow_events", "kind": "es_count", "minimum": 1, "index": "microservices-*", "query": {"bool": {"filter": [{"match_phrase": {"scenario.id": "${run_id}"}}, {"range": {"event.duration": {"gte": 2_000_000_000}}}]}}},
                {"id": "service_events", "kind": "es_count", "minimum": 1, "index": "microservices-*", "query": {"bool": {"filter": [{"match_phrase": {"scenario.id": "${run_id}"}}, {"match_phrase": {"service.name": truth["root_cause_service"]}}, {"range": {"event.duration": {"gte": readiness["minimum_duration_ms"] * 1_000_000}}}]}}},
                {"id": "representative_trace", "kind": "trace_from_action", "minimum": 3, "index": "microservices-*"},
            ],
        },
        "answer_schema": {"type": "diagnosis", "fields": [
            {"id": "service", "label": "Affected service", "kind": "string", "weight": 2, "answer_from_truth": "answers.service"},
            {"id": "fault_type", "label": "Failure type", "kind": "string", "weight": 1, "answer_from_truth": "answers.fault_type"},
            {"id": "affected_route", "label": "Affected route", "kind": "string", "weight": 1, "answer_from_truth": "answers.affected_route"},
            {"id": "trace_id", "label": "Trace ID", "kind": "string", "scored": False},
            {"id": "evidence", "label": "Evidence", "kind": "text", "scored": False},
        ]},
        "cleanup": {"delete_space": True, "delete_run_data": True, "managed_resources": []},
    })
    # Keep the legacy fault alias for callers that materialize a v1 template
    # directly. Runtime provisioning uses the normalized v2 copy above.
    for obsolete in ("traffic", "readiness"):
        scenario.pop(obsolete, None)
    return scenario


PARAM_TOKEN = re.compile(r"\$\{param\.([A-Za-z0-9_.]+)\}")


def _param_lookup(parameters, dotted):
    """Resolve a dotted path such as ``incident.finding`` (or ``reasons.0.id``) inside chosen parameters."""
    current = parameters
    for part in dotted.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


def _release(spec, generator):
    """Three versions of one service, oldest last: the new release, the one it replaces, and an older one
    still running on a legacy pool. Drawn from ranges, so the version to find is new on every run. ``as``
    renames the three (e.g. to ``bad_version``) when they are merged into a bundle."""
    major = generator.randint(*spec.get("major", (1, 6)))
    minor = generator.randint(*spec.get("minor", (2, 9)))
    patch = generator.randint(*spec.get("patch", (1, 9)))
    versions = {
        "new": f"{major}.{minor}.0",
        "current": f"{major}.{minor - 1}.{patch}",
        "legacy": f"{major}.{generator.randint(0, minor - 2)}.{generator.randint(0, 9)}",
    }
    names = spec.get("as", {})
    return {names.get(key, key): value for key, value in versions.items()}


def _choose_parameter(spec, generator):
    """Deterministically select one value for a declared scenario parameter.

    Supported declarations mirror the Parameterized Scenario Contract in PLAN.md §14:
    ``choose`` picks one entry (a scalar or a correlated bundle) uniformly, and ``groups``
    picks a group of entries uniformly and then one entry in it, while
    ``integer``/``decimal`` pick from an inclusive stepped range. ``sample`` picks
    ``count`` different entries in a random order, so one pool can supply the value to
    find and the everyday values around it without repeating one. ``release`` draws a
    service's versions (see ``_release``). ``merge`` draws each of its specs in turn
    and joins the resulting bundles into one, so values that don't belong together
    (a service and the status its failures return) are drawn independently and every
    pairing can occur. Anything else is a literal constant shared by every run.
    """
    if isinstance(spec, dict) and "merge" in spec:
        merged = {}
        for part in spec["merge"]:
            merged.update(_choose_parameter(part, generator))
        return merged
    if isinstance(spec, dict) and "choose" in spec:
        return copy.deepcopy(generator.choice(spec["choose"]))
    if isinstance(spec, dict) and "groups" in spec:
        # One group, then one entry in it: a group with few entries is as likely as a large one.
        return copy.deepcopy(generator.choice(generator.choice(spec["groups"])))
    if isinstance(spec, dict) and "sample" in spec:
        pool = spec["sample"]
        return copy.deepcopy(generator.sample(pool, int(spec.get("count", len(pool)))))
    if isinstance(spec, dict) and "release" in spec:
        return _release(spec["release"], generator)
    if isinstance(spec, dict) and "integer" in spec:
        bounds = spec["integer"]
        step = max(1, int(bounds.get("step", 1)))
        return generator.choice(list(range(int(bounds["min"]), int(bounds["max"]) + 1, step)))
    if isinstance(spec, dict) and "decimal" in spec:
        bounds = spec["decimal"]
        step = float(bounds.get("step", 0.1))
        steps = int(round((float(bounds["max"]) - float(bounds["min"])) / step))
        return round(float(bounds["min"]) + generator.randint(0, max(0, steps)) * step, 6)
    return copy.deepcopy(spec)


def _apply_parameters(value, parameters):
    """Substitute ``${param.<path>}`` tokens, preserving the native type of whole-token strings.

    A dict's keys take tokens too, so an overlay can name a field the run draws
    (``"set": {"${param.facet.field}": ...}``); a key always stays a string."""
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
        return {(str(_apply_parameters(key, parameters)) if isinstance(key, str) else key): _apply_parameters(item, parameters)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_apply_parameters(item, parameters) for item in value]
    return value


# Parameters can name each other (a facet whose value is the run's new version), at most this deep.
PARAMETER_REFERENCE_DEPTH = 4


def choose_parameters(param_specs, seed):
    """Choose a concrete value for every declared parameter, seeded for reproducibility.

    A drawn value may name another parameter's (``"value": "${param.incident.new_version}"``), so
    one draw (which field holds the answer) can point at a value drawn on its own (the version).
    Those references are resolved once everything is drawn."""
    generator = random.Random(f"parameters:{seed}")
    chosen = {name: _choose_parameter(spec, generator) for name, spec in param_specs.items()}
    for _depth in range(PARAMETER_REFERENCE_DEPTH):
        resolved = _apply_parameters(chosen, chosen)
        if resolved == chosen:
            break
        chosen = resolved
    return chosen


def _is_drawn(spec):
    """Whether a parameter is drawn per run (a literal constant is the same in every run)."""
    return isinstance(spec, dict) and any(kind in spec for kind in ("choose", "groups", "integer", "decimal", "sample", "release", "merge"))


def _leaves(value, path=""):
    """Every scalar in a chosen parameter, by its dotted path (list items by index)."""
    if isinstance(value, dict):
        return {leaf: item for key, child in value.items() for leaf, item in _leaves(child, f"{path}.{key}" if path else str(key)).items()}
    if isinstance(value, list):
        return {leaf: item for index, child in enumerate(value) for leaf, item in _leaves(child, f"{path}.{index}" if path else str(index)).items()}
    return {path: value}


def _fixed_leaves(name, spec):
    """The scalars of a ``choose`` (or ``groups``) that every option shares, so no run can differ in them."""
    if not isinstance(spec, dict):
        return set()
    if "merge" in spec:
        return set().union(*(_fixed_leaves(name, part) for part in spec["merge"]))
    choices = spec.get("choose") or [option for group in spec.get("groups") or [] for option in group]
    if len(choices) < 2:
        return set()
    options = [_leaves(option, name) for option in choices]
    return {path for path in options[0] if all(option.get(path) == options[0][path] for option in options)}


def drawn_values(param_specs, scenario_key):
    """What a scenario key draws for a pack: the scalars of each drawn parameter that can differ from
    run to run, by dotted path. A true/false leaf is a switch (a fourth retry or not), not a value a
    learner reads or filters on, so it is left out."""
    seed, _ = scenario_key_seed(scenario_key)
    chosen = choose_parameters(param_specs, seed)
    values = {}
    for name, spec in param_specs.items():
        if _is_drawn(spec):
            fixed = _fixed_leaves(name, spec)
            values.update({path: value for path, value in _leaves(chosen[name], name).items() if path not in fixed and not isinstance(value, bool)})
    return values


# Fresh keys read like the launcher's own (three words), with a number so there are plenty to draw from.
KEY_WORDS = (
    ("amber", "bright", "calm", "clear", "gentle", "hidden", "lively", "quiet", "silver", "steady", "swift", "warm"),
    ("canyon", "delta", "forest", "garden", "harbor", "island", "meadow", "prairie", "reef", "river", "summit", "valley"),
    ("beacon", "comet", "falcon", "heron", "lantern", "orbit", "otter", "pine", "signal", "sparrow", "tide", "willow"),
)
FRESH_KEY_ATTEMPTS = 500


def fresh_scenario_key(scenario_name, after=()):
    """A scenario key whose run differs from each run in `after` (earlier keys) in every drawn value.

    A learner who starts the same scenario again must get a different incident, so filtering on what
    they found last time leads nowhere and the method is what carries over. The key still decides its
    run, so typing it again gives the same incident. Returns the key and whether it is wholly fresh,
    which it can only fail to be if a pack draws a value from a single option (a test rules that out).
    """
    return fresh_key_for(load_template(scenario_name).get("parameters") or {}, after)


def fresh_key_for(specs, after=()):
    """``fresh_scenario_key`` for a pack's parameter declarations."""
    earlier = [drawn_values(specs, key) for key in after if isinstance(key, str) and SCENARIO_KEY_MIN_LENGTH <= len(key) <= SCENARIO_KEY_MAX_LENGTH]
    generator = random.SystemRandom()
    best, best_repeats = "", None
    for _attempt in range(FRESH_KEY_ATTEMPTS):
        key = "-".join([*(generator.choice(words) for words in KEY_WORDS), str(generator.randint(10, 99))])
        mine = drawn_values(specs, key)
        repeats = sum(mine[path] == values.get(path) for values in earlier for path in mine)
        if not repeats:
            return key, True
        if best_repeats is None or repeats < best_repeats:
            best, best_repeats = key, repeats
    return best, False


def materialize(template, seed, run_id=None, scenario_key=None):
    canonical = json.dumps(template, sort_keys=True, separators=(",", ":")).encode()
    generator = random.Random(seed)
    scenario = copy.deepcopy(template)
    if scenario.get("schema_version") == 1:
        base_delay = scenario["fault"]["delay_ms"]
        scenario["fault"]["delay_ms"] = generator.choice(sorted({max(3000, base_delay - 300), base_delay, base_delay + 300}))
        scenario["fault"]["probability"] = generator.choice([0.85, 0.9, 0.95])
        scenario["readiness"]["minimum_duration_ms"] = min(scenario["readiness"]["minimum_duration_ms"], scenario["fault"]["delay_ms"] - 100)
        scenario = _legacy_to_v2(scenario)
    # Randomize the run's specifics from the template's declared parameters so two
    # seeds need different filters and land on a different record. The chosen values
    # flow into the brief, seeded signal, truth, and (via the manifest) the playbook.
    parameters = {}
    param_specs = scenario.pop("parameters", None)
    if param_specs:
        parameters = choose_parameters(param_specs, seed)
        scenario = _apply_parameters(scenario, parameters)
    identifier = run_id or f"run-{uuid.uuid4().hex[:12]}"
    space_id = f"lab-{identifier.removeprefix('run-')}"
    manifest = {
        "schema_version": 2,
        "run_id": identifier,
        "space_id": space_id,
        "template_id": template["id"],
        "template_version": template.get("version", 1),
        "template_hash": hashlib.sha256(canonical).hexdigest(),
        "seed": seed,
        "generator_version": 2,
        "created_at": now_iso(),
        "scenario": scenario,
        "playbook": f"{scenario['id']}/{scenario['playbook']}" if "/" not in scenario["playbook"] else scenario["playbook"],
        "rubric": f"{scenario['id']}/{scenario['rubric']}" if "/" not in scenario["rubric"] else scenario["rubric"],
    }
    answers = scenario.get("truth", {}).get("answers", {})
    manifest["expected"] = {
        "service": answers.get("service", ""), "fault_type": answers.get("fault_type", ""), "route": answers.get("affected_route", ""),
        "minimum_duration_ns": int(answers.get("minimum_duration_ns", 0)), "evidence": [item.get("id") for item in scenario.get("truth", {}).get("assertions", [])],
    }
    if scenario_key:
        manifest["scenario_key"] = scenario_key
    if parameters:
        manifest["parameters"] = parameters
    return manifest


def _substitute(value, manifest):
    truth = manifest["scenario"].get("truth", {})
    replacements = {"${run_id}": manifest["run_id"], "${space_id}": manifest["space_id"], "${scenario_id}": manifest["template_id"]}
    for key, item in truth.get("answers", {}).items():
        replacements[f"${{truth.{key}}}"] = item
    if isinstance(value, str):
        for source, replacement in replacements.items():
            value = value.replace(source, str(replacement))
        return value
    if isinstance(value, dict):
        return {key: _substitute(item, manifest) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, manifest) for item in value]
    return value


# APM opens on the last 15 minutes, where a run's requests are (learning-service/server.py, APM_WINDOW).
APM_WINDOW = "now-15m"
# An APM incident reaches 20 minutes back (seconds before the run's creation, newest first), so the whole
# of that opening view is the incident: every request of its transaction group there failed, or was slow,
# as the packs' cards say. Before it, the group ran normally (_group_requests), as it did the day before.
APM_SIGNAL_WINDOW_SECONDS = (10, 20 * 60)


def _signal_window(manifest):
    """When a run's incident requests are (seconds before its creation, newest first): the pack's own
    ``signal_window_seconds``, else the last 10 minutes, or APM_SIGNAL_WINDOW_SECONDS for an APM run."""
    return _signal_shape(manifest)[:2]


def _signal_shape(manifest):
    """The incident's window (as _signal_window) and how many requests it has. A pack's `signal_count` is
    for the 10 minutes it is authored over, so an APM run's longer window has as many more, at the same
    rate: its opening view holds as many incident requests as before."""
    profile = manifest["scenario"].get("provisioning", {}).get("seeded_events", {})
    application = manifest["scenario"].get("starting_view", {}).get("app")
    count = int(profile.get("signal_count", 36))
    if "signal_window_seconds" in profile:
        newest, oldest = (int(value) for value in profile["signal_window_seconds"])
        return newest, oldest, count
    if application != "apm":
        return 10, 600, count
    newest, oldest = APM_SIGNAL_WINDOW_SECONDS
    return newest, oldest, round(count * (oldest - newest) / (600 - 10))


def starting_url(manifest):
    path = manifest["scenario"]["starting_view"].get("path") or f"/app/{manifest['scenario']['starting_view']['app']}"
    path = _substitute(path, manifest)
    if manifest["scenario"]["starting_view"].get("app") == "apm" and "environment=" not in path:
        separator = "&" if "?" in path else "?"
        path = f"{path}{separator}environment={quote(manifest['run_id'], safe='')}&rangeFrom={APM_WINDOW}&rangeTo=now"
    return f"{PUBLIC_KIBANA_URL}/s/{manifest['space_id']}{path}"


def public_state(run, include_manifest=False):
    if not run:
        return {"state": "CREATED", "run_id": None}
    manifest = run["manifest"]
    response = {
        "run_id": manifest["run_id"], "space_id": manifest["space_id"], "state": run["state"], "seed": manifest["seed"],
        "scenario_key": manifest.get("scenario_key"), "template_id": manifest["template_id"], "title": manifest["scenario"]["title"],
        "brief": manifest["scenario"]["brief"], "scenario_type": manifest["scenario"]["type"], "created_at": manifest["created_at"],
        "ready_at": run.get("ready_at"), "completed_at": run.get("completed_at"), "reclaim_at": run.get("reclaim_at"), "evidence": run.get("evidence", {}),
        "error": run.get("error"), "investigation_url": starting_url(manifest),
    }
    if include_manifest:
        response["manifest"] = manifest
    return response


def get_run(run_id):
    with state_lock:
        return runs.get(run_id)


def update_run(run_id, **updates):
    with state_lock:
        run = runs.get(run_id)
        if run:
            run.update(updates)
            return True
    return False


def load_compatibility():
    path = LEARNING_DIR / "compatibility" / "kibana-9.5.2.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"kibana_version": "9.5.2", "capabilities": {"discover": {"supported": True}, "spaces": {"supported": True}}}


def probe_capabilities():
    baseline = load_compatibility()
    result = {key: bool(value.get("supported", value)) for key, value in baseline.get("capabilities", {}).items()}
    status, _body = kibana_json("/api/status", timeout=5)
    if status >= 400:
        return {key: False for key in result}
    probes = {
        "spaces": "/api/spaces/space",
        "alerting": "/api/alerting/rule_types",
    }
    for capability, path in probes.items():
        probe_status, _ = kibana_json(path, timeout=8)
        result[capability] = probe_status < 400
    return result


def scenario_availability(entry, capabilities=None):
    capabilities = capabilities or probe_capabilities()
    missing = [item for item in entry.get("required_capabilities", []) if not capabilities.get(item, False)]
    return {"available": not missing, "reason": "" if not missing else "Unavailable capabilities: " + ", ".join(missing), "missing_capabilities": missing}


def catalog_public():
    capabilities = probe_capabilities()
    entries = []
    for item in load_catalog().get("scenarios", []):
        if not in_mvp_track(item):
            continue
        availability = scenario_availability(item, capabilities)
        entries.append({**item, **availability})
    return {"schema_version": 2, "kibana_version": "9.5.2", "capabilities": capabilities, "scenarios": entries}


def create_space(manifest):
    space_id = manifest["space_id"]
    status, response = kibana_json("/api/spaces/space", "POST", {
        "id": space_id, "name": f"Lab {manifest['template_id']} {manifest['run_id'][-6:]}",
        "description": "Controller-managed, isolated learner space", "initials": "LB", "disabledFeatures": [], "solution": "classic",
    })
    if status not in {200, 409}:
        raise RuntimeError(f"space creation failed ({status}): {response}")


# Kibana apps address a saved object by the type of object they open.
STARTING_VIEW_OBJECT_TYPES = {"discover": "search", "dashboards": "dashboard", "dashboard": "dashboard"}


def rebind_starting_view(manifest, id_map):
    """Point the run's starting view at the id the import assigned to its saved object.

    Scenarios declare a stable saved-object id (for example ``incident-investigation``),
    but importing regenerates that id per space. Left unrewritten, the starting URL opens
    a saved object that does not exist, and Discover/Dashboard turn that miss into a fatal
    "Unable to load page" error boundary. Rewriting the manifest keeps ``starting_url`` and
    every downstream investigation URL resolvable.
    """
    starting = manifest["scenario"].get("starting_view", {})
    original = starting.get("saved_object")
    if not original:
        return
    object_type = STARTING_VIEW_OBJECT_TYPES.get(starting.get("app", "discover"))
    destination = id_map.get((object_type, original)) if object_type else None
    if not destination:
        destination = next((value for (_type, source), value in id_map.items() if source == original), None)
    if not destination or destination == original:
        return
    starting["saved_object"] = destination
    if starting.get("path"):
        starting["path"] = starting["path"].replace(original, destination)


def import_saved_objects(manifest):
    if not SAVED_OBJECTS_FILE.is_file():
        return
    boundary = f"scenario-{uuid.uuid4().hex}"
    content = SAVED_OBJECTS_FILE.read_bytes()
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"saved-objects.ndjson\"\r\n"
        "Content-Type: application/ndjson\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    path = f"/s/{manifest['space_id']}/api/saved_objects/_import?overwrite=true"
    request = Request(f"{KIBANA_URL}{path}", data=body, method="POST", headers={"kbn-xsrf": "scenario-controller", "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read() or b"{}")
    except HTTPError as error:
        raise RuntimeError(f"saved-object import failed ({error.code}): {error.read().decode(errors='replace')}") from error
    if not result.get("success", False):
        raise RuntimeError(f"saved-object import failed: {result.get('errors', result)}")
    imported = result.get("successResults", [])
    # The import regenerates the id of every shareable saved-object type so each run's
    # space owns an isolated copy. Record what each original id became so the run's
    # starting view can point at the copy that actually exists in this space.
    id_map = {(item.get("type"), item.get("id")): (item.get("destinationId") or item.get("id")) for item in imported}
    imported_data_view = next((item for item in imported if item.get("type") == "index-pattern"), {})
    data_view_id = imported_data_view.get("destinationId") or imported_data_view.get("id")
    if not data_view_id:
        raise RuntimeError("saved-object import did not return the baseline data view ID")
    index_title = f"lab-{manifest['run_id']}"
    status, result = kibana_json(
        f"/s/{manifest['space_id']}/api/data_views/data_view/{quote(data_view_id)}",
        "POST",
        # A plain name, like the Discover tab's "Incident": titles are phrases that don't take a suffix.
        {"data_view": {"title": index_title, "timeFieldName": "@timestamp", "name": "Incident data"}, "refresh_fields": True},
    )
    if status >= 400:
        raise RuntimeError(f"run data-view update failed ({status}): {result}")
    rebind_starting_view(manifest, id_map)
    update_run(manifest["run_id"], saved_object_ids={f"{obj_type}:{obj_id}": destination for (obj_type, obj_id), destination in id_map.items()})


def create_live_data_alias(manifest):
    alias = f"lab-{manifest['run_id']}"
    status, result = http_json(
        f"{ELASTICSEARCH_URL}/_aliases",
        "POST",
        {"actions": [{"add": {"index": "microservices-*", "alias": alias, "filter": {"term": {"scenario.id.keyword": manifest["run_id"]}}}}]},
        timeout=20,
    )
    if status >= 400:
        raise RuntimeError(f"run data alias creation failed ({status}): {result}")


def delete_space(space_id):
    try:
        kibana_json(f"/api/spaces/space/{quote(space_id)}", "DELETE", timeout=15)
    except (OSError, URLError):
        pass


def _deep_merge(base, overlay):
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


# Placeholder duration/transaction name baked into the shared event template. A
# row still carrying either value is treated as "unset" and given lifelike
# variety by ``_apply_realism``; a scenario that overrides them (for example a
# deliberately slow signal) keeps exactly what it authored.
_TEMPLATE_DURATION_NS = 120_000_000
_TEMPLATE_TRANSACTION_NAME = "GET /checkout"

# Coherent (service, method, route) triples for benign background traffic, so
# transaction.name reads like a real endpoint instead of one flat constant on
# every row. None of these carry an error status, so background noise never
# introduces a second failing endpoint alongside a scenario's signal unless the
# pack asks for everyday failures (_everyday_failures).
_NOISE_ENDPOINTS = (
    {"service": "checkout", "method": "GET", "path": "/checkout"},
    {"service": "catalog", "method": "GET", "path": "/api/catalog/search"},
    {"service": "auth", "method": "POST", "path": "/api/auth/token"},
    {"service": "orders", "method": "GET", "path": "/api/orders"},
)


# The failures a production system has on an ordinary day, for a pack's `everyday_failures` that names
# no `kinds` of its own: server errors, which count as failures (event.outcome) and as 5xx events.
_EVERYDAY_FAILURE_KINDS = (
    {"event": {"outcome": "failure"}, "http": {"response": {"status_code": 503}}, "error": {"type": "UpstreamTimeout"}, "message": "upstream request timed out"},
    {"event": {"outcome": "failure"}, "http": {"response": {"status_code": 500}}, "error": {"type": "ConnectionReset"}, "message": "connection reset by peer"},
)


def _everyday_failures(manifest):
    """A pack's everyday failures, as ``(seconds before the run was created, document)`` pairs.

    A chart that splits the failures (by service, by status code) has nothing to choose between when
    only the incident fails: it shows one bar. ``everyday_failures`` ({interval_seconds, kinds, unlike})
    adds the failures any production system has on an ordinary day, one about every ``interval_seconds``
    (jittered, so never more than a little over that apart), through the run's hour and the background
    hours on either side of it, so every window holds some at the same everyday rate. Each is a
    background request (an endpoint of _NOISE_ENDPOINTS, less the pack's excluded services) with one of
    ``kinds`` merged over it, taken in turn. None takes the incident's own value of a field in ``unlike``
    (its service, its status code), so the incident's value stands among others and the records behind
    it stay the incident's own. generate_seeded_events seeds the run's hour of them with the incident,
    and _background_requests the rest.
    """
    profile = manifest["scenario"].get("provisioning", {}).get("seeded_events", {})
    spec = profile.get("everyday_failures")
    if not spec:
        return []
    application = manifest["scenario"].get("starting_view", {}).get("app")
    signal = _substitute(profile.get("signal", {}), manifest)
    unlike = {field: _lookup_nested(signal, field) for field in spec.get("unlike", [])}
    excluded_services = set(_substitute(profile.get("noise_exclude_services", []), manifest))
    endpoints = [endpoint for endpoint in _NOISE_ENDPOINTS if endpoint["service"] not in excluded_services] or list(_NOISE_ENDPOINTS)
    kinds = _substitute(spec.get("kinds"), manifest) or list(_EVERYDAY_FAILURE_KINDS)
    interval = float(spec.get("interval_seconds", 75))
    generator = random.Random(f"{manifest['seed']}:everyday-failures")
    anchor = _seed_anchor(manifest)
    reach = max(BACKGROUND_SECONDS, 0)
    failures = []
    for sequence in range(int((3600 + 2 * reach) / interval)):
        offset = 3600 + reach - interval * (sequence + 0.5) + generator.uniform(-interval / 3, interval / 3)
        kind = kinds[sequence % len(kinds)]
        candidates = []
        for endpoint in endpoints:
            event = _deep_merge({"service": {"name": endpoint["service"]}, "http": {"request": {"method": endpoint["method"]}}, "url": {"path": endpoint["path"]}}, kind)
            if all(_lookup_nested(event, field) != value for field, value in unlike.items()):
                candidates.append(event)
        if not candidates:
            continue
        timestamp = anchor - timedelta(seconds=offset)
        trace_id = hashlib.md5(f"{manifest['run_id']}:everyday-failure:{sequence}".encode()).hexdigest()
        event = _deep_merge(_event_template(manifest, timestamp, trace_id, sequence), generator.choice(candidates))
        prepared = _prepare_application_event(event, application)
        _apply_realism(prepared, generator)
        failures.append((offset, prepared))
        if application == "apm":
            failures.extend((offset, document) for document in _derived_apm_documents(prepared))
    return failures


def _in_seeded_hour(offset):
    """Whether a moment (seconds before the run was created) is in the hour seeded with the incident."""
    return 90 <= offset <= 3600


def _apply_realism(prepared, generator):
    """Give placeholder rows lifelike duration and transaction.name variety.

    Only rows still holding the template defaults are touched, so any
    scenario-authored latency or endpoint is left exactly as written. Failures
    are deliberately drawn from the same latency band as successes: this keeps
    duration from becoming an accidental tell in scenarios (such as the
    incident-window hunt) where the answer is a time range, not a slow request.
    """
    txn = prepared.get("transaction")
    path = _lookup_nested(prepared, "url.path")
    if isinstance(txn, dict) and txn.get("name") == _TEMPLATE_TRANSACTION_NAME and path:
        method = _lookup_nested(prepared, "http.request.method") or "GET"
        txn["name"] = f"{method} {path}"
    # The template's result is "HTTP 2xx"; a row that answered with an error says so, as APM shows it.
    status = _lookup_nested(prepared, "http.response.status_code")
    if isinstance(txn, dict) and txn.get("result") == "HTTP 2xx" and isinstance(status, int) and status >= 300:
        txn["result"] = f"HTTP {status // 100}xx"
    if _lookup_nested(prepared, "event.duration") == _TEMPLATE_DURATION_NS:
        duration_ns = generator.randint(35, 260) * 1_000_000
        prepared.setdefault("event", {})["duration"] = duration_ns
        if isinstance(txn, dict) and isinstance(txn.get("duration"), dict):
            txn["duration"]["us"] = duration_ns // 1000


def _event_template(manifest, timestamp, trace_id, sequence):
    return {
        "@timestamp": timestamp.isoformat(),
        "message": "request completed",
        "service": {"name": "checkout", "version": "1.0.0", "environment": manifest["run_id"], "node": {"name": f"instance-{sequence % 4}"}},
        "event": {"dataset": "application.request", "category": "web", "type": "transaction", "outcome": "success", "duration": _TEMPLATE_DURATION_NS},
        "http": {"request": {"method": "GET"}, "response": {"status_code": 200}},
        "url": {"path": "/checkout"},
        "trace": {"id": trace_id}, "transaction": {"id": uuid.uuid5(uuid.NAMESPACE_URL, f"{trace_id}:{sequence}").hex[:16], "name": _TEMPLATE_TRANSACTION_NAME, "type": "request", "result": "HTTP 2xx", "sampled": True, "duration": {"us": 120_000}},
        "processor": {"event": "transaction"}, "agent": {"name": "opentelemetry/python", "version": "1.0.0"}, "observer": {"version": "9.5.2"},
        "host": {"name": f"instance-{sequence % 4}", "os": {"platform": "linux"}},
    }


def _set_path(document, dotted, value):
    """Write ``value`` at a dotted field path (``host.name``), creating the objects on the way."""
    current = document
    parts = dotted.split(".")
    for part in parts[:-1]:
        if not isinstance(current.get(part), dict):
            current[part] = {}
        current = current[part]
    current[parts[-1]] = copy.deepcopy(value)


def _apply_set(document):
    """Apply an event's ``set`` overlay: dotted field paths written after every other overlay.

    Events are nested dicts with fixed keys, but which field holds a pack's answer can be drawn per
    run (``"set": {"${param.facet.field}": "${param.facet.value}"}``). Overlays merge their ``set``
    entries like any other object, and they are written last here, so the drawn field keeps its one
    value even where a cycle spreads that field across several values for the other draws."""
    overrides = document.pop("set", None)
    for dotted, value in (overrides or {}).items():
        _set_path(document, dotted, value)
    return document


def _cycled(event, cycles, sequence):
    """Merge one overlay from each cycle, taken in turn by ``sequence``. Cycles of different lengths
    (three endpoints, four hosts) pair up differently on every row, so each field varies on its own."""
    for cycle in cycles:
        if cycle:
            event = _deep_merge(event, cycle[sequence % len(cycle)])
    return event


def _cycles(profile, single, several):
    """A profile's cycles: one list under ``single`` (``signal_cycle``), or several under ``several``."""
    return [*([profile[single]] if profile.get(single) else []), *(profile.get(several) or [])]


def _prepare_application_event(event, application, template=None):
    """Normalize generated documents for the application that will read them."""
    template = template or {}
    prepared = _apply_set(copy.deepcopy(event))
    if application == "metrics" and (_lookup_nested(template, "log") or _lookup_nested(template, "processor.event") == "log"):
        # A pack's log line beside its metrics (a queueing warning, a restart) stays a log, so the host's
        # or pod's Logs tab finds it.
        service = (_lookup_nested(prepared, "service.name") or "app").replace("-", "_")
        prepared["processor"] = {"event": "log"}
        prepared["event"]["dataset"] = f"{service}.log"
        prepared.pop("transaction", None)
    elif application == "metrics":
        # The Infrastructure inventory only lists hosts the system module reports, and pods the
        # kubernetes module's pod metricset reports (verified 9.5.2: without `event.module` it shows
        # "There is no data to display"). A row naming a pod is that pod's metrics.
        pod = _lookup_nested(prepared, "kubernetes.pod.name")
        if pod:
            module, metric_name = "kubernetes", "pod"
            usage = prepared["kubernetes"]["pod"]
            usage.setdefault("uid", pod)
            memory = _lookup_nested(prepared, "system.memory.actual.used.pct")
            cpu = _lookup_nested(prepared, "system.cpu.total.norm.pct")
            # The pods view reads usage against the pod's limit, and only once usage against its node
            # is reported too (verified 9.5.2: without `node.pct` the memory metric comes back empty).
            if memory is not None:
                usage.setdefault("memory", _pod_usage(memory))
            if cpu is not None:
                usage.setdefault("cpu", _pod_usage(cpu))
        else:
            module, metric_name = "system", _lookup_nested(prepared, "metricset.name") or "cpu"
        prepared["processor"] = {"event": "metric"}
        prepared["event"]["module"] = module
        prepared["event"]["dataset"] = f"{module}.{metric_name}"
        prepared["metricset"] = {**prepared.get("metricset", {}), "name": metric_name, "module": module, "period": 10_000}
        prepared["agent"] = {"name": "metricbeat", "type": "metricbeat", "version": "9.5.2"}
        prepared.pop("transaction", None)
    elif application == "apm" and _lookup_nested(template, "processor.event") == "log":
        prepared.pop("transaction", None)
    elif application == "apm" and "span" in template and "transaction" not in template:
        transaction_id = prepared.get("transaction", {}).get("id")
        prepared["processor"] = {"event": "span"}
        prepared["span"].setdefault("id", uuid.uuid5(uuid.NAMESPACE_URL, f"{prepared['trace']['id']}:{prepared['@timestamp']}:span").hex[:16])
        prepared["span"].setdefault("type", "external")
        prepared["parent"] = {"id": transaction_id}
        prepared["transaction"] = {"id": transaction_id}
    return prepared


def _lookup_nested(value, path, default=None):
    current = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return default
        current = current[part]
    return current


def _derived_apm_documents(event):
    """Split embedded span/error facts into documents understood by APM views."""
    derived = []
    if event.get("processor", {}).get("event") == "transaction" and event.get("span"):
        span_document = copy.deepcopy(event)
        transaction_id = event.get("transaction", {}).get("id")
        span_document["processor"] = {"event": "span"}
        span_document["span"].setdefault("id", uuid.uuid5(uuid.NAMESPACE_URL, f"{event['trace']['id']}:{event['@timestamp']}:span").hex[:16])
        span_document["span"].setdefault("type", "external")
        span_document["parent"] = {"id": transaction_id}
        span_document["transaction"] = {"id": transaction_id}
        derived.append(span_document)
    if event.get("error") and event.get("processor", {}).get("event") != "log":
        error_document = copy.deepcopy(event)
        error_document["processor"] = {"event": "error"}
        error_document["error"].setdefault("id", uuid.uuid5(uuid.NAMESPACE_URL, f"{event['trace']['id']}:{event['@timestamp']}:error").hex[:16])
        # APM's trace API rejects a trace holding an error without a grouping key (verified 9.5.2:
        # "Missing required fields (error.grouping_key)"), which leaves the waterfall loading forever.
        error_type = error_document["error"].get("type") or "Error"
        service = error_document.get("service", {}).get("name", "")
        error_document["error"].setdefault("grouping_key", hashlib.md5(f"{service}:{error_type}".encode()).hexdigest())
        error_document["error"].setdefault("grouping_name", error_type)
        error_document["error"].setdefault("exception", [{"type": error_type, "message": event.get("message", error_type), "handled": False}])
        error_document["parent"] = {"id": event.get("span", {}).get("id") or event.get("transaction", {}).get("id")}
        derived.append(error_document)
    return derived


def _run_namespace(manifest):
    """Return a data-stream-safe namespace unique to this scenario run."""
    return f"lab{manifest['run_id'].removeprefix('run-')}"


def _application_document(document, application, manifest):
    """Add canonical data-stream metadata and return the concrete stream name."""
    prepared = copy.deepcopy(document)
    namespace = _run_namespace(manifest)
    processor_event = prepared.get("processor", {}).get("event")
    if application == "apm":
        prepared["timestamp"] = {"us": int(datetime.fromisoformat(prepared["@timestamp"]).timestamp() * 1_000_000)}
        if processor_event == "log":
            service = prepared.get("service", {}).get("name", "scenario").replace("-", "_")
            stream_type, dataset = "logs", f"apm.app.{service}"
            prepared.setdefault("event", {})["dataset"] = dataset
        elif processor_event == "error":
            stream_type, dataset = "logs", "apm.error"
            prepared.setdefault("event", {}).update({"dataset": dataset, "category": "error", "type": "error", "outcome": "failure"})
        else:
            stream_type, dataset = "traces", "apm"
            if processor_event == "transaction":
                # A pack's signal embeds its dependency call as `span` (split into its own span
                # document by _derived_apm_documents). Left on the transaction, APM labels and types
                # the transaction as that span, so the waterfall shows the dependency at its root.
                prepared.pop("span", None)
    elif application == "metrics":
        stream_type = "logs" if processor_event == "log" else "metrics"
        dataset = prepared.get("event", {}).get("dataset", "system.cpu")
    else:
        return None, prepared
    prepared["data_stream"] = {"type": stream_type, "dataset": dataset, "namespace": namespace}
    return f"{stream_type}-{dataset}-{namespace}", prepared


def _span_or_transaction_id(document):
    """The id a downstream call's parent.id names: the caller's exit span, else its transaction."""
    span = document.get("span")
    if isinstance(span, dict) and span.get("name"):
        return span.setdefault("id", uuid.uuid5(uuid.NAMESPACE_URL, f"{document['trace']['id']}:{document['@timestamp']}:span").hex[:16])
    return document.get("transaction", {}).get("id")


def _pod_usage(share_of_limit):
    """A pod's usage reading: its share of the pod's limit, and of its node (a pod gets a quarter)."""
    return {"usage": {"limit": {"pct": share_of_limit}, "node": {"pct": round(share_of_limit / 4, 4)}}}


def _healthy_baseline(document, generator):
    """Give a background host or pod ordinary CPU and memory readings (a pack's own values win), so the
    inventory shows healthy peers for the outlier to stand apart from."""
    cpu = round(generator.uniform(0.12, 0.42), 2)
    memory = round(generator.uniform(0.32, 0.58), 2)
    system = document.setdefault("system", {})
    system.setdefault("cpu", {}).setdefault("total", {}).setdefault("norm", {}).setdefault("pct", cpu)
    system.setdefault("memory", {}).setdefault("actual", {}).setdefault("used", {}).setdefault("pct", memory)
    pod = _lookup_nested(document, "kubernetes.pod")
    if isinstance(pod, dict):
        pod.setdefault("cpu", _pod_usage(system["cpu"]["total"]["norm"]["pct"]))
        pod.setdefault("memory", _pod_usage(system["memory"]["actual"]["used"]["pct"]))


# How far an APM request's pace (_request_paces) spreads below and above the pack's authored durations:
# the spread of the natural log of the pace on either side of 1, as a normal distribution's. Real
# latency has a short rise and a long tail, so the tail is the wider side. With at most 2.4 of these
# below, no request runs faster than about 82% of what the pack wrote (a pack's "slower than" claim
# holds), and the slowest run about three times as long.
_PACE_SPREAD_BELOW = 0.08
_PACE_SPREAD_ABOVE = 0.45
_PACE_FLOOR = 0.82


def _request_paces(manifest, count):
    """One pace for each of a run's ``count`` APM requests: how much longer (or shorter) than authored
    its durations run.

    A pack writes one duration for its slow request ("3,100 ms, of which the call takes 2,800"). If every
    request kept it exactly, APM's Latency distribution, which buckets a group's requests from the
    fastest to twice the slowest, would draw them all in its first bucket and leave the rest of the chart
    empty. Each request instead runs at its own pace, spread like real latency: most of them close to
    what the pack wrote and a long tail of slower ones. The paces are evenly spread quantiles, handed out
    in a shuffled order, so every run has the same shape, never a lucky cluster. The draw has its own
    generator, so every other value a run draws stays as it was.
    """
    generator = random.Random(f"{manifest['seed']}:pace")
    normal = statistics.NormalDist()
    paces = []
    for position in range(count):
        spread = normal.inv_cdf((position + 0.5) / count)
        paces.append(max(_PACE_FLOOR, math.exp(spread * (_PACE_SPREAD_BELOW if spread < 0 else _PACE_SPREAD_ABOVE))))
    generator.shuffle(paces)
    return paces


# The durations a request's pace stretches, where the pack wrote them (a template default is replaced by
# _apply_realism instead): the request's own and its calls'.
_PACED_DURATIONS = ("event.duration", "transaction.duration.us", "span.duration.us")


def _paced(event, template, pace):
    """Stretch the durations ``template`` authors in ``event`` by ``pace``. A request and every call in it
    share one pace, so its waterfall keeps its shape and each call its share of the request."""
    if pace == 1:
        return event
    for path in _PACED_DURATIONS:
        authored = _lookup_nested(template, path)
        value = _lookup_nested(event, path)
        if isinstance(authored, (int, float)) and not isinstance(authored, bool) and isinstance(value, (int, float)) and not isinstance(value, bool):
            _set_path(event, path, int(round(value * pace)))
    return event


def _companions_per_signal(manifest, application, generator, companion_index, companion, template, signal_documents, callers, paces=None):
    """One copy of a companion inside each signal request's trace, a few milliseconds after it starts.

    ``"parent": "previous"`` makes it a call from the companion emitted just before it in the same
    request (otherwise from the signal request itself), so a pack can seed a whole call chain — say
    api-gateway → orders → inventory — into every failing trace, which APM draws as one waterfall.
    It runs at its request's pace (``paces``, by request), offset and durations alike.
    """
    documents = []
    cycles = _substitute(_cycles(companion, "cycle", "cycles"), manifest)
    for position, signal_document in enumerate(signal_documents):
        caller = callers[id(signal_document)] if companion.get("parent") == "previous" else signal_document
        pace = (paces or {}).get(id(signal_document), 1)
        # `offset_ms` places a companion within the request, so a pack can lay out calls one after another.
        started = datetime.fromisoformat(signal_document["@timestamp"]) + timedelta(milliseconds=int(companion.get("offset_ms", 5 * (companion_index + 1))) * pace)
        sequence = 2000 + companion_index * 1000 + position
        event = _paced(_cycled(_deep_merge(_event_template(manifest, started, signal_document["trace"]["id"], sequence), template), cycles, position), template, pace)
        if template.get("processor", {}).get("event") != "log":
            event["parent"] = {"id": _span_or_transaction_id(caller)}
        prepared = _prepare_application_event(event, application, template)
        # Preparing a bare span points it at its own template's transaction, which no document carries;
        # here it is a call the request made, so it hangs off the caller. An orphan draws APM's "the trace
        # document is incomplete" over the waterfall (verified 9.5.2).
        if prepared.get("processor", {}).get("event") == "span" and "parent" in event:
            prepared["parent"] = event["parent"]
            prepared["transaction"] = {"id": signal_document["transaction"]["id"]}
        _apply_realism(prepared, generator)
        _span_or_transaction_id(prepared)
        documents.append(prepared)
        callers[id(signal_document)] = prepared
        if application == "apm":
            documents.extend(_derived_apm_documents(prepared))
    return documents


def _seed_anchor(manifest):
    """The instant a run's timestamps count back from: when it was created. The learning service names
    the incident's moments ("noticed at 14:03") from the same instant, so they match the data to the
    second rather than drifting by however long the space and saved objects took to set up."""
    try:
        anchor = datetime.fromisoformat(str(manifest.get("created_at")))
    except ValueError:
        return datetime.now(timezone.utc)
    return anchor if anchor.tzinfo else anchor.replace(tzinfo=timezone.utc)


def generate_seeded_events(manifest):
    profile = manifest["scenario"].get("provisioning", {}).get("seeded_events", {})
    generator = random.Random(manifest["seed"])
    now = _seed_anchor(manifest)
    newest, oldest, signal_count = _signal_shape(manifest)
    noise_count = int(profile.get("noise_count", 72))
    signal = _substitute(profile.get("signal", {}), manifest)
    # `signal_cycle` (and a companion's `cycle`) is a list of overlays taken in turn, one per event, so a
    # field can vary across otherwise identical requests: several endpoints, say, rather than one.
    # `signal_cycles` (a companion's `cycles`, the background's `noise_cycles`) holds several such
    # lists, one per field, so each field spreads on its own.
    signal_cycles = _substitute(_cycles(profile, "signal_cycle", "signal_cycles"), manifest)
    noise_cycles = _substitute(_cycles(profile, "noise_cycle", "noise_cycles"), manifest)
    distractors = [_substitute(item, manifest) for item in profile.get("distractors", [])]
    excluded_services = set(_substitute(profile.get("noise_exclude_services", []), manifest))
    noise_endpoints = [endpoint for endpoint in _NOISE_ENDPOINTS if endpoint["service"] not in excluded_services] or _NOISE_ENDPOINTS
    application = manifest["scenario"].get("starting_view", {}).get("app")
    documents = []
    # Metrics are sampled continuously, so every host must have recent readings for the inventory's
    # "now" view; request noise spreads over the last hour.
    noise_newest, noise_oldest = (5, 900) if application == "metrics" else (90, 3600)
    for sequence in range(noise_count):
        timestamp = now - timedelta(seconds=generator.randint(noise_newest, noise_oldest))
        trace_id = hashlib.md5(f"{manifest['run_id']}:noise:{sequence}".encode()).hexdigest()
        event = _event_template(manifest, timestamp, trace_id, sequence)
        endpoint = generator.choice(noise_endpoints)
        event = _deep_merge(event, {"service": {"name": endpoint["service"]}, "http": {"request": {"method": endpoint["method"]}}, "url": {"path": endpoint["path"]}, "message": generator.choice(["request completed", "cache refreshed", "token accepted", "background reconciliation completed"])})
        event = _cycled(event, noise_cycles, sequence)
        if distractors and sequence % 5 == 0:
            event = _deep_merge(event, distractors[sequence % len(distractors)])
        prepared = _prepare_application_event(event, application)
        _apply_realism(prepared, generator)
        if application == "metrics":
            _healthy_baseline(prepared, generator)
        documents.append(prepared)
    documents.extend(document for offset, document in _everyday_failures(manifest) if _in_seeded_hour(offset))
    if application == "apm":
        # Before the incident, its transaction group ran normally, through the rest of the hour (the
        # background carries it further back). Its own generator leaves every other draw as it was.
        documents.extend(_group_requests(manifest, random.Random(f"{manifest['seed']}:group-hour"), "group-hour", oldest, 3600 - oldest))
    representative_trace =hashlib.md5(f"{manifest['run_id']}:representative".encode()).hexdigest()
    # By default the incident runs right up to now (newest, oldest: _signal_shape). A pack can bound it
    # instead (seconds before now, newest first) so the histogram shows normal traffic both before and
    # after the incident.
    # `signal_starts_at_oldest` puts the last one exactly at the oldest bound, so the incident's first
    # failure is a known moment (the pack's `timing.first`) that its briefing can come after. The draw
    # is still taken, so every other value stays as it was.
    # An APM incident always does: its transaction group's usual traffic runs up to that moment (_group_requests).
    starts_at_oldest = bool(profile.get("signal_starts_at_oldest")) or application == "apm"
    signal_documents = []
    # Each APM request runs at its own pace around the pack's durations (_request_paces), its calls too.
    request_paces = _request_paces(manifest, signal_count) if application == "apm" else [1] * signal_count
    paces = {}
    for sequence in range(signal_count):
        offset = generator.randint(newest, oldest)
        if starts_at_oldest and sequence == signal_count - 1:
            offset = oldest
        timestamp = now - timedelta(seconds=offset)
        # Log rows pair up as one request's two lines. An APM trace has one root, though: two transactions
        # sharing a trace.id double its spans and draw "the trace document is incomplete" (verified 9.5.2).
        trace_key = sequence if application == "apm" else sequence // 2
        trace_id = representative_trace if sequence == 0 else hashlib.md5(f"{manifest['run_id']}:signal:{trace_key}".encode()).hexdigest()
        event = _paced(_cycled(_deep_merge(_event_template(manifest, timestamp, trace_id, sequence), signal), signal_cycles, sequence), signal, request_paces[sequence])
        prepared = _prepare_application_event(event, application, signal)
        _apply_realism(prepared, generator)
        documents.append(prepared)
        signal_documents.append(prepared)
        paces[id(prepared)] = request_paces[sequence]
        if application == "apm":
            documents.extend(_derived_apm_documents(prepared))
    # Companions with "trace": "each" join every signal request rather than one representative, so any
    # failing trace a learner opens carries the evidence (see _companions_per_signal).
    callers = {id(document): document for document in signal_documents}
    for companion_index, companion in enumerate(profile.get("companions", [])):
        # A drawn value can leave a companion out (a fourth retry only on runs that draw four attempts).
        if companion.get("enabled", True) is False:
            continue
        repeats = int(companion.get("count", 1))
        template = _substitute(companion.get("event", {}), manifest)
        cycles = _substitute(_cycles(companion, "cycle", "cycles"), manifest)
        if companion.get("trace") == "each":
            documents.extend(_companions_per_signal(manifest, application, generator, companion_index, companion, template, signal_documents, callers, paces))
            continue
        # `jitter_seconds` moves each one up to that far either way, so a steady background reads as
        # traffic rather than a metronome (the histogram would otherwise draw identical bars).
        jitter = float(companion.get("jitter_seconds", 0))
        for sequence in range(repeats):
            offset = int(companion.get("offset_seconds", 120)) + sequence * int(companion.get("interval_seconds", 1))
            if jitter:
                offset = max(5, offset + generator.uniform(-jitter, jitter))
            timestamp = now - timedelta(seconds=offset)
            # Companions corroborate the representative request unless they are background of their own
            # (a repetitive warning flood), which must not all claim to be one trace.
            trace_id = representative_trace if companion.get("trace") != "own" else hashlib.md5(f"{manifest['run_id']}:companion:{companion_index}:{sequence}".encode()).hexdigest()
            event = _cycled(_deep_merge(_event_template(manifest, timestamp, trace_id, 1000 + companion_index * 100 + sequence), template), cycles, sequence)
            prepared = _prepare_application_event(event, application, template)
            _apply_realism(prepared, generator)
            documents.append(prepared)
            if application == "apm":
                documents.extend(_derived_apm_documents(prepared))
    return documents


def _background_requests(manifest):
    """The run's ordinary background requests, before and after its own seeded hour.

    A run seeds an hour of background traffic around its incident, which leaves a production system
    that only existed for that hour: a wider window shows nothing before it, and a learner who comes
    back to an investigation later sees the histogram stop where the run began. So the same background
    (the pack's endpoints, field cycles and occasional distractor lines, at its usual rate) reaches
    ``BACKGROUND_SECONDS`` further back than that hour and as far forward from the run's creation. The
    later ones are future-dated: Discover's searches end at now, so each appears when its time comes.
    None of them carries the incident's signal or companions, and the hour the coach works in is the
    pack's own, so the incident and every step's evidence stay as they were. A pack's everyday failures
    (_everyday_failures) reach just as far. Metrics packs keep their own tail (_metric_tail). An APM run's
    incident transaction group also ran normally before the incident (_group_requests): through the rest
    of the pack's hour (generate_seeded_events), and here, as far back as the background.
    """
    application = manifest["scenario"].get("starting_view", {}).get("app")
    if application == "metrics" or BACKGROUND_SECONDS <= 0:
        return []
    profile = manifest["scenario"].get("provisioning", {}).get("seeded_events", {})
    noise_count = int(profile.get("noise_count", 72))
    if noise_count <= 0:
        return []
    anchor = _seed_anchor(manifest)
    # The pack's own background spreads from an hour before the anchor to 90 s before it.
    newest, oldest = 90, 3600
    interval = (oldest - newest) / noise_count
    noise_cycles = _substitute(_cycles(profile, "noise_cycle", "noise_cycles"), manifest)
    distractors = [_substitute(item, manifest) for item in profile.get("distractors", [])]
    excluded_services = set(_substitute(profile.get("noise_exclude_services", []), manifest))
    noise_endpoints = [endpoint for endpoint in _NOISE_ENDPOINTS if endpoint["service"] not in excluded_services] or _NOISE_ENDPOINTS
    # ``noise_lead`` ({service, method, path, share}) sends that share of the background to one endpoint,
    # so it stays the most common value of its fields however far the window reaches. A step that starts
    # from the most common value (the server-errors pack) then points at the same value hours later.
    lead = _substitute(profile["noise_lead"], manifest) if profile.get("noise_lead") else None
    generator = random.Random(f"{manifest['seed']}:background")
    # Seconds before the anchor: the hours before the pack's hour, then on from its newest request.
    before = [oldest + interval * (step + 0.5) for step in range(int(BACKGROUND_SECONDS / interval))]
    after = [newest - interval * (step + 0.5) for step in range(int((BACKGROUND_SECONDS + newest) / interval))]
    requests = _background_events(manifest, before + after, interval, generator, "background",
                                  noise_endpoints, noise_cycles, distractors, lead)
    requests.extend(document for offset, document in _everyday_failures(manifest) if not _in_seeded_hour(offset))
    if application == "apm":
        # The incident's transaction group ran normally before the pack's hour too (see generate_seeded_events).
        requests.extend(_group_requests(manifest, random.Random(f"{manifest['seed']}:group"), "group", 3600, BACKGROUND_SECONDS))
    return requests


def _background_events(manifest, offsets, interval, generator, salt, noise_endpoints, noise_cycles, distractors, lead):
    """One background request per offset (seconds before the run was created), each moved up to a third
    of ``interval`` either way: the pack's endpoints, field cycles and occasional distractor lines."""
    application = manifest["scenario"].get("starting_view", {}).get("app")
    anchor = _seed_anchor(manifest)
    requests = []
    for sequence, offset in enumerate(offsets):
        timestamp = anchor - timedelta(seconds=offset + generator.uniform(-interval / 3, interval / 3))
        trace_id = hashlib.md5(f"{manifest['run_id']}:{salt}:{sequence}".encode()).hexdigest()
        event = _event_template(manifest, timestamp, trace_id, sequence)
        endpoint = lead if lead and generator.random() < float(lead.get("share", 0)) else generator.choice(noise_endpoints)
        event = _deep_merge(event, {"service": {"name": endpoint["service"]}, "http": {"request": {"method": endpoint["method"]}}, "url": {"path": endpoint["path"]}, "message": generator.choice(["request completed", "cache refreshed", "token accepted", "background reconciliation completed"])})
        event = _cycled(event, noise_cycles, sequence)
        if distractors and sequence % 5 == 0:
            event = _deep_merge(event, distractors[sequence % len(distractors)])
        prepared = _prepare_application_event(event, application)
        _apply_realism(prepared, generator)
        requests.append(prepared)
    return requests


def _day_before_requests(manifest):
    """An APM run's traffic at the same time the day before, healthy, for APM's comparison.

    APM's charts compare the window with the same window a day earlier (Comparison: Day before, on by
    default, verified 9.5.2), and a run's data only reaches BACKGROUND_SECONDS back, so the comparison
    drew nothing. These are the pack's background requests and its incident's own transaction group
    (service, transaction, route, at the incident's rate) one day earlier, from DAY_BEFORE_LEAD_SECONDS
    before the run's creation to BACKGROUND_SECONDS after it: every request succeeds in an ordinary
    time, so yesterday reads as the healthy baseline the incident departs from. They go to the APM data
    streams only, never the run's own index, so no evidence count or Discover view changes.
    """
    application = manifest["scenario"].get("starting_view", {}).get("app")
    if application != "apm" or DAY_BEFORE_LEAD_SECONDS <= 0:
        return []
    profile = manifest["scenario"].get("provisioning", {}).get("seeded_events", {})
    span = DAY_BEFORE_LEAD_SECONDS + max(BACKGROUND_SECONDS, 0)
    # Seconds before the run's creation, the latest first: from a day less BACKGROUND_SECONDS back to a
    # day and DAY_BEFORE_LEAD_SECONDS back.
    latest = DAY_SECONDS - max(BACKGROUND_SECONDS, 0)
    generator = random.Random(f"{manifest['seed']}:day-before")
    requests = []

    noise_count = int(profile.get("noise_count", 72))
    if noise_count > 0:
        interval = 3510 / noise_count
        noise_cycles = _substitute(_cycles(profile, "noise_cycle", "noise_cycles"), manifest)
        excluded_services = set(_substitute(profile.get("noise_exclude_services", []), manifest))
        noise_endpoints = [endpoint for endpoint in _NOISE_ENDPOINTS if endpoint["service"] not in excluded_services] or _NOISE_ENDPOINTS
        offsets = [latest + interval * (step + 0.5) for step in range(int(span / interval))]
        requests.extend(_background_events(manifest, offsets, interval, generator, "day-before", noise_endpoints, noise_cycles, [], None))

    # The incident's transaction group as it ran the day before.
    requests.extend(_group_requests(manifest, generator, "day-before-group", latest, span))
    return requests


def _group_requests(manifest, generator, salt, latest, span):
    """The incident's transaction group running normally: its service, transaction, method and route, at
    the incident's rate (its requests over its window), each request a success in an ordinary time. From
    ``latest`` seconds before the run's creation back ``span`` seconds more. The message is the ordinary
    "request completed", so no count of the incident's own requests changes."""
    profile = manifest["scenario"].get("provisioning", {}).get("seeded_events", {})
    application = manifest["scenario"].get("starting_view", {}).get("app")
    signal = _substitute(profile.get("signal", {}), manifest)
    service, name = _lookup_nested(signal, "service.name"), _lookup_nested(signal, "transaction.name")
    if not service or not name or span <= 0:
        return []
    # A transaction is named for its method and route ("POST /checkout"); the signal may give only that name.
    named = re.match(r"^([A-Z]+) (/\S*)$", name)
    method = _lookup_nested(signal, "http.request.method") or (named.group(1) if named else None)
    path = _lookup_nested(signal, "url.path") or (named.group(2) if named else None)
    group = {"service": {"name": service}, "transaction": {"name": name}}
    if path:
        group["url"] = {"path": path}
    if method:
        group["http"] = {"request": {"method": method}}
    newest, oldest, count = _signal_shape(manifest)
    interval = max(1.0, (oldest - newest) / max(1, count))
    anchor = _seed_anchor(manifest)
    requests = []
    for sequence in range(int(span / interval)):
        offset = latest + interval * (sequence + 0.5) + generator.uniform(-interval / 3, interval / 3)
        trace_id = hashlib.md5(f"{manifest['run_id']}:{salt}:{sequence}".encode()).hexdigest()
        event = _deep_merge(_event_template(manifest, anchor - timedelta(seconds=offset), trace_id, sequence), group)
        prepared = _prepare_application_event(event, application)
        _apply_realism(prepared, generator)
        requests.append(prepared)
    return requests


def seed_background(manifest, stop):
    """Index the run's background requests (_background_requests) without holding up the run.

    It runs on its own thread once the incident's records are in: readiness only counts those, so a
    learner's Start never waits for this, and nothing it adds lies in the hour the coach works in. It
    doesn't wait for Elasticsearch's refresh either; the records are searchable within a second, long
    before anyone opens a window wide enough to hold them. Cleanup waits for it before deleting the
    run's data, so a run reclaimed meanwhile isn't recreated. A failure only leaves less history.
    """
    run_id = manifest["run_id"]
    if stop.is_set():
        return
    try:
        documents = _background_requests(manifest)
        # The day before (APM's comparison) goes to the application's streams only.
        yesterday = _day_before_requests(manifest)
        if not documents and not yesterday:
            return
        index = f"lab-{run_id}"
        application = manifest["scenario"].get("starting_view", {}).get("app")
        lines, data_streams = [], set()
        for document in documents:
            lines.append(json.dumps({"index": {"_index": index}}))
            lines.append(json.dumps(document, separators=(",", ":")))
        for document in documents + yesterday:
            application_index, application_document = _application_document(document, application, manifest)
            if application_index:
                data_streams.add(application_index)
                lines.append(json.dumps({"create": {"_index": application_index}}))
                lines.append(json.dumps(application_document, separators=(",", ":")))
        # Recorded first, so cleanup also removes a stream this request creates.
        run = get_run(run_id)
        if data_streams and run:
            update_run(run_id, data_streams=sorted(set(run.get("data_streams", [])) | data_streams))
        if stop.is_set():
            return
        request = Request(f"{ELASTICSEARCH_URL}/_bulk", data=("\n".join(lines) + "\n").encode(), method="POST", headers={"Content-Type": "application/x-ndjson"})
        with urlopen(request, timeout=60) as response:
            result = json.loads(response.read())
        failed = sum(1 for item in result.get("items", []) if any(operation.get("error") for operation in item.values()))
        emit("background requests seeded", "WARN" if failed else "INFO", run_id, action="background_seeded", documents=len(documents), day_before=len(yesterday), failed=failed)
    except (OSError, URLError, ValueError) as error:
        emit("background requests not seeded", "WARN", run_id, action="background_seeded", error={"type": type(error).__name__, "message": str(error)})


def _metric_tail(manifest, documents, application, now):
    """Readings that keep every host and pod reporting for the life of the run.

    The Infrastructure inventory reads only about the last minute (verified 9.5.2: a host whose newest
    metric is older than that comes back null, which it draws as 0%), and seeded documents stop when the
    run is provisioned. So without these, every entity falls to 0% a minute later, the outlier included.
    Each entity repeats its latest reading from just before now to well beyond any session; queries end
    at now, so a reading stays out of view until its time comes. They go to the metrics stream only,
    never the run's own index, so they change no evidence count. A reading a pack leaves out (a CPU pack's
    memory) gets a healthy baseline, so a view of that metric doesn't read 0% either.
    """
    if application != "metrics":
        return []
    latest = {}
    for document in documents:
        if document.get("processor", {}).get("event") != "metric":
            continue
        entity = _lookup_nested(document, "kubernetes.pod.name") or _lookup_nested(document, "host.name")
        if entity and (entity not in latest or document["@timestamp"] > latest[entity]["@timestamp"]):
            latest[entity] = document
    generator = random.Random(manifest["seed"])
    tail = []
    for offset in range(-60, METRIC_TAIL_SECONDS, METRIC_TAIL_INTERVAL_SECONDS):
        timestamp = (now + timedelta(seconds=offset)).isoformat()
        for document in latest.values():
            reading = copy.deepcopy(document)
            reading["@timestamp"] = timestamp
            _healthy_baseline(reading, generator)
            tail.append(reading)
    return tail


def bulk_seed(manifest):
    documents = generate_seeded_events(manifest)
    index = f"lab-{manifest['run_id']}"
    application = manifest["scenario"].get("starting_view", {}).get("app")
    lines = []
    data_streams = set()
    for document in documents:
        lines.append(json.dumps({"index": {"_index": index}}))
        lines.append(json.dumps(document, separators=(",", ":")))
        application_index, application_document = _application_document(document, application, manifest)
        if application_index:
            data_streams.add(application_index)
            lines.append(json.dumps({"create": {"_index": application_index}}))
            lines.append(json.dumps(application_document, separators=(",", ":")))
    for reading in _metric_tail(manifest, documents, application, datetime.now(timezone.utc)):
        application_index, application_document = _application_document(reading, application, manifest)
        lines.append(json.dumps({"create": {"_index": application_index}}))
        lines.append(json.dumps(application_document, separators=(",", ":")))
    # Record these before indexing so lifecycle cleanup can also remove streams
    # created by a partially successful bulk request.
    update_run(manifest["run_id"], data_streams=sorted(data_streams))
    request = Request(f"{ELASTICSEARCH_URL}/_bulk?refresh=wait_for", data=("\n".join(lines) + "\n").encode(), method="POST", headers={"Content-Type": "application/x-ndjson"})
    with urlopen(request, timeout=30) as response:
        result = json.loads(response.read())
    if result.get("errors"):
        failures = [item for item in result.get("items", []) if any(operation.get("error") for operation in item.values())]
        raise RuntimeError(f"seeded event indexing failed: {failures[:2]}")
    return {"documents": len(documents), "data_streams": sorted(data_streams)}


def activate_fault(manifest):
    live = manifest["scenario"]["provisioning"].get("live_traffic", {})
    fault = live["fault"]
    service_url = SERVICE_URLS.get(fault["service"])
    if not service_url:
        raise RuntimeError(f"no URL configured for {fault['service']}")
    payload = {"scenario_id": manifest["run_id"], "scenario_name": manifest["template_id"], "fault": fault["type"], "delay_ms": fault["delay_ms"], "probability": fault["probability"], "paths": fault["paths"]}
    status, response = http_json(f"{service_url}/_control/fault", "POST", payload)
    if status != 200:
        raise RuntimeError(f"fault activation failed ({status}): {response}")


def clear_active_fault(run):
    if not run or "live-traffic" not in run["manifest"]["scenario"]["provisioning"].get("strategies", []):
        return
    fault = run["manifest"]["scenario"]["provisioning"].get("live_traffic", {}).get("fault", {})
    service_url = SERVICE_URLS.get(fault.get("service"))
    if service_url:
        try:
            http_json(f"{service_url}/_control/fault?scenario_id={quote(run['manifest']['run_id'])}", "DELETE", timeout=5)
        except (OSError, URLError):
            pass


def send_target_request(manifest):
    traffic = manifest["scenario"]["provisioning"]["live_traffic"]["traffic"]
    request = Request(SERVICE_URLS[traffic["entrypoint"]] + traffic["path"], headers={"X-Trace-Id": uuid.uuid4().hex, "X-Scenario-Id": manifest["run_id"], "X-Scenario-Name": manifest["template_id"]})
    try:
        with urlopen(request, timeout=20) as response:
            response.read()
    except HTTPError as error:
        error.read()
    except (OSError, URLError) as error:
        emit("target request failed", "ERROR", manifest["run_id"], action="traffic_error", error={"type": type(error).__name__})


def traffic_loop(manifest, stop):
    rate = float(manifest["scenario"]["provisioning"]["live_traffic"]["traffic"]["requests_per_second"])
    with ThreadPoolExecutor(max_workers=max(8, int(rate * 6)), thread_name_prefix="scenario-traffic") as pool:
        while not stop.wait(1 / rate):
            pool.submit(send_target_request, manifest)


def create_alert_rule(manifest, resource):
    # A rule's id must be unique across every Space (Kibana keeps rules as "multiple-isolated" saved
    # objects, verified 9.5.2), so a pack names its rule per run (`${run_id}`): an earlier run's Space
    # can still hold one under the same name for COMPLETED_RETENTION_SECONDS.
    rule_id = _substitute(resource.get("id", f"lab-{manifest['run_id'][-12:]}"), manifest)
    # A run can hold routine rules beside its incident's, each matching its own events (`query`). One
    # with `exclude_previous_hits` counts only matches newer than its last check, so it fires once on
    # its events and recovers at the next check (verified 9.5.2: Recovered 5 s after Active, and it
    # stays so). Kibana's own rule form checks that option by default.
    query = json.dumps({"query": _substitute(resource.get("query", {"term": {"event.outcome.keyword": "failure"}}), manifest)})
    payload = {
        "name": resource.get("name", "Active customer-impact signal"), "consumer": "stackAlerts", "rule_type_id": ".es-query", "enabled": True,
        "schedule": {"interval": resource.get("interval", "5s")}, "actions": [],
        "params": {"searchType": "esQuery", "esQuery": query, "index": [f"lab-{manifest['run_id']}"] , "timeField": "@timestamp", "timeWindowSize": 15, "timeWindowUnit": "m", "size": 100, "thresholdComparator": ">", "threshold": [0], "aggType": "count", "groupBy": "all", "excludeHitsFromPreviousRun": bool(resource.get("exclude_previous_hits", False))},
    }
    path = f"/s/{manifest['space_id']}/api/alerting/rule/{quote(rule_id)}"
    status, response = kibana_json(path, "POST", payload, timeout=30)
    # A conflict is fine only when this run's Space already holds the rule (provisioning ran again). One
    # held by another Space would leave this run without its rule, and readiness waiting for nothing.
    if status == 409 and kibana_json(path, timeout=10)[0] == 200:
        status = 200
    if status not in {200, 201}:
        raise RuntimeError(f"alert rule creation failed ({status}): {response}")
    return {"kind": "alert_rule", "id": rule_id}


def provision_managed_resources(manifest):
    created = []
    for resource in manifest["scenario"].get("provisioning", {}).get("managed_resources", []):
        if resource["kind"] == "alert_rule":
            created.append(create_alert_rule(manifest, resource))
    return created


def evaluate_es_validator(manifest, validator):
    query = {"size": 0, "query": _substitute(validator.get("query", {"match_all": {}}), manifest)}
    if validator["kind"] == "es_cardinality":
        query["aggs"] = {"value": {"cardinality": {"field": validator["field"], "precision_threshold": 100}}}
    index = validator.get("index") or f"lab-{manifest['run_id']}"
    status, result = http_json(f"{ELASTICSEARCH_URL}/{index}/_search?allow_no_indices=true", "POST", query)
    if status >= 400:
        return False, 0
    if validator["kind"] == "es_cardinality":
        value = int(result.get("aggregations", {}).get("value", {}).get("value", 0))
    else:
        total = result.get("hits", {}).get("total", 0)
        value = int(total.get("value", 0) if isinstance(total, dict) else total)
    return value >= int(validator.get("minimum", 1)), value


def readiness(manifest, stop):
    validators = manifest["scenario"]["provisioning"].get("readiness_validators", [])
    if not validators:
        return True, {"completed": 1, "required": 1, "validators": {}}
    timeout = max(int(item.get("timeout_seconds", 90)) for item in validators)
    deadline = time.monotonic() + timeout
    latest = {}
    while not stop.wait(1):
        all_ready = True
        for validator in validators:
            if validator["kind"] in {"es_count", "es_cardinality"}:
                ready, value = evaluate_es_validator(manifest, validator)
            elif validator["kind"] in {"kibana_api", "kibana_rule_ready"}:
                status, body = kibana_json(_substitute(validator["path"], manifest), timeout=10)
                ready = status < 400
                if validator["kind"] == "kibana_rule_ready":
                    execution = body.get("execution_status", {}) if isinstance(body, dict) else {}
                    last_run = body.get("last_run", {}) if isinstance(body, dict) else {}
                    alert_counts = last_run.get("alerts_count", {})
                    visible_alerts = int(alert_counts.get("active", 0)) + int(alert_counts.get("new", 0))
                    ready = (
                        ready
                        and execution.get("status") in {"ok", "active"}
                        and bool(execution.get("last_execution_date"))
                        and last_run.get("outcome") == "succeeded"
                        and visible_alerts > 0
                    )
                value = body.get("execution_status", {}).get("status", status) if isinstance(body, dict) else status
            else:
                raise RuntimeError(f"unknown readiness validator: {validator['kind']}")
            latest[validator["id"]] = {"ready": ready, "value": value, "minimum": validator.get("minimum")}
            all_ready = all_ready and ready
        evidence = {"completed": sum(1 for value in latest.values() if value["ready"]), "required": len(validators), "validators": latest}
        update_run(manifest["run_id"], evidence=evidence)
        if all_ready:
            return True, evidence
        if time.monotonic() >= deadline:
            return False, evidence
    return False, {"completed": 0, "required": len(validators), "validators": latest}


def cleanup_run(run, delete_data=True):
    if not run:
        return
    manifest = run["manifest"]
    clear_active_fault(run)
    traffic_thread = run.get("traffic_thread")
    if traffic_thread and traffic_thread.is_alive() and traffic_thread is not threading.current_thread():
        traffic_thread.join(timeout=30)
    # Background requests still being indexed would recreate the run's index after it is deleted.
    background_thread = run.get("background_thread")
    if background_thread and background_thread.is_alive() and background_thread is not threading.current_thread():
        background_thread.join(timeout=30)
    if manifest["scenario"].get("cleanup", {}).get("delete_space", True):
        delete_space(manifest["space_id"])
    if delete_data and manifest["scenario"].get("cleanup", {}).get("delete_run_data", True):
        regular_indices = [f"lab-{manifest['run_id']}", f"traces-apm.lab-{manifest['run_id']}"]
        data_streams = set(run.get("data_streams", [])) | {
            f"logs-apm.lab-{manifest['run_id']}",
            f"metrics-system.lab-{manifest['run_id']}",
        }
        for index in regular_indices:
            try:
                http_json(f"{ELASTICSEARCH_URL}/{quote(index)}?ignore_unavailable=true&allow_no_indices=true", "DELETE", timeout=15)
            except (OSError, URLError):
                pass
        live_alias = f"lab-{manifest['run_id']}"
        try:
            http_json(
                f"{ELASTICSEARCH_URL}/microservices-*/_alias/{quote(live_alias)}",
                "DELETE",
                timeout=15,
            )
        except (OSError, URLError):
            pass
        for data_stream in data_streams:
            try:
                http_json(f"{ELASTICSEARCH_URL}/_data_stream/{quote(data_stream)}", "DELETE", timeout=15)
                # If a future template resolves this name to an index instead,
                # retain a safe, exact-name fallback.
                http_json(f"{ELASTICSEARCH_URL}/{quote(data_stream)}?ignore_unavailable=true&allow_no_indices=true", "DELETE", timeout=15)
            except (OSError, URLError):
                pass
        if "live-traffic" in manifest["scenario"].get("provisioning", {}).get("strategies", []):
            # Requests have drained, but Logstash can still be flushing their
            # final file-backed events. Allow one ingest interval, then sweep
            # twice so cleanup cannot race a late bulk flush.
            threading.Event().wait(2)
            for attempt in range(2):
                if attempt:
                    threading.Event().wait(1)
                try:
                    http_json(
                        f"{ELASTICSEARCH_URL}/microservices-*/_delete_by_query?allow_no_indices=true&conflicts=proceed&refresh=true",
                        "POST",
                        {"query": {"term": {"scenario.id.keyword": manifest["run_id"]}}},
                        timeout=30,
                    )
                except (OSError, URLError):
                    pass


class RunAborted(Exception):
    """The run was stopped (stop_run) while it was still being prepared."""


def lifecycle(manifest, stop):
    """Prepare a run, step by step, until it is READY.

    stop_run can stop a run at any moment, cleaning up whatever exists at that instant. Each step
    therefore checks for that first, and a run stopped mid-preparation is cleaned up once more when its
    step in flight returns: that step may have created its Space, seeded index, fault or rule after the
    first cleanup ran. A state is only ever advanced while the run is unstopped (under the state lock,
    which stop_run's ABORTED respects), so a stopped run never reports WARMING, READY or FAILED.
    """
    run_id = manifest["run_id"]
    run = get_run(run_id)

    def advance(state=None, **updates):
        with state_lock:
            if stop.is_set():
                raise RunAborted()
            run.update(updates, **({"state": state} if state else {}))

    try:
        advance("ACTIVATING")
        emit("scenario activating", run_id=run_id, action="activating", state="ACTIVATING", seed=manifest["seed"])
        strategies = manifest["scenario"]["provisioning"].get("strategies", [])
        create_space(manifest)
        if "live-traffic" in strategies:
            advance()
            create_live_data_alias(manifest)
        if "saved-objects" in strategies:
            advance()
            import_saved_objects(manifest)
        if "seeded-events" in strategies:
            advance()
            indexed = bulk_seed(manifest)
            update_run(run_id, indexed_documents=indexed["documents"], data_streams=indexed["data_streams"])
            # The hours of ordinary traffic around the incident go in alongside, off the path to READY.
            background_thread = threading.Thread(target=seed_background, args=(manifest, stop), daemon=True, name=f"background-{run_id}")
            advance(background_thread=background_thread)
            background_thread.start()
        if "live-traffic" in strategies:
            advance()
            activate_fault(manifest)
            traffic_thread = threading.Thread(target=traffic_loop, args=(manifest, stop), daemon=True)
            advance(traffic_thread=traffic_thread)
            traffic_thread.start()
        if "managed-resource" in strategies:
            advance()
            update_run(run_id, managed_resources=provision_managed_resources(manifest))
        advance("WARMING")
        ready, evidence = readiness(manifest, stop)
        if not ready:
            advance()
            raise TimeoutError(f"scenario readiness timed out: {evidence}")
        advance("READY", ready_at=now_iso(), evidence=evidence)
        emit("scenario ready", run_id=run_id, action="ready", state="READY", evidence=evidence)
    except Exception as error:
        if stop.is_set():
            # Stopped while preparing (RunAborted, or a step that failed because its Space was already
            # gone): stop_run reports ABORTED; this only removes what the step in flight left behind.
            cleanup_run(run)
            return
        if update_run(run_id, state="FAILED", error=str(error)):
            emit("scenario failed", "ERROR", run_id, action="failed", state="FAILED", error={"type": type(error).__name__, "message": str(error)})
        stop.set()
        cleanup_run(run, delete_data=True)
        forget_after_retention(run_id)


def create_run(seed=None, scenario_name=None, scenario_key=SCENARIO_KEY_UNSET):
    global current_run_id
    if scenario_key is SCENARIO_KEY_UNSET:
        selected_seed, scenario_key = normalize_seed(seed)
    else:
        selected_seed, scenario_key = scenario_key_seed(scenario_key)
    template = load_template(scenario_name or SCENARIO_NAME)
    entry = catalog_entry(template["id"])
    if entry:
        availability = scenario_availability(entry)
        if not availability["available"]:
            raise ValueError(availability["reason"])
    manifest = materialize(template, selected_seed, scenario_key=scenario_key)
    stop = threading.Event()
    run = {"manifest": manifest, "state": "CREATED", "evidence": {"completed": 0, "required": max(1, len(manifest["scenario"]["provisioning"].get("readiness_validators", [])))}, "stop": stop}
    with state_lock:
        runs[manifest["run_id"]] = run
        current_run_id = manifest["run_id"]
        MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
        with (MANIFEST_DIR / f"{manifest['run_id']}.json").open("w", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2, sort_keys=True)
        snapshot = public_state(run, include_manifest=True)
    threading.Thread(target=lifecycle, args=(manifest, stop), daemon=True).start()
    return snapshot


def reclaim_after_retention(run):
    """Reclaim a completed run once its retention window passes, unless stop_run already has."""
    if not run.setdefault("reclaimed", threading.Event()).wait(COMPLETED_RETENTION_SECONDS):
        cleanup_run(run)
        forget_run(run["manifest"]["run_id"])


def forget_run(run_id):
    """Drop an ended run, and its manifest file, from this controller once nothing needs them.

    Its Space and data are already gone by then; a learner's tab still pointing at it is told the run
    is no longer available (the learning service sees 404) and offered the launcher.
    """
    with state_lock:
        run = runs.get(run_id)
        if not run or run["state"] not in ENDED_STATES:
            return False
        del runs[run_id]
    (MANIFEST_DIR / f"{run_id}.json").unlink(missing_ok=True)
    return True


def forget_after_retention(run_id):
    timer = threading.Timer(COMPLETED_RETENTION_SECONDS, forget_run, args=(run_id,))
    timer.daemon = True
    timer.start()


def stop_run(run_id):
    run = get_run(run_id)
    if not run:
        return False
    run["stop"].set()
    cleanup_run(run)
    run.setdefault("reclaimed", threading.Event()).set()
    if run["state"] == "COMPLETED":
        # The learner closed a finished investigation: it is reclaimed now rather than when its retention
        # window ends, and stays COMPLETED, since it was finished rather than stopped.
        update_run(run_id, reclaim_at=now_iso())
        emit("scenario closed", run_id=run_id, action="closed", state="COMPLETED")
    else:
        update_run(run_id, state="ABORTED", completed_at=now_iso())
        emit("scenario aborted", run_id=run_id, action="aborted", state="ABORTED")
    forget_after_retention(run_id)
    return True


def transition_run(run_id, requested_state):
    allowed = {"READY": {"INVESTIGATING", "COMPLETED"}, "INVESTIGATING": {"COMPLETED"}}
    with state_lock:
        run = runs.get(run_id)
        if not run:
            raise KeyError("run not found")
        previous = run["state"]
        if requested_state == previous:
            return public_state(run)
        if requested_state not in allowed.get(previous, set()):
            raise ValueError(f"cannot transition run from {previous} to {requested_state}")
        run["state"] = requested_state
        if requested_state == "COMPLETED":
            run["stop"].set()
            clear_active_fault(run)
            run["completed_at"] = now_iso()
            # Until then the learner can keep exploring the finished investigation; the coach says when.
            run["reclaim_at"] = (datetime.now(timezone.utc) + timedelta(seconds=COMPLETED_RETENTION_SECONDS)).isoformat()
        emit(f"scenario {requested_state.lower()}", run_id=run_id, action=requested_state.lower(), state=requested_state)
        snapshot = public_state(run)
    # Reclaim this run's per-run artifacts (lab-{run_id} index, filtered alias,
    # APM data streams, Kibana space) once the completed run's retention window
    # passes. Done off-thread so the learner's completion response returns
    # immediately; the shared ambient stream and global data view are left intact
    # to keep the next run fast.
    if requested_state == "COMPLETED":
        threading.Thread(target=reclaim_after_retention, args=(run,), daemon=True).start()
    return snapshot


class Handler(BaseHTTPRequestHandler):
    server_version = "scenario-controller/2"

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            with state_lock:
                self.respond(200, {"status": "ok", "runs": len(runs), "run": public_state(runs.get(current_run_id))})
            return
        if parsed.path == "/api/catalog":
            self.respond(200, catalog_public())
            return
        if parsed.path == "/api/capabilities":
            self.respond(200, {"kibana_version": "9.5.2", "capabilities": probe_capabilities()})
            return
        if parsed.path == "/ready":
            run = get_run(current_run_id)
            ready = bool(run and run["state"] == "READY")
            self.respond(200 if ready else 503, {"ready": ready, "run": public_state(run)})
            return
        parts = parsed.path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            run = get_run(parts[2])
            if not run:
                self.respond(404, {"error": "run not found"})
            else:
                include = parse_qs(parsed.query).get("include_manifest") == ["true"]
                self.respond(200, public_state(run, include_manifest=include))
            return
        self.respond(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            payload = self.read_json()
        except (ValueError, json.JSONDecodeError) as error:
            self.respond(400, {"error": str(error)})
            return
        parts = parsed.path.strip("/").split("/")
        try:
            if parsed.path == "/api/orphans/reclaim":
                try:
                    reclaimed = reclaim_orphaned_runs()
                except (RuntimeError, OSError, URLError) as error:
                    self.respond(502, {"error": str(error)})
                    return
                self.respond(200, {"reclaimed": reclaimed})
                return
            if parsed.path == "/api/runs":
                run = create_run(scenario_name=payload.get("scenario"), scenario_key=payload["scenario_key"]) if "scenario_key" in payload else create_run(payload.get("seed"), payload.get("scenario"))
                self.respond(202, run)
                return
            if parsed.path == "/api/keys":
                after = payload.get("after") or []
                if not isinstance(payload.get("scenario"), str) or not isinstance(after, list):
                    self.respond(400, {"error": "expected a scenario and a list of earlier keys"})
                    return
                key, fresh = fresh_scenario_key(payload["scenario"], after[:5])
                self.respond(200, {"key": key, "fresh": fresh})
                return
            if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "reset":
                existing = get_run(parts[2])
                if not existing:
                    self.respond(404, {"error": "run not found"})
                    return
                scenario = existing["manifest"]["template_id"]
                # Check the replay request before stopping anything: a rejected key or seed must leave the
                # existing (possibly completed) run, its Space and its evidence untouched.
                if "scenario_key" in payload:
                    scenario_key_seed(payload["scenario_key"])
                else:
                    seed = payload.get("seed", existing["manifest"]["seed"])
                    normalize_seed(seed)
                stop_run(parts[2])
                if "scenario_key" in payload:
                    run = create_run(scenario_name=scenario, scenario_key=payload["scenario_key"])
                else:
                    run = create_run(seed, scenario)
                self.respond(202, run)
                return
            if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "state":
                result = transition_run(parts[2], str(payload.get("state", "")).upper())
                self.respond(200, result)
                return
        except KeyError as error:
            self.respond(404, {"error": str(error)})
            return
        except (ValueError, RuntimeError, OSError, URLError) as error:
            self.respond(400, {"error": str(error)})
            return
        self.respond(404, {"error": "not found"})

    def do_DELETE(self):
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            stopped = stop_run(parts[2])
            self.respond(200 if stopped else 404, {"aborted": stopped})
            return
        self.respond(404, {"error": "not found"})

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length > 64 * 1024:
            raise ValueError("request body is too large")
        return json.loads(self.rfile.read(length) or b"{}")

    def respond(self, status, payload):
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


def ensure_lifecycle_management():
    """Idempotently install disk-safety guardrails on Elasticsearch at startup.

    Re-applied on every boot so a fresh ephemeral VM is protected from the first
    scenario onward: absolute disk watermarks (so ES only blocks when the shared
    disk is genuinely almost full, not at 95% of a disk it barely uses), an ILM
    policy that expires lab data at LAB_RETENTION, a template that attaches
    the policy and drops replicas to 0 (single node -> replicas are unassignable),
    and a shorter retention (KIBANA_EVENT_LOG_RETENTION) for Kibana's event log.
    """
    steps = (
        (
            "disk watermarks",
            f"{ELASTICSEARCH_URL}/_cluster/settings",
            "PUT",
            {
                "persistent": {
                    "cluster.routing.allocation.disk.watermark.low": "20gb",
                    "cluster.routing.allocation.disk.watermark.high": "10gb",
                    "cluster.routing.allocation.disk.watermark.flood_stage": "5gb",
                    "indices.lifecycle.poll_interval": "5m",
                }
            },
        ),
        (
            "read-only unblock",
            f"{ELASTICSEARCH_URL}/_all/_settings",
            "PUT",
            {"index.blocks.read_only_allow_delete": None},
        ),
        (
            "ilm policy",
            f"{ELASTICSEARCH_URL}/_ilm/policy/{LAB_ILM_POLICY}",
            "PUT",
            {"policy": {"phases": {"delete": {"min_age": LAB_RETENTION, "actions": {"delete": {}}}}}},
        ),
        (
            "index template",
            f"{ELASTICSEARCH_URL}/_index_template/{LAB_INDEX_TEMPLATE}",
            "PUT",
            {
                "index_patterns": LAB_INDEX_PATTERNS,
                "priority": 200,
                "template": {
                    "settings": {
                        "number_of_replicas": 0,
                        "index.lifecycle.name": LAB_ILM_POLICY,
                    }
                },
            },
        ),
        (
            "kibana event log retention",
            f"{ELASTICSEARCH_URL}/_data_stream/{KIBANA_EVENT_LOG}/_lifecycle",
            "PUT",
            {"data_retention": KIBANA_EVENT_LOG_RETENTION},
        ),
    )
    for label, url, method, payload in steps:
        try:
            status, detail = http_json(url, method, payload, timeout=15)
            if status >= 400:
                emit(f"lifecycle bootstrap: {label} rejected", "WARN", action="lifecycle", status=status, detail=detail)
            else:
                emit(f"lifecycle bootstrap: {label} applied", action="lifecycle", status=status)
        except (OSError, URLError) as error:
            emit(f"lifecycle bootstrap: {label} unreachable", "WARN", action="lifecycle", error=str(error))


ORPHAN_SPACE = re.compile(r"lab-([0-9a-f]{12})")
# Every Elasticsearch name a run owns: its index or filtered alias and its APM trace index
# (lab-run-<id>, traces-apm.lab-run-<id>, logs-apm.lab-run-<id>) and the data streams it seeds
# (<type>-<dataset>-lab<id>, see _run_namespace).
RUN_DATA_NAME = re.compile(r"(?:[a-z0-9_.-]+[.])?lab-run-([0-9a-f]{12})|[a-z]+-[a-z0-9_.]+-lab([0-9a-f]{12})")
RUN_FAULT = re.compile(r"run-[0-9a-f]{12}")
RECLAIM_WORKERS = 4
reclaim_lock = threading.Lock()
last_reclaim = {"finished": float("-inf"), "runs": []}


def runs_with_spaces():
    status, spaces = kibana_json("/api/spaces/space", timeout=30)
    if status >= 400 or not isinstance(spaces, list):
        raise RuntimeError(f"Kibana did not list its Spaces (HTTP {status})")
    return {f"run-{match.group(1)}" for space in spaces if (match := ORPHAN_SPACE.fullmatch(str(space.get("id", ""))))}


def runs_with_data():
    """Run id -> the data streams it still has, for every run with an index, alias or data stream left."""
    status, resolved = http_json(f"{ELASTICSEARCH_URL}/_resolve/index/lab-run-*,*.lab-run-*,*-lab*?expand_wildcards=open,closed", timeout=30)
    if status >= 400 or not isinstance(resolved, dict):
        raise RuntimeError(f"Elasticsearch did not list run data (HTTP {status})")
    owners = {}
    for kind in ("indices", "aliases", "data_streams"):
        for item in resolved.get(kind, []):
            match = RUN_DATA_NAME.fullmatch(str(item.get("name", "")))
            if match:
                streams = owners.setdefault(f"run-{match.group(1) or match.group(2)}", set())
                if kind == "data_streams":
                    streams.add(item["name"])
    return owners


def runs_with_faults():
    """Run id -> the services still holding a fault for it. A service that does not answer is skipped."""
    owners = {}
    for service, url in SERVICE_URLS.items():
        try:
            status, state = http_json(f"{url}/_control/state", timeout=5)
        except (OSError, URLError):
            continue
        if status < 400 and isinstance(state, dict):
            for scenario_id in state.get("faults") or {}:
                if RUN_FAULT.fullmatch(scenario_id):
                    owners.setdefault(scenario_id, set()).add(service)
    return owners


def reclaim_orphaned_runs():
    """Remove everything left by runs this controller no longer knows, and return those run ids.

    Runs live only in this process, so a restart forgets every run: one waiting out its completed-run
    retention, one a learner abandoned, the previous auto-started run. And a step in flight when a run
    is stopped, or a late write, can leave something after the run's own cleanup. Their Spaces would
    stay forever (Kibana's space selector filled with hundreds of them), their data until ILM expires
    it, and their faults until the service restarts; no session can reach any of it. This finds them
    by name: Spaces ``lab-<id>``, Elasticsearch names ending ``lab-run-<id>`` or ``-lab<id>``, faults
    keyed ``run-<id>``. A live run's are never touched: a run is registered before it creates anything,
    and everything is listed before the live runs are read, so whatever a live run owns is already in
    ``runs``.

    One pass runs at a time. A caller that arrives while a pass is under way (build-all.sh asking just
    after the boot pass started) waits for it and gets its result instead of listing again.
    """
    arrived = time.monotonic()
    with reclaim_lock:
        if last_reclaim["finished"] > arrived:
            return list(last_reclaim["runs"])
        spaces, data, faults = runs_with_spaces(), runs_with_data(), runs_with_faults()
        with state_lock:
            live = set(runs)
        orphans = sorted((spaces | set(data) | set(faults)) - live)

        def reclaim(run_id):
            space_id = f"lab-{run_id.removeprefix('run-')}"
            cleanup_run({"manifest": {"run_id": run_id, "space_id": space_id, "scenario": {"cleanup": {}, "provisioning": {"strategies": []}}},
                         "data_streams": sorted(data.get(run_id, ()))})
            for service in sorted(faults.get(run_id, ())):
                try:
                    http_json(f"{SERVICE_URLS[service]}/_control/fault?scenario_id={quote(run_id)}", "DELETE", timeout=5)
                except (OSError, URLError):
                    pass

        with ThreadPoolExecutor(max_workers=RECLAIM_WORKERS) as pool:
            list(pool.map(reclaim, orphans))
        if orphans:
            emit("reclaimed orphaned runs", action="reclaimed", count=len(orphans),
                 spaces=len(spaces & set(orphans)), data=len(set(data) & set(orphans)), faults=len(set(faults) & set(orphans)))
        last_reclaim.update(finished=time.monotonic(), runs=orphans)
        return orphans


def reclaim_at_boot():
    try:
        reclaim_orphaned_runs()
    except (RuntimeError, OSError, URLError) as error:
        emit("could not reclaim orphaned runs", "WARN", action="reclaimed", error=str(error))


if __name__ == "__main__":
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    ensure_lifecycle_management()
    if AUTO_START:
        create_run()
    if os.getenv("RECLAIM_ORPHANED_RUNS", "true").lower() != "false":
        threading.Thread(target=reclaim_at_boot, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
