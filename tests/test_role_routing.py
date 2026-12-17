"""Workspace role selection and replay with fake model gateways."""

import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ascendfirst.coder import Coder
from ascendfirst.runtime import Runtime
from ascendfirst.store import new_id

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def tools(*entries):
    return {"content": "", "tool_calls": [{"id": new_id(), "name": name, "arguments": args}
                                          for name, args in entries]}


class OfflineRoleRoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime = Runtime(self.root / "state", work_concurrency=1)
        self.addCleanup(self.runtime.close)
        for model_id in ("main", "replacement"):
            self.runtime.providers.save({"id": model_id, "model": model_id, "protocol": "anthropic",
                                         "base_url": "http://fixture.invalid/v1", "streaming": False})

    def wait_turn(self, turn_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            turn = self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn_id,))
            if turn["status"] not in {"pending", "running"}:
                self.assertEqual(turn["status"], "completed", self.runtime.store.messages("router"))
                return
            time.sleep(0.01)
        self.fail("The main chat turn did not complete")

    def test_default_model_change_keeps_the_active_signed_tool_group_on_its_model(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        (self.root / "note.txt").write_text("Read this fixture", encoding="utf-8")
        requests = []

        def respond(profile, _key, request, _budget, _discovery):
            requests.append((profile["id"], request.decode()))
            if len(requests) == 1:
                self.runtime.providers.set_default("replacement")
                return {"stop_reason": "tool_use", "content": [
                    {"type": "thinking", "thinking": "Read the note", "signature": "fixture-signature"},
                    {"type": "tool_use", "id": "read-note", "name": "read_file", "input": {"path": "note.txt"}},
                ]}
            return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Done."}]}

        with patch("ascendfirst.providers._request", side_effect=respond):
            for _ in range(2):
                coder = Coder(self.runtime, caller_role="side_chat", project_id=project["id"], origin="side:fixture")
                self.assertTrue({"run_command", "write_file", "edit_file"}.isdisjoint(
                    tool.schema["name"] for tool in coder.schemas()))
                result = coder.run("Read the note.", self.runtime.role_model("coder"))
                self.assertEqual(result["status"], "completed")
        self.assertEqual([model for model, _ in requests], ["main", "main", "replacement"])
        self.assertIn("fixture-signature", requests[1][1])
        self.assertIn("Read this fixture", requests[1][1])
        self.assertEqual(self.runtime.role_model("planner"), "replacement")

    def test_approval_continues_main_chat_after_replacing_an_unused_coder(self):
        runtime = self.runtime
        runtime.providers.save({"id": "former-coder", "model": "former-coder", "base_url": "http://fixture.invalid/v1"})
        runtime.set_model_selection("coder", "former-coder")
        external = self.root / "external"
        external.mkdir()
        (external / "note.txt").write_text("Approval readback", encoding="utf-8")
        observed = []

        def respond(messages, *, model_id, **_):
            observed.append((model_id, messages[-1]))
            if len(observed) == 1:
                return tools(("read_file", {"root": str(external), "path": "note.txt",
                                            "approval_reason": "Read the requested note"}))
            if len(observed) == 3:
                return tools(("read_approval", {"approval_id": pending["id"], "field": "content"}))
            return {"content": "Done."}

        runtime.providers.complete = respond
        turn_id = runtime.submit_chat("Read the note.", project_id=None)["turn_id"]
        self.wait_turn(turn_id)
        pending, = runtime.actions.list("pending")
        runtime.set_model_selection("coder", "replacement")
        runtime.providers.delete("former-coder")
        approved = runtime.confirm_approval(pending["id"], expected_digest=pending["digest"], continue_turn=True)
        self.assertEqual(approved["approval"]["status"], "succeeded")
        self.assertEqual(approved["continued_turn_id"], turn_id)
        self.wait_turn(turn_id)
        self.assertEqual([model for model, _ in observed], ["main"] * 4)
        self.assertEqual(json.loads(observed[-1][1]["content"])["text"], "Approval readback")

    def test_delegated_unregistered_directory_uses_current_read_grant(self):
        runtime = self.runtime
        external = self.root / "authorized-directory"
        external.mkdir()
        note = external / "note.txt"
        note.write_text("Delegated readback", encoding="utf-8")
        runtime.actions.set_policy("project_turbo", roots=[str(external)], expected_version=0)
        observed = []

        def respond(messages, *, purpose, **options):
            if purpose == "main_chat":
                if messages[-1]["role"] == "user":
                    return tools(("delegate", {"outcome": "temporary_reply", "root": str(external),
                                               "brief": "Read note.txt"}))
                return {"content": "Done."}
            names = {tool["name"] for tool in options["tools"]}
            self.assertTrue({"read_file", "run_command"} <= names)
            if messages[-1]["role"] == "user":
                return tools(("read_file", {"path": "note.txt"}))
            if not observed:
                observed.append(json.loads(messages[-1]["content"]))
                return tools(("run_command", {"command": "echo fixture"}),
                             ("write_file", {"path": "note.txt", "content": "No write grant"}))
            if len(observed) == 1:
                observed.extend(json.loads(message["content"]) for message in messages[-2:])
                runtime.actions.set_policy("project_turbo", expected_version=1)
                return tools(("read_file", {"path": "note.txt"}))
            observed.append(json.loads(messages[-1]["content"]))
            return {"content": "Done."}

        runtime.providers.complete = respond
        with patch("ascendfirst.runtime.run_command") as execute:
            turn_id = runtime.submit_chat("Check the unregistered directory.", project_id=None)["turn_id"]
            self.wait_turn(turn_id)
            execute.assert_not_called()
        first, command, write, denied = observed
        self.assertEqual(first["content"], "Delegated readback")
        self.assertEqual((command["code"], command["requestable"]), ("outside_grant", True))
        self.assertEqual(write["code"], "permission_denied")
        self.assertEqual((denied["code"], denied["execution_state"], denied["requestable"]),
                         ("permission_denied", "not_run", False))
        self.assertEqual(runtime.actions.list(), [])
        self.assertEqual(runtime.store.projects(), [])
        self.assertEqual(note.read_text(encoding="utf-8"), "Delegated readback")


class RoleRoutingTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        for profile in ("fallback", "dialog", "plan", "implement", "replacement"):
            self.runtime.providers.save({"id": profile, "model": f"fixture-{profile}", "base_url": self.server.url,
                                         "reasoning_efforts": ["low", "high", "max"], "reasoning_effort": "low",
                                         "context_window": 32768})
        self.runtime.providers.set_default("fallback")

    def select(self, role, model_id, effort=None):
        body = {"role": role, "model_id": model_id}
        if effort is not None:
            body["reasoning_effort"] = effort
        return self.request("POST", "/api/models/selection", body)["model_selection"]

    def configure_roles(self):
        self.select("main", "dialog", "high")
        self.select("planner", "plan", "low")
        return self.select("coder", "implement", "max")

    def chat(self, message, *, project_id=None):
        path = "/api/chat/messages"
        turn = self.request("POST", path, {"message": message, "project_id": project_id,
                                          "client_turn_id": new_id()}, status=202)["turn_id"]
        self.wait_chat(turn)

    def wait_chat(self, turn):
        row = self.wait_until(lambda: self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn,)),
                              lambda saved: saved["status"] not in {"pending", "running"})
        self.assertEqual(row["status"], "completed")

    def capture(self, respond):
        observed = []

        def complete(messages, *, purpose, model_id, **options):
            profile, _ = self.runtime.providers._select(model_id)
            observed.append((purpose, profile["id"], profile["reasoning_effort"]))
            return respond(messages, purpose, options["conversation"])

        self.runtime.providers.complete = complete
        return observed

    def test_workspace_persists_explicit_choices_and_clears_only_one_role(self):
        self.assertEqual(self.request("GET", "/api/models").get("model_selection"), {})
        self.assertEqual(self.request("GET", "/api/session").get("model_selection"), {})
        expected = {"model_id": "dialog", "role_models": {"planner": "plan", "coder": "implement"},
                    "model_efforts": {"main": "high", "planner": "low", "coder": "max"}}
        self.assertEqual(self.configure_roles(), expected)
        self.assertEqual(self.runtime.model_selection(), expected)
        for path in ("/api/models", "/api/session"):
            self.assertEqual(self.request("GET", path)["model_selection"], expected)
        self.assertEqual(self.select("planner", None), {"model_id": "dialog", "role_models": {"coder": "implement"},
                                                         "model_efforts": {"main": "high", "coder": "max"}})
        self.assertEqual(self.runtime.set_model_selection("planner", "plan", "low"), expected)
        self.runtime.close()
        with closing(Runtime(self.root / "state")) as reopened:
            self.assertEqual(reopened.model_selection(), expected)
            with closing(Runtime(self.root / "separate-state")) as separate:
                self.assertEqual(separate.model_selection(), {})
                self.assertEqual(separate.providers.list(), [])
                # The same profile ID can describe unrelated services in two workbenches.
                separate.providers.save({"id": "dialog", "model": "other-dialog", "base_url": self.server.url,
                                         "reasoning_efforts": ["low", "high"], "reasoning_effort": "high"})
                separate.set_model_selection("main", "dialog", "low")
                separate.set_model_selection("planner", "dialog", "high")
                for workspace, model, effort in ((reopened, "fixture-dialog", "high"),
                                                 (separate, "other-dialog", "low")):
                    profile, _ = workspace.providers._select(workspace.role_model("main"))
                    self.assertEqual((profile["model"], profile["reasoning_effort"]), (model, effort))
                self.assertEqual(reopened.model_selection(), expected)
                reopened.set_model_selection("planner", None)
                self.assertEqual(separate.model_selection()["role_models"], {"planner": "dialog"})

    def test_unset_roles_ignore_older_ticket_models_and_invalid_updates_leave_other_windows_alone(self):
        older = {"role_models": {"planner": "plan", "coder": "implement"}, "model_id": "dialog",
                 "model_efforts": {"planner": "max", "main": "high"}}
        for role in ("main", "planner", "coder"):
            resolved = self.runtime.role_model(role, older)
            profile, _ = self.runtime.providers._select(resolved)
            self.assertEqual((profile["id"], profile["reasoning_effort"]), ("fallback", "low"))
        previous = self.runtime.events.cursor()
        saved = self.select("planner", "implement", "max")
        for request in ({"role": "side", "model_id": "plan"}, {"role": "coder", "model_id": "missing"},
                        {"role": "main", "model_id": None, "reasoning_effort": "high"},
                        {"role": "main", "model_id": "plan", "reasoning_effort": "invalid"},
                        {"role": "planner"}):
            self.request("POST", "/api/models/selection", request, status=400)
        self.assertEqual(self.runtime.model_selection(), saved)
        events = [event for event in self.runtime.events.read(previous) if event["type"] == "settings.updated"]
        self.assertEqual([event["payload"] for event in events], [{"section": "models", "version": 1}])

    def test_chat_retry_keeps_its_turn_when_workspace_selection_changes(self):
        self.select("main", "dialog", "high")
        self.select("planner", "plan", "max")
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def respond(messages, purpose, conversation):
            if messages[-1]["content"] == "Retry the same message":
                started.set()
                self.assertTrue(release.wait(8), "The original model request never resumed")
            return {"content": "Done."}

        observed = self.capture(respond)
        request_id = new_id()
        submitted = self.submit("Retry the same message", request_id)["turn_id"]
        self.assertTrue(started.wait(5), "The first model request did not start")
        queued = self.submit("Not sent to the provider yet", new_id())["turn_id"]
        self.select("main", "implement", "max")
        self.select("planner", "fallback", "low")
        self.runtime.providers.save({"id": "plan", "reasoning_efforts": ["low"], "reasoning_effort": "low"})
        self.assertEqual(self.submit("Retry the same message", request_id)["turn_id"], submitted)
        release.set()
        self.wait_chat(submitted)
        self.wait_chat(queued)
        self.chat("Send a new message")
        self.assertEqual(observed, [("main_chat", "dialog", "high"), ("main_chat", "implement", "max"),
                                    ("main_chat", "implement", "max")])

    def test_intake_uses_coder_and_an_untrusted_delegation_cannot_replace_a_role(self):
        self.configure_roles()
        project = self.runtime.store.save_project({"root": str(self.project_dir)})
        errors = []

        def respond(messages, purpose, conversation):
            if purpose == "main_chat" and messages[-1]["role"] == "user":
                return tools(("delegate", {"outcome": "verified_delivery", "options": {"model_id": "plan"}}))
            if purpose == "main_chat" and not errors:
                errors.append(json.loads(messages[-1]["content"]).get("code"))
                return tools(("delegate", {"outcome": "verified_delivery"}))
            return {"content": "Inspection complete."}

        observed = self.capture(respond)
        self.chat("Inspect the new project", project_id=project["id"])
        self.assertEqual(errors, ["model_selection"])
        self.assertIn(("project_intake", "implement", "max"), observed)
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_short_delegations_and_open_side_use_their_own_roles(self):
        self.select("main", "dialog", "high")

        def respond(messages, purpose, conversation):
            last = messages[-1]
            if purpose == "main_chat" and last["role"] == "user":
                return tools(("delegate", {"outcome": "temporary_reply", "brief": "Check the workspace"}))
            if purpose == "side_chat" and last["content"] == "Ask an assistant":
                return tools(("delegate_coder", {"goal": "Read the workspace"}))
            return {"content": "Done."}

        observed = self.capture(respond)
        self.chat("Delegate first")
        self.assertEqual(observed, [("main_chat", "dialog", "high"), ("coder", "fallback", "low"),
                                    ("main_chat", "dialog", "high")])
        self.configure_roles()
        observed.clear()
        self.chat("Delegate again")
        owner = {"owner_client": "role-routing"}
        side = self.request("POST", "/api/side-chats", owner, status=201)["id"]
        path = f"/api/side-chats/{side}/messages"
        self.assertEqual(self.request("POST", path, {**owner, "message": "Ask an assistant"})["status"], "completed")
        self.select("main", "fallback", "max")
        self.assertEqual(self.request("POST", path, {**owner, "message": "Use the updated role"})["status"], "completed")
        self.assertEqual(observed, [("main_chat", "dialog", "high"), ("coder", "implement", "max"),
                                    ("main_chat", "dialog", "high"), ("side_chat", "dialog", "high"),
                                    ("coder", "implement", "max"), ("side_chat", "dialog", "high"),
                                    ("side_chat", "fallback", "max")])

    def test_existing_ticket_uses_current_roles_for_child_callback_and_consultation(self):
        expected = self.configure_roles()
        (self.project_dir / "kernel.txt").write_text("fixture", encoding="utf-8")
        project = self.runtime.save_contract(self.project_dir, {
            "python_check": "def check(source_dir, work_dir): return (source_dir / 'kernel.txt').is_file()",
        })["project"]["id"]
        planning, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        ticket_id = None
        planner_sessions = []

        def respond(messages, purpose, conversation):
            if purpose == "main_chat":
                if messages[-1]["role"] == "user":
                    return tools(("workspace", {"operation": "consult", "params": {
                        "ticket_id": ticket_id, "question": "What did the ticket find?"}}))
                return {"content": "Consulted the ticket."}
            if purpose == "ticket_coder":
                return tools(("finish", {"summary": "Checked the assigned implementation"}))
            if conversation.startswith("plan:"):
                return {"content": "The ticket's checks are complete."}
            planner_sessions.append(conversation)
            opening = next(row["content"] for row in reversed(messages) if row["role"] == "user")
            facts = json.loads(opening.removeprefix("Recorded inputs for this cycle:\n"))
            if facts.get("returned_work"):
                return tools(("finish", {"summary": "Review complete", "close_ticket": True}))
            planning.set()
            self.assertTrue(release.wait(8), "Workspace roles were not updated while the ticket was running")
            return tools(("assign_work", {"role": "coder", "brief": "Check the implementation", "reply_to": "issuer"}),
                         ("finish", {"summary": "Delegated the check"}))

        observed = self.capture(respond)
        created = self.request("POST", "/api/tickets", {"project_id": project, "goal": "Check the project",
                               "options": {"distill": False, "continue_research": True,
                                           "budget_grant": {"max_model_calls": 12, "max_evals": 5}}})
        ticket_id = created["id"]
        history = self.runtime.store.ticket(ticket_id)["spec"]
        self.assertEqual({key: history.get(key) for key in expected}, expected)
        self.assertTrue(planning.wait(8), "The direct ticket did not start its planner")
        self.select("planner", "implement", "high")
        self.select("coder", "plan", "max")
        release.set()
        ticket = self.wait_until(lambda: self.runtime.store.ticket(ticket_id),
                                 lambda row: row["status"] not in {"queued", "running"}, timeout=12)
        self.assertEqual(ticket["status"], "completed", ticket["summary"])
        self.assertEqual({key: ticket["spec"].get(key) for key in expected}, expected)
        first, resumed = planner_sessions
        self.assertEqual(first, resumed)
        self.chat("Consult the completed ticket", project_id=project)
        self.request("POST", "/api/models/default", {"id": "replacement"})
        self.select("planner", None)
        self.chat("Consult after resetting the planner", project_id=project)
        self.assertEqual(observed, [("ticket_planner", "plan", "low"), ("ticket_coder", "plan", "max"),
                                    ("ticket_planner", "implement", "high"), ("main_chat", "dialog", "high"),
                                    ("ticket_planner", "implement", "high"), ("main_chat", "dialog", "high"),
                                    ("main_chat", "dialog", "high"), ("ticket_planner", "replacement", "low"),
                                    ("main_chat", "dialog", "high")])
