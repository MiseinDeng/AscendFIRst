"""Public, opt-in activity projected from the main chat's stored tool results."""

import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from ascendfirst.actions import ExecutionGrant
from ascendfirst.chat_activity import TIMELINE_STEPS_PER_TURN
from ascendfirst.eval import ProjectContract
from ascendfirst.runtime import Runtime


def answer(content, *calls):
    return {"content": content, "reasoning_content": "private-model-reasoning",
            "tool_calls": [{"id": identifier, "name": name, "arguments": arguments}
                           for identifier, name, arguments in calls]}


class ChatOperationSummaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)

    def tool(self, turn, name, status="succeeded", *, result=None, **meta):
        return self.runtime.store.add_message(turn["scope"], "tool", {
            "role": "tool", "tool_call_id": "private-tool-id", "tool_status": status,
            "content": json.dumps({"secret": "private-command-and-home-path"} if result is None else result),
        }, turn_id=turn["turn_id"], meta={"tool_name": name, **meta})

    def test_activity_is_bounded_to_visible_turns_and_does_not_change_pagination(self):
        store = self.runtime.store
        first = store.add_message("router", "user", "List the available material")
        listed = [self.tool(first, "list_files"), self.tool(first, "list_files"), self.tool(first, "list_files", "failed")]
        self.tool(first, "list_files", "skipped")
        self.tool(first, "list_files", "cancelled")
        self.tool(first, "list_files", "failed", result={"code": "invalid_tool_call"})
        self.tool(first, "list_files", "pending", pending_action="private-approval-id")
        self.tool(first, "list_files", intake=True)
        self.tool(first, "delegate_coder")
        self.tool(first, "leaked-name/private-workspace")
        command = self.tool(first, "run_command", result={"approval": {"status": "failed"}, "stdout": "private-output"})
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
        steps = [{"id": row["id"], "name": "list_files", "status": row["content"]["tool_status"]} for row in listed]
        steps.append({"id": command["id"], "name": "run_command", "status": "failed"})
        timeline = [{"turn_id": first["turn_id"], "steps": steps}]
        self.assertEqual(changed["timeline"], timeline)

        store.add_message("router", "approval", {
            "approval": {"id": "a" * 32, "kind": "list_files", "status": "succeeded", "digest": "b" * 64},
            "tool_status": "succeeded",
        }, turn_id=first["turn_id"], meta={"tool_name": "list_files"})
        newer = store.add_message("router", "user", "Another request")
        self.tool(newer, "probe_environment")
        initial = self.runtime.chat_messages(limit=1, include_activity=True)
        legacy = self.runtime.chat_messages(limit=1)
        self.assertEqual({key: initial[key] for key in legacy}, legacy)
        self.assertFalse({"activity", "pending_approvals", "active_tool", "timeline", "active_step"} & legacy.keys())
        self.assertTrue(initial["has_more"])
        self.assertEqual([row["id"] for row in initial["messages"]], [newer["id"]])
        self.assertEqual(initial["activity"], [{"turn_id": newer["turn_id"], "tools": [
            {"name": "probe_environment", "succeeded": 1, "failed": 0},
        ]}])
        older = self.runtime.chat_messages(before=newer["id"], limit=1, include_activity=True)
        self.assertEqual(older["activity"], expected)
        self.assertEqual(older["timeline"], timeline)
        first_after = self.runtime.chat_messages(after=0, limit=1, include_activity=True)
        self.assertEqual(first_after["activity"], expected)
        self.assertEqual(first_after["timeline"], timeline)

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
        self.assertEqual(running["active_step"], running["active_tool"])
        self.assertIsNone(self.runtime.chat_messages(before=user["id"], include_activity=True)["active_step"])
        self.assertEqual(running["activity"], [])
        self.assertEqual(running["timeline"], [])
        self.assertEqual(running["messages"], [])
        events = self.runtime.events.read(after=cursor)
        self.assertGreaterEqual(sum(event["payload"] == {"turn_id": turn, "status": "running"} for event in events), 1)
        cursor = self.runtime.events.cursor()

        finish_tool.set()
        self.assertTrue(returning.wait(5))
        recorded = self.runtime.chat_messages(after=user["id"], include_activity=True)
        self.assertIsNone(recorded["active_tool"])
        self.assertIsNone(recorded["active_step"])
        self.assertEqual(recorded["messages"], [])
        self.assertEqual(recorded["activity"], [{"turn_id": turn, "tools": [
            {"name": "list_projects", "succeeded": 1, "failed": 0},
        ]}])
        result = self.runtime.store.messages("router")[-1]
        self.assertEqual(recorded["timeline"], [{"turn_id": turn, "steps": [
            {"id": result["id"], "name": "list_projects", "status": "succeeded"},
        ]}])
        self.assertTrue(any(event["type"] == "chat.updated" for event in self.runtime.events.read(after=cursor)))
        finish_reply.set()

    def test_comments_and_fast_tools_replay_in_sequence_without_private_fields(self):
        project = self.root / "private-project-name"
        sources = project / "private-folder-name"
        sources.mkdir(parents=True)
        (sources / "README.md").write_text("private-file-content", encoding="utf-8")
        (sources / "credentials.json").write_text("private-credential-content", encoding="utf-8")
        (sources / "UserAPIKeyFixture.py").write_text("provider-secret file", encoding="utf-8")
        self.runtime.providers.save({"id": "fixture", "model": "fixture", "base_url": "http://localhost:9/v1",
                                     "api_key": "UserAPIKeyFixture"})
        project_id = self.runtime.store.save_project({"root": str(project)})["id"]
        replies = iter([
            answer("I'll read the project files.",
                   ("private-call-1", "read_file", {"path": "private-folder-name/README.md"}),
                   ("private-call-2", "read_file", {"path": "private-folder-name/missing-check.py"})),
            answer("I'll confirm the references.",
                   ("private-call-3", "search_files", {"query": "private-query"}),
                   ("private-call-4", "read_file", {"path": "private-folder-name/credentials.json"}),
                   ("private-call-5", "read_file", {"path": str(sources / "README.md")}),
                   ("private-call-6", "read_file", {"path": "private-folder-name/UserAPIKeyFixture.py"})),
            answer("The project review is complete."),
        ])
        self.runtime.providers.complete = lambda *_args, **_options: next(replies)
        self.runtime.route("Review the project", project_id=project_id)
        page = self.runtime.chat_messages(include_activity=True)
        user, opening, followup, final = page["messages"]
        self.assertNotIn("phase", user)
        self.assertEqual([row["phase"] for row in (opening, followup, final)], ["commentary", "commentary", "final"])
        self.assertTrue(all("phase" not in row for row in self.runtime.chat_messages()["messages"]))
        item, = page["timeline"]
        steps = item["steps"]
        stored = [row["id"] for row in self.runtime.store.messages("router") if row["role"] == "tool"]
        self.assertEqual([step["id"] for step in steps], stored)
        self.assertLess(opening["id"], steps[0]["id"])
        self.assertLess(steps[1]["id"], followup["id"])
        self.assertLess(followup["id"], steps[2]["id"])
        self.assertLess(steps[-1]["id"], final["id"])
        self.assertEqual([step["status"] for step in steps[:2]], ["succeeded", "failed"])
        self.assertEqual([step.get("target") for step in steps], ["README.md", None, None, None, None, None])
        wire = json.dumps(page)
        for private in ("private-call-", "private-model-reasoning", "private-folder-name", "private-file-content",
                        "private-query", "credentials.json", "UserAPIKeyFixture", "missing-check.py", "tool_call_id"):
            self.assertNotIn(private, wire)
        self.assertEqual(self.runtime.chat_messages(after=followup["id"], include_activity=True)["timeline"],
                         page["timeline"])
        self.runtime.close()
        with closing(Runtime(self.root / "state")) as resumed:
            replay = resumed.chat_messages(include_activity=True)
            self.assertEqual(replay["timeline"], page["timeline"])
            self.assertEqual(replay["messages"], page["messages"])
            resumed.providers.save({"id": "fixture", "api_key": "README"})
            redacted = resumed.chat_messages(include_activity=True)["timeline"]
            self.assertNotIn("target", redacted[0]["steps"][0])

    def test_public_commentary_notifies_before_unlisted_tool_without_a_preview(self):
        entered, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def list_user_messages():
            entered.set()
            if not finish.wait(5):
                raise RuntimeError("Test did not release the tool")
            return []

        replies = iter([answer("I'll review the original request.", ("called", "list_user_messages", {})), answer("Done.")])
        self.runtime.router.list_user_messages = list_user_messages
        self.runtime.providers.complete = lambda *_args, **_options: next(replies)
        cursor = self.runtime.events.cursor()
        turn = self.runtime.submit_chat("Check the original request")
        self.assertTrue(entered.wait(5))
        page = self.runtime.chat_messages(include_activity=True)
        self.assertEqual(page["messages"][-1]["phase"], "commentary")
        self.assertNotIn("stream_id", page["active_turn"])
        self.assertIsNone(page["active_step"])
        self.assertTrue(any(event["type"] == "chat.updated" and event["payload"] == {
            "turn_id": turn["turn_id"], "status": "running",
        } for event in self.runtime.events.read(after=cursor)))
        finish.set()

    def test_workspace_and_delegation_include_only_public_operations(self):
        project = self.root / "project"
        project.mkdir()
        (project / "kernel.py").write_text("source", encoding="utf-8")
        project_id = self.runtime.store.save_project({"root": str(project)})["id"]
        contract = ProjectContract({"writable": ["kernel.py"], "stages": {"check": ["{python}", "test.py"]}}, project)
        grant = ExecutionGrant.freeze(contract, {"max_model_calls": 3}).as_dict()
        ticket = self.runtime.store.create_ticket(project_id, "private goal", {
            "contract": contract.as_dict(), "execution_grant": grant}, status="paused")["id"]
        main = iter([answer("I'll check recent progress.",
            ("consult-id", "workspace", {"operation": "consult", "params": {"ticket_id": ticket, "question": "private-question"}}),
            ("scratch-id", "delegate", {"outcome": "temporary_reply", "brief": "private-brief"}),
            ("targets-id", "workspace", {"operation": "list_targets"}),
            ("hidden-id", "workspace", {"operation": "list_questions"}),
        ), answer("Reviewed.")])

        def complete(_messages, *, purpose, **_options):
            if purpose == "ticket_planner":
                running = self.runtime.chat_messages(include_activity=True)
                self.assertEqual(running["active_step"], {"turn_id": running["active_turn"]["id"], "name": "workspace:consult"})
                self.assertIsNone(running["active_tool"])
            return next(main) if purpose == "main_chat" else answer(f"private-{purpose}-reply")

        self.runtime.providers.complete = complete
        self.runtime.route("Check progress", project_id=project_id)
        page = self.runtime.chat_messages(include_activity=True)
        steps = page["timeline"][0]["steps"]
        self.assertEqual([(step["name"], step["status"]) for step in steps], [
            ("workspace:consult", "succeeded"), ("delegate", "succeeded"), ("workspace:list_targets", "succeeded"),
        ])
        self.assertEqual(page["activity"], [])
        wire = json.dumps(page)
        for private in (ticket, "private-question", "private-brief", "private-ticket_planner-reply", "private-coder-reply"):
            self.assertNotIn(private, wire)

    def test_timeline_cap_and_card_and_scope_exclusions(self):
        store = self.runtime.store
        first = store.add_message("router", "user", "Long turn")
        kept = [self.tool(first, "list_projects", "failed" if i == 0 else "succeeded")
                for i in range(TIMELINE_STEPS_PER_TURN + 3)]
        action = {"id": "a" * 32, "kind": "run_command", "status": "succeeded", "digest": "b" * 64}
        self.tool(first, "run_command", result={"approval": action})
        approval = store.add_message("router", "approval", {"approval": action}, turn_id=first["turn_id"], group_no=1)
        handoff = self.tool(first, "delegate", chat_step={"name": "delegate", "status": "succeeded"},
                            handoff={"ticket_id": "t" * 32, "content": "Handed off."})
        notice = store.add_message("router", "assistant", answer("A background job settled."), turn_id=first["turn_id"],
                                   group_no=1, meta={"kind": "notice", "display_only": True})
        error = store.add_message("router", "assistant", answer("An error occurred."), turn_id=first["turn_id"],
                                  group_no=1, meta={"kind": "error"})
        self.tool(first, "read_file", intake=True)
        self.tool(first, "list_files", display_only=True)
        private = store.add_message("ticket:private", "user", "In another scope")
        self.tool(private, "read_file")
        page = self.runtime.chat_messages(include_activity=True)
        item, = page["timeline"]
        self.assertEqual(item["omitted"], 3)
        self.assertEqual(item["failed"], 1)
        self.assertEqual([step["id"] for step in item["steps"]], [result["id"] for result in kept[3:]])
        self.assertEqual(page["activity"][0]["tools"][-1], {"name": "run_command", "succeeded": 1, "failed": 0})
        ordinary_exclusions = {approval["id"], handoff["id"], notice["id"], error["id"]}
        self.assertEqual({row["id"] for row in page["messages"] if row["id"] in ordinary_exclusions and "phase" not in row},
                         ordinary_exclusions)
        self.runtime.reset_chat()
        self.assertEqual(self.runtime.chat_messages(after=error["id"], include_activity=True)["timeline"], [])
