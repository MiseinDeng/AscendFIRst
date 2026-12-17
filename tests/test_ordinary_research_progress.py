"""Ordinary delivery keeps working across reads and prose updates."""

from collections import deque
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ascendfirst.runtime import Runtime


class OrdinaryResearchTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.runtime = self.enterContext(closing(Runtime(root / "state", work_protocol=1)))
        self.project_dir = root / "project"
        self.project_dir.mkdir()
        self.source = self.project_dir / "variant"
        self.source.write_text("10", encoding="utf-8")
        check = ("import json,sys; from pathlib import Path; x=int(Path('variant').read_text()); "
                 "Path(sys.argv[1]).write_text(json.dumps({'verified': x > 0, 'metrics': {'cost': x}}))")
        self.project = self.runtime.save_contract(self.project_dir, {
            "writable": ["variant"], "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
            "stages": {"verify": {"command": ["{python}", "-B", "-c", check, "{result_path}"], "verify": True}},
        })["project"]["id"]
        self.steps = deque()
        self.roles = []
        self.runtime.providers.complete = self.model

    def model(self, _messages, *, purpose, **_):
        self.roles.append(purpose)
        if purpose == "ticket_planner":
            return {"content": "Try a different way to reduce the recorded cost."}
        self.assertEqual(purpose, "ticket_coder")
        self.assertTrue(self.steps, "The work should finish after all scripted steps")
        step = self.steps.popleft()
        if isinstance(step, str):
            return {"content": step}
        return {"content": "", "tool_calls": [{"id": f"mock-{len(self.roles)}-{index}", "name": name,
                                                "arguments": args} for index, (name, args) in enumerate(step)]}

    def submit(self, **budget):
        return self.runtime.create_ticket(self.project, "Reduce cost to one point and deliver.", {
            "criteria": {"target": {"metric": "cost", "op": "at_most", "value": 1}},
            "budget_grant": budget, "distill": False,
        })["id"]

    def wait(self, ticket, ready):
        with self.runtime._condition:
            def matching():
                observed = self.runtime.ticket_details(ticket)
                if ready(observed) or observed["status"] not in {"queued", "running"}:
                    return observed
                return None

            detail = self.runtime._condition.wait_for(matching, timeout=10)
        self.assertTrue(detail and ready(detail), detail or self.runtime.ticket_details(ticket))
        return detail

    def test_repeated_prose_does_not_interrupt_the_preserved_draft(self):
        self.steps.extend([[("write_file", {"path": "variant", "content": "1"})],
                           "Draft prepared.", "Still checking.", "I will keep looking.", "Still in review.",
                           [("run_eval", {})]])
        ticket = self.submit()
        done = self.wait(ticket, lambda row: row["status"] == "delivered")
        self.assertEqual(done["assessment"]["status"], "met")
        self.assertEqual(done["consumed"]["evals"], 2)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "10")
        self.assertEqual(self.roles, ["ticket_coder"] * 6)

    def test_repeated_read_across_slices_does_not_trigger_wait_or_review(self):
        self.steps.extend([[("read_file", {"path": "variant"})]] * 4)
        self.steps.append([("write_file", {"path": "variant", "content": "1"}), ("run_eval", {})])
        ticket = self.submit(max_model_calls_per_cycle=1)
        result = self.wait(ticket, lambda row: row["status"] == "delivered")
        self.assertEqual(self.roles, ["ticket_coder"] * 5)
        self.assertEqual(result["consumed"]["cycles"], 5)
        self.assertEqual(len(result["deliveries"]), 1)

    def test_changed_tool_activity_can_still_deliver(self):
        same_read = [("read_file", {"path": "variant"})]
        self.steps.extend([same_read, same_read, [("list_files", {})],
                           [("write_file", {"path": "variant", "content": "1"}), ("run_eval", {})]])
        ticket = self.submit(max_model_calls_per_cycle=1)
        result = self.wait(ticket, lambda row: row["status"] == "delivered")
        self.assertEqual(result["assessment"]["status"], "met")
        self.assertEqual(self.roles, ["ticket_coder"] * 4)

    def test_low_storage_waits_before_claiming_an_unbounded_ordinary_ticket(self):
        with patch("ascendfirst.continuation.storage_available", return_value=False):
            ticket = self.submit()
            waiting = self.wait(ticket, lambda row: row["wait_reason"] == "waiting_storage")
            self.assertEqual(waiting["consumed"]["cycles"], 0)
            self.assertEqual(waiting["consumed"]["evals"], 0)
            self.assertEqual(self.roles, [])
            self.runtime.stop_ticket(ticket)

    def test_distinct_evaluations_continue_past_the_old_default_and_deliver(self):
        for value in (20, 19, 18, 17, 16, 1):
            self.steps.append([("write_file", {"path": "variant", "content": str(value)}), ("run_eval", {})])
        ticket = self.submit(max_model_calls_per_cycle=1)
        done = self.wait(ticket, lambda row: row["status"] == "delivered")
        self.assertEqual(done["consumed"]["cycles"], 6)
        self.assertEqual(done["consumed"]["evals"], 7)
        self.assertEqual(len(done["deliveries"]), 1)
        self.assertEqual(self.roles, ["ticket_coder"] * 6)
