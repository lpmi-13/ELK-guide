"""The link from the guide to Kibana Quest (plan-docs/KIBANA_QUEST.md, ledger row G-5).

Kibana Quest replaces the guide's solo practice. The guide links to it from the launcher (a card) and at
the end of every guided debrief. The link is behind one setting, KIBANA_QUEST_URL, because it may go live
only once a quest version with an incident is published: until then nothing shows. The link lives in the
shared launcher and debrief code, never in a scenario's files.
"""

import importlib.util
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "learning-service"))


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = load_module("learning_server_quest_link", ROOT / "learning-service" / "server.py")
server.LEARNING_DIR = ROOT / "learning"
controller = load_module("scenario_controller_quest_link", ROOT / "scenario-controller" / "controller.py")


class QuestSettingTests(unittest.TestCase):
    def test_only_an_http_page_counts_as_the_quest_url(self):
        self.assertEqual(server.quest_url("https://labs.iximiuz.com/playgrounds/kibana-quest"), "https://labs.iximiuz.com/playgrounds/kibana-quest")
        self.assertEqual(server.quest_url("  http://localhost:8099/  "), "http://localhost:8099/")
        for value in (None, "", "   ", "javascript:alert(1)", "labs.iximiuz.com/x", "https://a.example/\"><script>", "https://a b"):
            with self.subTest(value=value):
                self.assertIsNone(server.quest_url(value))

    def test_the_published_lab_links_to_the_quest_page_the_contract_records(self):
        """Release gate: the guide's quest link goes live only with a published quest. Q-13 published one with
        an incident and recorded its page in the contract's Links line, so the published playground sets the
        URL. The local stack leaves it empty unless .env sets it, and then nothing shows."""
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertEqual(compose.count("KIBANA_QUEST_URL: ${KIBANA_QUEST_URL:-}"), 2)
        start = (ROOT / "iximiuz" / "start-lab.sh").read_text(encoding="utf-8")
        setting = re.search(r"(?m)^KIBANA_QUEST_URL=(.*)$", start)
        self.assertIsNotNone(setting, "start-lab.sh no longer writes KIBANA_QUEST_URL")
        self.assertEqual(setting.group(1), "https://labs.iximiuz.com/playgrounds/kibana-quest-6f3e22af")
        self.assertEqual(server.quest_url(setting.group(1)), setting.group(1))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KIBANA_QUEST_URL", None)
            fresh = load_module("learning_server_quest_default", ROOT / "learning-service" / "server.py")
        self.assertIsNone(fresh.QUEST_URL)


class GuidedDebriefLinkTests(unittest.TestCase):
    def finished_guided_session(self):
        template = json.loads((ROOT / "learning/scenarios/discover-time-window/scenario.json").read_text())
        manifest = controller.materialize(template, 3, run_id="run-000000000003")
        session = server.create_session({"manifest": manifest}, "guided")
        session["run_ready"] = True
        goals = server.playbook_goals(session)
        session["completed_goals"] = {goal["id"] for goal in goals[:-2]}
        last = goals[-2]
        with mock.patch.object(server, "evaluate_action", return_value={"outcome": "accepted", "goals_progressed": [last["id"]], "meaningful": True}), \
             mock.patch.object(server, "action_evidence", return_value={"assertions": {}, "trace_services": 0}), \
             mock.patch.object(server, "transition_run"):
            session["completed_goals"].add(last["id"])
            server.record_action(session, {"type": "document_expanded", "sequence": 1, "run_id": session["run_id"], "session_id": session["id"],
                                           "protocol_version": 2, "actor": "learner", "details": {}})
        return session

    def test_every_guided_debrief_carries_the_quest_url_or_null(self):
        for url in (None, "https://kibana-quest.example/"):
            with self.subTest(url=url), mock.patch.object(server, "QUEST_URL", url):
                session = self.finished_guided_session()
                self.assertTrue(session["feedback"], "guided practice did not finish")
                self.assertIn("quest_url", session["feedback"])
                self.assertEqual(session["feedback"]["quest_url"], url)

    def test_the_link_is_in_shared_code_not_in_any_scenario(self):
        for path in (ROOT / "learning").rglob("*.json"):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"(?i)kibana[ _-]?quest|quest_url")


class LauncherCardTests(unittest.TestCase):
    def test_the_card_is_hidden_until_the_service_fills_in_a_quest_url(self):
        launcher = (ROOT / "telemetry/index.html").read_text(encoding="utf-8")
        card = re.search(r'<a id="quest-card"[^>]*>', launcher).group(0)
        self.assertIn("hidden", card)
        self.assertIn('target="_blank"', card)
        self.assertIn('rel="noopener"', card)
        self.assertIn("const questUrl = __QUEST_URL__;", launcher)
        self.assertIn("if (/^https?:\\/\\//.test(questUrl))", launcher)

    def test_the_launcher_service_substitutes_only_a_valid_url(self):
        for value, expected in (("https://kibana-quest.example/", "https://kibana-quest.example/"), ("", ""), ("javascript:alert(1)", "")):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"KIBANA_QUEST_URL": value, "LOG_DIR": "/tmp"}):
                service = load_module("browser_telemetry_quest", ROOT / "telemetry" / "service.py")
                self.assertEqual(service.QUEST_URL, expected)
        source = (ROOT / "telemetry" / "service.py").read_text(encoding="utf-8")
        self.assertIn('.replace("__QUEST_URL__", json.dumps(QUEST_URL))', source)


if __name__ == "__main__":
    unittest.main()
