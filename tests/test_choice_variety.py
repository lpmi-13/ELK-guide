"""Every value a step picks is one of several on screen.

A step that picks one value (a service in a dashboard panel, a status code, a field's value in Discover,
a service or transaction group in APM, an alert) teaches nothing when the view offers only that value:
there is nothing to choose between, and filtering to it changes nothing. So for every pack the launcher
lists, each such step's view must offer at least two values, in every run and at every moment the
briefing can report the problem. A pack whose incident would be the only failure adds the everyday
failures of other values (seeded_events.everyday_failures, scenario-controller's _everyday_failures).

The walk follows each pack's reference actions in order, the way Discover keeps them: a typed query
replaces the one before, and a filter pill on a field replaces that field's pill.
"""

import fnmatch
import importlib.util
import json
import sys
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "learning-service"))
sys.path.insert(0, str(ROOT / "learning-service" / "engine"))

import contracts  # noqa: E402
import kql  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


controller = load_module("scenario_controller_choices", ROOT / "scenario-controller/controller.py")
evaluator = load_module("evaluator_choices", ROOT / "learning-service/engine/evaluator.py")
saved_objects = load_module("saved_objects_choices", ROOT / "scripts/generate-saved-objects.py")

CATALOG = json.loads((ROOT / "learning/catalog.json").read_text())["scenarios"]
LISTED = [entry["id"] for entry in CATALOG if entry.get("track") == "mvp"]
BRIEFINGS = json.loads((ROOT / "learning/incident-briefings.json").read_text())["scenarios"]
PANELS = {panel["attributes"]["title"]: panel["attributes"]["state"] for panel in saved_objects.PANELS}

# Steps that pick one value out of a view, and the ones that don't (a window, a read, an answer). A
# command in neither list fails the walk, so a new kind of step is sorted into one of them.
PICKS = {"interact_with_panel_value", "filter_top_value", "set_filter_inclusion", "add_filter", "filter_field_present",
         "enter_kql", "select_apm_service", "open_transaction_group", "select_trace_sample", "open_alert"}
NOT_PICKS = {"set_time_range", "open_field_statistics", "show_field_statistics", "expand_document", "sort_column",
             "view_panel_underlying_data", "inspect_panel", "switch_query_language", "enter_esql", "inspect_field",
             "inspect_alert_reason", "navigate_from_alert_to_source", "select_span", "navigate_to_correlated_logs",
             "open_surrounding_documents", "request_answer"}


def value_at(document, field):
    current = document
    for part in field.removesuffix(".keyword").split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def text(value):
    return str(value).casefold() if not isinstance(value, bool) else str(value).lower()


def matches(document, query):
    """Whether a document matches the Elasticsearch query kql.py builds from a KQL string or a pill."""
    if not query:
        return True
    (kind, body), = query.items()
    if kind == "match_all":
        return True
    if kind == "bool":
        return (all(matches(document, clause) for clause in body.get("filter", []) + body.get("must", []))
                and not any(matches(document, clause) for clause in body.get("must_not", []))
                and (not body.get("should") or sum(matches(document, clause) for clause in body["should"]) >= int(body.get("minimum_should_match", 1))))
    if kind == "exists":
        return value_at(document, body["field"]) is not None
    (field, wanted), = body.items()
    actual = value_at(document, field)
    if actual is None:
        return False
    if kind in {"match", "match_phrase", "term"}:
        wanted = wanted.get("query", wanted.get("value")) if isinstance(wanted, dict) else wanted
        return text(actual) == text(wanted) or (isinstance(actual, str) and text(wanted) in text(actual))
    if kind == "range":
        number = lambda value: float(value) if isinstance(actual, (int, float)) else value
        checks = {"gte": lambda bound: actual >= bound, "gt": lambda bound: actual > bound, "lte": lambda bound: actual <= bound, "lt": lambda bound: actual < bound}
        return all(checks[operator](number(bound)) for operator, bound in wanted.items())
    if kind == "wildcard":
        return fnmatch.fnmatch(text(actual), text(wanted["value"]))
    raise ValueError(f"no matcher for {kind}")


def query_fields(query):
    """The fields a KQL query's clauses name, each with whether the clause only asks that it is present."""
    (kind, body), = query.items()
    if kind == "bool":
        return [field for clauses in body.values() if isinstance(clauses, list) for clause in clauses for field in query_fields(clause)]
    if kind == "exists":
        return [(body["field"], True)]
    if kind in {"match", "match_phrase", "term", "range", "wildcard"}:
        return [(next(iter(body)), False)]
    return []


def moment(document):
    return datetime.fromisoformat(document["@timestamp"])


