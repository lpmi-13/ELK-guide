"""The log-hunt packs must randomize their specifics per run while staying consistent.

These checks exercise the real materialize -> playbook-resolution path (not just the
static matrix) so that a seeded run's brief, seeded signal, truth, and demonstrated KQL
all agree, and the same seed is reproducible. A fixed symptom can use the same first
filter across seeds while the producer and version found in its results vary.
"""

import importlib.util
from collections import Counter
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Importing server.py pulls in the engine package; the matrix script imports the engine
# modules top-level. Put both directories on the path so either import style resolves.
sys.path.insert(0, str(ROOT / "learning-service"))
sys.path.insert(0, str(ROOT / "learning-service" / "engine"))

LOG_HUNT_PACKS = (
    "http-error-regression",
    "rare-error-signature",
    "auth-rejection-surge",
    "deployment-version-regression",
    "log-pattern-noise-reduction",
    "discover-time-window",
    "schema-drift-data-quality",
)
# Packs whose answer is the field the failures share, drawn per run: the field each run may draw from,
# and the step whose result names it.
FIELD_SCAN_PACKS = {
    "deployment-version-regression": {"fields": ("service.version", "host.name", "url.path"), "reveal": "inspect"},
    "auth-rejection-surge": {"fields": ("client.application.name", "client.geo.country_iso_code", "user_agent.version"), "reveal": "inspect"},
    "schema-drift-data-quality": {"fields": ("telemetry.producer", "service.version", "host.name"), "reveal": "inspect"},
}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RandomizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server", ROOT / "learning-service/server.py")
        cls.matrix = load_module("scenario_matrix", ROOT / "scripts/test-scenario-matrix.py")
        cls.server.LEARNING_DIR = ROOT / "learning"

    def template(self, pack):
        return json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())

    def materialize(self, pack, seed):
        return self.controller.materialize(self.template(pack), seed, run_id=f"run-{seed:012d}")

    @staticmethod
    def _isolate_target(isolate):
        """Return (targeted_text, signature) for the isolate demo action, whether the
        pack demonstrates a filter (add_filter dict arguments) or a query (enter_kql
        string arguments). ``targeted_text`` contains the decisive field and value;
        ``signature`` is a hashable form that differs when the demonstrated narrowing does."""
        arguments = isolate["reference_action"]["arguments"]
        if isinstance(arguments, dict):
            return " ".join(str(value) for value in arguments.values()), json.dumps(arguments, sort_keys=True)
        return arguments, arguments

    def test_same_seed_is_reproducible_but_independent_of_run_identity(self):
        for pack in LOG_HUNT_PACKS:
            first = self.controller.materialize(self.template(pack), 424242, run_id="run-aaaaaaaaaaaa")
            second = self.controller.materialize(self.template(pack), 424242, run_id="run-bbbbbbbbbbbb")
            with self.subTest(pack=pack):
                self.assertNotEqual(first["run_id"], second["run_id"])
                self.assertEqual(first["parameters"], second["parameters"])
                self.assertEqual(first["scenario"], second["scenario"])

    def test_nothing_ships_with_unresolved_parameter_tokens(self):
        for pack in LOG_HUNT_PACKS:
            manifest = self.materialize(pack, 97531)
            playbook = self.server.load_manifest_definition(manifest, "playbook")
            with self.subTest(pack=pack):
                self.assertNotIn("${param", json.dumps(manifest["scenario"]))
                self.assertNotIn("parameters", manifest["scenario"])  # specs are popped, not leaked
                self.assertNotIn("${param", json.dumps(playbook))

    def test_seeded_signal_truth_and_query_agree(self):
        manifest = self.materialize("http-error-regression", 135)
        incident = manifest["parameters"]["incident"]
        signal = manifest["scenario"]["provisioning"]["seeded_events"]["signal"]
        playbook = self.server.load_manifest_definition(manifest, "playbook")
        isolate = next(goal for goal in playbook["goals"] if goal["id"] == "isolate")
        targeted, _ = self._isolate_target(isolate)

        self.assertEqual(signal["service"]["name"], incident["service"])
        self.assertEqual(signal["error"]["type"], incident["error_type"])
        # A whole-token substitution keeps the native int type for the status code.
        self.assertEqual(signal["http"]["response"]["status_code"], incident["status"])
        self.assertIsInstance(signal["http"]["response"]["status_code"], int)
        self.assertEqual(manifest["scenario"]["truth"]["answers"]["finding"], incident["finding"])
        # The demonstrated isolate action (a filter) checks the most common value of this run's decisive
        # field first: a healthy decoy, not the answer. The answer comes from the same field read inside the
        # server errors (the `where` step).
        self.assertIn(incident["signal_field"], targeted)
        self.assertIn(incident["decoy"], targeted)
        self.assertNotEqual(incident["decoy"], incident["finding"])
        where = next(goal for goal in playbook["goals"] if goal["id"] == "where")
        self.assertEqual(where["demonstration"]["evidence_focus"], {"kind": "top_values", "field": incident["signal_field"], "value": incident["finding"]})

    def test_the_most_common_value_is_healthy_and_not_where_the_errors_are_at_any_delay(self):
        """The server-errors pack starts from the most common value of the decisive field, the likeliest
        place for the errors, and teaches that it still has to be checked: every one of its requests
        succeeded, and once it is left out every server error shares the answer's value. Background traffic
        favours its endpoint (the pack's noise_lead), so it stays the most common value, by a clear margin,
        in any window from the recommended start to hours later. That holds for the whole window and for
        the newest 500 records, which Discover's Top values are counted from."""
        from datetime import datetime, timedelta
        evaluator = sys.modules["engine.evaluator"]
        for seed in range(24):
            manifest = self.materialize("http-error-regression", seed)
            incident = manifest["parameters"]["incident"]
            field = incident["signal_field"]
            documents = self.controller.generate_seeded_events(manifest) + self.controller._background_requests(manifest)
            created = datetime.fromisoformat(manifest["created_at"])
            start = evaluator.recommended_window_start(evaluator.incident_moments(manifest, 10))
            value = lambda document: self.controller._lookup_nested(document, field)
            for hours in (0, 1, 3, 6):
                window = [document for document in documents if start <= datetime.fromisoformat(document["@timestamp"]) <= created + timedelta(hours=hours)]
                decoy = [document for document in window if value(document) == incident["decoy"]]
                errors = [document for document in window if value(document) != incident["decoy"] and document["http"]["response"]["status_code"] >= 500]
                newest = sorted(window, key=lambda document: document["@timestamp"], reverse=True)[:500]
                with self.subTest(seed=seed, hours=hours):
                    self.assertTrue(decoy)
                    self.assertEqual({document["http"]["response"]["status_code"] for document in decoy}, {200})
                    self.assertEqual({value(document) for document in errors}, {incident["finding"]})
                    for sample in (window, newest):
                        (top, count), (_, runner_up) = Counter(value(document) for document in sample).most_common(2)
                        self.assertEqual(top, incident["decoy"])
                        self.assertGreaterEqual(count, 1.5 * runner_up)

    def test_change_failures_share_the_drawn_field_and_nothing_else(self):
        """The change pack teaches a general method: keep only the failures, scan every field for one
        that they all share, then check that the successes don't share it. Which field that is (the new
        version, one host, one endpoint) is drawn per run, so the method carries over and the field
        doesn't. The other two spread over several values the successes share, no successful request has
        the shared value, and the first page after the service filter shows both outcomes."""
        look = self.controller._lookup_nested
        for seed in range(30):
            manifest = self.materialize("deployment-version-regression", seed)
            incident, facet = manifest["parameters"]["incident"], manifest["parameters"]["facet"]
            documents = self.controller.generate_seeded_events(manifest)
            service_rows = [document for document in documents if document["service"]["name"] == incident["service"]]
            failed = [row for row in service_rows if row["event"]["outcome"] == "failure"]
            succeeded = [row for row in service_rows if row["event"]["outcome"] == "success"]
            newest_first = sorted(service_rows, key=lambda document: document["@timestamp"], reverse=True)
            with self.subTest(seed=seed, facet=facet["field"]):
                self.assertEqual({row["service"]["version"] for row in service_rows},
                                 {incident["new_version"], incident["current_version"], incident["legacy_version"]})
                self.assertEqual({look(row, facet["field"]) for row in failed}, {facet["value"]})
                self.assertNotIn(facet["value"], {look(row, facet["field"]) for row in succeeded})
                for field in {"service.version", "host.name", "url.path"} - {facet["field"]}:
                    self.assertGreaterEqual(len({look(row, field) for row in failed}), 2, field)
                    # What the failures don't share, the successes have too.
                    self.assertTrue({look(row, field) for row in failed} & {look(row, field) for row in succeeded}, field)
                self.assertEqual({row["http"]["response"]["status_code"] for row in failed}, {incident["status"]})
                self.assertEqual({row["http"]["response"]["status_code"] for row in succeeded}, {200})
                self.assertTrue(all(row["transaction"]["result"] == "HTTP 5xx" for row in failed))
                # A server names itself the same way in both fields that carry it.
                self.assertTrue(all(row["host"]["name"] == row["service"]["node"]["name"] for row in service_rows))
                # No log line names the shared value: the learner finds it in its field.
                self.assertTrue(all(facet["value"] not in row["message"] for row in service_rows))
                # The first page after the service filter shows both outcomes, so failures are a question.
                self.assertTrue({200, incident["status"]}.issubset({row["http"]["response"]["status_code"] for row in newest_first[:10]}))

            session = self.server.create_session({"manifest": manifest}, "demonstration")
            session["run_ready"] = True
            goals = session["playbook"]["goals"]
            self.assertEqual([goal["id"] for goal in goals], ["scope", "isolate", "failures", "inspect", "first", "contrast", "submit"])
            commands = {}
            for goal_id in ("isolate", "inspect", "first", "contrast"):
                session["completed_goals"] = {goal["id"] for goal in goals[:next(index for index, goal in enumerate(goals) if goal["id"] == goal_id)]}
                session["pending_command"] = None
                commands[goal_id] = self.server.next_command(session)
            with self.subTest(seed=seed, goal="steps"):
                self.assertEqual(commands["isolate"]["learning_focus"], ["http.response.status_code"])
                self.assertIn(str(incident["status"]), commands["isolate"]["evidence"])
                self.assertIn("200", commands["isolate"]["evidence"])
                # The scan rings all three candidates, whichever the failures share, and gives the shared
                # one the primary ring: the column set and the rings give nothing away before the result.
                self.assertEqual(commands["inspect"]["evidence_focus"], {
                    "kind": "field_cardinality",
                    "fields": ["service.version", "host.name", "url.path"],
                    "primary_field": facet["field"],
                })
                # It says why the other one-value rows don't count: our own filters put them there.
                self.assertIn("because we filtered", commands["inspect"]["evidence"])
                self.assertIn(".keyword", commands["inspect"]["evidence"])
                self.assertIn(facet["field"], commands["inspect"]["evidence"])
                self.assertNotIn(facet["value"], commands["inspect"]["narration"] + commands["inspect"]["evidence"])
                self.assertIn(facet["value"], commands["first"]["evidence"])
                self.assertEqual(commands["first"]["evidence_focus"], {"kind": "table_row", "field": facet["field"], "value": facet["value"]})
                self.assertIn(facet["value"], commands["contrast"]["evidence"])
                self.assertEqual(commands["contrast"]["evidence_focus"], {"kind": "columns", "fields": [facet["field"]]})

    def test_a_scenario_started_again_is_a_new_incident_in_every_value(self):
        """The launcher asks for a key whose run differs from the learner's last run of that scenario in
        every value drawn for it, so nothing filtered on last time (a client, a service, a version, a
        status) carries over and only the method does. The key still decides its run."""
        import random
        generator = random.Random(20261126)
        # Every scenario in the catalog, not only the ones the launcher lists today (the MVP track), so a
        # pack that joins the launcher, or a new one that forgets to draw its values, fails here.
        catalog = [entry["id"] for entry in json.loads((ROOT / "learning/catalog.json").read_text())["scenarios"]]
        self.assertTrue(set(LOG_HUNT_PACKS) < set(catalog))
        for pack in catalog:
            specs = self.template(pack).get("parameters") or {}
            for _ in range(25):
                previous = "-".join(generator.choice(words) for words in self.controller.KEY_WORDS) + "-11"
                key, fresh = self.controller.fresh_key_for(specs, [previous])
                with self.subTest(pack=pack, previous=previous):
                    self.assertTrue(fresh)
                    mine, last = self.controller.drawn_values(specs, key), self.controller.drawn_values(specs, previous)
                    self.assertTrue(mine)
                    self.assertEqual(mine.keys(), last.keys())
                    self.assertTrue(all(mine[path] != last[path] for path in mine), (mine, last))
                    self.assertEqual(self.controller.drawn_values(specs, key), mine)

    def test_values_that_belong_apart_are_drawn_apart(self):
        """Who an increase affects is not tied to one rejection reason, nor a service to one version or
        status: each is drawn on its own, so knowing one from an earlier run says nothing about the others."""
        pairs = {
            "auth-rejection-surge": ("incident.reason", "facet.value"),
            "deployment-version-regression": ("incident.service", "incident.status"),
            "discover-time-window": ("incident.route", "incident.status"),
            "schema-drift-data-quality": ("incident.service", "facet.value"),
        }
        for pack, (first, second) in pairs.items():
            seen = {}
            for seed in range(400):
                parameters = self.materialize(pack, seed)["parameters"]
                value = lambda dotted: self.controller._param_lookup(parameters, dotted)
                seen.setdefault(value(first), set()).add(value(second))
            with self.subTest(pack=pack):
                self.assertTrue(all(len(values) > 1 for values in seen.values()), seen)
        versions = {self.materialize("deployment-version-regression", seed)["parameters"]["incident"]["new_version"] for seed in range(200)}
        self.assertGreater(len(versions), 20)

    def test_specifics_and_required_filters_vary_across_seeds(self):
        for pack in LOG_HUNT_PACKS:
            findings, queries = set(), set()
            for seed in range(60):
                manifest = self.materialize(pack, seed)
                # What the learner must find: the time-window lesson's window is always "the last 15
                # minutes" around a randomized onset, so its run-specific facts are in the scope.
                answers = manifest["scenario"]["truth"]["answers"]
                findings.add((answers["finding"], answers["scope"]))
                playbook = self.server.load_manifest_definition(manifest, "playbook")
                isolate = next(goal for goal in playbook["goals"] if goal["id"] == "isolate")
                _, signature = self._isolate_target(isolate)
                queries.add(signature)
            with self.subTest(pack=pack):
                self.assertGreater(len(findings), 1, "findings should differ across seeds")
                if pack == "schema-drift-data-quality":
                    self.assertEqual(queries, {"schema.route_present: false"})
                elif pack == "rare-error-signature":
                    # Kept by the field's presence: the filter is the same every run, what it keeps is not.
                    self.assertEqual(queries, {json.dumps({"field": "error.type"})})
                else:
                    self.assertGreater(len(queries), 1, "the demonstrated narrowing should differ across seeds")

    def test_a_randomized_run_is_internally_consistent_and_solvable(self):
        # Drive the resolved playbook against the materialized (concrete) truth the way the
        # matrix drives static packs: the reference route must complete and score 100.
        for pack in LOG_HUNT_PACKS:
            for seed in (1, 7, 20260909):
                manifest = self.materialize(pack, seed)
                scenario = manifest["scenario"]
                playbook = self.server.load_manifest_definition(manifest, "playbook")
                rubric = self.server.load_manifest_definition(manifest, "rubric")
                session = {"manifest": manifest, "playbook": playbook, "rubric": rubric, "mode": "challenge",
                           "completed_goals": set(), "actions": [], "assistance": {"hints": 0, "demonstrated_steps": 0}}
                evidence = {"assertions": {item["id"]: True for item in scenario["truth"]["assertions"]}, "trace_services": 4}
                with self.subTest(pack=pack, seed=seed):
                    for goal in playbook["goals"]:
                        action = self.matrix.action_for(goal, scenario)
                        self.matrix.evaluate_action(session, action, evidence)
                        session["actions"].append({"action": action, "evaluation": {"meaningful": True}})
                        self.assertIn(goal["id"], session["completed_goals"])
                    # Clock answers are typed as Discover shows them; this browser is on UTC.
                    clock = {"manifest": manifest, "utc_offset_minutes": 0, "detected_offset_minutes": self.server.select_detected_offset(manifest)}
                    tokens = self.server.incident_clock(clock)
                    answers = {}
                    for key, value in scenario["truth"]["answers"].items():
                        for token, text in tokens.items():
                            value = value.replace(token, text) if isinstance(value, str) else value
                        answers[key] = value
                    session["answer"] = {**answers, "client_utc_offset_minutes": 0,
                                         "evidence_refs": [item["id"] for item in scenario["truth"]["assertions"]],
                                         "evidence": "The reference route established every declared assertion."}
                    feedback = self.matrix.score_session(session, evidence=evidence)
                    self.assertTrue(feedback["task_correct"])
                    self.assertEqual(feedback["total"], 100)

    def test_demonstration_copy_is_resolved_and_staged(self):
        catalog = json.loads((ROOT / "learning/catalog.json").read_text())
        for offset, entry in enumerate(catalog["scenarios"]):
            manifest = self.materialize(entry["id"], 135 + offset)
            session = self.server.create_session({"manifest": manifest}, "demonstration")
            session["run_ready"] = True
            session["utc_offset_minutes"] = 0
            goals = session["playbook"]["goals"]
            finding = self.server.substitute(manifest["scenario"]["truth"]["answers"]["finding"], session)
            conclusion = self.server.substitute(manifest["scenario"]["truth"]["answers"]["conclusion"], session)
            demonstrated = [
                item for item in goals
                if item["reference_action"]["command"] not in {"request_answer", "request_diagnosis"}
            ]

            for index, goal in enumerate(goals):
                session["completed_goals"] = {item["id"] for item in goals[:index]}
                session["pending_command"] = None
                command = self.server.next_command(session)
                with self.subTest(scenario=entry["id"], goal=goal["id"]):
                    self.assertNotIn("${", json.dumps(command))
                    if command["type"] == "show_debrief":
                        summary = command["value"]
                        answer = summary.get("answer", {})
                        # The debrief is a compact recap: a few lines that tell the investigation as a
                        # story ("we found the service, then the version that fails"), plus the graded
                        # answer shown as "Problem found". The lines name what kind of thing was found,
                        # never the value itself (that is the Problem found box's job), and join their
                        # clauses with commas and "and"/"so", never semicolons.
                        for check in summary["checks"]:
                            self.assertNotIn(";", check["detail"])
                            self.assertRegex(check["detail"], r"\b[Ww]e\b")
                            self.assertFalse(self.server.reveals_answer(check["detail"], [part for part in finding.split("–") if part]), check["detail"])
                        summary_copy = " ".join([
                            answer.get("conclusion", ""), answer.get("evidence", ""),
                            *(check["detail"] for check in summary["checks"]),
                        ])
                        # A clock-time finding ("14:05–14:12") reads "between 14:05 and 14:12" in prose.
                        self.assertTrue(all(part in summary_copy for part in finding.split("–")), finding)
                        # A short story of the investigation's big steps, not one line per click.
                        self.assertGreaterEqual(len(summary["checks"]), 3)
                        self.assertLessEqual(len(summary["checks"]), len(demonstrated))
                        self.assertEqual(summary["answer"]["conclusion"], conclusion)
                        self.assertLessEqual(len(summary["answer"]["conclusion"].split()), 25)
                        # Each check is a real one-line recap, not a stub — but no longer an essay.
                        self.assertTrue(all(len(check["detail"].split()) >= 4 for check in summary["checks"]))
                        if entry["id"] == "discover-time-window":
                            # The debrief still walks the derive-don't-presume flow: survey the status
                            # codes, filter to the observed one, then isolate the endpoint. The lines
                            # are plain language now, so assert the concept and the observed values
                            # rather than the raw field ids.
                            titles = [check["title"] for check in summary["checks"]]
                            self.assertEqual(titles, ["Time range", "Status codes", "Affected endpoint", "Confirming"])
                            status_check = next(check for check in summary["checks"] if check["title"] == "Status codes")
                            self.assertIn("status", status_check["detail"].lower())
                            endpoint_check = next(check for check in summary["checks"] if check["title"] == "Affected endpoint")
                            self.assertIn("endpoint", endpoint_check["detail"].lower())
                            onset, end = finding.split("–")
                            self.assertIn(f"spiked between {onset} and {end}", summary["answer"]["conclusion"])
                    else:
                        self.assertGreaterEqual(len(command["narration"].split()), 12)
                        if command["type"] == "set_time_range" or (
                            entry["id"] == "schema-drift-data-quality" and goal["id"] == "isolate"
                        ):
                            # These opening cards include the motivation directly before the action.
                            self.assertEqual(command["reasoning"], "")
                        else:
                            self.assertGreaterEqual(len(command["reasoning"].split()), 12)
                        self.assertGreaterEqual(len(command["evidence"].split()), 12)

            guided = self.server.create_session({"manifest": manifest}, "guided")
            guided["run_ready"] = True
            guided_command = self.server.next_command(guided)
            self.assertEqual(guided_command["narration"], self.server.substitute(goals[0]["narration"], guided))
            self.assertEqual(guided_command["reasoning"], "")
            self.assertEqual(guided_command["evidence"], "")

    def test_scope_window_tracks_the_noticed_offset_in_demonstration_and_guided_modes(self):
        """The coach starts its window at a fixed time tied to the incident, never a random long range.

        Exercise the real session path across every Discover-template pack and both coached modes. The
        start is a little before the window's reference moment (the report, a rollout, or a seeded rise)
        on a clock time a learner would type; the copy names the report's clock time, and only the
        bottom-out hint names the start.
        """
        from datetime import datetime, timedelta
        catalog = json.loads((ROOT / "learning/catalog.json").read_text())["scenarios"]
        discover_packs = [
            entry["id"] for entry in catalog
            if json.loads((ROOT / "learning/scenarios" / entry["id"] / "playbook.json").read_text()).get("extends") == "discover.json"
        ]
        self.assertIn("discover-time-window", discover_packs)
        self.assertIn("deployment-version-regression", discover_packs)
        for pack in discover_packs:
            for seed in range(20):
                for mode in ("demonstration", "guided"):
                    session = self.server.create_session({"manifest": self.materialize(pack, seed)}, mode)
                    session["run_ready"] = True
                    session["utc_offset_minutes"] = -60
                    scope = next(goal for goal in session["playbook"]["goals"] if goal["id"] == "scope")
                    command = self.server.next_command(session)
                    moments = self.server.incident_moments(session["manifest"], session["detected_offset_minutes"])
                    reference = self.server.window_reference(moments)
                    start = datetime.fromisoformat(command["value"]["from"].replace("Z", "+00:00"))
                    lead = (reference["at"] - start).total_seconds() / 60
                    local = lambda moment: f"{moment + timedelta(minutes=60):%H:%M}"
                    rendered_hints = self.server.substitute(scope["hints"], session)

                    with self.subTest(pack=pack, seed=seed, mode=mode):
                        self.assertEqual(command["value"]["to"], "now")
                        self.assertEqual(start.second, 0)
                        self.assertIn(local(start), rendered_hints[-1])
                        if "baseline" in moments:
                            # A pack that compares the incident with the usual level before it starts the
                            # window where that stretch begins, on a five-minute mark, well before the rise
                            # the briefing dates.
                            self.assertEqual(start.minute % 5, 0)
                            self.assertGreaterEqual((moments["baseline"] - start).total_seconds() / 60, 0)
                            self.assertLess((moments["baseline"] - start).total_seconds() / 60, 5)
                            self.assertGreaterEqual((moments["onset"] - start).total_seconds() / 60, 10)
                            self.assertIn(local(moments["onset"]), command["narration"])
                            if mode == "demonstration":
                                self.assertIn(local(start), command["narration"])
                            else:
                                self.assertFalse(self.server.reveals_answer(command["narration"], [local(start)]))
                                self.assertIn(local(start), command["walkthrough"]["narration"])
                            continue
                        self.assertEqual(start.minute % reference["step_minutes"], 0)
                        self.assertGreaterEqual(lead, reference["lead_minutes"])
                        self.assertLess(lead, reference["lead_minutes"] + reference["step_minutes"])
                        # Clock times read in the learner's own time, as Discover shows them.
                        self.assertIn(local(start), rendered_hints[-1])
                        self.assertFalse(self.server.reveals_answer(" ".join(rendered_hints[:-1]), [local(start)]))
                        self.assertIn(local(moments["noticed"]) if reference["key"] != "rollout" else local(moments["rollout"]), command["narration"])
                        if reference["key"] == "onset":
                            # The copy sends the learner to the histogram's rise; the report only says
                            # when the failures were noticed, which is after they began.
                            self.assertLess(moments["onset"], moments["noticed"])
                            self.assertIn("histogram", command["narration"])
                            self.assertIn("histogram", rendered_hints[0])
                            if mode == "demonstration":
                                # The demo must explain the visual estimate before it types the start.
                                self.assertIn("Looking at the histogram", command["narration"])
                                self.assertIn(local(start), command["narration"])
                                self.assertIn("fall back", command["narration"])
                                self.assertIn("probably the incident window", command["evidence"])
                        elif mode == "demonstration":
                            self.assertIn(local(start), command["narration"])
                            self.assertIn("five-minute mark", command["narration"])
                            self.assertEqual(command["reasoning"], "")
                        else:
                            # Guided practice states the moment and leaves the start to the learner;
                            # Show me's walkthrough names it.
                            self.assertFalse(self.server.reveals_answer(command["narration"], [local(start)]))
                            self.assertIn(local(start), command["walkthrough"]["narration"])
                            self.assertEqual(command["walkthrough"]["narration"],
                                             self.server.substitute(scope["demonstration"]["narration"], session))

    def test_a_fixed_start_keeps_reaching_the_incident_as_the_run_ages(self):
        """A start date reaches the incident however long the learner takes; "the last N minutes" set
        early stops reaching it as the clock moves on. Both are judged in absolute time on arrival."""
        from datetime import datetime, timedelta, timezone
        from unittest import mock
        manifest = self.materialize("discover-time-window", 3)
        onset = manifest["parameters"]["timing"]["onset"]
        for minutes_later in (0, 4, 25):
            manifest["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=minutes_later)).isoformat()
            session = self.server.create_session({"manifest": manifest}, "guided")
            session["run_ready"] = True
            start = self.server.substitute("${incident.window_start}", session)
            relative = f"now-{onset + 2}m"
            with self.subTest(minutes_later=minutes_later):
                for window, expected in ((start, True), (relative, minutes_later < 1)):
                    trial = self.server.create_session({"manifest": manifest}, "guided")
                    action = {"type": "time_range_changed", "sequence": 1, "run_id": trial["run_id"], "session_id": trial["id"],
                              "protocol_version": 2, "details": {"from": window, "to": "now"}}
                    with mock.patch.object(self.server, "action_evidence", return_value={"assertions": {}, "trace_services": 0}):
                        accepted = bool(self.server.record_action(trial, action)["goals_progressed"])
                    self.assertEqual(accepted, expected, window)

    def test_incident_window_is_a_bounded_rise_the_histogram_can_date(self):
        """The time-window lesson's answer must be in the data, not derived from the report.

        Its failures start before support noticed them and stop before seeding, so the histogram shows
        normal traffic either side of a rise; the recommended window opens a few minutes before that
        rise. The briefing names the user-facing symptom of the run's service, so a catalog incident
        is not reported as checkout.
        """
        from datetime import datetime, timedelta, timezone
        for seed in range(30):
            manifest = self.materialize("discover-time-window", seed)
            session = self.server.create_session({"manifest": manifest}, "demonstration")
            incident, timing = manifest["parameters"]["incident"], manifest["parameters"]["timing"]
            # Seeding counts back from the run's creation, the same instant the incident's clock times use.
            seeded_at = datetime.fromisoformat(manifest["created_at"])
            documents = self.controller.generate_seeded_events(manifest)
            failing = [document for document in documents if document["http"]["response"]["status_code"] == incident["status"]]
            ages = [(seeded_at - datetime.fromisoformat(document["@timestamp"])).total_seconds() / 60 for document in failing]
            scope = session["playbook"]["goals"][0]
            start = datetime.fromisoformat(self.server.substitute(scope["reference_action"]["arguments"], session)["from"].replace("Z", "+00:00"))
            onset_at = datetime.fromisoformat(manifest["created_at"]) - timedelta(minutes=timing["onset"])
            briefing = self.server.build_incident_briefing(session)
            with self.subTest(seed=seed):
                self.assertEqual(session["detected_offset_minutes"], timing["noticed"])
                self.assertTrue(timing["end"] < timing["noticed"] < timing["onset"])
                self.assertLessEqual(max(ages), timing["onset"])
                self.assertGreaterEqual(min(ages), timing["end"] - 0.1)
                self.assertGreaterEqual((onset_at - start).total_seconds(), 90)
                self.assertLess((onset_at - start).total_seconds(), 150)
                self.assertEqual(briefing["noticed_at"], self.server.iso_instant(datetime.fromisoformat(manifest["created_at"]) - timedelta(minutes=timing["noticed"])))
                self.assertIn(incident["headline"], briefing["headline"])
                self.assertIn(incident["journey"], briefing["summary"])
                self.assertNotIn("checkout", manifest["scenario"]["title"].lower())
                self.assertNotIn("${", json.dumps(briefing))

    # The incident's own failures in each log hunt (not the background, nor everyday rejections).
    INCIDENT_FAILURES = {
        "http-error-regression": lambda document, parameters: document["http"]["response"]["status_code"] >= 500,
        "rare-error-signature": lambda document, parameters: document["event"]["outcome"] == "failure",
        "auth-rejection-surge": lambda document, parameters: document.get("authentication", {}).get("rejection_reason") == parameters["incident"]["reason"],
        "deployment-version-regression": lambda document, parameters: document["event"]["outcome"] == "failure" and document["service"]["name"] == parameters["incident"]["service"],
        "log-pattern-noise-reduction": lambda document, parameters: document["event"]["outcome"] == "failure",
        "discover-time-window": lambda document, parameters: document["http"]["response"]["status_code"] == parameters["incident"]["status"],
        "schema-drift-data-quality": lambda document, parameters: document.get("schema", {}).get("route_present") is False,
    }

    def test_every_briefing_reports_the_problem_after_its_first_failure(self):
        """No report comes in before the problem it reports. In every log hunt the first failure falls in
        an earlier clock minute than the briefing's noticed time, so the table never shows a report at 14:12
        and the first failure at 14:12:40. The coach's recommended window holds that first failure, so the
        histogram it opens on shows when the failures began. A pack that reports only when the problem was
        noticed draws its timing with the first failure one minute before (``timing.first``), and seeds a
        failure at exactly that moment; its briefing's choices name the same noticed times."""
        from datetime import datetime, timedelta
        evaluator = sys.modules["engine.evaluator"]
        briefings = json.loads((ROOT / "learning/incident-briefings.json").read_text())["scenarios"]
        self.assertEqual(set(self.INCIDENT_FAILURES), set(LOG_HUNT_PACKS))
        for pack, failing in self.INCIDENT_FAILURES.items():
            timings = self.template(pack)["parameters"]["timing"]["choose"]
            self.assertEqual(sorted(briefings[pack]["observed_minutes_ago"]), sorted(timing["noticed"] for timing in timings), pack)
            for seed in range(24):
                manifest = self.materialize(pack, seed)
                created, timing = datetime.fromisoformat(manifest["created_at"]), manifest["parameters"]["timing"]
                failures = [datetime.fromisoformat(document["@timestamp"]) for document in self.controller.generate_seeded_events(manifest)
                            if failing(document, manifest["parameters"])]
                noticed = created - timedelta(minutes=self.server.select_detected_offset(manifest))
                first = min(failures)
                start = evaluator.recommended_window_start(evaluator.incident_moments(manifest, timing["noticed"]))
                minute = lambda moment: moment.replace(second=0, microsecond=0)
                with self.subTest(pack=pack, seed=seed):
                    self.assertLess(minute(first), minute(noticed))
                    self.assertLessEqual(start, first)
                    if "first" in timing and "rollout" not in timing:
                        self.assertEqual(first, created - timedelta(minutes=timing["first"]))
                        self.assertEqual(timing["first"], timing["noticed"] + 1)

    def test_the_release_comparison_charts_one_release_failing_from_its_rollout(self):
        """The release comparison charts each release's failure rate per minute (G-8). Its claims hold in
        every run: the new release's first request is at the rollout the briefing gives, before the report
        and in an earlier minute, and every request it serves fails. The old release serves in every minute
        of the hour, the rollout's included, and fails none. Both keep serving for ten minutes after the run
        was created, so a run prepared ahead, or a slow learner, still sees bars up to now."""
        from collections import defaultdict
        from datetime import datetime, timedelta
        pack = "esql-before-after-deploy"
        briefings = json.loads((ROOT / "learning/incident-briefings.json").read_text())["scenarios"]
        timings = self.template(pack)["parameters"]["timing"]["choose"]
        self.assertEqual(sorted(briefings[pack]["observed_minutes_ago"]), sorted(timing["noticed"] for timing in timings))
        minute = lambda moment: moment.replace(second=0, microsecond=0)
        for seed in range(24):
            manifest = self.materialize(pack, seed)
            parameters = manifest["parameters"]
            created, timing = datetime.fromisoformat(manifest["created_at"]), parameters["timing"]
            rollout = created - timedelta(minutes=timing["rollout"])
            noticed = created - timedelta(minutes=timing["noticed"])
            served = defaultdict(lambda: [0, 0])
            for document in self.controller.generate_seeded_events(manifest):
                if document["service"]["name"] != parameters["incident"]["service"]:
                    continue
                version, failed = document["service"]["version"], document["event"]["outcome"] == "failure"
                at = datetime.fromisoformat(document["@timestamp"])
                served[(minute(at), version)][0] += 1
                served[(minute(at), version)][1] += failed
                with self.subTest(seed=seed, version=version, at=at.isoformat()):
                    self.assertIn(version, {parameters["release"]["new"], parameters["release"]["current"]})
                    self.assertEqual(failed, version == parameters["release"]["new"])
                    if version == parameters["release"]["new"]:
                        self.assertGreaterEqual(at, rollout)
            new = sorted(moment for moment, version in served if version == parameters["release"]["new"])
            with self.subTest(seed=seed):
                self.assertEqual(new[0], minute(rollout))
                self.assertLess(minute(rollout), minute(noticed))
                for step in range(int((created + timedelta(minutes=10) - minute(rollout)).total_seconds() // 60)):
                    moment = minute(rollout) + timedelta(minutes=step)
                    self.assertGreater(served[(moment, parameters["release"]["new"])][0], 0, moment)
                for step in range(55):
                    moment = minute(created) - timedelta(minutes=step)
                    self.assertGreater(served[(moment, parameters["release"]["current"])][0], 0, moment)

    def test_every_log_hunt_filter_comes_from_a_value_a_survey_revealed(self):
        """No demonstrated filter may name a value the learner hasn't been shown on screen.

        Each pack reads a field's Top values before it filters on one of that field's values, and that
        filter (or the phrase it searches for) is the value the survey step rings — never one taken from
        the answer key. A pack may first narrow to the problem itself (the failed requests), with the +
        in event.outcome's Top values or a query for the failures, before it surveys. A filter for the
        field's presence names no value at all; the authentication pack first leaves the surveyed value
        out (its baseline step) and then turns that same pill around to include it.
        """
        for pack in ("discover-time-window", "rare-error-signature", "auth-rejection-surge", "log-pattern-noise-reduction"):
            for seed in range(12):
                manifest = self.materialize(pack, seed)
                playbook = self.server.load_manifest_definition(manifest, "playbook")
                goals = {goal["id"]: goal for goal in playbook["goals"]}
                order = [goal["id"] for goal in playbook["goals"]]
                survey = goals["survey"]
                first = goals[order[order.index("survey") + 1]]
                focus = survey["demonstration"]["evidence_focus"]
                with self.subTest(pack=pack, seed=seed):
                    self.assertEqual(order[0], "scope")
                    for step in order[1:order.index("survey")]:
                        self._assert_narrows_to_the_failures(goals[step])
                    self.assertLessEqual(order.index("survey"), 2)
                    self.assertIn(first["id"], {"isolate", "baseline", "warning"})
                    self.assertEqual(first["requires"], ["survey"])
                    if first["id"] == "baseline":
                        self.assertEqual(goals["isolate"]["requires"], ["baseline"])
                    self.assertEqual(survey["reference_action"], {"command": "open_field_statistics", "target": "kibana.field_list", "arguments": {"field": focus["field"]}})
                    for step in {first["id"]: first, "isolate": goals["isolate"]}.values():
                        self._assert_filter_names_the_survey(step, focus, manifest)
                    for phase in ("narration", "reasoning"):
                        self.assertNotIn(str(focus["value"]), survey["demonstration"][phase])

    def test_a_named_lead_comes_from_the_briefing(self):
        """The change pack starts from a lead the report gives (the service the change went to), not from
        the busiest value of a field. Its first filter names exactly that value, and the briefing the
        learner reads first shows it: in the lines the briefing dialog displays (summary, impact and the
        triage request), not only in a signal it keeps to itself. (The server-errors pack starts from the
        most common value instead; see test_the_most_common_value_is_healthy_and_not_where_the_errors_are_at_any_delay.)"""
        leads = {"deployment-version-regression": lambda incident: ("service.name", incident["service"])}
        for pack, lead in leads.items():
            for seed in range(12):
                manifest = self.materialize(pack, seed)
                session = self.server.create_session({"manifest": manifest}, "guided")
                goals = session["playbook"]["goals"]
                field, value = lead(manifest["parameters"]["incident"])
                briefing = self.server.build_incident_briefing(session)
                triage = [signal["value"] for signal in briefing["signals"] if signal["label"].lower() == "triage request"]
                shown = " ".join([briefing["summary"], briefing["impact"], *triage])
                isolate = goals[1]
                with self.subTest(pack=pack, seed=seed):
                    self.assertEqual([goal["id"] for goal in goals[:2]], ["scope", "isolate"])
                    self.assertEqual(isolate["requires"], ["scope"])
                    arguments = isolate["reference_action"]["arguments"]
                    self.assertEqual((arguments["field"], arguments["value"]), (field, value))
                    self.assertIn(str(value), shown)

    def _assert_narrows_to_the_failures(self, step):
        action = step["reference_action"]
        if action["command"] == "filter_top_value":
            self.assertEqual(action["arguments"], {"field": "event.outcome", "value": "failure", "negate": False})
        else:
            self.assertEqual(action, {"command": "enter_kql", "target": "kibana.query_bar", "arguments": "event.outcome: failure"})

    def _assert_filter_names_the_survey(self, step, focus, manifest):
        arguments = step["reference_action"]["arguments"]
        if isinstance(arguments, dict):
            self.assertEqual(arguments["field"], focus["field"])
            if "value" in arguments:
                self.assertEqual(str(arguments["value"]), str(focus["value"]))
            else:
                self.assertEqual(step["reference_action"]["command"], "filter_field_present")
        else:
            # A query may only name what was on screen: the surveyed value, or a phrase of the
            # ringed line when it searches for (or leaves out) that line.
            fragment = manifest["parameters"]["incident"].get("exclude_fragment")
            if fragment:
                self.assertIn(fragment, focus["value"])
                self.assertIn(f'{focus["field"]}: "{fragment}"', arguments)
            else:
                self.assertIn(f'{focus["field"]}: {focus["value"]}', arguments)

    def test_time_window_copy_names_the_incident_in_clock_times_for_every_variant(self):
        """The incident window is stated as the clock times Discover shows, for every timing variant;
        the full conclusion is reserved for the event-inspection card."""
        from datetime import datetime, timedelta
        timings = self.template("discover-time-window")["parameters"]["timing"]["choose"]
        for seed, timing in enumerate(timings):
            template = self.template("discover-time-window")
            template["parameters"]["timing"]["choose"] = [timing]
            manifest = self.controller.materialize(template, seed, run_id=f"run-window-{seed:05d}")
            session = {"run_id": manifest["run_id"], "manifest": manifest, "actions": [], "detected_offset_minutes": timing["noticed"], "utc_offset_minutes": 0}
            rendered = self.server.substitute(self.server.load_manifest_definition(manifest, "playbook"), session)
            created = datetime.fromisoformat(manifest["created_at"])
            onset, end = (f"{created - timedelta(minutes=timing[key]):%H:%M}" for key in ("onset", "end"))
            isolate = next(goal for goal in rendered["goals"] if goal["id"] == "isolate")
            inspect = next(goal for goal in rendered["goals"] if goal["id"] == "inspect")
            with self.subTest(timing=timing):
                # Drift notes keep ${action.*}, filled in from the learner's action when one fires.
                self.assertNotRegex(json.dumps(rendered), r"\$\{(?!action\.)")
                self.assertEqual(rendered["demonstration_summary"]["answer"]["finding"], f"{onset}–{end}")
                self.assertNotIn(f"spiked between {onset} and {end}", isolate["demonstration"]["evidence"])
                self.assertIn(f"spiked between {onset} and {end}", inspect["demonstration"]["evidence"])

    def test_deployment_first_appearance_is_the_first_request_with_the_shared_value(self):
        """The change, the first request with the shared value (a failure) and the report happen in that
        order, and the window the coach recommends starts before the change with the current release's
        traffic in view."""
        from datetime import datetime, timedelta
        for seed in range(18):
            manifest = self.materialize("deployment-version-regression", seed)
            incident, facet = manifest["parameters"]["incident"], manifest["parameters"]["facet"]
            moments = self.server.incident_moments(manifest, self.server.select_detected_offset(manifest))
            start = self.server.recommended_window_start(moments)
            documents = self.controller.generate_seeded_events(manifest)
            at = lambda document: datetime.fromisoformat(document["@timestamp"])
            new = sorted((document for document in documents if self.controller._lookup_nested(document, facet["field"]) == facet["value"]), key=at)
            old = [document for document in documents if document["service"].get("version") == incident["current_version"]]
            with self.subTest(seed=seed, facet=facet["field"]):
                self.assertTrue(start < moments["rollout"] < moments["first"] < moments["noticed"])
                self.assertEqual(at(new[0]), moments["first"])
                self.assertGreaterEqual((at(new[1]) - at(new[0])).total_seconds(), 20)
                self.assertTrue(all(document["http"]["response"]["status_code"] == incident["status"] for document in new))
                # The first_appearance evidence is that one request: with the shared value, at its time.
                self.assertEqual(sum(at(document) <= moments["first"] + timedelta(seconds=5) for document in new), 1)
                # The current release was serving before the change, inside the window, and kept serving.
                self.assertTrue(any(start <= at(document) < moments["rollout"] for document in old))
                self.assertTrue(any(at(document) > moments["first"] and document["http"]["response"]["status_code"] == 200 for document in old))

    def test_deployment_scope_takes_any_window_that_reaches_the_rollout(self):
        from datetime import timedelta
        from unittest import mock
        manifest = self.materialize("deployment-version-regression", 4)
        moments = self.server.incident_moments(manifest, self.server.select_detected_offset(manifest))
        # A fixed start or a relative window both count while they reach back before the rollout; one
        # that doesn't is explained in terms of the rollout.
        cases = (
            (self.server.iso_instant(moments["rollout"] - timedelta(minutes=3)), True),
            ("now-1h", True),
            (self.server.iso_instant(moments["rollout"] + timedelta(minutes=2)), False),
            ("now-5m", False),
        )
        for window, accepted in cases:
            session = self.server.create_session({"manifest": manifest}, "guided")
            action = {"type": "time_range_changed", "sequence": 1, "run_id": session["run_id"], "session_id": session["id"],
                      "protocol_version": 2, "actor": "learner", "details": {"from": window, "to": "now"}}
            with self.subTest(window=window), mock.patch.object(self.server, "action_evidence", return_value={"assertions": {}, "trace_services": 0}):
                evaluation = self.server.record_action(session, action)
                self.assertEqual("scope" in evaluation["goals_progressed"], accepted)
                if not accepted:
                    self.assertEqual((evaluation["outcome"], evaluation["reason_code"]), ("dead_end", "window_misses_incident"))
                    self.assertIn(f"after the rollout at {self.server.clock_text(moments['rollout'], session)}", evaluation["headline"])

    def test_a_window_that_ends_before_the_incident_misses_it(self):
        from datetime import timedelta
        manifest = self.materialize("discover-time-window", 2)
        session = self.server.create_session({"manifest": manifest}, "guided")
        onset = self.server.incident_moments(manifest, session["detected_offset_minutes"])["onset"]
        for start, end, expected in ((onset - timedelta(minutes=5), onset - timedelta(minutes=1), False),
                                     (onset - timedelta(minutes=5), onset + timedelta(minutes=1), True)):
            action = {"type": "time_range_changed", "details": {"from": self.server.iso_instant(start), "to": self.server.iso_instant(end)}}
            self.server.judge_window(session, action)
            with self.subTest(end=end):
                self.assertEqual(self.server.evaluate_action.__globals__["window_reaches_incident"](action["details"]), expected)

    def test_clock_answers_are_read_in_the_learners_time(self):
        """A stated time is compared with the moment as Discover showed it in the learner's browser."""
        from datetime import timedelta
        evaluator = self.server.evaluate_action.__globals__
        manifest = self.materialize("deployment-version-regression", 9)
        first = self.server.incident_moments(manifest)["first"]
        field = {"id": "first_seen", "kind": "clock", "at": "first"}
        for offset, stated, expected in ((-60, first + timedelta(minutes=60), True), (-60, first + timedelta(minutes=62), True),
                                         (-60, first + timedelta(minutes=64), False), (-60, first, False), (300, first - timedelta(minutes=300), True)):
            context = {"moment": first, "utc_offset_minutes": offset, "accepted": []}
            with self.subTest(offset=offset, stated=stated):
                self.assertEqual(evaluator["_answer_matches"](f"{stated:%H:%M}", None, field, context), expected)

    def test_briefing_states_each_moment_as_a_clock_time(self):
        from datetime import datetime, timedelta
        manifest = self.materialize("deployment-version-regression", 5)
        session = self.server.create_session({"manifest": manifest}, "guided")
        briefing = self.server.build_incident_briefing(session)
        created = datetime.fromisoformat(manifest["created_at"])
        timing = manifest["parameters"]["timing"]
        self.assertEqual(briefing["noticed_at"], self.server.iso_instant(created - timedelta(minutes=timing["noticed"])))
        self.assertEqual(briefing["timed_facts"], [{"text": "The change began rolling out at {time} ({ago}).",
                                                    "at": self.server.iso_instant(created - timedelta(minutes=timing["rollout"]))}])
        # The clock reads in the browser's time once it has said what that is, and says UTC until then.
        self.assertTrue(self.server.clock_text(created, {}).endswith(" UTC"))
        self.assertEqual(self.server.clock_text(created, {"utc_offset_minutes": -120}), f"{created + timedelta(minutes=120):%H:%M}")

    def test_every_mode_receives_the_same_seeded_incident_briefing(self):
        manifest = self.materialize("slow-payments", 424242)
        briefings = []
        for mode in ("demonstration", "guided", "challenge"):
            session = self.server.create_session({"manifest": manifest}, mode)
            briefing = self.server.build_incident_briefing(session)
            briefings.append(briefing)
            with self.subTest(mode=mode):
                self.assertEqual(briefing["message_type"], "incident_briefing")
                self.assertEqual(briefing["mode"], mode)
                self.assertEqual(briefing["duration_ms"], 30_000)
                self.assertIn(briefing["detected_offset_minutes"], [4, 6, 8])
                self.assertIn(briefing["source"]["key"], {"support", "pager", "synthetics", "monitoring"})
                self.assertEqual(len(briefing["signals"]), 3)
                self.assertNotIn("${", json.dumps(briefing))
        for key in ("headline", "summary", "impact", "signals", "source", "detected_offset_minutes"):
            self.assertEqual(briefings[0][key], briefings[1][key])
            self.assertEqual(briefings[1][key], briefings[2][key])

        sources = set()
        offsets = set()
        for seed in range(30):
            varied = self.server.build_incident_briefing(
                self.server.create_session({"manifest": self.materialize("slow-payments", seed)}, "guided")
            )
            sources.add(varied["source"]["key"])
            offsets.add(varied["detected_offset_minutes"])
        self.assertGreater(len(sources), 1)
        self.assertGreater(len(offsets), 1)


class AnswerFieldTests(unittest.TestCase):
    """Which field holds the answer is drawn per run, so learners carry the method over, not the field.

    In the packs that find what the failures share, every candidate field turns up across runs, the
    failures share only the drawn one, nothing the coach says before the scan names it, and the
    starting view shows every candidate as a column (Field statistics counts only the columns shown,
    so a missing one would give the answer away)."""

    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_fields", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server_fields", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"
        from contracts import expand_descriptor
        cls.expand = staticmethod(expand_descriptor)

    def materialize(self, pack, seed):
        template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
        return self.controller.materialize(template, seed, run_id=f"run-{seed:012d}")

    # The records the drawn field describes, and (where the pack checks it) the ones that must not have its value.
    RECORDS = {
        "deployment-version-regression": (
            lambda document, parameters: document["service"]["name"] == parameters["incident"]["service"] and document["event"]["outcome"] == "failure",
            lambda document, parameters: document["service"]["name"] == parameters["incident"]["service"] and document["event"]["outcome"] == "success"),
        "auth-rejection-surge": (
            lambda document, parameters: (document.get("authentication") or {}).get("rejection_reason") == parameters["incident"]["reason"],
            None),
        "schema-drift-data-quality": (
            lambda document, parameters: (document.get("schema") or {}).get("route_present") is False,
            lambda document, parameters: (document.get("schema") or {}).get("route_present") is True),
    }

    def test_every_declared_field_holds_the_answer_in_some_run(self):
        self.assertEqual(set(self.RECORDS), set(FIELD_SCAN_PACKS))
        for pack, spec in FIELD_SCAN_PACKS.items():
            drawn = {self.materialize(pack, seed)["parameters"]["facet"]["field"] for seed in range(60)}
            with self.subTest(pack=pack):
                self.assertEqual(drawn, set(spec["fields"]))
        # The server-errors pack names the field it surveys (its lesson is the healthy busiest value), but
        # which field that is changes too: endpoint, service, request method or browser.
        fields = {self.materialize("http-error-regression", seed)["parameters"]["incident"]["signal_field"] for seed in range(80)}
        self.assertEqual(fields, {"url.path", "service.name", "http.request.method", "user_agent.name"})

    def test_the_records_share_the_drawn_field_and_no_other(self):
        look = self.controller._lookup_nested
        for pack, (records, other_side) in self.RECORDS.items():
            for seed in range(24):
                manifest = self.materialize(pack, seed)
                parameters, facet = manifest["parameters"], manifest["parameters"]["facet"]
                documents = self.controller.generate_seeded_events(manifest)
                shared = [document for document in documents if records(document, parameters)]
                with self.subTest(pack=pack, seed=seed, field=facet["field"]):
                    self.assertGreaterEqual(len(shared), 20)
                    self.assertEqual({look(document, facet["field"]) for document in shared}, {facet["value"]})
                    for field in set(FIELD_SCAN_PACKS[pack]["fields"]) - {facet["field"]}:
                        self.assertGreaterEqual(len({look(document, field) for document in shared}), 2, field)
                    if other_side:
                        others = [document for document in documents if other_side(document, parameters)]
                        self.assertTrue(others)
                        self.assertNotIn(facet["value"], {look(document, facet["field"]) for document in others})
                    # The answer is read from its field, never from a log line that spells it out.
                    self.assertTrue(all(facet["value"] not in document.get("message", "") for document in shared))
                    truth = manifest["scenario"]["truth"]
                    finding = truth["answers"]["finding"] if pack != "auth-rejection-surge" else truth["answers"]["scope"]
                    self.assertEqual(finding, f'{facet["field"]}: {facet["value"]}')

    def test_nothing_names_the_drawn_field_before_the_scan_shows_it(self):
        """Every card, hint and drift note before the step that reveals the field is field-agnostic, as
        are that step's own card and early hints: only its result (and the bottom-out hint, which counts
        as being shown) names the field. Copy may list every candidate at once, never one alone."""
        copy_keys = ("title", "concept", "narration", "reasoning", "evidence")
        for pack, spec in FIELD_SCAN_PACKS.items():
            raw = self.expand(ROOT / "learning", "playbook", json.loads((ROOT / "learning/scenarios" / pack / "playbook.json").read_text()))
            order = [goal["id"] for goal in raw["goals"]]
            reveal = order.index(spec["reveal"])
            for index, goal in enumerate(raw["goals"][:reveal + 1]):
                demonstration = goal.get("demonstration", {})
                texts = [goal.get(key, "") for key in copy_keys] + [demonstration.get(key, "") for key in ("narration", "reasoning")]
                texts += goal.get("hints", [])[:-1] if index == reveal else goal.get("hints", [])
                texts += [drift["note"] for drift in goal.get("drifts", [])]
                if index < reveal:
                    texts += [demonstration.get("evidence", ""), json.dumps(demonstration.get("evidence_focus") or {})]
                with self.subTest(pack=pack, goal=goal["id"]):
                    for text in texts:
                        self.assertNotIn("${param.facet.", text)
            self.assertIn("${param.facet.field}", raw["goals"][reveal]["demonstration"]["evidence"])
            for seed in range(12):
                manifest = self.materialize(pack, seed)
                field = manifest["parameters"]["facet"]["field"]
                for mode in ("demonstration", "guided"):
                    session = self.server.create_session({"manifest": manifest}, mode)
                    goals = session["playbook"]["goals"][:reveal + 1]
                    for index, goal in enumerate(goals):
                        demonstration = goal.get("demonstration", {})
                        hints = goal.get("hints", [])[:-1] if index == reveal else goal.get("hints", [])
                        shown = [goal.get(key, "") for key in copy_keys] + [demonstration.get("narration", ""), demonstration.get("reasoning", ""), *hints]
                        for text in self.server.substitute(shown, session):
                            if field in text:
                                with self.subTest(pack=pack, seed=seed, mode=mode, goal=goal["id"]):
                                    self.assertTrue(all(candidate in text for candidate in spec["fields"]), text)

    def test_the_debrief_shows_every_part_of_the_answer(self):
        """The demonstration's debrief is a compact recap whose "Problem found" is the run's conclusion, so
        the conclusion (with the debrief's lines) must show every part of the finding: a drawn field's name
        as well as its value. The browser audit (scenario-recorder/coach-audit.mjs) checks the same facts
        the same way: each number, clock time or name, a slashed name by its parts."""
        import re
        stop = {"between", "with", "from", "that", "this", "than", "only", "their"}

        def missing(value, text):
            shown = text.lower()
            tokens = [token for token in dict.fromkeys(re.findall(r"\d+(?:[.:]\d+)*|[a-z][\w.@/-]{3,}", str(value).lower())) if token not in stop]
            present = lambda token: token in shown or ("/" in token and all(part in shown for part in token.split("/") if len(part) > 2))
            return [token for token in tokens if not present(token)]

        for entry in json.loads((ROOT / "learning/catalog.json").read_text())["scenarios"]:
            for seed in range(8):
                session = self.server.create_session({"manifest": self.materialize(entry["id"], seed)}, "demonstration")
                session["utc_offset_minutes"] = 0
                summary = self.server.substitute(session["playbook"]["demonstration_summary"], session)
                shown = " ".join([summary["title"], summary["answer"]["conclusion"], *(f'{check["title"]} {check["detail"]}' for check in summary["checks"])])
                with self.subTest(pack=entry["id"], seed=seed):
                    self.assertEqual(missing(summary["answer"]["finding"], shown), [], summary["answer"]["finding"])

    def test_the_starting_view_shows_every_candidate_as_a_column(self):
        for pack, spec in FIELD_SCAN_PACKS.items():
            path = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())["starting_view"]["path"]
            columns = path.split("columns:!(", 1)[1].split(")", 1)[0].replace("'", "").split(",")
            with self.subTest(pack=pack):
                self.assertTrue(set(spec["fields"]) <= set(columns), columns)
                playbook = self.expand(ROOT / "learning", "playbook", json.loads((ROOT / "learning/scenarios" / pack / "playbook.json").read_text()))
                scan = next(goal for goal in playbook["goals"] if goal["id"] == spec["reveal"])
                self.assertEqual(scan["reference_action"]["command"], "show_field_statistics")
                self.assertEqual(set(scan["reference_action"]["arguments"]["fields"]), set(spec["fields"]))
                self.assertEqual(scan["demonstration"]["evidence_focus"]["primary_field"], "${param.facet.field}")


if __name__ == "__main__":
    unittest.main()


class AnswerGradingTests(unittest.TestCase):
    """Challenge answers are graded on the facts they state, the way a reviewer would read them."""

    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_grading", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server_grading", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"
        cls.evaluator = sys.modules["engine.evaluator"]

    def session(self, pack, seed, created_minutes_ago=0):
        from datetime import datetime, timedelta, timezone
        manifest = self.controller.materialize(json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text()), seed, run_id=f"run-{seed:012d}")
        manifest["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=created_minutes_ago)).isoformat()
        session = self.server.create_session({"manifest": manifest}, "challenge")
        session["completed_goals"] = {goal["id"] for goal in session["playbook"]["goals"]}
        return session

    def grade(self, session, **answer):
        session["answer"] = answer
        evidence = {"assertions": {item["id"]: True for item in session["manifest"]["scenario"]["truth"]["assertions"]}}
        feedback = self.server.score_session(session, evidence=evidence)
        return {item["id"]: item["correct"] for item in feedback["answer_review"]}, feedback

    def clock(self, moment, minutes=0):
        from datetime import timedelta
        return f"{moment + timedelta(minutes=minutes):%H:%M}"

    def test_incident_window_is_graded_against_when_the_rise_happened(self):
        session = self.session("discover-time-window", 3)
        incident = session["manifest"]["parameters"]["incident"]
        start, end = self.evaluator.incident_bounds(session["manifest"])
        conclusion = f"{incident['service']} errors spiked from {self.clock(start)} to {self.clock(end)}"
        results, feedback = self.grade(session, finding=f"{self.clock(start, 1)}–{self.clock(end, 1)}", status=f"HTTP {incident['status']}",
                                       route=incident["route"], scope=f"the {incident['service']} service", conclusion=conclusion,
                                       evidence="Top values and one expanded request.", client_utc_offset_minutes=0)
        self.assertTrue(all(results.values()), results)
        self.assertTrue(feedback["task_correct"])
        # No internal assertion ids were cited: evidence the learner reached in Kibana still counts.
        self.assertEqual(feedback["components"]["evidence_quality"], 20)
        self.assertEqual(next(item for item in feedback["answer_review"] if item["id"] == "finding")["expected"],
                         f"{self.clock(start)}–{self.clock(end)}")
        for wrong in (f"{self.clock(start, -6)}–{self.clock(end)}", f"{self.clock(start)}–{self.clock(end, -4)}", "recently"):
            with self.subTest(finding=wrong):
                self.assertFalse(self.grade(session, finding=wrong, client_utc_offset_minutes=0)[0]["finding"])
        # Discover shows local time: the same instant read in UTC+2 is a different clock reading.
        self.assertTrue(self.grade(session, finding=f"{self.clock(start, 120)} to {self.clock(end, 120)}", client_utc_offset_minutes=-120)[0]["finding"])
        self.assertTrue(self.grade(session, finding="the last 15 minutes")[0]["finding"])
        self.assertFalse(self.grade(session, finding="the last hour")[0]["finding"])

    def test_a_relative_window_is_judged_when_it_is_submitted(self):
        # Twenty minutes later "the last 15 minutes" no longer reaches back to the onset.
        session = self.session("discover-time-window", 3, created_minutes_ago=20)
        onset = session["manifest"]["parameters"]["timing"]["onset"]
        self.assertFalse(self.grade(session, finding="last 15 minutes")[0]["finding"])
        self.assertTrue(self.grade(session, finding=f"last {onset + 21} minutes")[0]["finding"])

    def test_values_are_matched_as_words_and_conclusions_by_the_facts_they_state(self):
        for seed in range(40):
            session = self.session("http-error-regression", seed)
            incident = session["manifest"]["parameters"]["incident"]
            if incident["finding"] == "/api/orders/refund":
                break
        results, _ = self.grade(session, finding="the /api/orders/refund endpoint", scope=f"{incident['status']}s",
                                conclusion=f"Refund calls fail with {incident['error_type']} on /api/orders/refund since the release.")
        self.assertTrue(all(results.values()), results)
        self.assertFalse(self.grade(session, finding="/api/orders")[0]["finding"])
        self.assertFalse(self.grade(session, finding="/api/orders, /api/orders/refund or /checkout")[0]["finding"])
        self.assertFalse(self.grade(session, conclusion="Something regressed after the release.")[0]["conclusion"])
        self.assertFalse(self.grade(session, conclusion=f"{incident['error_type']} is failing.")[0]["conclusion"])


class StepCheckTests(unittest.TestCase):
    """A step completes on the right evidence, not on any action that touches the right field."""

    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_checks", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server_checks", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"
        cls.matrix = load_module("scenario_matrix_checks", ROOT / "scripts/test-scenario-matrix.py")

    def at_step(self, pack, seed, step_id):
        manifest = self.controller.materialize(json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text()), seed, run_id=f"run-{seed:012d}")
        session = self.server.create_session({"manifest": manifest}, "guided")
        goals = session["playbook"]["goals"]
        session["completed_goals"] = {goal["id"] for goal in goals[:[goal["id"] for goal in goals].index(step_id)]}
        evidence = {"assertions": {item["id"]: True for item in manifest["scenario"]["truth"]["assertions"]}}
        return session, next(goal for goal in goals if goal["id"] == step_id), evidence

    def completes(self, session, evidence, step_id, action):
        trial = {**session, "completed_goals": set(session["completed_goals"])}
        return step_id in self.server.evaluate_action(trial, action, evidence)["goals_progressed"]

    def test_a_filter_step_needs_the_observed_value_not_just_the_field(self):
        for pack in LOG_HUNT_PACKS:
            for seed in (2, 9):
                session, isolate, evidence = self.at_step(pack, seed, "isolate")
                reference = self.matrix.action_for(isolate, session["manifest"]["scenario"])
                field = next(validator for route in isolate["accepts"] for validator in route["validators"]
                             if validator["kind"] in {"query_contains", "filter_contains", "filter_excludes"})
                field = (field.get("fields") or [field.get("field")])[0]
                with self.subTest(pack=pack, seed=seed):
                    self.assertTrue(self.completes(session, evidence, "isolate", reference))
                    for wrong in ({"type": "query_submitted", "details": {"query": f'{field}: "something-else"'}},
                                  {"type": "filter_added", "details": {"field": field, "value": "something-else", "negate": False}},
                                  {"type": "filter_added", "details": {"field": "event.outcome", "value": "success", "negate": True}}):
                        self.assertFalse(self.completes(session, evidence, "isolate", wrong), wrong)

    def test_checking_one_event_means_opening_one(self):
        """Opening one event checks the evidence; the packs that find which field the failures share
        check it by scanning every field at once, and only that scan completes the step."""
        for pack in LOG_HUNT_PACKS:
            session, _inspect, evidence = self.at_step(pack, 4, "inspect")
            with self.subTest(pack=pack):
                for action_type in ("column_removed", "field_statistics_opened", "field_inspected"):
                    self.assertFalse(self.completes(session, evidence, "inspect", {"type": action_type, "details": {"field": "message"}}))
                if pack in FIELD_SCAN_PACKS:
                    self.assertTrue(self.completes(session, evidence, "inspect", {"type": "field_statistics_opened", "details": {"view": "field_statistics"}}))
                    self.assertFalse(self.completes(session, evidence, "inspect", {"type": "document_expanded", "details": {}}))
                else:
                    # Guided practice asks for the evidence pinned in the open event, as the demonstration
                    # leaves it; opening one isn't enough on its own.
                    self.assertFalse(self.completes(session, evidence, "inspect", {"type": "document_expanded", "details": {}}))
                    self.assertTrue(self.completes(session, evidence, "inspect", {"type": "field_pinned", "details": {"pinned": _inspect["pinned_fields"]}}))


class ChallengeModeTests(unittest.TestCase):
    """A challenge is the learner's own investigation, scored only in its debrief."""

    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_challenge", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server_challenge", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"

    def test_the_answer_form_is_open_from_the_start_and_progress_stays_private(self):
        from unittest import mock
        for pack in LOG_HUNT_PACKS:
            manifest = self.controller.materialize(json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text()), 5, run_id="run-000000000005")
            session = self.server.create_session({"manifest": manifest}, "challenge")
            session["run_ready"] = True
            command = self.server.next_command(session)
            with self.subTest(pack=pack):
                self.assertIn(command["type"], {"request_answer", "request_diagnosis"})
                self.assertFalse(session["completed_goals"])
                self.assertFalse(session["policy"]["allow_hints"])
                scope = session["playbook"]["goals"][0]
                action = {"type": "time_range_changed", "sequence": 1, "run_id": session["run_id"], "session_id": session["id"],
                          "protocol_version": 2, "details": {**self.server.substitute(scope["reference_action"]["arguments"], session), "from_minutes": 60}}
                with mock.patch.object(self.server, "action_evidence", return_value={"assertions": {}, "trace_services": 0}):
                    evaluation = self.server.record_action(session, action)
                # The step is recorded for the debrief, but the coach is told nothing about it.
                self.assertEqual(evaluation["goals_progressed"], ["scope"])
                self.assertEqual(self.server.learner_evaluation(session, evaluation), {"outcome": "recorded", "goals_progressed": [], "meaningful": False})
                self.assertFalse({"completed_goals", "step", "step_count"} & set(self.server.learner_session(session)))
                self.assertEqual(self.server.next_command(session)["command_id"], command["command_id"])
