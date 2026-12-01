"""Solo practice (a Discover challenge) has no answer form and scores no route: the learner presses
"I finished", and it is solved if their own Discover then holds the incident's evidence, by whatever route.
These checks cover what it must reach in every launcher pack, and how a finish is judged."""

import importlib.util
import json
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


class SoloChallengeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_solo", ROOT / "scenario-controller/controller.py")
        cls.server = load_module("learning_server_solo", ROOT / "learning-service/server.py")
        cls.server.LEARNING_DIR = ROOT / "learning"
        cls.catalog = json.loads((ROOT / "learning/catalog.json").read_text())

    def setUp(self):
        self.counts = {}
        self.transitions = []
        self.original_http_json = self.server.http_json
        self.server.http_json = self.fake_http_json

    def tearDown(self):
        self.server.http_json = self.original_http_json

    def fake_http_json(self, url, method="GET", payload=None, timeout=10):
        if url.startswith(self.server.CONTROLLER_URL):
            self.transitions.append(payload)
            return 200, {}
        if "/_count" in url:
            # In view, in view and the evidence search, the evidence in the incident's stretch, and the
            # same in view, in that order (solo_counts).
            sequence = self.counts.setdefault("sequence", [])
            return 200, {"count": sequence.pop(0) if sequence else 0}
        if "/_search" in url or "/_query" in url:
            # Each action's own evidence assertions (action_evidence), which solo practice doesn't use.
            return 200, {"hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}, "aggregations": {}, "columns": [], "values": []}
        raise AssertionError(f"unexpected request {method} {url}")

    def session(self, pack, mode="challenge", seed=3):
        entry = next(item for item in self.catalog["scenarios"] if item["id"] == pack)
        template = json.loads((ROOT / "learning" / entry["pack"] / "scenario.json").read_text())
        manifest = self.controller.materialize(template, seed, run_id=f"run-{seed:012d}")
        session = self.server.create_session({"manifest": manifest}, mode)
        session["run_ready"] = True
        return session

    def action(self, session, kind, details=None, state_after=None, view=None):
        message = {"protocol_version": 2, "run_id": session["run_id"], "session_id": session["id"],
                   "sequence": session["last_action_sequence"] + 1, "type": kind, "actor": "learner",
                   "observed_at": self.server.now_iso(), "details": details or {}, "state_after": state_after or {}}
        if view:
            message["view"] = view
        return message

    def evidence_view(self, session):
        search = self.server.solo_target(session)["search"]
        time = search.get("time") or search.get("baseline_time") or {}
        return {"app": "discover", "time_from": time.get("from"), "time_to": time.get("to") or "now", "language": "kql",
                "query": search.get("query") or "", "filters": search.get("filters") or []}

    def test_every_launcher_pack_has_a_solo_finish_and_other_surfaces_keep_the_answer_form(self):
        for entry in self.catalog["scenarios"]:
            if entry["classification"] != "core":
                continue
            session = self.session(entry["id"])
            target = self.server.solo_target(session)
            command = self.server.next_command(session)
            with self.subTest(pack=entry["id"]):
                if entry.get("track") == "mvp":
                    self.assertTrue(self.server.solo_supported(session))
                    self.assertEqual(target["goal"], "inspect")
                    self.assertTrue(target["fields"])
                    self.assertTrue(target["search"]["filters"] or target["search"]["query"])
                    self.assertEqual(command["type"], "investigate")
                    self.assertIsNone(command["value"])
                else:
                    self.assertFalse(self.server.solo_supported(session))
                    self.assertIn(command["type"], {"request_answer", "request_diagnosis"})

    def test_the_evidence_search_is_the_one_read_at_the_evidence_step_not_a_later_contrast(self):
        """The change pack ends by turning its failure pill around to read the successes; that contrast
        isn't the evidence, so solo practice asks for the failures the evidence step reads."""
        session = self.session("deployment-version-regression")
        filters = self.server.solo_target(session)["search"]["filters"]
        outcome = next(item for item in filters if item["field"] == "event.outcome")
        self.assertEqual((outcome["value"], outcome["negate"]), ("failure", False))

    def test_a_field_statistics_evidence_step_asks_for_the_field_that_carries_the_answer(self):
        for pack in ("deployment-version-regression", "auth-rejection-surge", "schema-drift-data-quality"):
            session = self.session(pack)
            focus = self.server.substitute(next(goal for goal in self.server.playbook_goals(session) if goal["id"] == "inspect")["demonstration"]["evidence_focus"], session)
            with self.subTest(pack=pack):
                self.assertEqual(self.server.solo_target(session)["fields"], [focus["primary_field"]])

    def finish(self, session, view, pinned, counts):
        self.counts["sequence"] = list(counts)
        return self.server.submit_answer(session, {"view": view, "pinned": pinned})

    def test_actions_alone_never_finish_it(self):
        """The learner says when they are done: reaching the evidence and pinning it doesn't end the run."""
        session = self.session("http-error-regression")
        field = self.server.solo_target(session)["fields"][0]
        view = self.evidence_view(session)
        self.counts["sequence"] = [35, 35, 35, 35] * 3
        self.server.record_action(session, self.action(session, "query_submitted", {"query": view["query"]}, {}, view=view))
        self.server.record_action(session, self.action(session, "field_pinned", {"field": field, "pinned": [field]}, {"pinned": [field]}, view=view))
        self.assertIsNone(session["feedback"])
        self.assertEqual(session["pinned"], [field])
        self.assertNotIn({"state": "COMPLETED"}, self.transitions)

    def test_i_finished_with_the_evidence_in_view_and_pinned_is_solved(self):
        session = self.session("http-error-regression")
        field = self.server.solo_target(session)["fields"][0]
        feedback = self.finish(session, self.evidence_view(session), [field], [35, 35, 35, 35])
        self.assertTrue(feedback["solo"])
        self.assertTrue(feedback["solved"])
        self.assertEqual(feedback["missing"], [])
        self.assertEqual(feedback["events"], 35)
        self.assertIn(field, feedback["pinned"])
        self.assertTrue(feedback["problem"])
        self.assertIn({"state": "COMPLETED"}, self.transitions)
        # A second press gets the same debrief.
        self.assertIs(self.server.submit_answer(session, {}), feedback)

    def test_i_finished_too_early_says_what_was_missing_without_the_answer(self):
        cases = {
            "nothing pinned": ([35, 35, 35, 35], [], ["No field that explains the problem was pinned"]),
            "extra events": ([41, 35, 35, 35], None, ["also kept events that don't show the problem"]),
            "window cuts the incident": ([20, 20, 35, 20], None, ["were not in view"]),
            "empty": ([0, 0, 35, 0], None, ["showed no events"]),
        }
        for name, (counts, pinned, expected) in cases.items():
            session = self.session("http-error-regression")
            fields = self.server.solo_target(session)["fields"]
            feedback = self.finish(session, self.evidence_view(session), fields if pinned is None else pinned, counts)
            finding = session["manifest"]["parameters"]["incident"]["finding"]
            with self.subTest(case=name):
                self.assertFalse(feedback["solved"])
                self.assertEqual(feedback["total"], 0)
                self.assertEqual(len(feedback["missing"]), len(expected))
                for line, phrase in zip(feedback["missing"], expected):
                    self.assertIn(phrase, line)
                    self.assertNotIn(str(finding), line)
                self.assertIn({"state": "COMPLETED"}, self.transitions)

    def test_any_route_counts_a_bare_query_that_keeps_the_same_records(self):
        """The reference route leaves out the most common value and then keeps the server errors; a learner
        who only types the range keeps the same records (that value has no errors) and is just as done."""
        session = self.session("http-error-regression")
        field = self.server.solo_target(session)["fields"][-1]
        view = {**self.evidence_view(session), "query": "http.response.status_code >= 500", "filters": []}
        self.assertTrue(self.finish(session, view, [field], [35, 35, 35, 35])["solved"])

    def test_a_wider_window_with_the_right_search_is_solved(self):
        """Older records of the same kind in a wider window ("Last 1 hour") don't spoil it: every record in
        view matches the evidence search, and all of the incident's evidence is there."""
        session = self.session("rare-error-signature")
        field = self.server.solo_target(session)["fields"][0]
        view = {**self.evidence_view(session), "time_from": "now-1h", "time_to": "now"}
        self.assertTrue(self.finish(session, view, [field], [52, 52, 40, 40])["solved"])

    def test_the_incident_stretch_starts_at_its_moment_not_at_the_coach_s_earlier_window(self):
        """A window chosen tightly around the incident is enough: the records the coach's wider window
        holds before the incident began don't have to be in view."""
        session = self.session("discover-time-window")
        start, end = self.server.solo_period(session, self.server.solo_target(session)["search"])
        window_start = self.server.solo_target(session)["search"]["time"]["from"]
        self.assertGreater(start, window_start)
        self.assertNotEqual(end, "now")

    def test_an_esql_view_cannot_be_judged_and_says_so(self):
        session = self.session("log-pattern-noise-reduction")
        fields = self.server.solo_target(session)["fields"]
        view = {"app": "discover", "language": "esql", "query": "FROM lab-* | LIMIT 10", "time_from": "now-1h", "time_to": "now"}
        feedback = self.finish(session, view, fields, [])
        self.assertFalse(feedback["solved"])
        self.assertIn("couldn't be checked", feedback["missing"][0])


if __name__ == "__main__":
    unittest.main()
