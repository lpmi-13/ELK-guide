"""Rules every scenario pack follows, MVP or not, so a pack is ready whenever its surface is.

The coach never gives an answer away before the learner's screen shows it, a step that picks
something checks what was picked, and answers are graded on the facts they state.
"""

import copy
import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "learning-service"))
sys.path.insert(0, str(ROOT / "learning-service" / "engine"))


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CATALOG = json.loads((ROOT / "learning/catalog.json").read_text())["scenarios"]

# Opening something (a document, a trace, the records behind a chart, an alert's reason) is the
# step itself; there is no value to get wrong. Every other observation picks something.
VALUE_FREE_ACTIONS = {
    "document_expanded", "trace_opened", "trace_sample_selected", "surrounding_documents_opened", "column_added",
    "panel_underlying_data_opened", "panel_drilldown_opened", "panel_inspected", "error_details_opened",
    "correlated_logs_opened", "metrics_logs_opened", "metric_period_compared", "alert_reason_inspected",
    "alert_history_inspected", "alert_source_opened", "answer_submitted", "auto_refresh_changed",
}
VALUE_CHECKS = {"query_contains", "filter_contains", "filter_excludes", "filter_exists", "filter_values", "filter_field", "selected_value", "detail_equals", "result_contains",
                "time_range_contains", "query_language", "state_equals", "pinned_fields"}


class PackRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_rules", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server_rules", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"
        cls.matrix = load_module("scenario_matrix_rules", ROOT / "scripts/test-scenario-matrix.py")
        cls.evaluator = sys.modules["engine.evaluator"]

    def session(self, entry, seed, mode="guided"):
        template = json.loads((ROOT / "learning" / entry["pack"] / "scenario.json").read_text())
        manifest = self.controller.materialize(template, seed, run_id=f"run-{seed:012d}")
        return self.server.create_session({"manifest": manifest}, mode)

    def test_guided_copy_and_early_hints_never_name_the_answer(self):
        for entry in CATALOG:
            for seed in range(1, 6):
                session = self.session(entry, seed)
                truth = session["manifest"]["scenario"]["truth"]
                for goal in session["playbook"]["goals"]:
                    phrases = self.evaluator.answer_phrases(truth, self.server.substitute(goal.get("reference_action", {}).get("arguments"), session))
                    shown = [goal.get("title"), goal.get("narration"), goal.get("concept"), *goal.get("hints", [])[:-1]]
                    with self.subTest(pack=entry["id"], seed=seed, goal=goal["id"]):
                        for text in shown:
                            self.assertFalse(self.evaluator.reveals_answer(self.server.substitute(text or "", session), phrases), text)
                        # A demonstration says what it will do before it does it, never what it will find.
                        before = self.server.substitute((goal.get("demonstration") or {}).get("narration", ""), session)
                        self.assertFalse(self.evaluator.reveals_answer(before, self.evaluator.answer_phrases(truth, None)), before)

    def test_every_step_that_picks_something_checks_what_was_picked(self):
        for entry in CATALOG:
            session = self.session(entry, 3)
            for goal in session["playbook"]["goals"]:
                for route in goal["accepts"]:
                    actions = route["action"] if isinstance(route["action"], list) else [route["action"]]
                    if set(actions) <= VALUE_FREE_ACTIONS:
                        continue
                    with self.subTest(pack=entry["id"], goal=goal["id"], actions=actions):
                        self.assertTrue({validator["kind"] for validator in route["validators"]} & VALUE_CHECKS)

    def test_a_value_check_rejects_a_wrong_value(self):
        def wrong(route):
            mutated = copy.deepcopy(route)
            for validator in mutated["validators"]:
                if validator["kind"] in {"filter_contains", "filter_excludes", "selected_value", "detail_equals"} or (
                        validator["kind"] == "query_contains" and any(key in validator for key in ("value", "values", "value_from_truth", "values_from_truth"))):
                    for key in ("value", "values", "value_from_truth", "values_from_truth"):
                        validator.pop(key, None)
                    validator["value"] = "something-else"
            return mutated

        checked = 0
        for entry in CATALOG:
            session = self.session(entry, 4)
            scenario = session["manifest"]["scenario"]
            evidence = {"assertions": {item["id"]: True for item in scenario["truth"]["assertions"]}}
            goals = session["playbook"]["goals"]
            for index, goal in enumerate(goals):
                for route in goal["accepts"]:
                    kinds = {validator["kind"] for validator in route["validators"]}
                    if not kinds & {"filter_contains", "filter_excludes", "selected_value", "detail_equals", "query_contains", "result_contains"}:
                        continue
                    trial = {**session, "completed_goals": {item["id"] for item in goals[:index]}}
                    right = self.matrix.action_for({**goal, "accepts": [route]}, scenario)
                    right_evidence, wrong_evidence = evidence, evidence
                    if "result_contains" in kinds:
                        column = next(validator.get("column") for validator in route["validators"] if validator["kind"] == "result_contains")
                        right_evidence = {**evidence, "esql_result": {"columns": [column], "values": [[scenario["truth"]["answers"]["finding"]]]}}
                        wrong_evidence = {**evidence, "esql_result": {"columns": [column], "values": [["something-else"]]}}
                    mistaken = self.matrix.action_for({**goal, "accepts": [wrong(route)]}, scenario)
                    with self.subTest(pack=entry["id"], goal=goal["id"], route=route["action"]):
                        progressed = self.server.evaluate_action({**trial, "completed_goals": set(trial["completed_goals"])}, right, right_evidence)["goals_progressed"]
                        self.assertIn(goal["id"], progressed)
                        if mistaken != right or wrong_evidence is not evidence:
                            progressed = self.server.evaluate_action({**trial, "completed_goals": set(trial["completed_goals"])}, mistaken, wrong_evidence)["goals_progressed"]
                            self.assertNotIn(goal["id"], progressed, mistaken)
                            checked += 1
        self.assertGreater(checked, 30)

    def test_a_column_checks_the_evidence_only_on_the_field_the_step_names(self):
        """Adding any column used to count as checking the evidence (url.path passed the deployment
        pack's "add the version field"). Now only the pack's key field does; another column is drift
        that names what was added. (A challenge, which keeps the column route; guided practice asks for the
        fields pinned in an open event instead, see test_guided_one_event_steps_need_the_evidence_pinned.)"""
        checked = 0
        for entry in CATALOG:
            session = self.session(entry, 5, mode="challenge")
            goals = session["playbook"]["goals"]
            index = next((i for i, goal in enumerate(goals) if goal["id"] == "inspect"), None)
            routes = [route for route in goals[index]["accepts"] if "column_added" in route["action"]] if index is not None else []
            if not routes:
                continue
            check = next(v for v in routes[0]["validators"] if v["kind"] == "detail_equals")
            fields = [self.server.substitute(value, session) for value in check.get("values") or [check["value"]]]
            evidence = {"assertions": {item["id"]: True for item in session["manifest"]["scenario"]["truth"]["assertions"]}}
            trial = lambda: {**session, "completed_goals": {goal["id"] for goal in goals[:index]}}
            with self.subTest(pack=entry["id"], fields=fields):
                for field in fields:
                    self.assertRegex(field, r"^[\w.@]+$")
                    right = self.server.evaluate_action(trial(), {"type": "column_added", "actor": "learner", "details": {"field": field}}, evidence)
                    self.assertIn("inspect", right["goals_progressed"])
                other = "agent.name"
                wrong = self.server.evaluate_action(trial(), {"type": "column_added", "actor": "learner", "details": {"field": other}}, evidence)
                self.assertNotIn("inspect", wrong["goals_progressed"])
                self.assertEqual(wrong["outcome"], "drift")
                self.assertIn(other, wrong["note"])
                for field in fields:
                    self.assertIn(field, wrong["note"])
                checked += 1
        # The packs that find which field the failures share check it with a scan of every field, not a
        # column, so they have no column route to check here.
        self.assertGreaterEqual(checked, 5)

    def test_guided_one_event_steps_need_the_evidence_pinned(self):
        """Where the demonstration pins an event's fields, guided practice is finished by pinning those
        fields in an open event: opening one, or adding a column, isn't enough."""
        checked = 0
        for entry in CATALOG:
            session = self.session(entry, 5)
            goals = session["playbook"]["goals"]
            for index, goal in enumerate(goals):
                fields = goal.get("pinned_fields")
                if not fields:
                    continue
                evidence = {"assertions": {item["id"]: True for item in session["manifest"]["scenario"]["truth"]["assertions"]}}
                trial = lambda: {**session, "completed_goals": {item["id"] for item in goals[:index]}}
                opened = {"type": "document_expanded", "actor": "learner", "details": {"pinned": []}}
                some = {"type": "field_pinned", "actor": "learner", "details": {"field": fields[0], "pinned": fields[:1]}}
                every = {"type": "field_pinned", "actor": "learner", "details": {"field": fields[-1], "pinned": [*fields, "agent.name"]}}
                with self.subTest(pack=entry["id"], goal=goal["id"]):
                    self.assertNotIn(goal["id"], self.server.evaluate_action(trial(), opened, evidence)["goals_progressed"])
                    if len(fields) > 1:
                        self.assertNotIn(goal["id"], self.server.evaluate_action(trial(), some, evidence)["goals_progressed"])
                    self.assertIn(goal["id"], self.server.evaluate_action(trial(), every, evidence)["goals_progressed"])
                    self.assertFalse(any("column_added" in route["action"] for route in goal["accepts"]))
                    # The coach's own Show me pins them itself and is trusted.
                    shown = {"type": "document_expanded", "actor": "tutorial", "details": {}}
                    if goal["reference_action"]["command"] == "expand_document":
                        self.assertIn(goal["id"], self.server.evaluate_action(trial(), shown, evidence)["goals_progressed"])
                checked += 1
        self.assertGreaterEqual(checked, 5)

    def test_guided_prompts_say_what_to_look_for_not_which_field(self):
        """A guided step's opening prompt describes what to look for ("the field that gives the reason for
        each rejection"); the field's name is for a hint the learner asks for."""
        field_names = set()
        for entry in [item for item in CATALOG if item.get("track") == "mvp"]:
            for seed in range(1, 6):
                session = self.session(entry, seed)
                manifest = session["manifest"]
                for document in self.controller.generate_seeded_events(manifest)[:400]:
                    field_names.update(path for path in self.controller._leaves(document) if "." in path and not path[0].isdigit())
                for goal in session["playbook"]["goals"]:
                    narration = self.server.substitute(goal.get("narration", ""), session)
                    named = sorted(name for name in field_names | set(goal.get("pinned_fields") or [])
                                   if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", narration))
                    with self.subTest(pack=entry["id"], seed=seed, goal=goal["id"]):
                        self.assertEqual(named, [], narration)

    def test_no_step_asks_for_the_busiest_value(self):
        """A ranking over all traffic depends on the window: background traffic keeps arriving, so the
        busiest value in a window that runs to now can change while a learner is away, and a step whose
        answer was the busiest value would then point at something else. Steps name their lead instead
        (a value from the briefing), or rank only failures, which background traffic adds to only at a
        pack's slow everyday rate (everyday_failures), never enough to change which value leads (checked
        by test_choice_variety). The
        server-errors pack starts from the most common value only because its background traffic keeps
        that value on top at any delay (noise_lead; checked by test_randomization)."""
        ranking = re.compile(r"\b(busiest|with the most requests|most of the (window|requests)|most traffic|less traffic|more traffic)\b", re.IGNORECASE)
        for entry in CATALOG:
            session = self.session(entry, 2)
            for goal in session["playbook"]["goals"]:
                texts = [goal.get(key) for key in ("title", "concept", "narration", "reasoning", "evidence")] + list(goal.get("hints") or [])
                texts += [(goal.get("demonstration") or {}).get(key) for key in ("narration", "reasoning", "evidence")]
                with self.subTest(pack=entry["id"], goal=goal["id"]):
                    self.assertEqual([text for text in texts if text and ranking.search(text)], [])

    def test_no_pack_asks_for_internal_evidence_ids(self):
        for path in [*(ROOT / "learning/scenarios").glob("*/*.json"), *(ROOT / "learning/templates").glob("*/*.json")]:
            with self.subTest(path=path.name):
                text = path.read_text()
                self.assertNotIn("evidence_refs", text)
                self.assertNotIn("evidence references", text)

    def test_dashboards_scope_a_window_from_when_the_problem_was_noticed(self):
        """A dashboard's window starts at a fixed time: the five-minute mark at least a minute before
        the report, so every panel covers it however long the learner takes."""
        from datetime import datetime, timedelta
        for entry in [item for item in CATALOG if item["surface"] == "dashboard"]:
            session = self.session(entry, 6)
            scope = session["playbook"]["goals"][0]
            created = datetime.fromisoformat(session["manifest"]["created_at"])
            noticed = created - timedelta(minutes=session["detected_offset_minutes"])
            start = datetime.fromisoformat(self.server.substitute(scope["reference_action"]["arguments"], session)["from"].replace("Z", "+00:00"))
            with self.subTest(pack=entry["id"]):
                self.assertEqual(scope["reference_action"]["command"], "set_time_range")
                self.assertEqual(start.minute % 5, 0)
                self.assertEqual(start.second, 0)
                self.assertGreaterEqual((noticed - start).total_seconds(), 60)
                self.assertLess((noticed - start).total_seconds(), 6 * 60)

    def test_a_routine_alert_never_answers_the_page(self):
        """G-9: the alert pack lists routine alerts beside the page's own. Opening one, reading its
        details or opening its events completes nothing and leaves a note naming both alerts (the guided
        check-in shows it). The page's own alert completes each step."""
        entry = next(item for item in CATALOG if item["id"] == "active-alert-triage")
        actions = {"scope": "alert_opened", "isolate": "alert_reason_inspected", "inspect": "alert_source_opened"}
        for seed in (3, 8):
            session = self.session(entry, seed)
            parameters = session["manifest"]["parameters"]
            page = f"{parameters['incident']['label']} customer failures"
            evidence = {"assertions": {item["id"]: True for item in session["manifest"]["scenario"]["truth"]["assertions"]}}
            goals = session["playbook"]["goals"]
            for index, (goal, action) in enumerate(actions.items()):
                done = {item["id"] for item in goals[:index]}
                for routine in (parameters["routine"]["firing"]["name"], parameters["routine"]["recovered"]["name"]):
                    with self.subTest(seed=seed, goal=goal, routine=routine):
                        wrong = self.server.evaluate_action({**session, "completed_goals": set(done)}, {"type": action, "actor": "learner", "details": {"value": routine}}, evidence)
                        self.assertEqual(wrong["outcome"], "drift")
                        self.assertEqual(wrong["goals_progressed"], [])
                        self.assertIn(routine, wrong["note"])
                        self.assertIn(page, wrong["note"])
                right = self.server.evaluate_action({**session, "completed_goals": set(done)}, {"type": action, "actor": "learner", "details": {"value": page}}, evidence)
                self.assertIn(goal, right["goals_progressed"])


class NonMvpAnswerTests(unittest.TestCase):
    """Every pack's answers are graded on the facts they state, in the learner's own words.

    The values are drawn per run, so each answer is written with the run's own values (``${param...}``)."""

    I, V = "${param.incident.", "${param.volume."
    # (pack, an answer a reviewer would accept, the fields a plausible mistake gets wrong)
    CASES = [
        ("esql-top-failing-routes",
         {"finding": f"{I}route}}", "scope": f"{V}failures}} failed requests, a {V}rate_exact}}% failure rate", "conclusion": f"{I}route}} leads on both count and rate"},
         {"finding": f"{I}decoy_route}}", "scope": f"{V}failures}} failures at 72%"}),
        ("esql-before-after-deploy",
         {"finding": "v${param.release.new}", "scope": "Since the rollout ${param.release.new} failed 100% of its requests each minute, and ${param.release.current} 0%",
          "conclusion": "${param.release.new} fails every request it serves, so roll it back"},
         {"finding": "${param.release.current}", "scope": "Both releases fail about half their requests", "conclusion": "Keep the rollout going"}),
        ("esql-cross-service-summary",
         {"finding": "${param.services.0}", "scope": f"{V}failures}} failures, p95 of {V}p95_s}}s", "conclusion": "${param.services.0} is the worst service"},
         {"finding": "${param.services.1}", "scope": f"{V}failures}} failures"}),
        ("dashboard-incident-triage",
         {"finding": "${param.regions.0}", "scope": "checkout", "conclusion": "Checkout is failing in ${param.regions.0} right now"},
         {"finding": "${param.regions.2}", "conclusion": "Checkout is failing everywhere"}),
        ("dashboard-drilldown-to-evidence",
         {"finding": f"{I}service}}", "scope": f"{I}route}}", "conclusion": f"The {I}service}} spike is {I}error_type}} failures"},
         {"finding": "billing", "conclusion": "The spike is real"}),
        ("dashboard-panel-inspection",
         {"finding": f"{I}status}} {I}status_text}}", "scope": "only status codes from 500 up",
          "conclusion": f"Customers get {I}status}} responses, and Failed requests keeps only 5xx server errors, so it never shows them"},
         {"finding": "500", "conclusion": "The service is down"}),
        ("capacity-throughput-saturation",
         {"finding": "about ${param.load.threshold} rps", "scope": "checkout", "conclusion": "Latency jumps once traffic passes ~${param.load.threshold} rps"},
         {"finding": "around 60", "conclusion": "Checkout is slow at 60 rps"}),
        ("slow-dependency-trace",
         {"finding": f"{I}dependency}} {I}operation}}", "scope": f"{I}transaction}}", "conclusion": f"The {I}dependency}} call dominates {I}route_word}}"},
         {"finding": f"{I}service}}", "conclusion": f"{I}service}} itself is slow"}),
        ("trace-error-propagation",
         {"finding": f"{I}origin}}, {I}origin_span}} span", "scope": f"{I}origin}} -> {I}caller}} -> {I}edge}}",
          "conclusion": f"{I}error_type}} in {I}origin}} surfaced as a {I}edge}} 502"},
         {"finding": f"{I}edge}}", "conclusion": f"The {I}edge}} is failing"}),
        ("retry-amplification",
         {"finding": "${param.retry.word} attempts per request", "scope": f"{I}caller}} to {I}dependency}}", "conclusion": f"Each request calls {I}dependency}} ${{param.retry.attempts}} times"},
         {"finding": "1 attempt", "scope": f"{I}caller}} to catalog"}),
        ("trace-log-correlation",
         {"finding": f"{I}log_error}}", "scope": f"{I}service}} {I}span}}", "conclusion": f"The log shows the {I}log_phrase}}"},
         {"finding": f"{I}span_error}}", "conclusion": "The request was declined"}),
        ("cpu-saturation",
         {"finding": f"{I}service}}-${{param.node}}", "scope": f"{I}service}}", "conclusion": f"{I}service}}-${{param.node}} hit ${{param.cpu.pct}}% CPU while latency rose"},
         {"finding": f"{I}service}}-99", "conclusion": f"Memory on {I}service}}-99 caused it"}),
        ("memory-leak-and-restarts",
         {"finding": "${param.services.0}-${param.pods.0}", "scope": "memory climbed to ${param.memory.pct}%", "conclusion": "${param.services.0}-${param.pods.0} memory rose until it restarted"},
         {"finding": "${param.services.0}-1a2b", "conclusion": "CPU spiked"}),
        ("hot-instance-imbalance",
         {"finding": f"{I}service}}-${{param.nodes.0}}", "scope": "the other instances stayed under ${param.load.peer_max}% CPU",
          "conclusion": f"{I}service}}-${{param.nodes.0}} runs hot while its peers are fine"},
         {"finding": f"{I}service}}-${{param.nodes.1}}", "conclusion": f"All {I}service}} instances are hot"}),
        ("active-alert-triage",
         {"finding": "active", "scope": f"high priority, {I}service}} {I}path}}", "conclusion": f"Still active: customers' {I}object}} requests are failing now"},
         {"finding": "resolved", "conclusion": "It is noise"}),
        ("slow-payments",
         {"finding": "${param.fault.service}", "scope": "/checkout", "conclusion": "${param.fault.service} latency slows the checkout path"},
         {"finding": "checkout", "conclusion": "Checkout is broken"}),
    ]

    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_answers", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server_answers", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"

    def grade(self, pack, answer, seed):
        template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
        manifest = self.controller.materialize(template, seed, run_id=f"run-{seed:012d}")
        session = self.server.create_session({"manifest": manifest}, "challenge")
        session["completed_goals"] = {goal["id"] for goal in session["playbook"]["goals"]}
        session["answer"] = self.controller._apply_parameters(answer, manifest["parameters"])
        self.assertNotIn("${", json.dumps(session["answer"]))
        evidence = {"assertions": {item["id"]: True for item in manifest["scenario"]["truth"]["assertions"]}}
        return {item["id"]: item["correct"] for item in self.server.score_session(session, evidence=evidence)["answer_review"]}

    def test_paraphrased_facts_pass_and_wrong_facts_fail(self):
        # Every pack the launcher doesn't list has its challenge graded here. A pack the launcher lists
        # keeps its challenge files (only its launcher card drops challenge), and so its case.
        cases = {pack for pack, _answer, _mistakes in self.CASES}
        self.assertLessEqual({entry["id"] for entry in CATALOG if entry.get("track") != "mvp"}, cases)
        self.assertLessEqual(cases, {entry["id"] for entry in CATALOG})
        for pack, answer, mistakes in self.CASES:
            for seed in (2, 5, 11):
                with self.subTest(pack=pack, seed=seed):
                    review = self.grade(pack, answer, seed)
                    self.assertTrue(all(review.values()), review)
                    review = self.grade(pack, {**answer, **mistakes}, seed)
                    for field in mistakes:
                        self.assertFalse(review[field], field)


class ViewScopedEvidenceTests(unittest.TestCase):
    """Evidence counts only when it is in the learner's own view: their window, query and pills."""

    @classmethod
    def setUpClass(cls):
        cls.server = load_module("learning_server_view", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"
        cls.kql = sys.modules["engine.kql"]
        cls.controller = load_module("scenario_controller_view", ROOT / "scenario-controller/controller.py")

    def test_kql_is_translated_the_way_discover_runs_it(self):
        kql = self.kql.kql_query
        self.assertEqual(kql(""), {"match_all": {}})
        self.assertEqual(kql('url.path: "/api/orders"'), {"match_phrase": {"url.path": "/api/orders"}})
        self.assertEqual(kql("service.name: payments"), {"match": {"service.name": "payments"}})
        self.assertEqual(kql("http.response.status_code >= 500"), {"range": {"http.response.status_code": {"gte": "500"}}})
        self.assertEqual(kql("error.type: *"), {"exists": {"field": "error.type"}})
        self.assertEqual(kql('not message: "heartbeat ok" and event.outcome: failure'),
                         {"bool": {"filter": [{"bool": {"must_not": [{"match_phrase": {"message": "heartbeat ok"}}]}}, {"match": {"event.outcome": "failure"}}]}})
        self.assertEqual(kql("service.name: (orders or payments)"),
                         {"bool": {"should": [{"match": {"service.name": "orders"}}, {"match": {"service.name": "payments"}}], "minimum_should_match": 1}})
        self.assertEqual(kql("order validation failed"), {"multi_match": {"type": "best_fields", "query": "order validation failed", "lenient": True}})
        # Syntax outside the subset is unknown, never a guess.
        for text in ("url.*: x", "a: (b", "service.name: {x}", "and"):
            self.assertIsNone(kql(text), text)

    def test_a_view_combines_window_query_and_pills(self):
        view = {"time_from": "now-15m", "time_to": "now", "language": "kql", "query": "event.outcome: failure",
                "filters": [{"field": "service.name", "value": "auth", "negate": True}, {"field": "url.path", "value": "/x", "disabled": True},
                            {"field": "http.response.status_code", "type": "phrases", "value": [500, 503]}]}
        self.assertEqual(self.kql.view_query(view), {"bool": {
            "filter": [{"range": {"@timestamp": {"gte": "now-15m", "lte": "now"}}}, {"match": {"event.outcome": "failure"}},
                       {"bool": {"should": [{"match_phrase": {"http.response.status_code": 500}}, {"match_phrase": {"http.response.status_code": 503}}], "minimum_should_match": 1}}],
            "must_not": [{"match_phrase": {"service.name": "auth"}}]}})
        self.assertIsNone(self.kql.view_query({**view, "language": "esql"}))
        self.assertIsNone(self.kql.view_query({**view, "filters": [{"type": "custom", "field": None}]}))

    def session(self):
        template = json.loads((ROOT / "learning/scenarios/http-error-regression/scenario.json").read_text())
        manifest = self.controller.materialize(template, 3, run_id="run-000000000003")
        return self.server.create_session({"manifest": manifest}, "guided")

    def test_the_view_follows_the_learner_and_the_coach_report_wins(self):
        session = self.session()
        self.server.track_view(session, {"type": "time_range_changed", "details": {"from": "now-15m", "to": "now"}})
        self.server.track_view(session, {"type": "filter_added", "details": {"field": "url.path", "value": "/api/orders", "operator": "is"}})
        self.assertEqual(session["view"]["filters"], [{"field": "url.path", "value": "/api/orders", "operator": "is"}])
        self.server.track_view(session, {"type": "query_submitted", "details": {"query": "event.outcome: failure"}, "state_after": {"filters": []}})
        self.assertEqual((session["view"]["query"], session["view"]["filters"]), ("event.outcome: failure", []))
        # After a restore the coach's report (read from Kibana's URL) puts the view right again.
        reported = {"time_from": "now-30m", "time_to": "now", "language": "kql", "query": "", "filters": [{"field": "url.path", "value": "/api/orders", "type": "phrase"}]}
        self.server.track_view(session, {"type": "document_expanded", "details": {}, "view": reported})
        self.assertEqual(session["view"], reported)

    def test_evidence_is_counted_inside_the_view_and_falls_back_when_it_cannot_be_read(self):
        from unittest import mock
        session = self.session()
        session["view"] = {"time_from": "now-15m", "time_to": "now", "language": "kql", "query": 'url.path: "/somewhere-else"', "filters": []}
        calls = []

        def http_json(url, method="GET", payload=None, timeout=10):
            calls.append(payload)
            scoped = "bool" in payload["query"] and len(payload["query"]["bool"].get("filter", [])) == 2
            return 200, {"hits": {"total": {"value": 0 if scoped else 50}}}

        with mock.patch.object(self.server, "http_json", side_effect=http_json):
            evidence = self.server.action_evidence(session, {"type": "document_expanded", "details": {}})
            self.assertTrue(evidence["view_scoped"])
            self.assertFalse(evidence["assertions"]["signal"])
            self.assertIn({"match_phrase": {"url.path": "/somewhere-else"}}, json.loads(json.dumps(calls[0]))["query"]["bool"]["filter"][1]["bool"]["filter"])
            # A view may hold less than the run's minimum and still show the evidence: the coach's own
            # "last 5 minutes" holds about half of a 10-minute incident.
            with mock.patch.object(self.server, "http_json", return_value=(200, {"hits": {"total": {"value": 3}}})):
                evidence = self.server.action_evidence(session, {"type": "document_expanded", "details": {}})
            self.assertTrue(evidence["view_scoped"])
            self.assertTrue(evidence["assertions"]["signal"])
            # A query the translator can't read is checked against the whole run instead.
            session["view"]["query"] = "url.*: x"
            evidence = self.server.action_evidence(session, {"type": "document_expanded", "details": {}})
            self.assertFalse(evidence["view_scoped"])
            self.assertTrue(evidence["assertions"]["signal"])
            # Show me is the coach performing the reference route, so it isn't judged by the view: a
            # record just outside the coach's own window must not refuse the step and leave no card up.
            session["view"]["query"] = 'url.path: "/somewhere-else"'
            evidence = self.server.action_evidence(session, {"type": "column_added", "actor": "tutorial", "details": {}})
            self.assertFalse(evidence["view_scoped"])
            self.assertTrue(evidence["assertions"]["signal"])

    def test_esql_only_runs_against_lab_data(self):
        from unittest import mock
        with mock.patch.object(self.server, "http_json", return_value=(200, {"columns": [{"name": "url.path"}], "values": [["/api/orders"]]})) as call:
            table = self.server.esql_result({}, "FROM lab-run-000000000003 | STATS c = COUNT(*) BY url.path", {"time_from": "now-15m", "time_to": "now"})
            self.assertEqual(table, {"columns": ["url.path"], "values": [["/api/orders"]]})
            self.assertEqual(call.call_args.args[2]["filter"], {"range": {"@timestamp": {"gte": "now-15m", "lte": "now"}}})
            for query in ("FROM .kibana | LIMIT 1", "FROM lab-x, .security | LIMIT 1", "ROW a = 1"):
                self.assertIsNone(self.server.esql_result({}, query, {}), query)
        # A query Elasticsearch rejects left the learner looking at an error: an empty table, not unknown.
        with mock.patch.object(self.server, "http_json", return_value=(400, {"error": {"type": "parsing_exception"}})):
            table = self.server.esql_result({}, "FROM lab-run-000000000003 | STATS BY", {})
        self.assertEqual(table["values"], [])
        self.assertFalse(sys.modules["engine.evaluator"].validate_result_contains({}, {}, {"esql_result": table}, {"value": "x"}))


if __name__ == "__main__":
    unittest.main()
