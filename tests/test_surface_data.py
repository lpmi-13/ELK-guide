"""The data the non-Discover packs seed must be readable by the Kibana view each one starts in.

APM, the Infrastructure inventory and the dashboards each read specific shapes; these checks pin the
shapes verified live against Kibana 9.5.2, so a pack keeps working when the generator changes.
"""

import importlib.util
import json
import math
import sys
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "learning-service"))
sys.path.insert(0, str(ROOT / "learning-service" / "engine"))


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SurfaceDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_surfaces", ROOT / "scenario-controller/controller.py")
        cls.evaluator = load_module("evaluator_surfaces", ROOT / "learning-service/engine/evaluator.py")

    def documents(self, pack, seed=7):
        documents, streams, _parameters = self.run_data(pack, seed)
        return documents, streams

    def run_data(self, pack, seed=7):
        """A run's seeded documents, as stored and as each application reads them, and the values it drew."""
        template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
        manifest = self.controller.materialize(template, seed, run_id=f"run-{seed:012d}")
        application = manifest["scenario"]["starting_view"]["app"]
        documents = self.controller.generate_seeded_events(manifest)
        streams = [self.controller._application_document(document, application, manifest) for document in documents]
        return documents, streams, manifest["parameters"]

    def test_apm_errors_carry_a_grouping_key_and_transactions_drop_their_span(self):
        # APM's trace API rejects an error without error.grouping_key, and a transaction that still
        # carries its dependency's `span` is drawn as that span.
        _documents, streams = self.documents("trace-error-propagation")
        errors = [document for _stream, document in streams if document.get("processor", {}).get("event") == "error"]
        transactions = [document for stream, document in streams if stream and document.get("processor", {}).get("event") == "transaction"]
        self.assertTrue(errors)
        for error in errors:
            self.assertTrue(error["error"]["grouping_key"])
            self.assertEqual(error["error"]["exception"][0]["type"], error["error"]["type"])
        self.assertTrue(transactions)
        self.assertFalse([document for document in transactions if "span" in document])

    def test_every_failing_trace_carries_the_whole_call_chain(self):
        for seed in (7, 8, 9, 10):
            documents, _streams, parameters = self.run_data("trace-error-propagation", seed)
            chain = parameters["incident"]
            edge = [document for document in documents if document["service"]["name"] == chain["edge"] and document.get("message") == "edge returned generic downstream failure" and document["processor"]["event"] == "transaction"]
            # The pack's 34 requests are for 10 minutes. An APM incident runs 20, at the same rate.
            template = json.loads((ROOT / "learning/scenarios/trace-error-propagation/scenario.json").read_text())
            self.assertEqual(len(edge), self.controller._signal_shape(self.controller.materialize(template, seed, run_id=f"run-{seed:012d}"))[2])
            self.assertEqual(len(edge), round(34 * (1200 - 10) / (600 - 10)))
            by_parent = {}
            for document in documents:
                if document["processor"]["event"] == "transaction" and document.get("parent"):
                    by_parent.setdefault((document["trace"]["id"], document["parent"]["id"]), []).append(document)
            for request in edge:
                caller = by_parent[(request["trace"]["id"], request["transaction"]["id"])]
                self.assertEqual([item["service"]["name"] for item in caller], [chain["caller"]])
                origin = by_parent[(request["trace"]["id"], caller[0]["span"]["id"])]
                self.assertEqual([(item["service"]["name"], item["span"]["name"], item["error"]["type"]) for item in origin],
                                 [(chain["origin"], chain["origin_span"], chain["error_type"])])

    def test_every_failing_payment_trace_has_its_application_log(self):
        documents, streams, parameters = self.run_data("trace-log-correlation")
        failing = {document["trace"]["id"] for document in documents if document.get("message") == "trace span failed without full context"}
        logs = [(stream, document) for stream, document in streams if document.get("message") == parameters["incident"]["log_message"]]
        self.assertTrue(logs)
        self.assertEqual({document["trace"]["id"] for _stream, document in logs}, failing)
        self.assertTrue(all(stream.startswith("logs-") for stream, _document in logs))

    def test_a_failed_request_reports_its_http_result(self):
        documents, _streams, parameters = self.run_data("trace-error-propagation")
        edge = next(document for document in documents if document["service"]["name"] == parameters["incident"]["edge"] and document["processor"]["event"] == "transaction"
                    and document["event"]["outcome"] == "failure")
        self.assertEqual(edge["transaction"]["result"], "HTTP 5xx")

    def test_host_metrics_are_system_module_samples_with_healthy_peers(self):
        documents, streams, parameters = self.run_data("cpu-saturation")
        metrics = [document for stream, document in streams if stream and stream.startswith("metrics-")]
        self.assertTrue(metrics)
        self.assertEqual({document["event"]["module"] for document in metrics}, {"system"})
        peers = [document["system"]["cpu"]["total"]["norm"]["pct"] for document in metrics if document["host"]["name"].startswith("instance-")]
        self.assertTrue(peers)
        self.assertTrue(all(0.12 <= value <= 0.42 for value in peers))
        host = f'{parameters["incident"]["service"]}-{parameters["node"]}'
        outlier = {document["system"]["cpu"]["total"]["norm"]["pct"] for document in metrics if document["host"]["name"] == host}
        self.assertEqual(outlier, {parameters["cpu"]["fraction"]})
        # The queueing warning is the host's log line, not a metric sample.
        warnings = [stream for stream, document in streams if document.get("message") == "request queueing aligned with CPU peak"]
        self.assertTrue(warnings)
        self.assertTrue(all(stream.startswith("logs-") for stream in warnings))

    def test_pod_metrics_are_the_kubernetes_pod_metricset(self):
        # The pods view needs kubernetes.pod.uid, and reads memory against the pod's limit only when
        # usage against its node is reported too.
        documents, streams, parameters = self.run_data("memory-leak-and-restarts")
        service, neighbour = parameters["services"]
        names = [f"{service}-{parameters['pods'][0]}", f"{service}-{parameters['pods'][1]}", f"{service}-{parameters['pods'][2]}", f"{neighbour}-{parameters['pods'][3]}"]
        pods = [document for stream, document in streams if stream and stream.startswith("metrics-kubernetes.pod-")]
        self.assertEqual({document["kubernetes"]["pod"]["name"] for document in pods}, set(names))
        for document in pods:
            self.assertEqual((document["event"]["module"], document["metricset"]["name"]), ("kubernetes", "pod"))
            self.assertEqual(document["kubernetes"]["pod"]["uid"], document["kubernetes"]["pod"]["name"])
            self.assertIn("pct", document["kubernetes"]["pod"]["memory"]["usage"]["limit"])
            self.assertIn("pct", document["kubernetes"]["pod"]["memory"]["usage"]["node"])
        leaking = {document["kubernetes"]["pod"]["memory"]["usage"]["limit"]["pct"] for document in pods if document["kubernetes"]["pod"]["name"] == names[0]}
        self.assertEqual(leaking, {parameters["memory"]["fraction"]})
        restarts = [(stream, document) for stream, document in streams if document.get("message") == f"first {service} pod restart"]
        self.assertTrue(restarts)
        self.assertTrue(all(stream.startswith("logs-") and document["kubernetes"]["pod"]["uid"] == names[0] for stream, document in restarts))

    def test_a_validator_value_naming_the_answer_resolves_to_it(self):
        # Playbooks are stored unsubstituted, so "${truth.finding}" must resolve when the evaluator
        # compares; otherwise the step could never be satisfied.
        session = {"manifest": {"scenario": {"truth": {"answers": {"finding": "eu-west-2"}}}}}
        selected = {"kind": "selected_value", "value": "${truth.finding}"}
        filtered = {"kind": "filter_contains", "field": "cloud.region", "value": "${truth.finding}"}
        self.assertTrue(self.evaluator.validate_selected_value(session, {"details": {"value": "eu-west-2"}}, {}, selected))
        self.assertFalse(self.evaluator.validate_selected_value(session, {"details": {"value": "us-east-1"}}, {}, selected))
        self.assertTrue(self.evaluator.validate_filter_contains(session, {"details": {"field": "cloud.region", "value": "eu-west-2"}}, {}, filtered))

    def test_a_completed_run_is_reclaimed_after_its_retention_unless_stopped_first(self):
        run = {"manifest": {"run_id": "run-00000000000a"}, "reclaimed": threading.Event()}
        with patch.object(self.controller, "COMPLETED_RETENTION_SECONDS", 0), patch.object(self.controller, "cleanup_run") as cleanup:
            self.controller.reclaim_after_retention(run)
            cleanup.assert_called_once_with(run)
        run["reclaimed"].set()
        with patch.object(self.controller, "COMPLETED_RETENTION_SECONDS", 0), patch.object(self.controller, "cleanup_run") as cleanup:
            self.controller.reclaim_after_retention(run)
            cleanup.assert_not_called()

    def test_every_inventory_entity_keeps_reporting_for_the_life_of_the_run(self):
        # The inventory reads about the last minute and draws a host with nothing newer as 0%, so seeded
        # readings that stop at provisioning would drop every entity to 0% a minute later.
        from datetime import datetime, timedelta, timezone
        for pack in ("cpu-saturation", "hot-instance-imbalance", "memory-leak-and-restarts"):
            with self.subTest(pack=pack):
                template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
                manifest = self.controller.materialize(template, 7, run_id="run-000000000007")
                documents = self.controller.generate_seeded_events(manifest)
                now = datetime.now(timezone.utc)
                tail = self.controller._metric_tail(manifest, documents, "metrics", now)
                entity = lambda document: self.controller._lookup_nested(document, "kubernetes.pod.name") or self.controller._lookup_nested(document, "host.name")
                entities = {entity(document) for document in documents if document.get("processor", {}).get("event") == "metric"}
                self.assertEqual({entity(reading) for reading in tail}, entities)
                for name in entities:
                    times = sorted(datetime.fromisoformat(reading["@timestamp"]) for reading in tail if entity(reading) == name)
                    self.assertLessEqual(times[0], now)
                    self.assertGreaterEqual(times[-1], now + timedelta(hours=2))
                    self.assertTrue(all(later - earlier <= timedelta(seconds=30) for earlier, later in zip(times, times[1:])))
                # Each entity reads both metrics, so neither view of the inventory draws one at 0%.
                for reading in tail:
                    self.assertIsNotNone(self.controller._lookup_nested(reading, "system.cpu.total.norm.pct"))
                    self.assertIsNotNone(self.controller._lookup_nested(reading, "system.memory.actual.used.pct"))
                # The outlier keeps its own reading.
                signal = manifest["scenario"]["provisioning"]["seeded_events"]["signal"]
                outlier = self.controller._lookup_nested(signal, "kubernetes.pod.name") or self.controller._lookup_nested(signal, "host.name")
                path = "system.memory.actual.used.pct" if pack == "memory-leak-and-restarts" else "system.cpu.total.norm.pct"
                wanted = self.controller._lookup_nested(signal, path)
                self.assertTrue([reading for reading in tail if entity(reading) == outlier])
                self.assertTrue(all(self.controller._lookup_nested(reading, path) == wanted for reading in tail if entity(reading) == outlier))

    def test_the_metric_tail_never_reaches_other_surfaces_or_the_runs_own_index(self):
        from datetime import datetime, timezone
        template = json.loads((ROOT / "learning/scenarios/slow-dependency-trace/scenario.json").read_text())
        manifest = self.controller.materialize(template, 7, run_id="run-000000000007")
        documents = self.controller.generate_seeded_events(manifest)
        self.assertEqual(self.controller._metric_tail(manifest, documents, "apm", datetime.now(timezone.utc)), [])

    def test_every_retry_trace_shows_each_attempt_one_after_another(self):
        # A learner may open any trace sample, so each must carry the spans the step reads; a transaction
        # without its own duration is drawn at APM's 120 ms default, shorter than its calls.
        attempt_counts = set()
        for seed in range(7, 19):
            documents, _streams, parameters = self.run_data("retry-amplification", seed)
            incident, retry = parameters["incident"], parameters["retry"]
            attempt_counts.add(retry["attempts"])
            transactions = [document for document in documents if document.get("processor", {}).get("event") == "transaction" and document.get("transaction", {}).get("name") == incident["transaction"] and document.get("retry", {}).get("count") == retry["attempts"]]
            self.assertTrue(transactions)
            spans = [document for document in documents if document.get("processor", {}).get("event") == "span" and document.get("span", {}).get("name") == incident["operation"]]
            for transaction in transactions:
                attempts = sorted((span for span in spans if span["trace"]["id"] == transaction["trace"]["id"]), key=lambda span: span["@timestamp"])
                self.assertEqual(len(attempts), retry["attempts"])
                # Each request runs at its own pace (_request_paces), its calls with it: each call starts
                # after the one before it ends, and the request lasts longer than all of them.
                begun = datetime_from_iso(transaction["@timestamp"])
                ends = [(datetime_from_iso(span["@timestamp"]) - begun).total_seconds() * 1_000_000 + span["span"]["duration"]["us"] for span in attempts]
                self.assertGreater(transaction["transaction"]["duration"]["us"], max(ends))
                for earlier, later in zip(attempts, attempts[1:]):
                    self.assertGreater((datetime_from_iso(later["@timestamp"]) - datetime_from_iso(earlier["@timestamp"])).total_seconds() * 1_000_000, earlier["span"]["duration"]["us"])
                # Each hangs off its request; an orphan draws "the trace document is incomplete" over the waterfall.
                for attempt in attempts:
                    self.assertEqual(attempt["parent"]["id"], transaction["transaction"]["id"])
                    self.assertEqual(attempt["transaction"]["id"], transaction["transaction"]["id"])
            # One root per trace: two transactions sharing a trace.id would double its spans.
            roots = [transaction["trace"]["id"] for transaction in transactions]
            self.assertEqual(len(roots), len(set(roots)))
        # Runs differ in how many times a request calls the dependency.
        self.assertEqual(attempt_counts, {2, 3, 4})

    def test_every_apm_incident_group_spreads_across_the_latency_distribution(self):
        """APM's Latency distribution buckets a transaction group's requests on a log scale, 100 buckets from
        the fastest request to twice the slowest (Kibana 9.5.2). Requests that all took one authored time
        land in its first bucket and leave the chart empty, so each request runs at its own pace
        (_request_paces): the incident's group reaches across most of the chart, in many buckets. The
        slow-dependency pack's requests all stay above the 2.5-second limit its briefing names, and the slow
        call keeps the share of each request that its copy states."""
        for pack in sorted(path.parent.name for path in (ROOT / "learning/scenarios").glob("*/scenario.json")):
            template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
            if template["starting_view"]["app"] != "apm":
                continue
            for seed in (7, 8, 9):
                documents, _streams, parameters = self.run_data(pack, seed)
                manifest = self.controller.materialize(template, seed, run_id=f"run-{seed:012d}")
                signal = manifest["scenario"]["provisioning"]["seeded_events"]["signal"]
                # The group as APM opens on it (the last 15 minutes): the incident's requests. Its usual
                # traffic ran before them (test_an_apm_incident_fills_the_opening_view_...).
                view = timedelta(minutes=int(self.controller.APM_WINDOW.removeprefix("now-").removesuffix("m")))
                anchor = datetime.fromisoformat(manifest["created_at"])
                group = [document for document in documents if document.get("processor", {}).get("event") == "transaction"
                         and document["service"]["name"] == signal["service"]["name"] and document["transaction"]["name"] == signal["transaction"]["name"]
                         and anchor - view <= datetime.fromisoformat(document["@timestamp"]) <= anchor]
                durations = [document["transaction"]["duration"]["us"] for document in group]
                low, high = min(durations), 2 * max(durations)
                bucket = lambda value: int(99 * math.log(value / low) / math.log(high / low))
                with self.subTest(pack=pack, seed=seed):
                    self.assertGreaterEqual(len(durations), 30)
                    # The slowest request is about halfway across the chart or further (its last half holds
                    # only the 2x). The incident runs 5 minutes longer than the view, so now and then its
                    # slowest requests come before it, and the slowest in view sits just short of halfway.
                    self.assertGreaterEqual(bucket(max(durations)), 45)
                    self.assertGreaterEqual(len({bucket(value) for value in durations}), 15)
                    if pack == "slow-dependency-trace":
                        self.assertGreater(low, 2_500_000)
                        spans = {document["trace"]["id"]: document["span"]["duration"]["us"] for document in documents
                                 if document.get("processor", {}).get("event") == "span" and document["span"]["name"] == parameters["incident"]["operation"]}
                        for document in group:
                            self.assertEqual(round(100 * spans[document["trace"]["id"]] / document["transaction"]["duration"]["us"]), parameters["durations"]["share"])

    def test_a_hosts_log_evidence_belongs_to_that_host(self):
        # The step reads the outlier's own Logs tab, which lists only lines carrying its host.name.
        hosts = {"hot-instance-imbalance": lambda parameters: f'{parameters["incident"]["service"]}-{parameters["nodes"][0]}',
                 "cpu-saturation": lambda parameters: f'{parameters["incident"]["service"]}-{parameters["node"]}'}
        for pack, outlier in hosts.items():
            with self.subTest(pack=pack):
                _documents, streams, parameters = self.run_data(pack)
                host = outlier(parameters)
                logs = [document for stream, document in streams if stream and stream.startswith("logs-")]
                self.assertTrue([document for document in logs if document.get("host", {}).get("name") == host])


