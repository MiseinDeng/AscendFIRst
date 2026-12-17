"""Role-neutral scheduling through real ticket work slots and scripted models."""

import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ascendfirst.work_execution import WorkExecution

if __package__:
    from . import test_autonomous_work as jobs
    from .test_prefix_journeys import HTTPPrefixCase, encoded
    from .test_work_prefix import finish, signed_group
else:
    import test_autonomous_work as jobs
    from test_prefix_journeys import HTTPPrefixCase, encoded
    from test_work_prefix import finish, signed_group


class PollingAssignments(unittest.TestCase):
    setUp = jobs.AutonomousWork.setUp
    open = jobs.AutonomousWork.open
    respond = jobs.AutonomousWork.respond
    submit = jobs.AutonomousWork.submit
    wait = jobs.AutonomousWork.wait

    def test_all_four_polling_coders_share_a_slot_with_a_planner(self):
        self.check_rotation()

    def test_private_method_survives_rotation_only_inside_its_own_session(self):
        from ascendfirst.workspace_targets import apply_target, target_binding
        environments = self.app.environments
        private = "rotation-only-51db"
        with patch("ascendfirst.environments._inspect", return_value={"interpreters": []}):
            probe = environments.probe("local", origin="turn")
            saved = environments.methods.propose(self.app, name="Fixture", method=private, target_id="local",
                                                 receipt_id=probe["receipt_id"], turn_id="turn")
            args = {"project_id": self.project, "target_id": saved["target_id"]}
            apply_target(self.app, "bind_target", args, target_binding(self.app, "bind_target", args))
        self.check_rotation(private)
        self.assertNotIn(private, json.dumps(self.app.store.query("SELECT body,meta FROM messages")))
        self.assertFalse(self.app.tickets_service._private_work.get(self.ticket))

    def check_rotation(self, private=None):
        self.app.work_concurrency = 4
        started = threading.Barrier(4, timeout=8)
        planner_entered = threading.Event()
        coders_returning = []
        first_question = []
        polls = {}

        def script(facts, messages, role, scope):
            assignment = facts["assignment"]
            if role == "ticket_planner":
                if private:
                    self.assertNotIn(private, json.dumps(messages))
                if assignment.startswith("answer coder "):
                    with self.lock:
                        if not first_question:
                            first_question.append(list(coders_returning))
                            planner_entered.set()
                    return jobs.tools(jobs.finish("Question answered"))
                if "returns" in facts:
                    return jobs.tools(jobs.finish("Reviewed", wait_for="Additional observations"))
                return jobs.tools(*(jobs.delegate(f"coder {index}") for index in range(4)), jobs.finish("Dispatched"))

            if private and messages[-1]["role"] == "user":
                return jobs.tools(("read_environment_method", {}))
            if private:
                self.assertIn(private, json.dumps(messages))
            if messages[-1]["role"] == "user" or private and json.loads(messages[-1]["content"]).get("method"):
                started.wait()
                return jobs.tools(("request_plan", {"question": f"answer {assignment}"}))
            receipt = json.loads(messages[-1]["content"])
            if polls.get(assignment, 0) < 4:
                polls[assignment] = polls.get(assignment, 0) + 1
                return jobs.tools(("read_work", {"work_id": receipt["work_id"]}))
            # Bound the script even if no queued consultation can run. In that
            # case the first Planner can enter only after a Coder starts returning.
            planner_entered.wait(3)
            with self.lock:
                coders_returning.append(assignment)
            return jobs.tools(jobs.finish("Finished polling"))

        self.submit(script, max_model_calls=40)
        detail = self.wait(timeout=25)
        self.assertEqual(first_question, [[]])
        self.assertEqual(polls, {f"coder {index}": 4 for index in range(4)})
        self.assertEqual(detail["consumed"]["cycles"], 1)
        rows = self.app.store.query("SELECT id, generation FROM work_items WHERE ticket_id=?", (self.ticket,))
        resumed = [row for row in rows if row["generation"] > 1]
        self.assertTrue(resumed)
        for row in resumed:
            returns = self.app.store.query("SELECT operation_key FROM work_events WHERE ticket_id=? AND source_id=? "
                                           "AND operation_key GLOB 'return:*'", (self.ticket, row["id"]))
            self.assertEqual(returns, [{"operation_key": f"return:{row['id']}:{row['generation']}"}])


