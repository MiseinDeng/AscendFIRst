"""Recover a Coder's planning request through the workspace API and CPU evaluator."""

import json
import shutil
import threading
from collections import deque
from pathlib import Path

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class PlanRecoveryTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    reason = "The changed implementation has verified timing evidence."
    question = "Should the remaining evaluation be used for an independent comparison?"

    def setUp(self):
        super().setUp()
        example = Path(__file__).resolve().parents[1] / "examples" / "vector_add"
        shutil.copytree(example, self.project_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        path = self.project_dir / "ascendfirst.json"
        contract = json.loads(path.read_text(encoding="utf-8"))
        # Always retain the baseline champion. The candidate still yields real correctness and timing evidence.
        contract["acceptance"]["min_improvement_percent"] = 100
        path.write_text(json.dumps(contract), encoding="utf-8")
        self.plans = []
        self.coder_steps = deque(("edit_file", "run_eval", "request_plan", "finish", "finish"))
        self.candidate_id = None
        self.request_in_flight = threading.Event()
        self.release_request = threading.Event()
        self.addCleanup(self.release_request.set)
        self.pause_request = False
        self.runtime.providers.complete = self.model
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})

    def model(self, messages, *, purpose, **kwargs):
        if purpose == "ticket_planner":
            self.plans.append(json.loads(messages[-1]["content"]))
            return {"content": '{"steps":["Compare the retained evidence."]}', "tool_calls": []}
        self.assertEqual(purpose, "ticket_coder")
        name = self.coder_steps.popleft()
        if name == "edit_file":
            arguments = {"path": "vector_add.py", "anchor": "[a + b for a, b in zip(left, right)]",
                         "replacement": "list(map(int.__add__, left, right))"}
        elif name == "run_eval":
            arguments = {}
        elif name == "request_plan":
            self.assertEqual(self.plans, [])
            measured = json.loads(messages[-1]["content"])
            self.assertTrue(measured["evidence"]["verified"])
            self.candidate_id = measured["id"]
            arguments = {"reason": self.reason, "evidence_refs": [self.candidate_id], "unresolved": self.question}
            if self.pause_request:
                self.request_in_flight.set()
                self.assertTrue(self.release_request.wait(5))
        else:
            self.assertEqual(name, "finish")
            arguments = {"summary": "Finished this research cycle with the retained evidence."}
        call = {"id": name, "name": name, "arguments": arguments}
        return {"content": "", "tool_calls": [call]}

    def start_ticket(self, max_cycles=1):
        ticket = self.request("POST", "/api/tickets", {"project_id": self.project["id"],
            "goal": "Optimize vector addition while retaining a reliable version.",
            "options": {"budget_grant": {"max_cycles": max_cycles, "max_evals": 3}}})
        self.route = "/api/tickets/" + ticket["id"]

    def settled(self, status):
        result = self.wait_until(lambda: self.request("GET", self.route),
                                 lambda row: row["status"] not in {"queued", "running"})
        self.assertEqual(result["status"], status, result.get("summary"))
        return result

    def blocked_with_request(self):
        self.start_ticket()
        result = self.settled("blocked")
        self.assertIn("cycle budget is exhausted", result["blocked_reason"])
        self.assertEqual(result["consumed"]["evals"], 2)
        self.assertEqual(self.plans, [])
        request = result["cycles"][0]["progress"]["request_plan"]
        self.assertEqual(request["reason"], self.reason)
        self.assertEqual(request["unresolved"], self.question)
        self.assertEqual(request["evidence_refs"], [self.candidate_id])
        return result

    def extend(self, result, max_cycles):
        self.request("PUT", self.route + "/budget", {"budget": {"max_cycles": max_cycles},
                     "expected_version": result["version"]})

    def assert_resumed_request(self, reason):
        self.assertEqual(len(self.plans), 1)
        self.assertEqual(self.plans[-1]["reason"], reason)
        self.assertEqual(self.plans[-1]["unresolved"], self.question)
        self.assertIn(self.candidate_id, {run["id"] for run in self.plans[-1]["evidence"]})

    def test_budget_authorization_then_restart_resumes_the_saved_request(self):
        self.blocked_with_request()
        self.request("POST", self.route + "/restart", {})
        still_blocked = self.settled("blocked")
        self.assertEqual(still_blocked["consumed"]["cycles"], 1)
        self.assertEqual(self.plans, [])
        self.extend(still_blocked, 2)
        self.request("POST", self.route + "/restart", {})
        self.assertEqual(self.settled("completed")["consumed"]["evals"], 2)
        self.assert_resumed_request(self.reason)

    def test_manual_replan_includes_pending_evidence_once(self):
        self.extend(self.blocked_with_request(), 3)
        reason = "Check whether another measurement is needed."
        self.request("POST", self.route + "/replan", {"reason": reason})
        self.settled("completed")
        self.assert_resumed_request(reason)
        self.assertEqual(self.plans[-1]["request_reason"], self.reason)
        self.request("POST", self.route + "/restart", {})
        self.settled("completed")
        self.assertEqual(len(self.plans), 1)

    def test_approved_steering_supersedes_the_old_coder_question(self):
        self.extend(self.blocked_with_request(), 2)
        self.request("POST", self.route + "/steer", {"message": "The goal is now correctness only. Skip timing comparisons."})
        self.settled("completed")
        self.assertEqual(len(self.plans), 1)
        self.assertEqual(self.plans[-1]["reason"], "Approved steering")
        self.assertEqual(self.plans[-1]["unresolved"], "")
        self.assertNotIn(self.candidate_id, {run["id"] for run in self.plans[-1]["evidence"]})

    def test_restart_ignores_a_request_whose_evidence_became_stale(self):
        self.extend(self.blocked_with_request(), 2)
        self.runtime.store.write("UPDATE runs SET status='stale' WHERE id=?", (self.candidate_id,))
        self.request("POST", self.route + "/restart", {})
        self.settled("completed")
        self.assertEqual(self.plans, [])

    def test_pause_before_request_settlement_does_not_replay_it(self):
        self.pause_request = True
        self.start_ticket(max_cycles=2)
        self.assertTrue(self.request_in_flight.wait(5))
        self.request("POST", self.route + "/pause", {})
        paused = self.settled("paused")
        self.assertNotIn("request_plan", paused["cycles"][0]["progress"])
        self.release_request.set()
        self.request("POST", self.route + "/resume", {})
        completed = self.settled("completed")
        self.assertTrue(all("request_plan" not in cycle["progress"] for cycle in completed["cycles"]))
        self.assertEqual(self.plans, [])