def datetime_from_iso(value):
    from datetime import datetime
    return datetime.fromisoformat(value)


if __name__ == "__main__":
    unittest.main()


class AlertRuleTests(unittest.TestCase):
    """Kibana keeps alert rules as "multiple-isolated" saved objects: a rule id is unique across every
    Space (verified 9.5.2, a second Space gets 409 and then 404). An earlier run's Space keeps its rule
    for COMPLETED_RETENTION_SECONDS, so a demonstration followed at once by guided practice of the alert
    pack must not reuse the id."""

    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_alert_rules", ROOT / "scenario-controller/controller.py")

    def manifest(self, run_id):
        template = json.loads((ROOT / "learning/scenarios/active-alert-triage/scenario.json").read_text())
        manifest = self.controller.materialize(template, 4, run_id=run_id)
        manifest["space_id"] = f"lab-{run_id[-12:]}"
        return manifest

    def create(self, manifest, answers):
        calls = []
        def kibana(path, method="GET", *args, **kwargs):
            calls.append((method, path))
            return answers[method]
        resource = manifest["scenario"]["provisioning"]["managed_resources"][0]
        with patch.object(self.controller, "kibana_json", side_effect=kibana):
            return self.controller.create_alert_rule(manifest, resource), calls

    def test_each_run_names_its_rule_and_waits_for_that_rule(self):
        first, second = self.manifest("run-000000000001"), self.manifest("run-000000000002")
        (made, calls), (other, _calls) = self.create(first, {"POST": (200, {})}), self.create(second, {"POST": (200, {})})
        self.assertNotEqual(made["id"], other["id"])
        self.assertEqual(calls, [("POST", f"/s/{first['space_id']}/api/alerting/rule/{made['id']}")])
        ready = next(item for item in first["scenario"]["provisioning"]["readiness_validators"] if item["kind"] == "kibana_rule_ready")
        self.assertEqual(self.controller._substitute(ready["path"], first), f"/s/{first['space_id']}/api/alerting/rule/{made['id']}")

    def test_a_rule_id_held_by_another_space_fails_the_run_at_once(self):
        manifest = self.manifest("run-000000000003")
        with self.assertRaisesRegex(RuntimeError, "409"):
            self.create(manifest, {"POST": (409, {"error": "Conflict"}), "GET": (404, {})})
        # Provisioning that runs again finds its own rule in its own Space.
        made, calls = self.create(manifest, {"POST": (409, {"error": "Conflict"}), "GET": (200, {})})
        self.assertEqual([method for method, _path in calls], ["POST", "GET"])

    @staticmethod
    def matches(document, query):
        """A rule's `term` query against a seeded document (`message.keyword` reads `message`)."""
        (field, value), = query["term"].items()
        current = document
        for part in field.removesuffix(".keyword").split("."):
            current = current.get(part) if isinstance(current, dict) else None
        return current == value

    def rules(self, manifest):
        """Each managed rule as the controller sends it to Kibana: its name, query and params."""
        sent = []
        def kibana(path, method="GET", payload=None, *args, **kwargs):
            sent.append(payload)
            return 200, {}
        with patch.object(self.controller, "kibana_json", side_effect=kibana):
            for resource in manifest["scenario"]["provisioning"]["managed_resources"]:
                self.controller.create_alert_rule(manifest, resource)
        return [{"name": rule["name"], "query": json.loads(rule["params"]["esQuery"])["query"], "params": rule["params"]} for rule in sent]

    def test_routine_alerts_fire_beside_the_incident_and_leave_its_alert_as_it_was(self):
        """G-9: the page's alert arrives among routine ones. One fires on harmless warnings, one has
        already recovered, and neither changes what the incident's alert counts or opens."""
        from datetime import datetime
        for seed in range(12):
            with self.subTest(seed=seed):
                manifest = self.manifest(f"run-0000000001{seed:02d}")
                documents = self.controller.generate_seeded_events(manifest)
                incident, firing, recovered = self.rules(manifest)
                parameters = manifest["parameters"]
                self.assertEqual(incident["name"], f"{parameters['incident']['label']} customer failures")
                self.assertEqual([firing["name"], recovered["name"]], [parameters["routine"]["firing"]["name"], parameters["routine"]["recovered"]["name"]])
                # The coach finds a row by its rule's name, so no routine name may hold the incident's.
                for routine in (firing, recovered):
                    self.assertNotIn(incident["name"], routine["name"])
                    self.assertNotIn("customer", routine["name"].lower())
                # Only the recovered rule counts new matches alone, which is what makes it recover.
                self.assertEqual([rule["params"]["excludeHitsFromPreviousRun"] for rule in (incident, firing, recovered)], [False, False, True])
                self.assertEqual(incident["query"], {"term": {"event.outcome.keyword": "failure"}})
                counted = [document for document in documents if self.matches(document, incident["query"])]
                for routine in (firing, recovered):
                    own = [document for document in documents if self.matches(document, routine["query"])]
                    self.assertGreaterEqual(len(own), 5, routine["name"])
                    # Harmless: warnings from successful work, none of them in the incident's count.
                    self.assertTrue(all(document["event"]["outcome"] == "success" and document["log"]["level"] == "warn" for document in own))
                    self.assertFalse(any(self.matches(document, routine["query"]) for document in counted))
                # Every routine warning is inside the rules' 15-minute window, so the firing alert is active.
                anchor = self.controller._seed_anchor(manifest)
                for document in documents:
                    if self.matches(document, firing["query"]):
                        age = (anchor - datetime.fromisoformat(document["@timestamp"])).total_seconds()
                        self.assertTrue(0 < age < 15 * 60, age)

    def test_readiness_waits_for_every_rule_and_the_table_lists_every_status(self):
        manifest = self.manifest("run-000000000009")
        validators = manifest["scenario"]["provisioning"]["readiness_validators"]
        text = json.dumps(validators)
        for resource in manifest["scenario"]["provisioning"]["managed_resources"]:
            self.assertIn(resource["id"], text)
        recovered = next(item for item in validators if item["id"] == "routine-recovered")
        query = self.controller._substitute(recovered["query"], manifest)
        self.assertIn({"term": {"kibana.alert.status": "recovered"}}, query["bool"]["filter"])
        self.assertIn({"term": {"kibana.alert.rule.uuid": "routine-recovered-run-000000000009"}}, query["bool"]["filter"])
        # Kibana's Alerts page lists only active alerts unless its Status control is cleared.
        self.assertIn("field_name:kibana.alert.status,selected_options:!()", manifest["scenario"]["starting_view"]["path"])


