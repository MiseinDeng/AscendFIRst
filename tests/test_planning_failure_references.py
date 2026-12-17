"""Explicit planning requests can cite settled environment failures."""

import json
import unittest
from collections import deque
from unittest.mock import Mock, patch

from ascendfirst.coder import TicketCoder
from ascendfirst.eval import EvaluationBlocked, ProjectContract, VERIFIED
from ascendfirst.tickets import Tickets

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class PlanningReferencePolicy(unittest.TestCase):
    def test_coder_and_planner_accept_the_same_references(self):
        runtime = Mock()
        runtime._redact.side_effect = lambda text: text
        service = Tickets(runtime)
        runtime.tickets_service = service
        coder = TicketCoder(runtime, "work")
        question = {"reason": "The last launch failed.", "unresolved": "What should be checked?", "evidence_refs": ["r"]}
        cycle = {"attempt_no": 1, "cut": 0, "plan": {},
                 "progress": {"outcome": "request_plan", "request_plan": question}}
        statuses = ("environment_unavailable", "timed_out", "running", "stale", "cleanup_unknown",
                    "cancelled", "protected_changed", "snapshot_changed")
        with patch.object(service, "previous_consultation", return_value=None), patch.object(service, "detail"):
            for status in statuses:
                with self.subTest(status=status):
                    run = {"id": "r", "ticket_id": "work", "status": status}
                    runtime.store.run.return_value = run
                    detail = {"runs": [run]}
                    if status in {"environment_unavailable", "timed_out"}:
                        self.assertEqual(coder.request_plan(**question)["terminal"]["evidence_refs"], ["r"])
                        self.assertEqual(service._request_plan(detail, question), question)
                        self.assertEqual(service._plan_intent([cycle], [], [run])[1][0], "coder_request")
                    else:
                        with self.assertRaises(ValueError):
                            coder.request_plan(**question)
                        with self.assertRaises(EvaluationBlocked):
                            service._request_plan(detail, question)
                        self.assertIsNone(service._plan_intent([cycle], [], [run])[1])
            runtime.store.run.return_value = {"id": "r", "ticket_id": "other", "status": "timed_out"}
            with self.assertRaises(KeyError):
                coder.request_plan(**question)

    def test_diagnostic_failures_do_not_enter_automatic_evidence_selection(self):
        ticket = {"baseline_run_id": "baseline", "champion_run_id": "timeout"}
        runs = [{"id": "baseline", "status": VERIFIED}, {"id": "timeout", "status": "timed_out"},
                {"id": "env", "status": "environment_unavailable"}, {"id": "cleanup", "status": "cleanup_unknown"}]
        self.assertEqual(Tickets._relevant(ticket, runs), runs[:1])
        self.assertEqual(Tickets._relevant(ticket, runs, ["env", "timeout", "cleanup"]), runs[:3])


class PlanningFailureJourney(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def test_settled_probe_failure_survives_handoff_and_is_not_promoted(self):
        (self.project_dir / "mode.txt").write_text("ready", encoding="utf-8")
        (self.project_dir / "verify.py").write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "ready = Path('mode.txt').read_text() == 'ready'\n"
            "report = {'verified': True} if ready else "
            "{'status': 'environment_unavailable', 'verified': False, 'error': 'Fixture could not start.'}\n"
            "Path(sys.argv[1]).write_text(json.dumps(report))\n", encoding="utf-8")
        ProjectContract({"writable": ["mode.txt"],
                         "stages": {"verify": ["{python}", "verify.py", "{result_path}"]}}, self.project_dir).save()
        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        steps = deque(("run_probe", "request_plan", "finish"))
        consultations = []

        def complete(messages, *, purpose, **kwargs):
            if purpose == "ticket_planner":
                consultations.append(json.loads(messages[-1]["content"]))
                return {"content": '{"steps":["Inspect the launch evidence."]}', "tool_calls": []}
            self.assertEqual(purpose, "ticket_coder")
            name = steps.popleft()
            if name == "run_probe":
                arguments = {"files": {"mode.txt": "unavailable"}}
            elif name == "request_plan":
                probe = json.loads(messages[-1]["content"])
                self.assertEqual(probe["status"], "environment_unavailable")
                arguments = {"reason": "Read the failed launch.", "evidence_refs": [probe["id"]],
                             "unresolved": "Which launch condition should we verify?"}
            else:
                arguments = {"summary": "Recorded the launch diagnosis."}
            return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": arguments}]}

        self.runtime.providers.complete = complete
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": "Inspect launch readiness.",
            "options": {"budget_grant": {"max_cycles": 2, "max_evals": 2}}})
        result = self.wait_until(lambda: self.request("GET", "/api/tickets/" + ticket["id"]),
                                 lambda row: row["status"] not in {"queued", "running"})
        self.assertEqual(result["status"], "completed", result.get("summary"))
        self.assertEqual(result["consumed"]["evals"], 2)
        self.assertEqual(result["baseline_run_id"], result["champion_run_id"])
        planner, = consultations
        diagnostic, = [run for run in planner["evidence"] if run["status"] == "environment_unavailable"]
        self.assertFalse(diagnostic["verified"])
        self.assertEqual(diagnostic["diagnostic"]["stage"], "verify")
        self.assertIn(diagnostic["id"], result["cycles"][1]["plan"]["evidence_refs"])


if __name__ == "__main__":
    unittest.main()
