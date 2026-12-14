"""Public, opt-in activity projected from the main chat's stored tool results."""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from ascendfirst.runtime import Runtime


class ChatOperationSummaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)

    def tool(self, turn, name, status="succeeded", *, result=None, **meta):
        self.runtime.store.add_message(turn["scope"], "tool", {
            "role": "tool", "tool_call_id": "private-tool-id", "tool_status": status,
            "content": json.dumps({"secret": "private-command-and-home-path"} if result is None else result),
        }, turn_id=turn["turn_id"], meta={"tool_name": name, **meta})

    def test_activity_is_bounded_to_visible_turns_and_does_not_change_pagination(self):
        store = self.runtime.store
        first = store.add_message("router", "user", "List the available material")
        self.tool(first, "list_files")
        self.tool(first, "list_files")
        self.tool(first, "list_files", "failed")
        self.tool(first, "list_files", "skipped")
        self.tool(first, "list_files", "cancelled")
        self.tool(first, "list_files", "failed", result={"code": "invalid_tool_call"})
        self.tool(first, "list_files", "pending", pending_action="private-approval-id")
        self.tool(first, "list_files", intake=True)
        self.tool(first, "delegate_coder")
        self.tool(first, "leaked-name/private-workspace")
        self.tool(first, "run_command", result={"approval": {"status": "failed"}, "stdout": "private-output"})
        self.tool(first, "run_command", result={"approval": {"status": "unknown"}})
        other = store.add_message("ticket:private", "user", "Work privately")
        self.tool(other, "list_projects")

        expected = [{"turn_id": first["turn_id"], "tools": [
            {"name": "list_files", "succeeded": 2, "failed": 1},
            {"name": "run_command", "succeeded": 0, "failed": 1},
        ]}]
        changed = self.runtime.chat_messages(after=first["id"], include_activity=True)
        self.assertEqual(changed["messages"], [])
        self.assertFalse(changed["has_more"])
        self.assertEqual(changed["activity"], expected)
        self.assertNotIn("private", json.dumps(changed["activity"]))

        store.add_message("router", "approval", {
            "approval": {"id": "a" * 32, "kind": "list_files", "status": "succeeded", "digest": "b" * 64},
            "tool_status": "succeeded",
        }, turn_id=first["turn_id"], meta={"tool_name": "list_files"})
        newer = store.add_message("router", "user", "Another request")
        self.tool(newer, "probe_environment")
        initial = self.runtime.chat_messages(limit=1, include_activity=True)
        legacy = self.runtime.chat_messages(limit=1)
        self.assertEqual({key: initial[key] for key in legacy}, legacy)
        self.assertFalse({"activity", "pending_approvals", "active_tool"} & legacy.keys())
        self.assertTrue(initial["has_more"])
        self.assertEqual([row["id"] for row in initial["messages"]], [newer["id"]])
        self.assertEqual(initial["activity"], [{"turn_id": newer["turn_id"], "tools": [
            {"name": "probe_environment", "succeeded": 1, "failed": 0},
        ]}])
        older = self.runtime.chat_messages(before=newer["id"], limit=1, include_activity=True)
        self.assertEqual(older["activity"], expected)
        first_after = self.runtime.chat_messages(after=0, limit=1, include_activity=True)
        self.assertEqual(first_after["activity"], expected)

    def test_pending_approvals_have_exact_current_epoch_turns_across_pages(self):
        first = self.runtime.store.add_message("router", "user", "Register this directory")
        second = self.runtime.store.add_message("router", "user", "Register another directory")
        action = {"operation": "register_project", "params": {"root": str(self.root)}}
        related = self.runtime.request_approval("workspace", action, scope={"turn_id": first["turn_id"]})
        latest = self.runtime.request_approval("workspace", action, scope={"turn_id": second["turn_id"]})
        self.runtime.request_approval("workspace", action)
        page = self.runtime.chat_messages(limit=1, include_activity=True)
        self.assertEqual(page["messages"][0]["id"], second["id"])
        self.assertEqual(page["pending_approvals"], [
            {"id": related["id"], "turn_id": first["turn_id"]}, {"id": latest["id"], "turn_id": second["turn_id"]},
        ])
        self.runtime.confirm_approval(related["id"], approve=False, expected_digest=related["digest"])
        after = self.runtime.chat_messages(after=second["id"], include_activity=True)
        self.assertEqual(after["pending_approvals"], [{"id": latest["id"], "turn_id": second["turn_id"]}])
        self.runtime.reset_chat()
        self.assertEqual(self.runtime.chat_messages(include_activity=True)["pending_approvals"], [])

    def test_running_tool_and_its_persisted_result_are_observable_before_an_answer(self):
        entered, finish_tool, returning, finish_reply = (threading.Event() for _ in range(4))
        self.addCleanup(finish_tool.set)
        self.addCleanup(finish_reply.set)
        original_list = self.runtime.router.list_projects

        def list_projects():
            entered.set()
            if not finish_tool.wait(5):
                raise RuntimeError("Test did not release the tool")
            return original_list()

        def complete(messages, *args, **kwargs):
            if messages[-1]["role"] == "user":
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "activity-fixture", "name": "list_projects", "arguments": {}},
                ]}
            returning.set()
            if not finish_reply.wait(5):
                raise RuntimeError("Test did not release the model fixture")
            return {"role": "assistant", "content": "Done"}

        self.runtime.router.list_projects = list_projects
        self.runtime.providers.complete = complete
        cursor = self.runtime.events.cursor()
        turn = self.runtime.submit_chat("What projects exist?")["turn_id"]
        self.assertTrue(entered.wait(5))
        user = self.runtime.chat_messages()["messages"][0]
        running = self.runtime.chat_messages(after=user["id"], include_activity=True)
        self.assertEqual(running["active_tool"], {"turn_id": turn, "name": "list_projects"})
        self.assertEqual(running["activity"], [])
        self.assertEqual(running["messages"], [])
        events = self.runtime.events.read(after=cursor)
        self.assertGreaterEqual(sum(event["payload"] == {"turn_id": turn, "status": "running"} for event in events), 1)
        cursor = self.runtime.events.cursor()

        finish_tool.set()
        self.assertTrue(returning.wait(5))
        recorded = self.runtime.chat_messages(after=user["id"], include_activity=True)
        self.assertIsNone(recorded["active_tool"])
        self.assertEqual(recorded["messages"], [])
        self.assertEqual(recorded["activity"], [{"turn_id": turn, "tools": [
            {"name": "list_projects", "succeeded": 1, "failed": 0},
        ]}])
        self.assertTrue(any(event["type"] == "chat.updated" for event in self.runtime.events.read(after=cursor)))
        finish_reply.set()