class BackgroundRequestTests(unittest.TestCase):
    """A run's ordinary background traffic reaches hours before its own seeded hour and hours after it
    was created, so a wide window shows a system that was already running and an investigation picked
    up later still shows requests arriving. It is indexed off the path to READY."""

    @classmethod
    def setUpClass(cls):
        cls.controller = load_module("scenario_controller_background", ROOT / "scenario-controller/controller.py")

    def manifests(self):
        catalog = json.loads((ROOT / "learning/catalog.json").read_text())["scenarios"]
        for entry in [item for item in catalog if item.get("track") == "mvp"]:
            template = json.loads((ROOT / "learning" / entry["pack"] / "scenario.json").read_text())
            yield entry["id"], self.controller.materialize(template, 3, run_id="run-000000000003")

    def test_background_requests_reach_hours_either_side_and_never_repeat_the_incident(self):
        from datetime import datetime, timedelta
        for pack, manifest in self.manifests():
            anchor = datetime.fromisoformat(manifest["created_at"])
            background = self.controller._background_requests(manifest)
            # A pack's everyday failures (_everyday_failures) reach as far as the background, and are not the incident.
            everyday = {document["trace"]["id"] for _offset, document in self.controller._everyday_failures(manifest)}
            seeded = [document for document in self.controller.generate_seeded_events(manifest) if document["trace"]["id"] not in everyday]
            # The incident's own lines: logged by failures and never by a request that succeeded (a
            # background warning shows up on both).
            messages = lambda outcome: {self.controller._lookup_nested(document, "message") for document in seeded
                                        if self.controller._lookup_nested(document, "event.outcome") == outcome}
            signal_messages = messages("failure") - messages("success")
            moments = sorted(datetime.fromisoformat(document["@timestamp"]) for document in background)
            hour = [moment for moment in moments if anchor - timedelta(hours=1) < moment < anchor - timedelta(seconds=90)]
            with self.subTest(pack=pack):
                # Six hours before the pack's own hour, and six after the run was created,
                self.assertLess(moments[0], anchor - timedelta(hours=6.9))
                self.assertGreater(moments[-1], anchor + timedelta(hours=5.9))
                # leaving the pack's own hour (the one the coach works in) as the pack seeded it,
                self.assertLessEqual(len(hour), 2)
                # with no gap a histogram would show as traffic stopping, either side of that hour,
                outside = [moment for moment in moments if not anchor - timedelta(hours=1) < moment < anchor - timedelta(seconds=90)]
                gaps = [(later - earlier).total_seconds() for earlier, later in zip(outside, outside[1:]) if later < anchor - timedelta(hours=1) or earlier > anchor - timedelta(seconds=90)]
                self.assertLess(max(gaps), 300)
                # and never the incident: no failed request but the everyday ones, none of its messages.
                self.assertFalse([document for document in background if self.controller._lookup_nested(document, "event.outcome") == "failure" and document["trace"]["id"] not in everyday])
                self.assertFalse({self.controller._lookup_nested(document, "message") for document in background} & signal_messages)

    def test_apm_runs_have_a_healthy_day_before_for_the_comparison(self):
        # APM compares its window with the same window a day earlier (Comparison: Day before, on by
        # default in 9.5.2). The incident's transaction group ran then too, at the incident's rate,
        # every request a success in an ordinary time, and only in the APM streams.
        from datetime import datetime, timedelta
        for pack in ("slow-dependency-trace", "trace-log-correlation"):
            template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
            manifest = self.controller.materialize(template, 7, run_id="run-000000000007")
            anchor = datetime.fromisoformat(manifest["created_at"])
            profile = manifest["scenario"]["provisioning"]["seeded_events"]
            signal = self.controller._substitute(profile["signal"], manifest)
            yesterday = self.controller._day_before_requests(manifest)
            group = [document for document in yesterday
                     if (document["service"]["name"], document["transaction"]["name"]) == (signal["service"]["name"], signal["transaction"]["name"])]
            with self.subTest(pack=pack):
                self.assertTrue(group)
                self.assertEqual({document["event"]["outcome"] for document in yesterday}, {"success"})
                self.assertEqual({document["service"]["environment"] for document in yesterday}, {manifest["run_id"]})
                self.assertLess(max(document["transaction"]["duration"]["us"] for document in group), 300_000)
                # The day-before window of APM's opening view (now-15m) all through the run's first hour,
                for minutes in (0, 30, 60):
                    start = anchor + timedelta(minutes=minutes) - timedelta(days=1, minutes=15)
                    window = [document for document in group if start <= datetime.fromisoformat(document["@timestamp"]) <= start + timedelta(minutes=15)]
                    # at the incident's rate (its requests over its window), give or take one request.
                    newest, oldest, count = self.controller._signal_shape(manifest)
                    rate = count / ((oldest - newest) / 60)
                    self.assertAlmostEqual(len(window), rate * 15, delta=rate + 1)
                # and its own background too.
                self.assertGreater(len(yesterday), len(group))
        for pack in ("dashboard-drilldown-to-evidence", "active-alert-triage", "discover-time-window"):
            template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
            with self.subTest(pack=pack):
                self.assertEqual(self.controller._day_before_requests(self.controller.materialize(template, 7, run_id="run-000000000007")), [])

    def test_an_apm_incident_fills_the_opening_view_and_its_group_ran_normally_before_it(self):
        # APM opens on the last 15 minutes, and the packs' cards say every request of the incident's
        # transaction group there failed or was slow. So the incident reaches further back than that view,
        # however late the learner opens it, and before it the group ran normally at the incident's rate.
        from datetime import datetime, timedelta
        view = timedelta(minutes=int(self.controller.APM_WINDOW.removeprefix("now-").removesuffix("m")))
        for pack in ("slow-dependency-trace", "trace-log-correlation", "trace-error-propagation", "retry-amplification"):
            template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
            for seed in (3, 7):
                manifest = self.controller.materialize(template, seed, run_id="run-000000000007")
                anchor = datetime.fromisoformat(manifest["created_at"])
                profile = manifest["scenario"]["provisioning"]["seeded_events"]
                signal = self.controller._substitute(profile["signal"], manifest)
                key = (signal["service"]["name"], signal["transaction"]["name"])

                def group(documents):
                    return [document for document in documents if document.get("processor", {}).get("event") == "transaction"
                            and (document["service"]["name"], document.get("transaction", {}).get("name")) == key]

                def moment(document):
                    return datetime.fromisoformat(document["@timestamp"])

                seeded = group(self.controller.generate_seeded_events(manifest))
                incident = [document for document in seeded if document["message"] != "request completed"]
                # The pack's hour carries the usual traffic since that hour began, the background the rest.
                usual = [document for document in seeded if document["message"] == "request completed"] + group(self.controller._background_requests(manifest))
                newest, oldest, count = self.controller._signal_shape(manifest)
                rate = count / ((oldest - newest) / 60)
                with self.subTest(pack=pack, seed=seed):
                    self.assertGreater(timedelta(seconds=oldest), view + timedelta(minutes=3))
                    self.assertTrue(usual)
                    self.assertEqual({document["event"]["outcome"] for document in usual}, {"success"})
                    self.assertEqual({document["message"] for document in usual}, {"request completed"})
                    self.assertLess(max(document["transaction"]["duration"]["us"] for document in usual), 300_000)
                    # None of the usual traffic is in the opening view, opened at once or minutes later,
                    for delay in (0, 3, 10):
                        end = anchor + timedelta(minutes=delay)
                        self.assertFalse([document for document in usual if end - view <= moment(document) <= end])
                    # it stops where the incident starts, and it runs at the incident's rate.
                    self.assertLess(max(map(moment, usual)), min(map(moment, incident)))
                    # The incident's first request is where its window starts, and the usual traffic hands
                    # over to it within one of its requests' spacing,
                    self.assertEqual(min(map(moment, incident)), anchor - timedelta(seconds=oldest))
                    self.assertLess(min(map(moment, incident)) - max(map(moment, usual)), timedelta(seconds=60 / rate))
                    # and the usual traffic runs on at that rate, through the pack's hour and before it.
                    for later in (20, 60, 180):
                        hour = [document for document in usual if anchor - timedelta(minutes=later + 60) <= moment(document) <= anchor - timedelta(minutes=later)]
                        self.assertAlmostEqual(len(hour), rate * 60, delta=rate + 1)
                    self.assertEqual({document["service"]["environment"] for document in usual}, {manifest["run_id"]})
        for pack in ("dashboard-drilldown-to-evidence", "active-alert-triage", "discover-time-window"):
            template = json.loads((ROOT / "learning/scenarios" / pack / "scenario.json").read_text())
            manifest = self.controller.materialize(template, 7, run_id="run-000000000007")
            signal = self.controller._substitute(manifest["scenario"]["provisioning"]["seeded_events"].get("signal", {}), manifest)
            with self.subTest(pack=pack):
                self.assertEqual(self.controller._signal_window(manifest)[1], int(manifest["scenario"]["provisioning"]["seeded_events"].get("signal_window_seconds", [10, 600])[1]))
                self.assertFalse([document for document in self.controller._background_requests(manifest)
                                  if document.get("transaction", {}).get("name") and document["transaction"]["name"] == (signal.get("transaction") or {}).get("name")
                                  and document["message"] == "request completed" and document["service"]["name"] == (signal.get("service") or {}).get("name")
                                  and (signal.get("transaction") or {}).get("name")])

    def test_the_incident_is_seeded_without_the_background_which_follows_on_its_own(self):
        import io
        import threading
        bodies = []

        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *_): return False

        def fake_urlopen(request, timeout=None):
            bodies.append((request.full_url, request.data.decode()))
            return Response(json.dumps({"errors": False, "items": []}).encode())

        controller = self.controller
        original = controller.urlopen, controller.update_run, controller.get_run, controller.emit
        controller.urlopen, controller.update_run = fake_urlopen, lambda *_args, **_kwargs: True
        controller.get_run, controller.emit = (lambda _run_id: {"data_streams": []}), (lambda *_args, **_kwargs: None)
        try:
            _pack, manifest = next(iter(self.manifests()))
            controller.bulk_seed(manifest)
            seeded = sum(1 for line in bodies[0][1].splitlines() if line.startswith('{"index"'))
            self.assertEqual(seeded, len(controller.generate_seeded_events(manifest)))
            self.assertIn("refresh=wait_for", bodies[0][0])
            controller.seed_background(manifest, threading.Event())
            background = sum(1 for line in bodies[1][1].splitlines() if line.startswith('{"index"'))
            self.assertEqual(background, len(controller._background_requests(manifest)))
            # An APM run's day before goes to its APM streams only (create lines), never the run's index.
            apm = controller.materialize(json.loads((ROOT / "learning/scenarios/slow-dependency-trace/scenario.json").read_text()), 3, run_id="run-000000000003")
            controller.seed_background(apm, threading.Event())
            lines = bodies[-1][1].splitlines()
            self.assertEqual(sum(1 for line in lines if line.startswith('{"index"')), len(controller._background_requests(apm)))
            self.assertEqual(sum(1 for line in lines if line.startswith('{"create"')),
                             len(controller._background_requests(apm)) + len(controller._day_before_requests(apm)))
            bodies.pop()
            # Nobody waits for it, so it doesn't wait for Elasticsearch's refresh.
            self.assertNotIn("refresh", bodies[1][0])
            stopped = threading.Event()
            stopped.set()
            controller.seed_background(manifest, stopped)
            self.assertEqual(len(bodies), 2)
        finally:
            controller.urlopen, controller.update_run, controller.get_run, controller.emit = original
