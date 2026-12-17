"""The configured ticket roles reach the model gateway in both work protocols."""

import json
from contextlib import closing
from pathlib import Path
import tempfile
import time
import unittest

from ascendfirst.runtime import Runtime
from ascendfirst.store import new_id


def tool_reply(*calls):
    return {"content": "", "tool_calls": [{"id": new_id(), "name": name, "arguments": args}
                                           for name, args in calls]}


class TicketRoleModelTests(unittest.TestCase):
    def start(self, protocol, complete, *, models, continuous=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project_root = root / "project"
        project_root.mkdir()
        (project_root / "sample.py").write_text("value = 1\n", encoding="utf-8")
        runtime = self.enterContext(closing(Runtime(root / "state", work_protocol=protocol)))
        for name in ("workspace-default", "main-model", "planning-model", "implementation-model"):
            runtime.providers.save({"id": name, "base_url": "http://127.0.0.1:1/v1", "model": name})
        runtime.providers.set_default("workspace-default")
        runtime.providers.complete = complete
        project = runtime.save_contract(project_root, {
            "python_check": "def check(source_dir, work_dir):\n    return (source_dir / 'sample.py').is_file()\n",
        })["project"]
        options = {"model_id": "main-model", "role_models": dict(models), "distill": False,
                   "continue_research": continuous,
                   "budget_grant": {"max_cycles": 4, "max_model_calls": 12, "max_evals": 6}}
        ticket = runtime.create_ticket(project["id"], "核对已有实现。", options)
        options["role_models"].clear()
        self.assertEqual(runtime.store.ticket(ticket["id"])["spec"]["role_models"], models)
        return runtime, ticket["id"]

    def wait_completed(self, runtime, ticket_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            detail = runtime.tickets_service.detail(ticket_id)
            if detail["status"] not in {"queued", "running"}:
                self.assertEqual(detail["status"], "completed", detail["summary"])
                return
            time.sleep(.02)
        self.fail("The fixture ticket did not complete")

    def test_work_assignments_and_independent_review_use_their_actual_role(self):
        calls = []

        def complete(messages, *, purpose, model_id, **_):
            opening = next(row["content"] for row in reversed(messages) if row["role"] == "user")
            facts = json.loads(opening.removeprefix("Recorded inputs for this cycle:\n"))
            review = "returns" in facts
            calls.append((purpose, model_id, review))
            if purpose == "ticket_coder":
                return tool_reply(("finish", {"summary": "Inspection complete"}))
            if review:
                return tool_reply(("finish", {"summary": "Review complete", "close_ticket": True}))
            return tool_reply(("assign_work", {"role": "coder", "brief": "Inspect the existing implementation"}),
                              ("finish", {"summary": "Assigned inspection"}))

        runtime, ticket_id = self.start(2, complete, continuous=True,
                                        models={"planner": "planning-model", "coder": "implementation-model"})
        self.wait_completed(runtime, ticket_id)
        self.assertEqual(calls, [("ticket_planner", "planning-model", False),
                                 ("ticket_coder", "implementation-model", False),
                                 ("ticket_planner", "planning-model", True)])

    def test_legacy_roles_use_their_override_and_fall_back_independently(self):
        for overrides, planner, coder in [
            ({"planner": "planning-model"}, "planning-model", "workspace-default"),
            ({"coder": "implementation-model"}, "workspace-default", "implementation-model"),
        ]:
            with self.subTest(overrides=overrides):
                calls = []

                def complete(messages, *, purpose, model_id, **_):
                    calls.append((purpose, model_id))
                    if purpose == "ticket_planner":
                        return {"content": "Keep the existing behavior."}
                    if len(calls) == 1:
                        opening = messages[-1]["content"].removeprefix("Recorded inputs for this cycle:\n")
                        baseline = json.loads(opening)["baseline"]["id"]
                        return tool_reply(("request_plan", {"reason": "Independent route check",
                                                           "evidence_refs": [baseline],
                                                           "unresolved": "Should we keep the existing behavior?"}))
                    return tool_reply(("finish", {"summary": "Retained the existing implementation"}))

                runtime, ticket_id = self.start(1, complete, models=overrides)
                self.wait_completed(runtime, ticket_id)
                self.assertEqual(calls, [("ticket_coder", coder), ("ticket_planner", planner), ("ticket_coder", coder)])
