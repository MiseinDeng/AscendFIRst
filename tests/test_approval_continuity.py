"""Approval continuation with fake model and command boundaries."""

import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ascendfirst.runtime import Runtime
from ascendfirst.store import encode, new_id, now


def call(name, identifier, **arguments):
    return {"content": "", "tool_calls": [{"name": name, "id": identifier, "arguments": arguments}]}


class ApprovalContinuity(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)

    def wait_turn(self, turn, status="completed"):
        until = time.monotonic() + 4
        while time.monotonic() < until:
            row = self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn,))
            if row["status"] == status:
                return
            time.sleep(.01)
        self.fail(f"Turn {turn} did not reach {status}")

    def test_running_copy_does_not_block_the_next_turn_or_lose_its_files(self):
        rt = self.runtime
        project = rt.store.save_project({"root": str(self.project)})
        rt.actions.set_policy("confirm", expected_version=0)
        replies = iter([call("run_command", "old", command="fake", workspace="copy"),
                        {"content": "Approval pending"}, {"content": "Independent turn"}])
        rt.providers.complete = lambda *_args, **_kwargs: next(replies)
        old = rt.submit_chat("Start an experiment", project_id=project["id"])["turn_id"]
        self.wait_turn(old)
        action, = rt.actions.list("pending")
        entered, release = threading.Event(), threading.Event()
        copies, decisions = [], []

        def command(_command, cwd, _timeout, cancel=None, output_limit=None):
            copy = Path(cwd)
            copies.append(copy)
            entered.set()
            self.assertTrue(release.wait(4))
            self.assertTrue(copy.is_dir())
            return {"exit_code": 0, "stdout": "finished"}

        with patch("ascendfirst.runtime.run_command", side_effect=command):
            worker = threading.Thread(target=lambda: decisions.append(rt.confirm_approval(action["id"])))
            worker.start()
            try:
                self.assertTrue(entered.wait(4))
                new = rt.submit_chat("Unrelated task")["turn_id"]
                self.wait_turn(new)
                self.assertTrue(copies[0].is_dir())
            finally:
                release.set()
                worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(decisions[0]["approval"]["status"], "succeeded")
        self.assertFalse(copies[0].exists())

    def assert_command_not_started(self, action):
        rt = self.runtime
        with patch("ascendfirst.runtime.run_command") as shell:
            result = rt.confirm_approval(action["id"], expected_digest=action["digest"])
        shell.assert_not_called()
        self.assertEqual(result["approval"]["status"], "failed")
        self.assertIs(result["result"]["started"], False)
        receipt, = [row["content"] for row in rt.chat_messages()["messages"] if row["role"] == "approval"]
        self.assertTrue(receipt["command_not_started"])

    def test_default_binding_change_after_claim_reports_not_started(self):
        rt = self.runtime
        rt.actions.set_policy("confirm", expected_version=0)
        replies = iter([call("run_command", "command", command="fixture"), {"content": "Ready."}])
        rt.providers.complete = lambda *_args, **_kwargs: next(replies)
        action, = rt.route("Run a check", project_id=None)["approvals"]
        binding = rt._command_binding(**action["params"])
        changed = {**binding, "root_identity": [0, 0]}
        with patch.object(rt, "_command_binding", side_effect=[binding, changed]):
            self.assert_command_not_started(action)

    def test_late_approval_for_retired_copy_reports_not_started(self):
        rt = self.runtime
        project = rt.store.save_project({"root": str(self.project)})
        rt.actions.set_policy("confirm", expected_version=0)

        def offer_command():
            with rt._command_copy(self.project, create=True):
                pass
            return call("run_command", "command", command="fixture")

        replies = iter([offer_command, lambda: {"content": "Ready."}])
        rt.providers.complete = lambda *_args, **_kwargs: next(replies)()
        action, = rt.route("Run in the existing copy", project_id=project["id"])["approvals"]
        self.assertTrue(action["bindings"]["_authority"]["scope"]["copy_id"])
        rt.providers.complete = lambda *_args, **_kwargs: {"content": "New topic."}
        rt.route("Unrelated turn", project_id=None)
        self.assert_command_not_started(action)

    def test_rejection_reaches_active_original_turn_before_a_queued_message(self):
        rt = self.runtime
        (self.project / "notes.txt").write_text("notes", encoding="utf-8")
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        requests = []

        def model(messages, **_):
            requests.append(messages)
            if len(requests) == 1:
                return call("read_file", "read", root=str(self.project), path="notes.txt",
                            approval_reason="Read notes outside the active project")
            if len(requests) == 2:
                entered.set()
                self.assertTrue(release.wait(4))
                return call("list_projects", "independent")
            return {"content": "Finished"}

        rt.providers.complete = model
        first = rt.submit_chat("Try the source if permitted")["turn_id"]
        self.assertTrue(entered.wait(4))
        pending, = rt.actions.list("pending")
        queued = rt.submit_chat("Next topic")["turn_id"]
        try:
            done = rt.confirm_approval(pending["id"], approve=False, continue_turn=True)
            self.assertEqual(done["approval"]["status"], "rejected")
        finally:
            release.set()
        self.wait_turn(first)
        self.wait_turn(queued)
        self.assertTrue(any(row.get("tool_status") == "rejected" for row in requests[2]))
        self.assertFalse(any(row.get("content") == "Next topic" for row in requests[2]))

    def test_settled_decision_is_projected_once_after_restart(self):
        rt = self.runtime
        (self.project / "notes.txt").write_text("notes", encoding="utf-8")
        replies = iter([call("read_file", "read", root=str(self.project), path="notes.txt",
                             approval_reason="Read the specified external notes"),
                        {"content": "Awaiting review"}])
        rt.providers.complete = lambda *_args, **_kwargs: next(replies)
        turn = rt.submit_chat("Read notes")["turn_id"]
        self.wait_turn(turn)
        with rt._chat_condition:
            self.assertTrue(rt._chat_condition.wait_for(lambda: rt._chat_active is None, timeout=4))
        action, = rt.actions.list("pending")
        rt.store.track_chat_approval(action["id"], action["digest"], True)
        rt.actions.confirm(action["id"], False)
        self.assertFalse(any(row["role"] == "approval" for row in rt.chat_messages()["messages"]))
        rt.close()
        for _ in range(2):
            with closing(Runtime(self.root / "state")) as reopened:
                receipts = [row for row in reopened.chat_messages()["messages"] if row["role"] == "approval"]
                self.assertEqual([(row["turn_id"], row["content"]["status"]) for row in receipts], [(turn, "rejected")])
                self.assertEqual(reopened.chat_messages()["turn"]["status"], "completed")

    def test_unknown_command_outcome_does_not_resume_or_retry(self):
        rt = self.runtime
        project = rt.store.save_project({"root": str(self.project)})
        rt.actions.set_policy("confirm", expected_version=0)
        calls = []

        def model(*_, **__):
            calls.append(None)
            return (call("run_command", "once", command="fake", workspace="fresh")
                    if len(calls) == 1 else {"content": "Awaiting review"})

        rt.providers.complete = model
        turn = rt.submit_chat("Run one check", project_id=project["id"])["turn_id"]
        self.wait_turn(turn)
        with rt._chat_condition:
            self.assertTrue(rt._chat_condition.wait_for(lambda: rt._chat_active is None, timeout=4))
        action, = rt.actions.list("pending")
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": None, "timed_out": True}) as run:
            decided = rt.confirm_approval(action["id"], continue_turn=True)
        run.assert_called_once()
        self.assertEqual(decided["approval"]["status"], "unknown")
        self.assertNotIn("continued_turn_id", decided)
        self.assertEqual(rt.chat_messages()["turn"]["status"], "completed")
        self.assertEqual(len(calls), 2)

    def settle_handoff(self, turn, *, pending_intake=False):
        rt = self.runtime
        action_id, ticket_id = new_id(), new_id()
        stamp = now()
        binding = {"_authority": {"scope": {"turn_id": turn}}}
        rt.store.write("""INSERT INTO actions VALUES (?,?,?,'main','create_ticket','', '{}', ?,0,'pending',NULL,?,?)""",
                       (action_id, action_id, "a" * 64, encode(binding), stamp, stamp))
        if pending_intake:
            rt.store.add_message("router", "tool", {"content": "pending"}, turn_id=turn,
                                 meta={"intake": True, "intake_request": {"project_id": None},
                                       "pending_action": action_id, "deferred": True})
        rt.store.track_chat_approval(action_id, "a" * 64, True)
        rt.store.write("UPDATE actions SET status='succeeded',receipt=? WHERE id=?", (encode({"id": ticket_id}), action_id))
        return ticket_id, rt._receive_chat_approval(rt.actions.get(action_id))

    def test_current_handoff_continues_main_chat_without_reopening_intake(self):
        rt = self.runtime
        purposes = []

        def model(messages, *, purpose, **_):
            purposes.append(purpose)
            return {"content": "Done"}

        rt.providers.complete = model
        turn = rt.submit_chat("Delegate current work")["turn_id"]
        self.wait_turn(turn)
        ticket_id, receipt = self.settle_handoff(turn, pending_intake=True)

        self.assertEqual(receipt["continued_turn_id"], turn)
        self.wait_turn(turn)
        self.assertEqual(purposes, ["main_chat", "main_chat"])
        self.assertIsNone(rt.store.intake_request(turn))
        self.assertEqual(sum(row.get("ticket_id") == ticket_id for row in rt.chat_messages()["messages"]), 1)

    def test_late_handoff_is_visible_for_its_original_turn_only(self):
        rt = self.runtime
        rt.providers.complete = lambda *_args, **_kwargs: {"content": "Done"}
        first = rt.submit_chat("Old topic")["turn_id"]
        self.wait_turn(first)
        next_turn = rt.submit_chat("New topic")["turn_id"]
        self.wait_turn(next_turn)
        ticket_id, receipt = self.settle_handoff(first)

        self.assertNotIn("continued_turn_id", receipt)
        displayed, = [row for row in rt.chat_messages()["messages"] if row.get("ticket_id") == ticket_id]
        self.assertEqual(displayed["turn_id"], first)
        self.assertNotIn(ticket_id, str(rt.store.chat_context(next_turn)))
