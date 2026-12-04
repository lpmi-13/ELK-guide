import hashlib
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "learning-service" / "engine"))
from contracts import expand_descriptor  # noqa: E402


class ContractTests(unittest.TestCase):
    def test_all_json_documents_parse(self):
        documents = list((ROOT / "learning").rglob("*.json")) + list((ROOT / "kibana-coach").rglob("*.json")) + list((ROOT / "scenario-controller" / "scenarios").glob("*.json"))
        self.assertGreater(len(documents), 8)
        for path in documents:
            with self.subTest(path=path.relative_to(ROOT)):
                json.loads(path.read_text(encoding="utf-8"))

    def test_fixture_hash_matches_versioned_template(self):
        template = json.loads((ROOT / "scenario-controller/scenarios/slow-payments.json").read_text())
        fixture = json.loads((ROOT / "learning/fixtures/slow-payments-run.json").read_text())
        canonical = json.dumps(template, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(hashlib.sha256(canonical).hexdigest(), fixture["template_hash"])
        self.assertEqual(template["id"], fixture["template_id"])

    def test_playbook_goals_match_rubric(self):
        playbook = json.loads((ROOT / "learning/playbooks/slow-service-investigation.json").read_text())
        rubric = json.loads((ROOT / "learning/rubrics/slow-service-beginner.json").read_text())
        self.assertEqual({step["goal"] for step in playbook["steps"]}, {goal["id"] for goal in rubric["goals"]})
        self.assertEqual(sum(rubric["weights"].values()), 100)

    def test_demonstration_has_reasoning_and_a_non_interactive_summary(self):
        playbook = json.loads((ROOT / "learning/playbooks/slow-service-investigation.json").read_text())
        for field in ("reasoning", "evidence", "concept"):
            self.assertTrue(all(step.get(field) for step in playbook["steps"]), field)
        self.assertGreaterEqual(len(playbook["demonstration_summary"]["checks"]), 4)

        learning_service = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        debrief = (ROOT / "kibana-coach/src/ui/debrief.js").read_text(encoding="utf-8")
        self.assertIn('command_type = "show_debrief"', learning_service)
        self.assertIn('explanation = step.get("demonstration", {})', learning_service)
        self.assertIn('"evidence": explanation_text("evidence")', learning_service)
        self.assertIn('"concept": explanation_text("concept")', learning_service)
        self.assertIn("command.mode === 'demonstration'", coach)
        self.assertIn('const demonstrationSlowdown = 3', content)
        self.assertIn('const demonstrationTimingScale = 10 * demonstrationSlowdown', content)
        self.assertIn('readingPause(text) * demonstrationSlowdown', content)
        self.assertNotIn("readBeat(command.reasoning)", content)
        self.assertIn('placeAwayFrom(target)', coach)
        self.assertIn("max-height:calc(100vh - 48px);overflow:auto", coach)
        self.assertIn("<strong>Problem found</strong>", debrief)
        self.assertIn("summary.answer?.conclusion || summary.conclusion", debrief)

    def test_guided_show_me_starts_with_the_action_and_explains_it_afterward(self):
        learning_service = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        self.assertIn('command["walkthrough"]', learning_service)
        self.assertIn("beginWalkthrough(command)", coach)
        self.assertIn("this.enterPhase('action', command)", coach)
        self.assertIn("coach.beginWalkthrough(walkthrough)", content)
        self.assertNotIn("await readBeat(walkthrough.narration)", content)
        self.assertNotIn("await readBeat(walkthrough.reasoning)", content)
        # It ends on the same result card as a demonstration, which waits for the learner, and the card
        # sets the reasoning under the finding rather than running the two together.
        self.assertIn("await showResult(learning, controller.signal)", content)
        self.assertNotIn("readBeat(learning.evidence)", content)
        self.assertIn("why: command?.mode === 'guided' ? command.reasoning : ''", coach)

    def test_every_demonstrated_step_highlights_what_its_result_card_talks_about(self):
        # A result card that rings nothing leaves the learner to guess what it refers to, so every command
        # a pack demonstrates must map to evidence, and only to registry targets that exist.
        import re
        adapter = (ROOT / "kibana-coach/src/kibana-adapter.js").read_text(encoding="utf-8")
        registry = json.loads((ROOT / "kibana-coach/selectors/kibana-9.5.json").read_text())["targets"]
        start = adapter.index("  defaultEvidenceFocus(command) {")
        mapping = adapter[start:adapter.index("  async evidenceTargets(focus, signal) {")]
        # findEvidence rings an added column directly.
        mapped = set(re.findall(r"case '([a-z_]+)':", mapping)) | {"add_column"}
        for name in re.findall(r"'(kibana\.[a-z_]+)'", mapping):
            self.assertIn(name, registry)
        catalog = json.loads((ROOT / "learning/catalog.json").read_text())
        for entry in catalog["scenarios"]:
            pack = ROOT / "learning" / entry["pack"]
            playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
            for goal in playbook["goals"]:
                command = goal["reference_action"]["command"]
                if command in {"request_answer", "request_diagnosis"}:
                    continue
                with self.subTest(pack=entry["id"], goal=goal["id"]):
                    self.assertTrue(command in mapped or goal.get("demonstration", {}).get("evidence_focus"), command)

    def test_no_demonstration_copy_hedges_about_what_is_on_screen(self):
        # "should corroborate" tells the learner to look for something instead of showing it.
        catalog = json.loads((ROOT / "learning/catalog.json").read_text())
        for entry in catalog["scenarios"]:
            pack = ROOT / "learning" / entry["pack"]
            playbook = expand_descriptor(ROOT / "learning", "playbook", json.loads((pack / "playbook.json").read_text()))
            for goal in playbook["goals"]:
                evidence = goal.get("demonstration", {}).get("evidence", "")
                with self.subTest(pack=entry["id"], goal=goal["id"]):
                    self.assertNotRegex(evidence, r"\b(should (corroborate|align|identify|establish|pair)|the topology)\b")
                    # A pack that forgets one of these would show the placeholder itself on the card.
                    self.assertNotRegex(evidence, r"\$\{var\.(trace_evidence|inspect_evidence|row_evidence|log_evidence)\}")
            for check in playbook["demonstration_summary"]["checks"]:
                self.assertNotRegex(check["detail"], r"\bthe the\b")

    def test_a_step_that_opens_another_page_tells_its_result_there(self):
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        self.assertIn("sessionStorage.setItem(carriedResultKey, JSON.stringify(learning));", content)
        self.assertIn("await showResult(command, controller.signal);\n      coach.finishCommand(command);", content)

    def test_the_coach_card_keeps_off_every_flyout_and_ringed_column(self):
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        self.assertIn("\"[data-test-subj='docViewerFlyout'], .euiFlyout\"", coach)
        self.assertIn("guards.push(...this.evidenceColumnRects());", coach)
        self.assertIn("[this.evidenceField, ...(this.evidenceFields || [])]", coach)

    def test_demonstration_step_is_goal_then_action_then_a_learner_paced_result(self):
        learning_service = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        adapter = (ROOT / "kibana-coach/src/kibana-adapter.js").read_text(encoding="utf-8")
        # A short goal card, not a long countdown, before the action.
        self.assertIn("Math.min(8000, Math.max(5000, wordCount(text) * 300))", content)
        self.assertIn("const pause = command.goal_focus ? chartPause(command.narration) : goalPause(command.narration);", content)
        # The result beat rings the evidence and waits for Continue; only then is the step reported,
        # so neither the next step nor the debrief can cover a result the learner is still reading.
        self.assertIn("if (command.mode === 'demonstration' && action && !leaving) await showResult(command, controller.signal);", content)
        self.assertLess(content.index("await showResult(command, controller.signal)"), content.index("client.sendAction(action, 'tutorial')"))
        self.assertIn("await coach.waitForAdvance(signal);", content)
        self.assertIn("adapter.closeTransientPopovers();", content)
        self.assertIn("if (executionController && currentCommand?.mode === 'demonstration') return;", content)
        self.assertIn("advance.textContent = 'Continue';", coach)
        self.assertIn('"evidence_focus": substitute(explanation.get("evidence_focus"), session)', learning_service)
        for kind in ("histogram", "query", "filter", "top_values", "document"):
            self.assertIn(f"kind === '{kind}'", adapter)
        # A goal that starts by reading the page (where the histogram rises) rings that while its line
        # is up, instead of dimming it behind the control's spotlight; the action phase clears the ring.
        self.assertIn('"goal_focus": substitute(explanation.get("goal_focus"), session)', learning_service)
        self.assertIn("coach.showCommand(command, command.goal_focus ? null : target, {focus});", content)
        # The goal card is judged by its own line (whether it mentions the hit count), not the result card's.
        # It is found before the card shows, so the card is placed clear of it once and the rings follow.
        self.assertIn("? await adapter.findEvidence({...command, evidence_focus: command.goal_focus}, controller.signal, command.narration) : null;", content)
        self.assertLess(content.index("await adapter.findEvidence({...command, evidence_focus: command.goal_focus}"), content.index("coach.showCommand(command, command.goal_focus ? null : target, {focus});"))
        self.assertLess(content.index("coach.showCommand(command, command.goal_focus ? null : target, {focus});"), content.index("const pause = command.goal_focus ? chartPause(command.narration) : goalPause(command.narration);"))
        self.assertIn("if (phase !== 'learning') this.clearEvidenceHighlights();", coach)

    def test_challenge_mode_shows_no_route_and_no_live_feedback(self):
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        debrief = (ROOT / "kibana-coach/src/ui/debrief.js").read_text(encoding="utf-8")
        server = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")
        self.assertIn("challenge ? 'challenge' : `${command.mode} · step ${command.step_index + 1} of ${command.step_count}`", coach)
        self.assertIn("this.root.querySelector('.progress').hidden = challenge;", coach)
        self.assertIn("this.root.querySelector('#hint').hidden = command.mode !== 'guided';", coach)
        self.assertIn('if not session["policy"].get("allow_hints", True):', server)
        self.assertIn('"evaluation": learner_evaluation(session, evaluation), "session": learner_session(session),', server)
        self.assertIn('and session["mode"] != "challenge":', server)
        # The debrief puts each answer beside what the evidence showed, as text, and names the route's steps.
        self.assertIn("item.querySelector('.answer-given').textContent = `You: ${field.submitted || '(blank)'}`;", debrief)
        self.assertIn("(feedback.reference_steps || feedback.reference_route || []).join(' → ')", debrief)
        self.assertIn("client_utc_offset_minutes: new Date().getTimezoneOffset()", content)

    def test_an_idle_learner_stays_connected_and_keeps_a_typed_answer(self):
        import re
        client = (ROOT / "kibana-coach/src/session-client.js").read_text(encoding="utf-8")
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        server = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")
        idle_timeout = int(re.search(r"connection\.settimeout\((\d+)\)", server).group(1))
        heartbeat = int(re.search(r"message_type: 'heartbeat'\}\)+;\n\s*\}, (\d+)\);", client).group(1))
        self.assertLess(heartbeat, idle_timeout * 1000 / 2)
        self.assertIn("clearInterval(this.heartbeat);", client)
        self.assertIn("currentCommand?.command_id === command.command_id) return;\n      // A reconnect", content)
        self.assertIn("if (['request_answer', 'request_diagnosis'].includes(command.type) && command.mode !== 'demonstration' &&", content)

    def test_expand_document_is_reported_only_once_the_document_is_open(self):
        discover = (ROOT / "kibana-coach/src/adapters/discover.js").read_text(encoding="utf-8")
        wait = discover.index("await host.waitFor('kibana.doc_viewer', 8000, signal)")
        self.assertLess(discover.index("await host.pointAt(target, coach, timingScale, signal, activity, {activate: true});"), wait)
        self.assertLess(wait, discover.index("expand_document: 'document_expanded'"))
        self.assertIn("throw new Error('The document did not open. Try expanding the first result again.');", discover)

    def test_demonstration_cursor_is_snappy_and_form_values_are_typed(self):
        cursor = (ROOT / "kibana-coach/src/ui/cursor.js").read_text(encoding="utf-8")
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        adapter = (ROOT / "kibana-coach/src/kibana-adapter.js").read_text(encoding="utf-8")

        self.assertIn("Math.min(900, 650 * timingScale)", cursor)
        self.assertIn("cubic-bezier(.4,.1,.6,.9)", coach)
        self.assertIn("this.typingIntervalMs = 70", adapter)
        self.assertIn("const range = this.relativeTimeRange(command.value)", adapter)
        # A start date is typed into the date box as a learner would, then confirmed in the URL.
        self.assertIn("if (start) return this.setAbsoluteStart(command, start, toggle, coach, timingScale, signal);", adapter)
        self.assertIn("await this.typeValue(input, typed, signal, coach);", adapter)
        self.assertIn("await this.typeValue(number, range.amount, signal, coach, {clearFirst: false})", adapter)
        self.assertIn("await this.typeValue(input, query, signal, coach)", adapter)
        self.assertIn("this.pointAt(number", adapter)
        self.assertIn("this.pointAt(unit", adapter)
        self.assertIn("this.pointAt(apply", adapter)

    def test_demonstration_steps_can_be_advanced(self):
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        client = (ROOT / "kibana-coach/src/session-client.js").read_text(encoding="utf-8")
        learning_service = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")

        # Advance replaces Skip: it performs the step's real action instead of jumping past it.
        self.assertIn('<button id="advance"', coach)
        self.assertIn("advance.hidden = command.mode !== 'demonstration'", coach)
        self.assertIn("coach.onAdvance = () =>", content)
        # Advance completes a reading pause on screen. During an action it waits for the action to
        # finish, then continues past the learning card; it never skips the Kibana action itself.
        self.assertIn("completeReadingBeat", content)
        self.assertIn("await readingBeatWait(pause, controller.signal)", content)
        # The un-performed skip pathway is gone from both the client and the service.
        self.assertNotIn("onSkip", content)
        self.assertNotIn("message_type: 'skip'", client)
        self.assertNotIn('message_type == "skip"', learning_service)
        self.assertNotIn("skip_pending_command", learning_service)

    def test_each_mode_waits_for_the_timed_incident_briefing(self):
        briefing = (ROOT / "kibana-coach/src/ui/incident-briefing.js").read_text(encoding="utf-8")
        client = (ROOT / "kibana-coach/src/session-client.js").read_text(encoding="utf-8")
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        learning_service = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")
        bootstrap = (ROOT / "kibana-coach/src/kibana-bootstrap.js").read_text(encoding="utf-8")

        # The report's moments are clock times beside how long ago they were, from the instants the
        # service sends, so they stay true however late the briefing is read.
        self.assertIn("new Date(briefing.noticed_at)", briefing)
        self.assertIn("`Noticed at ${this.clock(noticed)} (${this.ago(noticed)}).`", briefing)
        self.assertIn("briefing.timed_facts", briefing)
        self.assertIn("&utc_offset=${new Date().getTimezoneOffset()}", client)
        self.assertIn("setTimeout(dismiss, duration)", briefing)
        self.assertIn("dialog.showModal()", briefing)
        self.assertIn("briefing.summary", briefing)
        self.assertIn("briefing.impact", briefing)
        self.assertNotIn("briefing.environment", briefing)
        self.assertNotIn("briefing.owner", briefing)
        self.assertIn("image.src = briefing.graphic", briefing)
        self.assertIn("briefing.source.label", briefing)
        self.assertIn("briefing-source-icon", briefing)
        self.assertIn("transform:scaleX(0)", briefing)
        self.assertIn("fill.style.transform = 'scaleX(1)'", briefing)
        for mode in ("demonstration", "guided", "challenge"):
            self.assertIn(f"{mode}:", briefing)
        self.assertIn("case 'incident_briefing': this.onBriefing?.(message)", client)
        self.assertIn("message_type: 'briefing_ack'", client)
        # The briefing shows while Kibana starts; its button and countdown wait until Kibana can respond.
        self.assertIn("await coach.showBriefing(briefing, {ready: adapter.whenInteractive()})", content)
        self.assertIn("begin.disabled = true", briefing)
        self.assertIn('elif message_type == "briefing_ack":', learning_service)
        self.assertIn("build_incident_briefing(session)", learning_service)
        self.assertIn("'src/ui/incident-briefing.js'", bootstrap)
        self.assertTrue((ROOT / "kibana-coach/assets/incident-signal.webp").is_file())

    def test_guided_mode_can_reopen_the_incident_briefing_without_a_pause_control(self):
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")
        briefing = (ROOT / "kibana-coach/src/ui/incident-briefing.js").read_text(encoding="utf-8")

        self.assertIn('<button id="incident-info"', coach)
        self.assertIn("this.currentBriefing = briefing", coach)
        self.assertIn("this.briefing.show(this.currentBriefing, {review: true})", coach)
        self.assertIn("command.mode === 'demonstration' || !this.currentBriefing", coach)
        self.assertIn("command.mode !== 'demonstration'", coach)
        self.assertIn("show(briefing, {review = false, ready = null} = {})", briefing)
        self.assertIn("review ? copy.back : copy.action", briefing)
        self.assertIn("back: 'Return to guided practice'", briefing)
        self.assertIn("if (!review) {", briefing)

    def test_demonstration_explains_and_visibly_performs_the_trace_pivot(self):
        playbook = json.loads((ROOT / "learning/playbooks/slow-service-investigation.json").read_text())
        trace_step = next(step for step in playbook["steps"] if step["id"] == "inspect-correlated-trace")
        adapter = (ROOT / "kibana-coach/src/kibana-adapter.js").read_text(encoding="utf-8")
        coach = (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8")

        self.assertIn("To “pivot” means", trace_step["concept"])
        self.assertIn("trace.id", trace_step["narration"])
        self.assertIn('const traceQuery = `scenario.id:', adapter)
        self.assertIn("Search for this trace ID instead of the service", adapter)
        # The demonstration explains its motive before acting; guided Show me uses the same result card
        # when the learner starts its action immediately.
        for beat in ("beginActionPhase", "showResult", "Doing it now", "What this shows"):
            self.assertIn(beat, coach)
        content = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        self.assertNotIn("coach.showWhy(command)", content)
        self.assertIn("if (walkthrough && learning.evidence)", content)

    def test_saved_objects_are_ndjson_with_stable_ids(self):
        objects = [json.loads(line) for line in (ROOT / "kibana/saved-objects.ndjson").read_text().splitlines() if line]
        identities = {(item["type"], item["id"]) for item in objects}
        self.assertIn(("index-pattern", "microservices"), identities)
        self.assertIn(("search", "incident-investigation"), identities)
        self.assertIn(("dashboard", "incident-overview"), identities)
        # Kibana 9.5.2 keeps a Discover session as tabs; a legacy search is migrated into one tab labelled
        # "Untitled", so the search ships already tabbed, with a short label for its tab.
        search = next(item for item in objects if item["type"] == "search")
        self.assertEqual(search["typeMigrationVersion"], "10.13.0")
        self.assertEqual([tab["label"] for tab in search["attributes"]["tabs"]], ["Incident"])
        self.assertEqual(len(search["attributes"]["tabs"][0]["attributes"]["columns"]), 7)
        # Legacy aggregation-based XY visualizations throw in Kibana 9.5.2 and offer neither Inspect nor
        # Explore in Discover, so every panel is a Lens visualization reading the run's data view.
        self.assertNotIn("visualization", {object_type for object_type, _identifier in identities})
        lenses = {item["id"]: item for item in objects if item["type"] == "lens"}
        for item in lenses.values():
            self.assertEqual([(ref["type"], ref["id"]) for ref in item["references"]], [("index-pattern", "microservices")])
        dashboards = {item["id"]: item for item in objects if item["type"] == "dashboard"}
        panel_titles = {}
        for identifier, dashboard in dashboards.items():
            panels = json.loads(dashboard["attributes"]["panelsJSON"])
            self.assertEqual({panel["version"] for panel in panels}, {"9.5.2"})
            self.assertEqual({panel["type"] for panel in panels}, {"lens"})
            self.assertLessEqual({ref["id"] for ref in dashboard["references"]}, set(lenses))
            panel_titles[identifier] = {lenses[ref["id"]]["attributes"]["title"] for ref in dashboard["references"]}
        # Every dashboard pack opens a shipped dashboard, and the panel its playbook acts on is on it.
        for scenario_path in sorted((ROOT / "learning/scenarios").glob("*/scenario.json")):
            scenario = json.loads(scenario_path.read_text())
            if scenario["starting_view"]["app"] != "dashboards":
                continue
            dashboard_id = scenario["starting_view"]["saved_object"]
            self.assertIn(dashboard_id, dashboards, scenario["id"])
            playbook = json.loads((scenario_path.parent / "playbook.json").read_text())
            self.assertIn(playbook["variables"]["panel"], panel_titles[dashboard_id], scenario["id"])

    def test_saved_objects_match_their_generator(self):
        # Panels and dashboards are built by scripts/generate-saved-objects.py; a hand edit to the
        # ndjson would be lost on the next regeneration.
        spec = importlib.util.spec_from_file_location("generate_saved_objects", ROOT / "scripts/generate-saved-objects.py")
        generator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generator)
        existing = (ROOT / "kibana/saved-objects.ndjson").read_text(encoding="utf-8")
        self.assertEqual(generator.render(existing), existing)

    def test_stack_is_pinned_to_elastic_9_5_2(self):
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        environment = (ROOT / ".env.example").read_text(encoding="utf-8")
        recorder = (ROOT / "scenario-recorder/recorder.mjs").read_text(encoding="utf-8")
        self.assertEqual(compose.count("${STACK_VERSION:-9.5.2}"), 3)
        self.assertIn("STACK_VERSION=9.5.2", environment)
        self.assertIn("kibana_version: '9.5.2'", recorder)

    def test_coach_and_shared_selectors_stay_identical(self):
        shared = json.loads((ROOT / "learning/selectors/kibana-9.5.json").read_text())
        coach = json.loads((ROOT / "kibana-coach/selectors/kibana-9.5.json").read_text())
        self.assertEqual(shared, coach)
        self.assertEqual(shared["kibana_version"], "9.5.2")
        for target in ("kibana.time_picker", "kibana.time_custom_range", "kibana.time_value", "kibana.time_unit", "kibana.time_apply", "kibana.query_bar", "kibana.add_filter", "kibana.first_result", "kibana.first_trace_value", "kibana.trace_field"):
            self.assertTrue(shared["targets"][target])

    def test_kibana_first_run_prompts_are_suppressed(self):
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        # No fixed public base URL: Kibana then writes alert links as paths, which open on any origin
        # (a localhost base sent iximiuz learners to their own machine), and its missing-base toast is
        # dismissed ahead of time below.
        self.assertNotIn("SERVER_PUBLICBASEURL:", compose)
        self.assertIn('XPACK_SECURITY_SHOWINSECURECLUSTERWARNING: "false"', compose)

        gateway = (ROOT / "kibana-gateway/nginx.conf").read_text(encoding="utf-8")
        self.assertIn('<script src="/incident-coach/assets/v-__COACH_VERSION__/src/kibana-bootstrap.js"></script>', gateway)

        bootstrap = (ROOT / "kibana-coach/src/kibana-bootstrap.js").read_text(encoding="utf-8")
        recorder = (ROOT / "scenario-recorder/recorder.mjs").read_text(encoding="utf-8")
        for key in (
            "discover:docExplorerCalloutClosed",
            "discover:docExplorerUpdateCalloutClosed",
            "core.warnings.publicBaseUrlMissingDismissed",
        ):
            self.assertIn(key, bootstrap)
            self.assertIn(key, recorder)

    def test_launcher_uses_scenario_keys_and_new_tab_handoff(self):
        launcher = (ROOT / "telemetry/index.html").read_text(encoding="utf-8")
        self.assertIn('id="scenario-key"', launcher)
        self.assertIn('minlength="10" maxlength="40"', launcher)
        self.assertNotIn('id="scenario-key" type="text" value="quiet-river-signal" pattern=', launcher)
        self.assertIn("scenario_key:key", launcher)
        # Each start rolls on to a key the service draws, so a scenario started again is a new incident
        # (a key the learner typed is left alone, so an old incident can be replayed).
        self.assertIn("/api/scenario-keys", launcher)
        self.assertIn("await freshKey(scenario);", launcher)
        self.assertIn("rememberKey(scenario, key);", launcher)
        self.assertNotIn('id="session-card"', launcher)
        self.assertNotIn('id="evidence-progress"', launcher)
        self.assertNotIn("Incident evidence is ready", launcher)
        self.assertIn('id="launch-status" role="status" aria-live="polite" hidden', launcher)
        self.assertIn("investigationTab = openPrepTab()", launcher)
        self.assertIn("return window.open(`/preparing#${launchId}`, '_blank')", launcher)
        self.assertIn("signalTab({__url: investigationUrl, __done: true})", launcher)
        self.assertIn("if (!investigationTab) setLaunchStatus", launcher)
        self.assertIn("revealManualOpen('Investigation ready.')", launcher)
        preparing = (ROOT / "telemetry/preparing.html").read_text(encoding="utf-8")
        telemetry_service = (ROOT / "telemetry/service.py").read_text(encoding="utf-8")
        telemetry_image = (ROOT / "telemetry/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("<title>Preparing investigation…</title>", preparing)
        self.assertIn("location.replace(window.__url)", preparing)
        self.assertIn('self.path == "/preparing"', telemetry_service)
        self.assertIn("preparing.html", telemetry_image)

        manifest_schema = json.loads((ROOT / "learning/schemas/run-manifest.schema.json").read_text())
        scenario_key = manifest_schema["properties"]["scenario_key"]
        self.assertEqual(scenario_key, {"type": "string", "minLength": 10, "maxLength": 40})

    def test_launcher_defaults_to_demonstration_without_an_opening_dialog(self):
        launcher = (ROOT / "telemetry/index.html").read_text(encoding="utf-8")
        demonstration = '<option value="demonstration" selected>Demonstration</option>'
        guided = '<option value="guided">Guided practice</option>'

        self.assertLess(launcher.index(demonstration), launcher.index(guided))
        # Solo practice (the launcher's Challenge) is gone: Kibana Quest takes its place, so the launcher
        # offers demonstration and guided practice for every scenario it lists.
        self.assertNotIn('<option value="challenge"', launcher)
        self.assertEqual(launcher.count("<option value="), 2)
        self.assertNotIn('<dialog id="instructions"', launcher)
        self.assertNotIn("instructions.showModal()", launcher)
        manifest = (ROOT / "iximiuz/manifest.yaml").read_text(encoding="utf-8")
        self.assertIn("target: pane", manifest)

    def test_launcher_assistance_options_match_the_closed_control_width(self):
        launcher = (ROOT / "telemetry/index.html").read_text(encoding="utf-8")

        self.assertIn(".select-options { position:absolute", launcher)
        self.assertIn("left:0;right:0;width:auto;box-sizing:border-box", launcher)
        self.assertIn("modeControl.classList.add('enhanced')", launcher)
        self.assertIn("modeTrigger.setAttribute('aria-haspopup', 'listbox')", launcher)
        self.assertIn("modeSelect.selectedIndex = index", launcher)

    def test_kibana_session_starts_automatically_without_browser_install(self):
        launcher = (ROOT / "telemetry/index.html").read_text(encoding="utf-8")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        gateway = (ROOT / "kibana-gateway/nginx.conf").read_text(encoding="utf-8")
        bootstrap = (ROOT / "kibana-coach/src/kibana-bootstrap.js").read_text(encoding="utf-8")
        content_script = (ROOT / "kibana-coach/src/content-script.js").read_text(encoding="utf-8")
        session_client = (ROOT / "kibana-coach/src/session-client.js").read_text(encoding="utf-8")
        learning_service = (ROOT / "learning-service/server.py").read_text(encoding="utf-8")

        for parameter in ("incident_coach_server", "incident_coach_session", "incident_coach_token", "incident_coach_run", "incident_coach_mode"):
            self.assertIn(parameter, launcher)
            self.assertIn(parameter, bootstrap)
        self.assertIn("history.replaceState", bootstrap)
        self.assertIn("startSession(JSON.parse(savedConfig))", content_script)
        self.assertNotIn("host.hidden = session.mode === 'demonstration'", content_script)
        self.assertIn('<aside class="panel" aria-label="Incident coach" hidden>', (ROOT / "kibana-coach/src/ui/coach-panel.js").read_text(encoding="utf-8"))
        self.assertNotIn("incident-coach-pair", content_script)
        self.assertNotIn("/claim", session_client)
        self.assertNotIn("pairing_code", learning_service)
        self.assertIn('"connection_token"', learning_service)
        self.assertIn("kibana-gateway:", compose)
        self.assertIn("location /incident-coach/learning/", gateway)
        self.assertIn("sub_filter '</head>'", gateway)
        self.assertIn("built-in Kibana coach", launcher)
        self.assertIn("if (coachRuntimeReady)", launcher)
        self.assertIn("launchWhenReady()", launcher)
        self.assertIn("investigationTab = openPrepTab()", launcher)
        self.assertIn("${target.origin}/incident-coach/learning", launcher)
        self.assertIn("target.hash = `${route}?${parameters}`", launcher)
        self.assertIn("const hashParameters = new URLSearchParams", bootstrap)
        self.assertIn("access_log off", gateway)


if __name__ == "__main__":
    unittest.main()