def resolved_goals(pack, manifest):
    """The pack's playbook steps with the run's own values filled in."""
    descriptor = json.loads((ROOT / "learning/scenarios" / pack / "playbook.json").read_text())
    playbook = contracts.expand_descriptor(ROOT / "learning", "playbook", descriptor)
    playbook = controller._apply_parameters(playbook, manifest["parameters"])
    return controller._substitute(playbook, manifest)["goals"]


def run(pack, seed, background_seconds):
    template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
    manifest = controller.materialize(template, seed, run_id=f"run-{seed:012d}")
    with patch.object(controller, "BACKGROUND_SECONDS", background_seconds):
        documents = controller.generate_seeded_events(manifest) + controller._background_requests(manifest)
    return manifest, documents


def windows(pack, manifest):
    """Each window the coach can open the pack's view on: from its recommended start (for every moment the
    briefing may say the problem was noticed) to when the run was created."""
    created = evaluator._created_at(manifest)
    starts = set()
    for noticed in BRIEFINGS.get(pack, {}).get("observed_minutes_ago", [None]):
        starts.add(evaluator.recommended_window_start(evaluator.incident_moments(manifest, noticed)) or created - timedelta(hours=1))
    return [(start, created) for start in sorted(starts)]


class ChoiceVarietyTests(unittest.TestCase):
    SEEDS = range(5)

    def assertSeveral(self, values, where):
        self.assertGreaterEqual(len(values), 2, f"{where}: the view offers only {sorted(map(str, values))}")

    def walk(self, pack, manifest, documents, start, end):
        """Check every pick the pack's steps make, in order; returns how many it checked."""
        shown = [document for document in documents if start <= moment(document) <= end]
        apm_minutes = int(controller.APM_WINDOW.removeprefix("now-").removesuffix("m"))
        transactions = [document for document in documents if value_at(document, "processor.event") == "transaction" and end - timedelta(minutes=apm_minutes) <= moment(document) <= end]
        query, pills, checked = None, {}, 0

        def narrowed(skip=None, with_query=True):
            clauses = [query] if with_query and query else []
            return [document for document in shown
                    if all(matches(document, clause) for clause in clauses)
                    and all(matches(document, pill) != negate for field, (pill, negate) in pills.items() if field != skip)]

        for goal in resolved_goals(pack, manifest):
            action = goal.get("reference_action") or {}
            command, arguments = action.get("command"), action.get("arguments")
            where = f"{pack} step {goal['id']} ({command})"
            self.assertIn(command, PICKS | NOT_PICKS, f"{where}: sort this command into PICKS or NOT_PICKS")
            if command not in PICKS:
                continue
            # A query that should come back empty proves the incident has only one value of a field (the
            # rise is confined to one country, say): a check that nothing else is there, not a pick.
            if any(validator.get("kind") == "result_empty" for accept in goal.get("accepts", []) for validator in accept.get("validators", [])):
                continue
            checked += 1
            if command == "interact_with_panel_value":
                state = PANELS[arguments["panel"]]
                field = state["datasourceStates"]["formBased"]["layers"]["layer"]["columns"]["value"]["sourceField"]
                in_panel = [document for document in shown if matches(document, kql.kql_query(state["query"]["query"]))]
                self.assertSeveral(Counter(text(value_at(document, field)) for document in in_panel), where)
                # The step picks the value with the most failures, which the copy says it is (a panel can
                # count successes too: the panel pack's Requests by status code has every 200 in it).
                failures = Counter(text(value_at(document, field)) for document in in_panel if value_at(document, "event.outcome") == "failure")
                self.assertEqual(failures.most_common(1)[0][0], text(arguments["value"]), where)
            elif command in {"filter_top_value", "set_filter_inclusion", "add_filter"}:
                field = arguments["field"]
                self.assertSeveral({text(value_at(document, field)) for document in narrowed(skip=field) if value_at(document, field) is not None}, where)
                include = not arguments.get("negate", False) and arguments.get("include", True) and arguments.get("operator", "is") == "is"
                pills[field] = ({"match_phrase": {field: arguments["value"]}}, not include)
            elif command == "filter_field_present":
                field = arguments["field"]
                view = narrowed(skip=field)
                present = sum(value_at(document, field) is not None for document in view)
                self.assertTrue(0 < present < len(view), f"{where}: {present} of {len(view)} records have {field}")
                pills[field] = ({"exists": {"field": field}}, False)
            elif command == "enter_kql":
                parsed = kql.kql_query(arguments)
                self.assertIsNotNone(parsed, where)
                # Each field the query names is picked from the view without the query it replaces,
                # and without a pill on that same field (which the query restates or overrides).
                for field, presence in query_fields(parsed):
                    view = narrowed(skip=field, with_query=False)
                    if presence:
                        present = sum(value_at(document, field) is not None for document in view)
                        self.assertTrue(0 < present < len(view), f"{where}: {present} of {len(view)} records have {field}")
                    else:
                        self.assertSeveral({text(value_at(document, field)) for document in view if value_at(document, field) is not None}, f"{where} on {field}")
                query = parsed
            elif command == "select_apm_service":
                self.assertSeveral({value_at(document, "service.name") for document in transactions}, where)
            elif command == "open_transaction_group":
                self.assertSeveral({value_at(document, "transaction.name") for document in transactions if value_at(document, "service.name") == arguments["service"]}, where)
            elif command == "select_trace_sample":
                self.assertSeveral({value_at(document, "trace.id") for document in transactions
                                    if value_at(document, "service.name") == arguments["service"] and value_at(document, "transaction.name") == arguments["transaction"]}, where)
            elif command == "open_alert":
                rules = [resource for resource in manifest["scenario"]["provisioning"].get("managed_resources", []) if resource.get("kind") == "alert_rule"]
                self.assertSeveral({rule["name"] for rule in rules}, where)
                self.assertIn(arguments["value"], {rule["name"] for rule in rules}, where)
        return checked

    def test_every_value_a_listed_step_picks_is_one_of_several_on_screen(self):
        self.assertTrue(LISTED)
        for pack in LISTED:
            checked = 0
            for seed in self.SEEDS:
                manifest, documents = run(pack, seed, background_seconds=900)
                for start, end in windows(pack, manifest):
                    with self.subTest(pack=pack, seed=seed, start=start.isoformat()):
                        checked += self.walk(pack, manifest, documents, start, end)
            # Every listed pack picks something, or this check would pass without looking.
            if not pack.startswith("esql-"):
                self.assertGreater(checked, 0, pack)

    def test_a_dashboard_split_keeps_the_incidents_value_on_top_however_late_the_learner_looks(self):
        """The dashboard packs' copy says the incident's value has the most failures. Everyday failures keep
        arriving after the run starts while the incident's don't, so that must still hold an hour later in
        a window that runs to now; the shortest window must still show a few other values."""
        for pack in [pack for pack in LISTED if json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())["starting_view"]["app"] in {"dashboards", "dashboard"}]:
            for seed in range(8):
                manifest, documents = run(pack, seed, background_seconds=2 * 3600)
                goal = next(goal for goal in resolved_goals(pack, manifest) if (goal.get("reference_action") or {}).get("command") == "interact_with_panel_value")
                arguments = goal["reference_action"]["arguments"]
                state = PANELS[arguments["panel"]]
                field = state["datasourceStates"]["formBased"]["layers"]["layer"]["columns"]["value"]["sourceField"]
                panel_query = kql.kql_query(state["query"]["query"])
                for start, end in windows(pack, manifest):
                    for late in (0, 15, 30, 60):
                        with self.subTest(pack=pack, seed=seed, start=start.isoformat(), late=late):
                            counts = Counter(text(value_at(document, field)) for document in documents
                                             if start <= moment(document) <= end + timedelta(minutes=late) and matches(document, panel_query)
                                             and value_at(document, "event.outcome") == "failure")
                            (top, most), (_, next_most) = counts.most_common(2)
                            self.assertEqual(top, text(arguments["value"]))
                            self.assertGreater(most, next_most)

    def test_everyday_failures_never_take_the_incidents_value_and_reach_every_few_minutes(self):
        for pack in LISTED:
            template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
            if "everyday_failures" not in template["provisioning"].get("seeded_events", {}):
                continue
            for seed in range(4):
                manifest = controller.materialize(template, seed, run_id=f"run-{seed:012d}")
                profile = manifest["scenario"]["provisioning"]["seeded_events"]
                failures = controller._everyday_failures(manifest)
                with self.subTest(pack=pack, seed=seed):
                    self.assertTrue(failures)
                    for field in profile["everyday_failures"].get("unlike", []):
                        self.assertNotIn(value_at(profile["signal"], field), {value_at(document, field) for _offset, document in failures})
                    self.assertEqual({value_at(document, "event.outcome") for _offset, document in failures}, {"failure"})
                    # Spread through the hours either side of the run, never more than a few minutes apart.
                    offsets = sorted(offset for offset, _document in failures)
                    self.assertLess(offsets[0], 0)
                    self.assertGreater(offsets[-1], 3600)
                    self.assertLess(max(later - earlier for earlier, later in zip(offsets, offsets[1:])), 180)


if __name__ == "__main__":
    unittest.main()
