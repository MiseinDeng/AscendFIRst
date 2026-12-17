"""Check the result identity a user receives through loopback HTTP and event replay."""

import hashlib
import io
import json
import threading
import zipfile
from collections import deque

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class ResultVisibilityTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        self.launches = self.root / "launches.txt"
        self.perturbation = self.root / "repeat_measurement"
        (self.project_dir / "variant").write_text("100", encoding="utf-8")
        (self.project_dir / "measure.py").write_text(
            "from pathlib import Path\nimport json, sys\n"
            f"launches = Path({str(self.launches)!r})\n"
            f"perturbation = Path({str(self.perturbation)!r})\n"
            "variant = int(Path('variant').read_text())\n"
            "earlier = launches.read_text().splitlines() if launches.exists() else []\n"
            "with launches.open('a') as journal: journal.write(f'{variant}\\n')\n"
            "if variant == 90 and '90' not in earlier:\n"
            "    print('First candidate execution failed.', file=sys.stderr)\n"
            "    sys.exit(2)\n"
            "cost = 96 if variant == 85 and perturbation.exists() else variant\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified': True, 'metrics': {'cost': cost}}))\n",
            encoding="utf-8",
        )
        self.actions = deque()
        self.replies = {}
        self.reached = [threading.Event(), threading.Event()]
        self.resume = [threading.Event(), threading.Event()]
        self.addCleanup(self.resume[0].set)
        self.addCleanup(self.resume[1].set)
        self.runtime.providers.complete = self.model

    def model(self, messages, *, purpose, **kwargs):
        if purpose == "ticket_planner":
            return {"content": '{"steps":["Check the candidate using the existing contract."]}'}
        self.assertEqual(purpose, "ticket_coder")
        tail = messages[-1]
        if tail.get("role") == "tool":
            self.replies[tail["tool_call_id"]] = json.loads(tail["content"])
        action = self.actions.popleft()
        while isinstance(action, int):
            self.reached[action].set()
            if not self.resume[action].wait(12):
                raise AssertionError("Fixture did not release the live result checkpoint")
            action = self.actions.popleft()
        call_id, name, arguments = action
        return {"content": "", "tool_calls": [{"id": call_id, "name": name, "arguments": arguments}]}

    def start(self, actions, threshold, *, paired=False, ongoing=False):
        self.actions.extend(actions)
        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        self.request("PUT", f'/api/projects/{project["id"]}/contract', {
            "writable": ["variant"],
            "stages": {"measure": {"command": ["{python}", "{source_dir}/measure.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
            "acceptance": {"comparison_anchor": "baseline", "paired_pairs": int(paired)},
        })
        session = self.request("GET", "/api/session")
        self.events, self.stream = self.open_events(f'?event_epoch={session["event_epoch"]}&after={session["event_cursor"]}')
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": "核对成本并保留已验证版本。",
            "options": {"criteria": {"cost": self.criterion(threshold)}, "continue_research": ongoing,
                        "budget_grant": {"max_cycles": 4, "max_evals": 6}}})
        self.ticket_id = ticket["id"]
        self.path = f'/api/tickets/{self.ticket_id}'

    @staticmethod
    def criterion(value):
        return {"metric": "cost", "op": "improve_percent", "value": value}

    def views(self):
        detail = self.request("GET", self.path)
        card, = [row for row in self.request("GET", "/api/tickets")["tickets"] if row["id"] == self.ticket_id]
        brief = card["ticket_briefing"]
        self.assertEqual(card["status"], detail["status"])
        self.assertEqual(brief["current_phase"], detail["current_phase"])
        for counter in ("evals", "physical_runs"):
            self.assertEqual(brief["consumed"][counter], detail["consumed"][counter])
        return detail, brief

    def archive(self, delivery):
        content, headers = self.request("GET", f'{self.path}/deliveries/{delivery["id"]}', raw=True, with_headers=True)
        self.assertEqual(hashlib.sha256(content).hexdigest(), delivery["digest"])
        self.assertEqual(headers["ETag"], f'"{delivery["digest"]}"')
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            return content, json.loads(archive.read("evaluation.json")), archive.read("source/variant")

    def events_until(self, kind, condition):
        relevant = []
        for _ in range(80):
            event = self.event(self.stream)
            if event["ticket_id"] != self.ticket_id:
                continue
            relevant.append(event)
            if event["type"] == kind and condition(event["payload"]):
                return relevant
        self.fail(f"No matching {kind} event")

    def test_failure_retry_then_cache_preserve_evidence_identity_and_charges(self):
        self.start([
            ("edit", "write_file", {"path": "variant", "content": "90"}),
            ("failed", "run_eval", {}), 0, ("retry", "run_eval", {}),
            ("reuse", "run_eval", {}), 1, ("finish", "finish", {"summary": "保留已验证版本。"}),
        ], 15)
        self.assertTrue(self.reached[0].wait(8))
        failed, brief = self.views()
        self.assertEqual(failed["status"], "running")
        self.assertEqual((brief["consumed"]["evals"], brief["consumed"]["physical_runs"]), (2, 2))
        self.assertEqual(failed["runs"][-1]["status"], "failed")
        self.assertIsNone(brief["last_delivery"])
        self.resume[0].set()

        self.assertTrue(self.reached[1].wait(8))
        retried, brief = self.views()
        baseline, bad, passed = retried["runs"]
        self.assertEqual((bad["source_hash"], bad["eval_key"]), (passed["source_hash"], passed["eval_key"]))
        self.assertNotEqual(bad["id"], passed["id"])
        self.assertEqual(self.replies["reuse"]["id"], passed["id"])
        self.assertTrue(self.replies["reuse"]["reused"])
        self.assertEqual(self.replies["reuse"]["physical_runs_added"], 0)
        self.assertEqual(self.launches.read_text().splitlines(), ["100", "90", "90"])
        self.assertEqual((brief["consumed"]["evals"], brief["consumed"]["physical_runs"]), (3, 3))
        for _ in range(3):
            self.request("GET", f'{self.path}/runs/{bad["id"]}/evidence')
            reread, latest = self.views()
            self.assertEqual(latest, brief)
            self.assertEqual(reread["runs"], retried["runs"])
        self.resume[1].set()

        self.wait_until(lambda: self.request("GET", self.path), lambda row: row["status"] == "completed")
        events = self.events_until("ticket.updated", lambda payload: payload["status"] == "completed")
        self.assertEqual([event["payload"]["id"] for event in events if event["type"] == "run.recorded"],
                         [baseline["id"], bad["id"], passed["id"]])

    def test_old_stage_keeps_its_proof_when_fresh_evidence_or_new_terms_change_acceptance(self):
        self.start([
            ("edit", "write_file", {"path": "variant", "content": "85"}),
            ("first", "run_eval", {}), ("stage", "deliver", {"summary": "保留当前达标版本。"}),
            0, ("repeat", "run_eval", {"paired_with": "baseline", "remeasure": True}),
            1, ("interrupted", "finish", {"summary": "这一轮结束。"}),
            ("finish", "finish", {"summary": "保留已验证源码，当前目标暂未达成。"}),
        ], 10, paired=True, ongoing=True)
        self.assertTrue(self.reached[0].wait(8))
        staged, brief = self.views()
        stage = staged["last_delivery"]
        self.assertEqual(brief["last_met_delivery"]["id"], stage["id"])
        original_zip, original_report, source = self.archive(stage)
        self.assertEqual(source, b"85")
        self.assertEqual(original_report["assessment"]["status"], "met")

        self.perturbation.touch()
        self.resume[0].set()
        self.assertTrue(self.reached[1].wait(8))
        current, brief = self.views()
        self.assertEqual(current["champion_run_id"], stage["run_id"])
        self.assertEqual(current["assessment"]["revision"], original_report["assessment"]["revision"])
        self.assertNotEqual(current["assessment"]["evidence_run_id"], original_report["assessment"]["evidence_run_id"])
        self.assertEqual(current["assessment"]["status"], "unmet")
        self.assertEqual(brief["last_delivery"]["status"], "met")
        with self.subTest("an old archive may remain downloadable but must not be shown as current acceptance"):
            self.assertIn(brief.get("assessment_status"), (None, current["assessment"]["status"]))

        self.request("POST", self.path + "/steer", {"message": "改成改善 20%，先保留已验证源码。",
            "changes": {"criteria": {"cost": self.criterion(20)}, "continue_research": False}})
        self.resume[1].set()
        settled = self.wait_until(lambda: self.request("GET", self.path), lambda row: row["status"] == "completed")
        _, brief = self.views()
        self.assertIsNone(brief["last_met_delivery"])
        frozen = self.request("POST", self.path + "/deliveries", {"expected_version": settled["version"]})
        self.assertEqual(frozen["run_id"], stage["run_id"])
        self.assertNotEqual(frozen["id"], stage["id"])
        _, new_report, new_source = self.archive(frozen)
        self.assertEqual(new_source, source)
        self.assertEqual(new_report["assessment"]["status"], "unmet")
        self.assertGreater(new_report["assessment"]["revision"], original_report["assessment"]["revision"])
        self.assertEqual(self.archive(stage)[0], original_zip)
        final, brief = self.views()
        self.assertEqual(final["consumed"], settled["consumed"])
        self.assertEqual(brief["last_delivery"]["id"], frozen["id"])
        self.assertEqual(brief["assessment_status"], "unmet")
