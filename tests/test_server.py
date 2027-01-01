"""Loopback service tests using temporary projects and a fake model."""

import hashlib
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

from ascendfirst.eval import VERIFIED
from ascendfirst.evidence import ticket_run_view
from ascendfirst.runtime import EventHub, Runtime
from ascendfirst.server import CLIENT_HEADER, CSRF_HEADER, TOKEN_HEADER, WorkspaceServer
from ascendfirst.store import encode, new_id, now


class WorkspaceCase(unittest.TestCase):
    work_protocol = 2

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.project_dir = self.root / "project"
        self.project_dir.mkdir()
        self.web = self.root / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<title>Workspace</title>", encoding="utf-8")
        (self.root / "private.html").write_text("outside web", encoding="utf-8")
        self.runtime = Runtime(self.root / "state", work_protocol=self.work_protocol)
        self.addCleanup(self.runtime.close)
        self.server = WorkspaceServer(self.runtime, port=0, web_dir=self.web)
        self.addCleanup(self.server.server_close)
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        self.worker.start()
        self.addCleanup(self.stop_server)
        self.session = self.request("GET", "/api/session")
        self.token = self.session["csrf_token"]

    def stop_server(self):
        self.server.stopping.set()
        self.server.shutdown()
        self.worker.join(2)

    def request(self, method, path, body=None, *, status=200, token=True, headers=None, raw=False,
                with_headers=False):
        headers = dict(headers or {})
        if method != "GET" and token:
            headers[TOKEN_HEADER] = self.token
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            payload = response.read()
            self.assertEqual(response.status, status, payload)
            data = payload if raw else json.loads(payload)
            return (data, response.headers) if with_headers else data
        finally:
            connection.close()

    def submit(self, message, client_turn_id):
        return self.request("POST", "/api/chat/messages", {"message": message, "client_turn_id": client_turn_id},
                            status=202)

    def wait_until(self, read, condition, *, timeout=5):
        deadline = time.monotonic() + timeout
        value = read()
        while not condition(value) and time.monotonic() < deadline:
            time.sleep(0.02)
            value = read()
        self.assertTrue(condition(value), value)
        return value

    def open_events(self, query="", headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/events" + query, headers=headers or {})
        response = connection.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.status, 200)
        self.assertIn("text/event-stream", response.getheader("Content-Type"))
        self.assertEqual(response.readline(), b": connected\n")
        self.assertEqual(response.readline(), b"\n")
        return connection, response

    def event(self, response):
        cursor = None
        while line := response.readline():
            if line.startswith(b"id: "):
                cursor = int(line[4:])
            elif line.startswith(b"data: "):
                data = json.loads(line[6:])
                self.assertEqual(cursor, data["id"])
                self.assertEqual(set(data), {"id", "type", "timestamp", "ticket_id", "payload"})
                return data
        self.fail("Event stream closed before delivering a notification")