class SingleSlotRotation(HTTPPrefixCase):
    work_protocol = 2

    def test_fifo_resume_preserves_signed_group_draft_and_pending_command(self):
        self.runtime.work_concurrency = 1
        project = self.reduction_project()
        self.runtime.providers.save({**self.profile, "protocol": "anthropic",
                                     "capabilities": {"anthropic_cache": False}})
        initial = signed_group(
            "sig-local-rotation",
            ("write_file", "write-before-rotation", {"path": "plan.json", "content": '{"block":4}'}),
            ("request_plan", "queue-consultation", {"question": "First consultation"}),
            ("run_command", "request-approval", {"command": 'python -c "print(123)"',
                                                 "approval_reason": "Inspect the local interpreter."}),
        )
        consultation = signed_group("sig-local-consultation",
                                    ("request_plan", "queue-second", {"question": "Second consultation"}))
        self.queue("ticket_coder", initial)
        self.queue("ticket_planner", consultation)
        self.queue("ticket_coder", finish("return-coder", "Approval is pending."))
        self.queue("ticket_planner", finish("return-second", "Second consultation answered."))
        self.queue("ticket_planner", finish("return-first", "First consultation answered."))
        ticket = self.runtime.create_ticket(project["id"], "Reduce the number of reduction blocks.", {
            "distill": False, "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 1}},
            "budget_grant": {"max_cycles": 1, "max_model_calls": 8},
        })["id"]

        detail = self.wait_until(lambda: self.runtime.ticket_details(ticket),
                                 lambda item: item["wait_reason"] == "work_approval")
        (coder, scope, before), (planner, first, _), (coder_again, same, after), (_, second, _), (_, last, _) = (
            self.peer.calls)
        self.assertEqual((coder, planner, coder_again), ("ticket_coder", "ticket_planner", "ticket_coder"))
        self.assertEqual(scope, same)
        self.assertEqual(first, last)
        self.assertNotEqual(first, second)
        self.append_only(before, after)
        assistant, replies = after["messages"][len(before["messages"]):]
        self.assertEqual(assistant["content"], initial["content"])
        self.assertEqual([block["tool_use_id"] for block in replies["content"]],
                         ["write-before-rotation", "queue-consultation", "request-approval"])
        rows = self.runtime.store.query("SELECT id,generation,result FROM work_items WHERE ticket_id=? AND role='coder'",
                                        (ticket,))
        coder_item, = rows
        action, = [action for action in self.runtime.actions.list("pending") if action["kind"] == "run_command"]
        self.assertEqual(action["bindings"]["work"]["work_id"], coder_item["id"])
        self.assertEqual(action["bindings"]["work"]["generation"] + 1, coder_item["generation"])
        self.assertEqual(json.loads(coder_item["result"])["pending"], [action["id"]])
        self.assertEqual(detail["consumed"]["cycles"], 1)
        self.assertEqual(detail["consumed"]["model_calls"], 5)
        draft = self.runtime.state_dir / "tickets" / ticket / "work" / coder_item["id"] / "draft"
        self.assertEqual(json.loads((draft / "plan.json").read_text(encoding="utf-8")), {"block": 4})
        self.assertEqual(json.loads((Path(self.project_dir) / "plan.json").read_text(encoding="utf-8")), {"block": 1})

    def test_coder_resumes_after_switching_models_during_a_consultation(self):
        self.runtime.work_concurrency = 1
        project = self.reduction_project()
        old_model = {**self.profile, "model": "before-rotation", "protocol": "anthropic",
                     "capabilities": {"anthropic_cache": False}}
        new_model = {**old_model, "id": "replacement", "model": "after-rotation"}
        self.runtime.providers.save(old_model)
        self.runtime.providers.save(new_model)
        self.runtime.set_model_selection("coder", old_model["id"])
        initial = signed_group(
            "sig-before-model-switch",
            ("write_file", "old-coder-write", {"path": "plan.json", "content": '{"block":4}'}),
            ("request_plan", "old-coder-consult", {"question": "Inspect the proposed block size."}),
        )
        self.queue("ticket_coder", initial)
        self.queue("ticket_planner", finish("planner-answered", "The draft can continue."), hold=True)
        self.queue("ticket_coder", finish("new-coder-return", "Kept the draft.", close_ticket=True))
        ticket = self.runtime.create_ticket(project["id"], "Reduce the number of reduction blocks.", {
            "distill": False, "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 1}},
            "budget_grant": {"max_cycles": 1, "max_model_calls": 5},
        })["id"]
        try:
            self.assertTrue(self.peer.coder_waiting.wait(8))
            self.assertEqual([role for role, _, _ in self.peer.calls], ["ticket_coder", "ticket_planner"])
            self.runtime.set_model_selection("coder", new_model["id"])
        finally:
            self.peer.coder_release.set()

        def coder_item():
            return self.runtime.store.one("SELECT * FROM work_items WHERE ticket_id=? AND role='coder'", (ticket,))

        item = self.wait_until(coder_item, lambda row: row and row["status"] in {"finished", "failed"}, timeout=10)
        self.assertEqual(item["status"], "finished", item["result"])
        (scope_before, before), (scope_after, after) = [
            (scope, payload) for role, scope, payload in self.peer.calls if role == "ticket_coder"]
        self.assertEqual((before["model"], after["model"]), (old_model["model"], new_model["model"]))
        self.assertEqual(scope_before, scope_after)
        self.assertEqual(item["generation"], 2)
        for private in (b"sig-before-model-switch", b"private-sig-before-model-switch", b"Private fixture reasoning"):
            self.assertNotIn(private, encoded(after))
        recorded_tools = self.runtime.store.query(
            """SELECT json_extract(m.body,'$.tool_call_id') AS call_id FROM messages m JOIN turns t ON t.id=m.turn_id
               WHERE json_extract(t.context,'$.scope')=? AND m.role='tool' ORDER BY m.seq""", (scope_after,))
        self.assertEqual([record["call_id"] for record in recorded_tools],
                         ["old-coder-write", "old-coder-consult", "new-coder-return"])
        questions = self.runtime.store.query(
            "SELECT id FROM work_events WHERE ticket_id=? AND source_id=? AND kind='question'", (ticket, item["id"]))
        self.assertEqual(len(questions), 1)
        draft = self.runtime.state_dir / "tickets" / ticket / "work" / item["id"] / "draft"
        self.assertEqual(json.loads((draft / "plan.json").read_text(encoding="utf-8")), {"block": 4})


class TerminalRotation(unittest.TestCase):
    def test_pending_handoff_keeps_worker_in_slot_before_it_reads_execution_grant(self):
        actor = SimpleNamespace(ticket_id="ticket", work_id="work", session_id="session", role="coder",
                                attempt_no=1, input_cut=2, generation=4, deadline_at=None, read_only=False)
        handoff_owner = ("ticket", "work", "session", "coder", 2, "grant", 3, 7)
        execution = WorkExecution(SimpleNamespace(store=None, terminals=object(), work_concurrency=1))
        execution.terminals = Mock()
        execution.terminals.has_session.side_effect = lambda prefix: handoff_owner[:len(prefix)] == prefix
        self.assertTrue(execution.has_open_terminal(actor))


if __name__ == "__main__":
    unittest.main()
