"""Verify persisted main-chat traces across real model paging and HTTP replay."""

import json
from unittest.mock import patch
from urllib.parse import urlencode

from ascendfirst.runtime import Runtime
from ascendfirst.server import TOKEN_HEADER

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class ChatTraceHistoryTests(WorkspaceCase):
    def page(self, **cursors):
        query = urlencode({"activity": 1, "trace": "summary", **cursors})
        return self.request("GET", f"/api/chat/messages?{query}")

    def detail(self, epoch, turn, *, status=200, authenticated=True, **cursors):
        query = urlencode({"epoch": epoch, "turn_id": turn, **cursors})
        headers = {TOKEN_HEADER: self.token} if authenticated else {}
        return self.request("GET", f"/api/chat/trace?{query}", status=status, headers=headers)

    def test_approval_summaries_only_expose_known_operation_and_invalidation(self):
        store = self.runtime.store
        turn = store.add_message("router", "user", "Check the workspace.")["turn_id"]
        for index, operation in enumerate(("register_project", "unlisted-private-operation")):
            approval = {"id": str(index) * 32, "digest": "f" * 64, "kind": "workspace", "status": "expired",
                        "subject": "private-subject", "params": {"operation": operation, "params": {"root": "private-root"}},
                        "receipt": {"error": "Approval policy changed" if not index else "other private error"}}
            store.add_message("router", "approval", {"approval": approval}, turn_id=turn)

        page = self.page()
        known, unknown = [row["content"] for row in page["messages"] if row["role"] == "approval"]
        self.assertEqual(known["workspace_op"], "register_project")
        self.assertTrue(known["policy_changed"])
        self.assertEqual(set(unknown), {"id", "digest", "kind", "status"})
        self.assertNotIn("private", json.dumps([known, unknown]))
        legacy = self.runtime.chat_messages(include_activity=True)
        for row in legacy["messages"]:
            if row["role"] == "approval":
                self.assertEqual(set(row["content"]), set(unknown))

    def test_paged_model_history_still_loads_old_trace_from_disk(self):
        old_prompt = "Read the historical fixture."
        old_answer = "I read the historical fixture."
        current_prompt = "Answer the current question."
        thought = "Inspect the fixture before answering."
        source = "fixture source contents from the old tool result"
        call_id = "historical-read-fixture"
        (self.project_dir / "evidence.py").write_text(source, encoding="utf-8")
        project = self.runtime.store.save_project({"root": str(self.project_dir)})
        self.runtime.providers.save({
            "id": "fixture", "protocol": "openai_compatible", "model": "fixture",
            "base_url": "http://127.0.0.1:1/v1", "streaming": False,
            "context_window": 65_536, "hot_cap": 2_000, "max_tokens": 512,
        })
        messages = iter([
            {"content": "", "reasoning_content": thought, "tool_calls": [
                {"id": call_id, "type": "function", "function": {
                    "name": "read_file", "arguments": json.dumps({"path": "evidence.py"}),
                }},
            ]},
            {"content": old_answer},
            {"content": "Answered the current question."},
        ])
        sent = []

        def respond(_profile, _key, wire, *_):
            sent.append(json.loads(wire)["messages"])
            message = next(messages)
            return {"choices": [{"message": {"role": "assistant", **message},
                                 "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]}

        with patch("ascendfirst.providers._request", respond):
            self.assertEqual(self.runtime.route(old_prompt, project_id=project["id"])["content"], old_answer)
            initial = self.page()
            old_trace, = initial["traces"]
            old_turn = old_trace["turn_id"]

            store = self.runtime.store
            for index in range(5):
                user = store.add_message("router", "user", f"Intervening turn {index}: " + "x" * 900)
                if index == 0:
                    history_cursor = user["id"]
                store.add_message("router", "assistant", f"Intervening answer {index}.", turn_id=user["turn_id"])
            reply = self.runtime.route(current_prompt, project_id=project["id"])

        self.assertEqual(len(sent), 3)
        self.assertIn(source, json.dumps(sent[1]))
        self.assertTrue(reply["context"]["truncation_manifest"]["paged"])
        latest_wire = json.dumps(sent[-1])
        self.assertIn(current_prompt, latest_wire)
        for excluded in (old_prompt, old_answer, thought, source, call_id):
            self.assertNotIn(excluded, latest_wire)

        # The new runtime has the same database and an empty model context cache.
        self.runtime.close()
        self.runtime = self.server.runtime = Runtime(self.root / "state", work_protocol=self.work_protocol)
        self.addCleanup(self.runtime.close)
        latest = self.page(limit=2)
        self.assertTrue(latest["has_more"])
        self.assertNotIn(old_turn, {trace["turn_id"] for trace in latest["traces"]})
        history = self.page(before=history_cursor, limit=2)
        self.assertEqual([message["content"] for message in history["messages"]], [old_prompt, old_answer])
        self.assertEqual(history["traces"], [old_trace])
        group, = old_trace["groups"]
        self.assertEqual(group["thoughts"], 1)
        self.assertEqual(group["steps"], [{"name": "read_file", "target": "evidence.py", "succeeded": 1, "failed": 0}])
        self.assertNotIn(thought, json.dumps(history))

        detail = self.detail(history["epoch"], old_turn, after=group["after"])
        self.assertEqual((detail["epoch"], detail["turn_id"], detail["more"]), (history["epoch"], old_turn, False))
        reasoning, tool = detail["items"]
        self.assertEqual((reasoning["kind"], reasoning["text"]), ("thought", thought))
        self.assertEqual((tool["id"], tool["name"], tool["status"], tool["target"]),
                         (group["last_id"], "read_file", "succeeded", "evidence.py"))
        for excluded in (source, call_id):
            self.assertNotIn(excluded, json.dumps([history, detail]))

    def test_hidden_changes_refresh_old_trace_and_reset_rejects_old_epoch(self):
        store = self.runtime.store
        turn = store.add_message("router", "user", "List available projects.")["turn_id"]
        tool_result = {"content": "[]", "tool_status": "succeeded"}
        meta = {"tool_name": "list_projects"}
        first = store.add_message("router", "tool", tool_result, turn_id=turn, meta=meta)["id"]
        current = store.add_message("router", "user", "Current visible message.")
        epoch = self.page()["epoch"]
        self.assertEqual([item["id"] for item in self.detail(epoch, turn)["items"]], [first])
        later = store.add_message("router", "tool", tool_result, turn_id=turn, meta=meta)["id"]

        refreshed = self.page(after=current["id"])
        self.assertEqual(refreshed["messages"], [])
        old_trace = next(trace for trace in refreshed["traces"] if trace["turn_id"] == turn)
        self.assertEqual(old_trace["groups"], [{"after": 0, "last_id": later, "thoughts": 0, "steps": [
            {"name": "list_projects", "succeeded": 2, "failed": 0},
        ]}])
        self.assertEqual([item["id"] for item in self.detail(epoch, turn, since=first)["items"]], [later])
        self.assertEqual([item["id"] for item in self.detail(epoch, turn, before=later)["items"]], [first])
        self.detail(epoch, turn, status=403, authenticated=False)
        self.detail(epoch, turn, status=400, before=later, since=first)
        self.detail(epoch, turn, status=404, after=first)
        self.detail(epoch, turn, status=404, through=later)

        reset = self.request("POST", "/api/chat/reset", {})
        self.assertEqual(reset["epoch"], epoch + 1)
        self.assertEqual(self.page(after=current["id"])["traces"], [])
        self.detail(epoch, turn, status=404)
        self.detail(reset["epoch"], turn, status=404)
        self.assertIsNotNone(store.one("SELECT seq FROM messages WHERE seq=?", (later,)))