class ServerTests(WorkspaceCase):
    def test_target_approval_exposes_only_matching_display_fields(self):
        target = {"id": new_id(), "type": "ssh", "name": "Lab", "host": "lab-host", "env": {"TOKEN": "private"}}
        self.runtime.store.set_setting("targets", [target])
        saved = self.runtime.save_contract(self.project_dir, {"target": "local", "writable": ["example.py"],
            "stages": {"verify": ["fixture"]}, "metrics": [{"name": "value", "direction": "min"}]})
        project = saved["project"]
        pending = self.runtime.router.workspace("bind_target", {"project_id": project["id"], "target_id": target["id"]})["approval"]
        path = '/api/approvals/' + pending['id']
        item = self.request("GET", path)
        self.assertEqual(item["target_preview"], {"project_name": project["name"], "target_name": "Lab",
                                                 "type": "ssh", "host": "lab-host"})
        self.assertNotIn("private", json.dumps(item))
        self.runtime.store.set_setting("targets", [{**target, "host": "replacement"}])
        self.assertEqual(self.request("GET", path)["target_preview"], {"project_name": project["name"]})

    def test_replan_only_queues_the_version_actually_confirmed(self):
        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        store = self.runtime.store
        seen = store.create_ticket(project["id"], "Review the result", status="paused")
        key = seen["id"]
        path = f"/api/tickets/{key}/replan"
        latest = store.update_ticket(key, expected_version=seen["version"], status="stopped")
        for invalid in (True, None, "1"):
            self.request("POST", path, {"expected_version": invalid}, status=400)
        self.request("POST", path, {"reason": "original", "expected_version": seen["version"]}, status=409)
        self.assertEqual(store.ticket(key)["status"], "stopped")
        self.assertIsNone(store.one("SELECT seq FROM inputs WHERE ticket_id=? AND kind='replan'", (key,)))
        self.assertIsNone(store.one("SELECT id FROM actions WHERE subject=? AND kind='replan_ticket'", (key,)))
        body = {"reason": "reviewed", "expected_version": latest["version"]}
        result = self.request("POST", path, body)
        self.assertGreater(result["version"], latest["version"])
        self.request("POST", path, body, status=409)
        records = store.query("SELECT body FROM inputs WHERE ticket_id=? AND kind='replan'", (key,))
        self.assertEqual([json.loads(x["body"])["reason"] for x in records], ["reviewed"])

    def test_default_workspace_and_state_are_not_project_registration_targets(self):
        folder = Path(self.request("GET", "/api/session")["default_workspace"])
        folder.mkdir(parents=True, exist_ok=True)
        for root in (folder, folder.parent, folder.parent.parent):
            self.request("POST", "/api/projects", {"root": str(root)}, status=400)
        self.assertEqual(self.request("GET", "/api/projects"), {"projects": []})

    def test_session_csrf_and_static_root(self):
        self.assertEqual(self.request("GET", "/", raw=True), b"<title>Workspace</title>")
        self.request("GET", "/%2e%2e/private.html", status=404)
        self.request("GET", "/%2e%2e%5cprivate.html", status=404)
        self.request("GET", "/api/session", status=403, headers={"Host": "example.test"})
        self.request("GET", "/api/session", status=403, headers={"Origin": "https://example.test"})
        body = {"root": str(self.project_dir)}
        self.request("POST", "/api/projects", body, token=False, status=403)
        self.request("POST", "/api/projects", body, token=False, status=403, headers={TOKEN_HEADER: "wrong"})
        self.request("POST", "/api/projects", body, status=403, headers={"Origin": "https://example.test"})
        self.assertEqual(self.request("GET", "/api/projects"), {"projects": []})
        self.assertEqual(self.session["token"], self.token)
        self.assertEqual(self.session["approval_policy"]["mode"], "project_turbo")
        self.assertIsNone(self.session["advanced_settings"]["max_output_tokens"])
        self.assertEqual(self.session["models"], [])
        self.assertEqual(self.session["event_epoch"], self.runtime.events.epoch)
        target = self.request("POST", "/api/targets", {"id": "cpu", "type": "local"}, token=False,
                              headers={CSRF_HEADER: self.token})
        self.assertEqual(self.request("GET", "/api/targets")["targets"], [target])
        self.request("DELETE", "/api/targets/cpu")
        self.assertEqual(self.request("GET", "/api/targets")["targets"], [])

    def test_custom_launcher_validation_is_shared_with_the_web_editor(self):
        target = {"type": "custom", "name": "remote runner", "command": ["runner", "{argv}"]}
        saved = self.request("POST", "/api/targets", target)
        self.assertEqual(saved["command"], target["command"])
        for bad in (["runner", "{argv}", "{argv}"], "runner {argv}", ["runner", "{argv}xxx"]):
            self.request("POST", "/api/targets", {**saved, "command": bad}, status=400)
        self.assertEqual(self.request("GET", "/api/targets")["targets"], [saved])

    def test_project_contract_and_memory_rest(self):
        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        self.assertEqual(self.request("GET", "/api/projects")["projects"], [project])
        path = f'/api/projects/{project["id"]}/contract'
        contract = {
            "name": "sample",
            "writable": ["kernel.py"],
            "stages": {"correctness": {"command": ["python", "check.py"]}},
        }
        self.request("GET", path, status=404)
        saved = self.request("PUT", path, contract)
        self.assertEqual(self.request("GET", path), saved)
        self.assertEqual(json.loads((self.project_dir / "ascendfirst.json").read_text(encoding="utf-8")), saved)
        card = self.request("POST", "/api/memory", {"title": "Local feedback", "body": "Run the exact source"})
        card_path = f'/api/memory/{card["id"]}'
        self.assertEqual(self.request("GET", card_path), card)
        self.assertEqual(self.request("GET", "/api/memory?q=feedback")["cards"], [card])
        self.request("PUT", card_path, {"body": "Missing precondition"}, status=409)
        updated = self.request("PUT", card_path, {"expected_version": card["version"], "body": "Retain the evidence"})
        conflict = self.request("PUT", card_path, {"expected_version": card["version"], "pinned": True}, status=409)
        self.assertEqual(conflict["current_version"], updated["version"])
        exported = self.request("GET", "/api/memory/export")
        self.assertEqual(exported, [updated])
        self.request("DELETE", card_path, token=False, status=403)
        self.request("DELETE", card_path, {"expected_version": updated["version"]})
        deleted = self.request("GET", card_path)
        self.assertEqual(deleted["state"], "deleted")
        restored = self.request("POST", card_path + "/restore",
                                {"expected_version": deleted["version"], "target_version": updated["version"]})
        self.assertEqual(restored["id"], card["id"])
        self.assertEqual(restored["body"], updated["body"])
        revisions = self.request("GET", card_path + "/versions")["versions"]
        self.assertEqual([revision["version"] for revision in revisions], [4, 3, 2, 1])
        self.request("DELETE", f'/api/projects/{project["id"]}')
        self.assertEqual(self.request("GET", "/api/projects")["projects"], [])

    def test_pending_work_command_stays_with_the_ticket_and_out_of_chat(self):
        project = self.runtime.save_contract(self.project_dir, {
            "python_check": "def check(source_dir, work_dir):\n    return True\n"
        })["project"]
        calls = []
        def model(messages, *, purpose, conversation, **options):
            calls.append((purpose, conversation))
            if len(calls) == 1:
                return {"content": "", "tool_calls": [
                    {"id": "probe", "name": "run_command", "arguments": {"command": "fixture version"}}]}
            if len(calls) == 2:
                result = json.loads(messages[-1]["content"])
                self.assertEqual((result["status"], result["execution_state"]), ("outside_grant", "not_run"))
                self.assertFalse(self.runtime.actions.list("pending"))
                return {"content": "", "tool_calls": [
                    {"id": "job", "name": "run_command", "arguments": {"command": "fixture version",
                                                                      "approval_reason": "Need exact host version"}},
                    {"id": "return", "name": "finish", "arguments": {"summary": "Awaiting receipt."}}]}
            return {"content": "No further commands needed."}
        self.runtime.providers.complete = model
        ticket = self.runtime.create_ticket(project["id"], "Review the current environment.", {
            "continue_research": True, "budget_grant": {"max_model_calls": 4}, "distill": False})
        path = "/api/tickets/" + ticket["id"]
        waiting = self.wait_until(lambda: self.request("GET", path), lambda t: t.get("wait_reason") == "work_approval")
        offer, = self.request("GET", "/api/approvals?status=pending")["approvals"]
        self.assertEqual(offer["arguments"]["command"], "fixture version")
        owner = offer["arguments"]["work"]
        self.assertEqual(owner["ticket_id"], ticket["id"])
        self.assertEqual(owner["work_id"], waiting["work_items"][0]["id"])
        self.assertEqual(offer["origin"], "work:" + owner["work_id"])
        self.assertNotIn("session_id", owner)
        self.assertNotIn("grant_identity", owner)
        self.assertNotIn("root", offer["arguments"])
        receipt_path = f'/api/approvals/{offer["id"]}'
        self.assertEqual(self.request("GET", receipt_path), offer)
        result = self.request("POST", receipt_path + "/reject", {"expected_digest": offer["digest"]})
        self.assertEqual(result["approval"]["status"], "rejected")
        self.assertNotIn("continued_turn_id", result)
        self.wait_until(lambda: self.request("GET", path), lambda t: t.get("wait_reason") == "no_new_evidence")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(set(calls)), 1)
        self.assertNotIn(offer["id"], self.runtime.store.chat_approval_ids())

    def test_model_tool_approval(self):
        contract = {"name": "Approved sample", "stages": {"correctness": {"command": ["python", "check.py"]}}}
        expected_file = self.project_dir / "ascendfirst.json"

        def fake_complete(messages, tools=(), model_id=None, **options):
            if messages[-1]["role"] == "user":
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "first-call", "name": "save_contract",
                    "arguments": {"root": str(self.project_dir), "contract": contract,
                                  "approval_reason": "Persist the project contract."},
                }]}
            return {"role": "assistant", "content": "Waiting for approval."}

        self.runtime.providers.complete = fake_complete
        self.submit("Save the project's contract", "approve-contract")
        pending = self.wait_until(lambda: self.request("GET", "/api/approvals?status=pending")["approvals"], bool)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["action"], "save_contract")
        self.assertFalse(expected_file.exists())
        approval_path = f'/api/approvals/{pending[0]["id"]}'
        self.assertEqual(self.request("GET", approval_path), pending[0])
        self.assertNotIn("bindings", pending[0])
        approve = approval_path + "/approve"
        digest = {"expected_digest": pending[0]["digest"]}
        self.request("POST", approve, digest, token=False, status=403)
        self.request("POST", approve, status=400)
        self.request("POST", approve, {"expected_digest": "0" * 64}, status=409)
        self.assertFalse(expected_file.exists())
        self.request("POST", approve, digest)
        self.assertEqual(json.loads(expected_file.read_text(encoding="utf-8"))["name"], contract["name"])
        self.request("POST", approve, digest, status=409)
        self.submit("Save another contract", "reject-contract")
        pending = self.wait_until(lambda: self.request("GET", "/api/approvals?status=pending")["approvals"], bool)
        reject = f'/api/approvals/{pending[0]["id"]}/reject'
        self.assertEqual(self.request("POST", reject)["approval"]["status"], "rejected")
        self.request("POST", f'/api/approvals/{pending[0]["id"]}/approve',
                     {"expected_digest": pending[0]["digest"]}, status=409)
        history = self.request("GET", "/api/chat/messages")["messages"]
        self.assertTrue(any(message["role"] == "user" for message in history))
        self.request("POST", "/api/chat/reset")
        self.assertEqual(self.request("GET", "/api/chat/messages")["messages"], [])

    def test_chat_role_choices_are_bound_to_the_turn_and_follow_its_approval(self):
        rt = self.runtime
        policy = rt.actions.policy()
        rt.actions.set_policy("confirm", policy["roots"], policy["mounts"], policy["budget_grant"],
                              expected_version=policy["revision"])
        for model in ("dialog", "plan", "work"):
            rt.save_model({"id": model, "base_url": self.server.url, "model": model})
        project = rt.save_contract(self.project_dir, {
            "python_check": "def check(source_dir, work_dir): return True",
        })["project"]
        calls = []

        def complete(messages, **kwargs):
            calls.append((kwargs.get("purpose"), kwargs.get("model_id")))
            if len(calls) == 1:
                return {"content": "", "tool_calls": [{"id": "make", "name": "delegate", "arguments": {
                    "outcome": "verified_delivery", "approval_reason": "请确认这次交付",
                    "options": {"criteria": {"verified": {"op": "verified"}}},
                }}]}
            return {"content": "已接受委托。"}

        rt.providers.complete = complete
        url = "/api/chat/messages"
        body = {"message": "检查工程并交付。", "client_turn_id": "assigned", "project_id": project["id"],
                "model_id": "dialog", "role_models": {"planner": "plan", "coder": "work"}}
        for invalid in ({"other": "plan"}, {"planner": "missing"}, {"coder": []}):
            self.request("POST", url, {**body, "role_models": invalid}, status=400)
        sent = self.request("POST", url, body, status=202)
        retry = self.request("POST", url, {**body, "role_models": {"coder": "work", "planner": "plan"}}, status=202)
        self.assertEqual(sent["turn_id"], retry["turn_id"])
        self.request("POST", url, {**body, "role_models": {"planner": "work"}}, status=409)
        pending, = self.wait_until(lambda: rt.actions.list("pending"), bool)
        self.assertEqual(calls[0], ("main_chat", "dialog"))
        self.assertEqual(pending["bindings"]["role_models"], body["role_models"])
        self.request("POST", f'/api/approvals/{pending["id"]}/approve',
                     {"expected_digest": pending["digest"], "continue_turn": True})
        ticket, = rt.store.tickets()
        self.assertEqual(ticket["spec"]["role_models"], body["role_models"])
        self.assertEqual(ticket["spec"]["model_id"], "dialog")

    def test_chat_submission_replays_key_and_pages_display_messages(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def fake_complete(messages, tools=(), **options):
            calls.append(messages[-1]["content"])
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Test never released the provider")
            return {"role": "assistant", "content": "Visible answer.", "reasoning_content": "private thinking",
                    "wire": {"signature": "private signature"}}

        self.runtime.providers.complete = fake_complete
        self.request("POST", "/api/chat/messages", {"message": "No stable key.", "client_turn_id": None}, status=400)
        sent = self.submit("First user text.", "first-turn")
        self.assertTrue(entered.wait(2))
        replay = self.submit("First user text.", "first-turn")
        self.assertEqual(replay["turn_id"], sent["turn_id"])
        self.request("POST", "/api/chat/messages", {"message": "Changed text.", "client_turn_id": "first-turn"},
                     status=409)
        self.assertEqual(calls, ["First user text."])
        release.set()
        self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
                        lambda page: page["turn"]["status"] == "completed")
        second = self.submit("Next user text.", "next-turn")
        page = self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
                               lambda value: value["turn"]["id"] == second["turn_id"] and
                               value["turn"]["status"] == "completed")
        self.assertEqual(calls, ["First user text.", "Next user text."])
        self.assertEqual(len(page["messages"]), 4)
        self.assertNotIn("private", json.dumps(page))
        messages = page["messages"]
        cut = messages[2]["id"]
        self.assertEqual(self.request("GET", f"/api/chat/messages?before={cut}&limit=2")["messages"], messages[:2])
        self.assertEqual(self.request("GET", f"/api/chat/messages?after={cut}&limit=2")["messages"], messages[3:])
        self.request("GET", f"/api/chat/messages?before={cut}&after={cut}", status=400)
        self.request("DELETE", "/api/chat/history", status=400)
        self.assertTrue(self.request("DELETE", "/api/chat/history", {"confirm": True})["deleted"])
        self.assertEqual(self.request("GET", "/api/chat/messages")["messages"], [])
        self.assertFalse(self.runtime.store.query("SELECT 1 FROM messages"))

    def test_side_chats_are_owner_bound_forward_text_and_close(self):
        def fake_complete(messages, tools=(), **options):
            return {"role": "assistant", "content": "A visible reply.", "reasoning_content": "hidden"}

        self.runtime.providers.complete = fake_complete
        owner = {"owner_client": "browser-owner"}
        opened = self.request("POST", "/api/side-chats", owner, status=201)
        side = f'/api/side-chats/{opened["id"]}'
        scope = {CLIENT_HEADER: owner["owner_client"]}
        self.request("GET", side + "/messages", status=404)
        self.request("GET", side + "/messages", status=404, headers={CLIENT_HEADER: "different-owner"})
        self.request("POST", side + "/messages", {"message": "x", "owner_client": "different-owner"},
                     status=404, headers=scope)
        question = "Private side-only question."
        reply = self.request("POST", side + "/messages", {"message": question, **owner})
        self.assertEqual(reply["content"], "A visible reply.")
        messages = self.request("GET", side + "/messages?owner_client=browser-owner")["messages"]
        self.assertEqual([item["content"] for item in messages], [question, "A visible reply."])
        self.assertEqual(self.request("GET", "/api/chat/messages")["messages"], [])
        self.assertTrue(self.request("POST", side + "/heartbeat", headers=scope)["alive"])
        separated = "Explicitly forwarded short text."
        forwarded = self.request("POST", side + "/forward", {**owner, "message": separated}, status=202)
        page = self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
                               lambda value: bool(value["turn"]) and value["turn"]["id"] == forwarded["turn_id"]
                               and value["turn"]["status"] == "completed")
        self.assertEqual([item["content"] for item in page["messages"] if item["role"] == "user"], [separated])
        self.assertNotIn(question, json.dumps(page))
        self.request("DELETE", side, status=404, headers={CLIENT_HEADER: "different-owner"})
        self.assertTrue(self.request("DELETE", side, headers=scope)["closed"])
        self.request("GET", side + "/messages", status=404, headers=scope)
        self.request("POST", side + "/heartbeat", status=404, headers=scope)

    def test_stop_api_matches_the_active_request_and_keeps_the_original(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def held(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(4))
            return {"content": "Late answer."}

        self.runtime.providers.complete = held
        turn = self.submit("Investigate.", "api-stop")["turn_id"]
        self.assertTrue(entered.wait(2))
        self.assertEqual(self.request("GET", "/api/chat/messages")["active_turn"]["id"], turn)
        self.request("POST", "/api/chat/stop", {"turn_id": turn}, token=False, status=403)
        self.assertFalse(self.request("POST", "/api/chat/stop", {"turn_id": turn + 1})["stopping"])
        self.assertTrue(self.request("POST", "/api/chat/stop", {"turn_id": turn})["stopping"])
        release.set()
        page = self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
                               lambda data: data["turn"]["status"] == "interrupted")
        self.assertEqual([row["content"] for row in page["messages"]], ["Investigate."])
        self.assertIsNone(page["active_turn"])

    def test_settings_versions_and_session_metadata(self):
        approval_path, advanced_path = "/api/settings/approval", "/api/settings/advanced"
        policy = self.request("GET", approval_path)
        self.assertEqual(policy["mode"], "project_turbo")
        changed = self.request("PUT", approval_path,
                               {"mode": "confirm", "expected_version": policy["version"]})
        self.assertEqual(changed["mode"], "confirm")
        self.request("PUT", approval_path, {"mode": "project_turbo", "expected_version": policy["version"]}, status=409)
        settings = self.request("GET", advanced_path)
        self.assertEqual(len(settings), 12)
        for limit in ("max_chat_calls", "max_cycles", "max_evals"):
            self.assertIsNone(settings[limit])
            for invalid in (0, -1, True, 1.5):
                self.request("PUT", advanced_path, {limit: invalid}, status=400)
        self.request("PUT", advanced_path,
                     {"expected_version": settings["version"], "unapproved_slider": 3}, status=400)
        new = self.request("PUT", advanced_path, {"expected_version": settings["version"],
                                                 "max_output_tokens": 1024, "max_cycles": 3, "max_chat_calls": 64,
                                                 "model_timeout": 45, "protocol_compatibility": "legacy"})
        self.assertEqual((new["max_output_tokens"], new["max_cycles"]), (1024, 3))
        self.assertEqual(new["max_chat_calls"], 64)
        self.request("PUT", advanced_path, {"expected_version": settings["version"], "max_cycles": 2}, status=409)
        session = self.request("GET", "/api/session")
        self.assertEqual(session["approval_policy"], changed)
        self.assertEqual(session["advanced_settings"], new)
        cleared = self.request("PUT", advanced_path, {"expected_version": new["version"], "max_chat_calls": None})
        self.assertIsNone(cleared["max_chat_calls"])
        self.assertEqual(cleared["max_cycles"], 3)
        released = self.request("PUT", advanced_path, {"expected_version": cleared["version"],
                                                      "max_cycles": None, "max_evals": None})
        self.assertIsNone(released["max_cycles"])
        self.assertIsNone(released["max_evals"])
        model = self.request("POST", "/api/models",
                             {"id": "test-local", "model": "fixture", "base_url": self.server.url + "/v1"})
        self.assertEqual(model["timeout_seconds"], 45)
        self.assertIs(model["capabilities"]["max_completion_tokens"], False)
        self.assertEqual(self.request("GET", "/api/session")["models"], [model])

    def test_each_run_has_its_own_evidence_even_if_the_champion_changed(self):
        from ascendfirst.eval import ProjectContract
        from ascendfirst.actions import ExecutionGrant

        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        store = self.runtime.store
        code = 'expected = 3 * 2 + 2\nprint(expected)\n'
        contract = ProjectContract({"stages": {"compare": {"command": ["{python}", "-c", code]}}}, self.project_dir)
        grant = ExecutionGrant.freeze(contract, {}, self.runtime.state_dir).as_dict()

        def record(origin, delta):
            spec = {"contract_source": origin, "contract": contract.as_dict(), "execution_grant": grant}
            ticket = store.create_ticket(project["id"], "对照手头的失败记录", status="completed", options=spec)
            rid = new_id()
            sample = store.put_object(("1" * 2500 + "结果为八").encode())
            item = {"name": "stdout", "sample": 2, "stage": "compare", **sample}
            snapshot = {"artifacts": [item], "source": {"op": {}}, "diff": delta,
                        "contract_digest": grant["contract_digest"]}
            store.write("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                rid, ticket["id"], ticket["attempt_no"], None, None, "b" * 64, "a" * 64, "failed", 2,
                encode(snapshot), encode({"verified": False, "status": "failed"}), now()))
            return ticket["id"], rid, f'/api/tickets/{ticket["id"]}/runs/{rid}/evidence'

        tid, rid, url = record("inline", "+ return 8")
        other, _, saved = record("file", "")
        self.request("GET", url.replace(tid, other), status=404)
        self.request("GET", url + "?artifact=../secret", status=404)
        listing = self.request("GET", url)
        self.assertEqual((listing["run_id"], listing["diff"]), (rid, "+ return 8"))
        self.assertEqual(listing["artifacts"], ["2/compare/stdout", "2/compare/command.json"])
        self.assertEqual(self.request("GET", saved)["diff"], "")
        self.request("GET", saved + "?artifact=2/compare/command.json", status=404)
        command = self.request("GET", url + "?artifact=2/compare/command.json")
        self.assertEqual(json.loads(command["content"])["command"][-1], code)
        page = url + "?artifact=2%2Fcompare%2Fstdout"
        self.request("GET", page + "&offset=-1", status=400)
        first = self.request("GET", page)
        more = self.request("GET", page + f'&offset={first["next_offset"]}')
        self.assertEqual(first["hash"], more["hash"])
        self.assertEqual(first["content"] + more["content"], "1" * 2500 + "结果为八")
        self.assertIsNone(more["next_offset"])
        store.object_path(first["hash"]).write_bytes(b"tampered")
        self.request("GET", page, status=400)

    def test_failed_run_download_is_its_own_recorded_source_not_an_approval_or_delivery(self):
        from ascendfirst.eval import source_identity

        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        store = self.runtime.store
        ticket = store.create_ticket(project["id"], "核对未通过版本", status="completed")
        other = store.create_ticket(project["id"], "不同任务", status="completed")
        run_id = new_id()
        obj = store.put_object(b"def op(): return 8\n")
        source = {"src/op.py": {"mode": 0, "hash": obj["hash"]}}
        run_manifest = {"source": {"src/op.py": {**obj, "mode": 0}}}
        store.write("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
            run_id, ticket["id"], ticket["attempt_no"], None, None, source_identity(source), "a" * 64,
            "failed", 1, encode(run_manifest), encode({"verified": False, "status": "failed"}), now()))
        detail = f'/api/tickets/{ticket["id"]}'
        route = f'{detail}/runs/{run_id}/source.zip'
        self.assertTrue(self.request("GET", detail)["runs"][0]["source_available"])
        self.request("GET", route.replace(ticket["id"], other["id"]), status=404)
        self.request("GET", route.replace(run_id, new_id()), status=404)
        payload, headers = self.request("GET", route, raw=True, with_headers=True)
        self.assertEqual(headers["ETag"], '"' + hashlib.sha256(payload).hexdigest() + '"')
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            self.assertEqual(sorted(archive.namelist()), ["candidate.json", "source/src/op.py"])
            self.assertEqual(archive.read("source/src/op.py"), b"def op(): return 8\n")
            metadata = json.loads(archive.read("candidate.json"))
            self.assertEqual(metadata["source_hash"], source_identity(source))
            self.assertEqual(metadata["status"], "failed")
            self.assertFalse(metadata["verified"])
        (self.project_dir / "sample.py").write_bytes(b"unrelated edit")
        self.assertEqual(self.request("GET", route, raw=True), payload)
        self.assertIsNone(self.request("GET", detail)["champion_run_id"])
        self.request("GET", detail + "/delivery", status=404)
        self.assertEqual(store.ticket(ticket["id"])["version"], ticket["version"])
        store.object_path(obj["hash"]).write_bytes(b"unexpected replacement")
        self.request("GET", route, status=400)
        store.write("UPDATE runs SET source_hash=? WHERE id=?", ("f" * 64, run_id))
        self.request("GET", route, status=409)

    def test_ticket_detail_and_frozen_delivery_etag(self):
        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        ticket = self.runtime.store.create_ticket(project["id"], "Validate the saved result", status="delivered")
        ticket_path = f'/api/tickets/{ticket["id"]}'
        run_id, delivery_id = new_id(), new_id()
        with self.runtime.store.transaction() as db:
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                run_id, ticket["id"], ticket["attempt_no"], None, None, "a" * 64, "b" * 64,
                "independent_reference_verified", 1, encode({}),
                encode({"verified": True, "status": "independent_reference_verified", "metrics": {}}), now(),
            ))
            db.execute("UPDATE tickets SET baseline_run_id=?,champion_run_id=? WHERE id=?",
                       (run_id, run_id, ticket["id"]))
        self.request("GET", ticket_path + "/delivery", status=404)
        path = self.root / "delivery.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("source/example.py", "print(7)\n")
        sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        self.runtime.store.write("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)", (
            delivery_id, ticket["id"], ticket["attempt_no"], run_id, sha256,
            encode({"path": str(path), "hash": sha256, "size": path.stat().st_size}), now(),
        ))
        detail = self.request("GET", ticket_path)
        self.assertTrue({"attempt_no", "budget", "consumed", "physical_eval_ceiling", "baseline_status",
                         "champion_run_id", "current_phase", "last_delivery", "blocked_reason",
                         "cycles", "runs", "deliveries"} <= detail.keys(), detail)
        self.assertNotIn("messages", detail)
        self.assertEqual(detail["champion_run_id"], run_id)
        self.assertEqual(detail["last_delivery"]["digest"], sha256)
        for suffix in ("/delivery", f"/deliveries/{delivery_id}"):
            with self.subTest(suffix=suffix):
                content, headers = self.request("GET", ticket_path + suffix, raw=True, with_headers=True)
                self.assertEqual(headers["Content-Type"], "application/zip")
                self.assertEqual(headers["ETag"], f'"{sha256}"')
                self.assertIn("attachment", headers["Content-Disposition"])
                self.assertEqual(hashlib.sha256(content).hexdigest(), sha256)
        self.request("GET", ticket_path + f"/deliveries/{new_id()}", status=404)
        self.request("DELETE", f'/api/projects/{project["id"]}')
        self.assertEqual(self.runtime.store.project(project["id"])["archived"], 1)
        self.assertEqual(self.request("GET", ticket_path)["champion_run_id"], run_id)

    def test_metric_track_uses_exact_baseline_pairs_outside_the_run_page(self):
        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        store = self.runtime.store
        contract = {"metrics": [{"name": "latency", "unit": "ms", "direction": "min"}]}
        ticket = store.create_ticket(project["id"], "Measured improvement", {
            "contract": contract,
            "execution_grant": {"contract_digest": "fixture", "contract": contract},
            "track": {"view": "speedup", "metrics": ["latency"]},
        }, status="completed")
        ids = [f"{index:032x}" for index in range(1, 15)]
        baseline, champion = ids[:2]

        def observed(value, **more):
            return {"status": VERIFIED, "verified": True, "metrics": {"latency": value},
                    "comparison_context": {"protocol": "fixture"}, **more}

        stamp = now()
        with store.transaction() as db:
            for index, run_id in enumerate(ids):
                evidence = observed(80 if index else 120)
                reference = None
                if index in (2, 3, 4):
                    reference = champion if index == 4 else baseline
                    evidence["paired"] = {"reference_run_id": reference, "valid_pairs": 1, "samples": [{
                        "a": observed(60, stages=[{"stderr": "unpublished raw sample"}]),
                        "b": {**observed(30), "verified": index != 3},
                    }]}
                manifest = {"contract_digest": "fixture",
                            "identity": {"measurement_protocol": "fixture", "input_set_digest": "fixture"}}
                result = {"evidence": evidence} if index == 2 else evidence
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           (run_id, ticket["id"], 1, None, reference, f"{index:064x}", "a" * 64,
                            VERIFIED, 2 if reference else 1, encode(manifest), encode(result), stamp))
            db.execute("UPDATE tickets SET baseline_run_id=?,champion_run_id=? WHERE id=?",
                       (baseline, champion, ticket["id"]))

        page = ticket_run_view(self.runtime, ticket["id"])
        self.assertIsNotNone(page["next_offset"])
        self.assertNotIn(ids[2], [item["id"] for item in page["runs"]])
        detail = self.request("GET", f'/api/tickets/{ticket["id"]}')
        track = detail["metric_track"]
        self.assertEqual((track["baseline_run_id"], track["unit"], track["excluded"]), (baseline, "×", 2))
        points = track["points"]
        self.assertEqual(points[:3], [
            {"run_id": baseline, "ordinal": 1, "value": 1},
            {"run_id": champion, "ordinal": 2, "value": 1.5},
            {"run_id": ids[2], "ordinal": 3, "value": 2, "pairs": 1},
        ])
        self.assertEqual(points[3], {"run_id": ids[5], "ordinal": 6, "value": 1.5, "break_before": True})
        self.assertEqual(points[-1]["run_id"], ids[-1])
        self.assertEqual(detail["champion_run_id"], champion)
        self.assertEqual(detail["assessment"], self.runtime.ticket_details(ticket["id"])["assessment"])
        self.assertNotIn("unpublished raw sample", json.dumps(detail))
        self.assertNotIn("track_samples", json.dumps(detail))
        self.assertNotIn("metric_track", self.runtime.tickets_service.focused_detail(ticket["id"]))
        self.assertNotIn("metric_track", self.request("GET", "/api/tickets")["tickets"][0])

    def test_metric_track_and_run_rows_share_historical_unit_evidence(self):
        project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        store = self.runtime.store
        contract = {"metrics": [{"name": "latency", "unit": "ms", "direction": "min"},
                                {"name": "score", "direction": "max"}]}
        ticket = store.create_ticket(project["id"], "Keep original measurement units", {
            "contract": contract,
            "execution_grant": {"contract_digest": "current", "contract": contract},
        }, status="completed")
        ids = [f"{index:032x}" for index in range(1, 6)]
        rows = [
            ("current", 1000, 0, {"latency": "us", "score": None}, None),
            ("current", 2, 3, None, None),
            ("current", 3, 3, None, None),
            ("current", 4, 5, None, None),
            ("other", 9000, 0, None, {"latency": "us"}),
        ]
        with store.transaction() as db:
            for run_id, (digest, value, pairs, header, overrides) in zip(ids, rows):
                identity = {"input_set_digest": "fixture", "repeat_spec": {"pairs": pairs, "repeat_id": run_id}}
                manifest = {"contract_digest": digest, "identity": identity}
                if header is not None:
                    manifest["measurement"] = {"schema_version": 1, "metric_units": header}
                evidence = {"status": VERIFIED, "verified": True, "metrics": {"latency": value, "score": 1}}
                if pairs:
                    evidence["paired"] = {"valid_pairs": pairs}
                if overrides:
                    evidence["unit_overrides"] = overrides
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           (run_id, ticket["id"], 1, None, None, run_id.zfill(64), "a" * 64, VERIFIED,
                            2 * pairs if pairs else 1, encode(manifest), encode(evidence), "2026-01-01T00:00:00Z"))
        detail = self.request("GET", f'/api/tickets/{ticket["id"]}')
        self.assertEqual([run["metric_units"] for run in detail["runs"]], [
            {"latency": "us", "score": ""},
            {"latency": "ms", "score": ""},
            {"latency": "ms", "score": ""},
            {"latency": "ms", "score": ""},
            {"latency": "us", "score": None},
        ])
        track = detail["metric_track"]
        self.assertEqual((track["metrics"], track["unit"]), (["latency"], "ms"))
        self.assertEqual(track["points"], [
            {"run_id": ids[0], "ordinal": 1, "value": 1},
            {"run_id": ids[1], "ordinal": 2, "value": 2, "pairs": 3, "break_before": True},
            {"run_id": ids[2], "ordinal": 3, "value": 3, "pairs": 3},
            {"run_id": ids[3], "ordinal": 4, "value": 4, "pairs": 5, "break_before": True},
            {"run_id": ids[4], "ordinal": 5, "value": 9, "break_before": True},
        ])

    def test_metric_track_option_is_validated_at_ticket_creation(self):
        project = self.runtime.save_contract(self.project_dir, {
            "stages": {"verify": ["fixture"]},
            "metrics": [{"name": "score", "direction": "max"}],
        })["project"]
        body = {"project_id": project["id"], "goal": "Validate the score", "options": {
            "track": {"view": "speedup", "metrics": ["score"]},
        }}
        self.assertIn("Speedup requires duration metrics", self.request("POST", "/api/tickets", body,
                                                                      status=400)["error"])
        self.assertEqual(self.request("GET", "/api/tickets")["tickets"], [])

    def test_sse_delivery_and_replay(self):
        epoch = self.session["event_epoch"]
        connection, response = self.open_events(f"?event_epoch={epoch}")
        self.runtime.events.emit("side.updated", {"message": "side private data"})
        self.runtime.events.emit("chat.updated", {"turn_id": 1, "status": "queued", "content": "private data"})
        event = self.event(response)
        self.assertEqual(event["type"], "chat.updated")
        self.assertEqual(event["payload"], {"turn_id": 1, "status": "queued"})
        response.close()
        self.runtime.events.emit("chat.updated", {"turn_id": 2, "status": "completed"})
        connection.close()
        _, response = self.open_events(f"?event_epoch={epoch}", headers={"Last-Event-ID": str(event["id"])})
        replayed = self.event(response)
        self.assertGreater(replayed["id"], event["id"])
        self.assertEqual(replayed["payload"], {"turn_id": 2, "status": "completed"})
        response.close()

    def test_sse_overflow_and_epoch_require_resync(self):
        self.runtime.events = EventHub(capacity=2)
        epoch = self.request("GET", "/api/session")["event_epoch"]
        for seq in range(4):
            self.runtime.events.emit("chat.updated", {"turn_id": seq, "status": "completed"})
        for query in (f"?event_epoch={epoch}&after=0", f"?event_epoch={epoch}&after=99",
                      f"?event_epoch={self.session['event_epoch']}&after=3"):
            with self.subTest(query=query):
                _, response = self.open_events(query)
                event = self.event(response)
                self.assertEqual(event["type"], "resync.required")
                self.assertEqual(event["payload"]["event_epoch"], epoch)
                response.close()

    def test_tray_status_and_exit_keep_active_and_queued_turns(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def held(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(6))
            return {"content": "Completed."}

        self.runtime.providers.complete = held
        activity = "/api/tray/activity"
        self.request("GET", activity, status=403)
        headers = {TOKEN_HEADER: self.token}
        idle = {"chatting": 0, "pending": 0, "tasks": 0}
        self.assertEqual(self.request("GET", activity, headers=headers), idle)
        self.submit("Investigate.", "tray-running")
        self.assertTrue(entered.wait(2))
        self.submit("Summarize.", "tray-queued-1")
        last = self.submit("Review.", "tray-queued-2")["turn_id"]
        self.assertEqual(self.request("GET", activity, headers=headers),
                         {"chatting": 1, "pending": 2, "tasks": 0})
        self.request("POST", "/api/desktop/shutdown", {"mode": "graceful"}, status=409)
        self.assertFalse(self.server.stopping.is_set())
        release.set()
        self.wait_until(lambda: self.request("GET", "/api/chat/messages"), lambda value:
                        value["turn"]["id"] == last and value["turn"]["status"] == "completed")
        self.assertEqual(self.request("GET", activity, headers=headers), idle)
        project = self.runtime.store.save_project({"root": str(self.project_dir), "name": "tray"})
        self.runtime.store.create_ticket(project["id"], "Review", status="running")
        self.assertEqual(self.request("GET", activity, headers=headers), {**idle, "tasks": 1})
        self.request("POST", "/api/desktop/shutdown", {"mode": "graceful"}, status=409)
        self.assertFalse(self.server.stopping.is_set())

    def test_shutdown(self):
        self.request("GET", "/api/desktop/runtime", status=404)
        self.request("POST", "/api/desktop/shutdown", {"mode": "stop_all"}, status=400)
        self.assertFalse(self.server.stopping.is_set())
        self.request("POST", "/api/desktop/shutdown", token=False, status=403)
        self.assertTrue(self.request("POST", "/api/desktop/shutdown")["shutting_down"])
        self.worker.join(2)
        self.assertFalse(self.worker.is_alive())


if __name__ == "__main__":
    unittest.main()
