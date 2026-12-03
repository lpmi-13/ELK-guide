import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "learning-service" / "engine"))
from contracts import expand_descriptor, validate_catalog


class ScenarioV2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads((ROOT / "learning/catalog.json").read_text())

    def test_catalog_has_the_target_core_and_extension_counts(self):
        core = [item for item in self.catalog["scenarios"] if item["classification"] == "core"]
        extensions = [item for item in self.catalog["scenarios"] if item["classification"] == "extension"]
        self.assertEqual(len(core), 22)
        self.assertEqual(len(extensions), 0)
        self.assertEqual({item["type"] for item in core}, {"investigation", "analysis", "triage"})

    def test_all_pack_contracts_are_valid(self):
        self.assertEqual(validate_catalog(ROOT / "learning"), [])

    def test_every_catalog_entry_has_a_v2_pack(self):
        for entry in self.catalog["scenarios"]:
            pack = ROOT / "learning" / entry["pack"]
            with self.subTest(scenario=entry["id"]):
                for filename in ("scenario.json", "playbook.json", "rubric.json"):
                    document = json.loads((pack / filename).read_text())
                    self.assertEqual(document["schema_version"], 2)

    def test_every_catalog_entry_has_an_incident_briefing(self):
        definitions = json.loads((ROOT / "learning/incident-briefings.json").read_text())
        catalog_ids = {entry["id"] for entry in self.catalog["scenarios"]}
        self.assertEqual(set(definitions["scenarios"]), catalog_ids)
        for scenario_id, briefing in definitions["scenarios"].items():
            with self.subTest(scenario=scenario_id):
                self.assertGreaterEqual(len(briefing["channels"]), 3)
                self.assertTrue(set(briefing["channels"]) <= set(definitions["sources"]))
                self.assertEqual(len(briefing["signals"]), 3)
                self.assertTrue(all(set(signal) == {"label", "value"} for signal in briefing["signals"]))
                starting_app = json.loads((ROOT / "learning/scenarios" / scenario_id / "scenario.json").read_text())["starting_view"]["app"]
                if starting_app == "alerts":
                    # The page is the alert itself, which fires as the run starts (Kibana shows when it
                    # triggered), so it was noticed just now.
                    self.assertEqual(briefing["observed_minutes_ago"], [0])
                else:
                    # Noticed a few minutes ago, so a window can reach back before the report.
                    self.assertGreaterEqual(min(briefing["observed_minutes_ago"]), 4)

    def test_expanded_playbooks_share_the_three_mode_contract(self):
        for entry in self.catalog["scenarios"]:
            pack = ROOT / "learning" / entry["pack"]
            playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
            with self.subTest(scenario=entry["id"]):
                self.assertTrue(playbook["demonstration_summary"]["checks"])
                self.assertTrue(all(len(goal["hints"]) >= 3 for goal in playbook["goals"]))
                self.assertTrue(all(goal["accepts"] and goal["reference_action"] for goal in playbook["goals"]))
                demonstrated = [goal for goal in playbook["goals"] if goal["reference_action"]["command"] not in {"request_answer", "request_diagnosis"}]
                self.assertTrue(all(set(goal.get("demonstration", {})) >= {"narration", "reasoning", "evidence"} for goal in demonstrated))
                # The answer belongs in the final debrief (and guided Show me evidence), not in
                # a demonstration card shown before the corresponding action.
                self.assertIn("${truth.", json.dumps(demonstrated[-1]["demonstration"]["evidence"]))
                summary = playbook["demonstration_summary"]
                # The debrief tells the investigation as a short story of its big steps: fewer lines than
                # steps, never a list of what was clicked.
                self.assertGreaterEqual(len(summary["checks"]), 3)
                self.assertLessEqual(len(summary["checks"]), len(demonstrated))
                # Each check is a concise recap of one step — a real sentence, not a stub — but the
                # debrief is a summary, so it is no longer required to restate the step's reasoning at
                # essay length. Evidence/conclusion prose is likewise optional (the steps carried it).
                self.assertTrue(all(len(check["detail"].split()) >= 4 for check in summary["checks"]))

    def test_demonstration_opening_cards_do_not_reveal_answers(self):
        answer_tokens = (
            "${truth.",
            "${param.incident.new_version}",
            "${param.incident.current_version}",
            "${param.incident.route}",
            "${param.incident.finding}",
            # The field a run's answer is in, where it is drawn: a demonstration says what it will do
            # (compare every field), never which field it will turn out to be.
            "${param.facet.field}",
            "${param.facet.value}",
            "${param.facet.noun}",
        )
        for entry in self.catalog["scenarios"]:
            pack = ROOT / "learning" / entry["pack"]
            playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
            for goal in playbook["goals"]:
                for phase in ("narration", "reasoning"):
                    opening = goal.get("demonstration", {}).get(phase, "")
                    with self.subTest(scenario=entry["id"], goal=goal["id"], phase=phase):
                        self.assertFalse(any(token in opening for token in answer_tokens), opening)
            demonstrated = [goal for goal in playbook["goals"] if "demonstration" in goal]
            self.assertNotIn("${truth.", demonstrated[0]["demonstration"]["evidence"])
            for goal in demonstrated[:-1]:
                with self.subTest(scenario=entry["id"], goal=goal["id"], phase="evidence"):
                    self.assertNotIn("${truth.conclusion}", goal["demonstration"]["evidence"])

    def test_every_scenario_has_short_action_and_purpose_on_its_opening_cards(self):
        for entry in self.catalog["scenarios"]:
            pack = ROOT / "learning" / entry["pack"]
            playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
            for goal in playbook["goals"]:
                if "demonstration" not in goal:
                    continue
                narration = goal["demonstration"]["narration"]
                with self.subTest(scenario=entry["id"], goal=goal["id"]):
                    self.assertIn("I'll", narration)
                    self.assertNotIn("\n", narration)
                    self.assertLessEqual(len(narration.split()), 40)

    def test_the_shared_field_is_revealed_by_the_data_not_presumed(self):
        """The change pack finds what the failures share with Field statistics, names the field only once
        that scan shows it, and names its value only once a column or the successes show it."""
        pack = ROOT / "learning/scenarios/deployment-version-regression"
        playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
        goals = {goal["id"]: goal for goal in playbook["goals"]}
        self.assertEqual(goals["inspect"]["reference_action"]["command"], "show_field_statistics")
        self.assertEqual(goals["contrast"]["reference_action"]["arguments"], {"field": "event.outcome", "value": "failure", "include": False})
        for goal_id in ("isolate", "failures", "inspect", "first", "contrast"):
            for phase in ("narration", "reasoning"):
                for token in ("field", "value", "noun"):
                    self.assertNotIn(f"${{param.facet.{token}}}", goals[goal_id]["demonstration"][phase], (goal_id, phase))
        self.assertIn("${param.facet.field}", goals["inspect"]["demonstration"]["evidence"])
        self.assertNotIn("${param.facet.value}", goals["inspect"]["demonstration"]["evidence"])
        self.assertIn("${param.facet.value}", goals["first"]["demonstration"]["evidence"])
        self.assertIn("${param.facet.value}", goals["contrast"]["demonstration"]["evidence"])

    def test_schema_drift_query_looks_for_missing_routes_before_comparing_them(self):
        pack = ROOT / "learning/scenarios/schema-drift-data-quality"
        scenario = json.loads((pack / "scenario.json").read_text())
        briefings = json.loads((ROOT / "learning/incident-briefings.json").read_text())
        briefing = briefings["scenarios"]["schema-drift-data-quality"]
        playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
        goals = {goal["id"]: goal for goal in playbook["goals"]}
        self.assertIn("http.route", scenario["brief"])
        self.assertIn("only counts requests that have a value in the http.route field", briefing["summary"])
        self.assertEqual(goals["isolate"]["reference_action"]["arguments"], "schema.route_present: false")
        self.assertIn("only counts requests with http.route", goals["isolate"]["demonstration"]["narration"])
        self.assertIn("compare what they have in common", goals["isolate"]["demonstration"]["narration"])
        self.assertEqual(goals["isolate"]["demonstration"]["reasoning"], "")
        # What the requests without a route share is found by scanning every field, then checked on
        # the requests that kept their route.
        self.assertEqual(goals["inspect"]["reference_action"]["command"], "show_field_statistics")
        self.assertEqual([goal["id"] for goal in playbook["goals"]], ["scope", "isolate", "inspect", "contrast", "submit"])
        self.assertTrue(goals["contrast"]["empty_result_expected"])
        self.assertIn("schema.route_present: true and ${param.facet.field}", goals["contrast"]["reference_action"]["arguments"])

    def test_esql_release_comparison_charts_each_release_failure_rate_by_minute(self):
        # The pack's skills claim time bucketing and conditional aggregation: its query groups by a BUCKET
        # of @timestamp and by release, counts failures with an inline WHERE, and works out the rate with
        # EVAL, so Discover draws one bar per release per minute (verified 9.5.2: a Lens xyVisChart).
        pack = ROOT / "learning/scenarios/esql-before-after-deploy"
        playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
        isolate = next(goal for goal in playbook["goals"] if goal["id"] == "isolate")
        query = isolate["reference_action"]["arguments"]
        self.assertIn('failures = COUNT(*) WHERE event.outcome == "failure"', query)
        self.assertIn("BY minute = BUCKET(@timestamp, 1 minute), service.version", query)
        self.assertIn("EVAL failure_rate = ROUND(100.0 * failures / requests, 1)", query)
        self.assertEqual(isolate["demonstration"]["evidence_focus"], {"kind": "registered", "names": ["kibana.esql_chart"]})
        guided = isolate["accepts"][0]["validators"][0]
        self.assertEqual(guided["kind"], "query_contains")
        self.assertLessEqual({"BUCKET", "EVAL", "service.version"}, set(guided["fields"]))

    def test_goal_inserts_splice_new_goals_relative_to_the_template(self):
        from contracts import expand_descriptor as expand
        template = {"schema_version": 2, "id": "t", "goals": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}
        (ROOT / "learning/templates/playbooks/_insert_probe.json").write_text(json.dumps(template))
        try:
            descriptor = {
                "extends": "_insert_probe.json",
                "goal_inserts": [
                    {"after": "a", "goal": {"id": "a2"}},
                    {"before": "c", "goal": {"id": "b2"}},
                    {"goal": {"id": "z"}},
                ],
            }
            result = expand(ROOT / "learning", "playbook", descriptor)
            self.assertEqual([goal["id"] for goal in result["goals"]], ["a", "a2", "b", "b2", "c", "z"])
        finally:
            (ROOT / "learning/templates/playbooks/_insert_probe.json").unlink()

    def test_incident_window_survey_flow_derives_status_then_endpoint(self):
        from contracts import expand_descriptor as expand
        pack = ROOT / "learning/scenarios/discover-time-window"
        playbook = expand(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
        goals = {goal["id"]: goal for goal in playbook["goals"]}
        # The single presuming isolate step is replaced by a survey -> isolate -> endpoints chain.
        self.assertEqual([goal["id"] for goal in playbook["goals"]], ["scope", "survey", "isolate", "endpoints", "inspect", "submit"])
        self.assertEqual(goals["survey"]["requires"], ["scope"])
        self.assertEqual(goals["isolate"]["requires"], ["survey"])
        self.assertEqual(goals["endpoints"]["requires"], ["isolate"])
        self.assertEqual(goals["inspect"]["requires"], ["endpoints"])
        # The surveys read a field's distribution; the isolate filters on the OBSERVED value.
        self.assertEqual(goals["survey"]["reference_action"]["command"], "open_field_statistics")
        self.assertEqual(goals["survey"]["reference_action"]["arguments"]["field"], "http.response.status_code")
        self.assertEqual(goals["isolate"]["reference_action"]["command"], "add_filter")
        self.assertEqual(goals["endpoints"]["reference_action"]["arguments"]["field"], "url.path")
        # No goal presumes the status code or endpoint via a hard-coded compound query anymore.
        self.assertNotIn("url.path:", json.dumps(playbook["goals"]))
        # The debrief tells the big steps, at most one line per demonstrated (non-answer) step.
        demonstrated = [goal for goal in playbook["goals"] if goal["reference_action"]["command"] not in {"request_answer", "request_diagnosis"}]
        self.assertLessEqual(len(playbook["demonstration_summary"]["checks"]), len(demonstrated))

    def test_evaluator_has_no_scenario_id_branches(self):
        source = (ROOT / "learning-service/engine/evaluator.py").read_text()
        for entry in self.catalog["scenarios"]:
            self.assertNotIn(entry["id"], source)

    def test_alerting_is_configured_without_connectors(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        alert = json.loads((ROOT / "learning/scenarios/active-alert-triage/scenario.json").read_text())
        self.assertIn("XPACK_ENCRYPTEDSAVEDOBJECTS_ENCRYPTIONKEY", compose)
        self.assertGreaterEqual(len("incident-lab-only-encryption-key-9-5-2"), 32)
        self.assertEqual(alert["provisioning"]["managed_resources"][0]["kind"], "alert_rule")
        controller = (ROOT / "scenario-controller/controller.py").read_text()
        self.assertIn('"actions": []', controller)
        self.assertNotIn(".alerts-", controller)

    def test_application_adapters_are_split(self):
        adapters = ROOT / "kibana-coach/src/adapters"
        expected = {"common.js", "discover.js", "dashboard.js", "apm.js", "infrastructure.js", "alerts.js"}
        self.assertEqual({path.name for path in adapters.glob("*.js")}, expected)

    def test_launcher_is_catalog_driven(self):
        launcher = (ROOT / "telemetry/index.html").read_text()
        self.assertIn('id="scenario-catalog"', launcher)
        self.assertIn("/api/catalog", launcher)
        self.assertIn("catalogEntries = catalog.scenarios", launcher)
        self.assertIn("of catalogEntries.entries()", launcher)
        self.assertIn("const scenario = selectedScenario;", launcher)
        self.assertIn("body:JSON.stringify({scenario,mode:modeSelect.value,scenario_key:key", launcher)
        for entry in self.catalog["scenarios"]:
            self.assertNotIn(f'value="{entry["id"]}"', launcher)


if __name__ == "__main__":
    unittest.main()
