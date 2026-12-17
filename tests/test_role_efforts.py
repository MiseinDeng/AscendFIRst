"""Main, temporary and background conversations use independently selected reasoning effort."""

import json
import threading

from ascendfirst.providers import ModelSelection
from ascendfirst.tickets import ticket_role_model

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def calls(*entries):
    return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": arguments}
                                           for name, arguments in entries]}


class RoleEffortTests(WorkspaceCase):
    message_path = "/api/chat/messages"

    def setUp(self):
        super().setUp()
        self.runtime.providers.save({"id": "shared", "model": "fixture", "base_url": self.server.url,
                                     "reasoning_efforts": ["low", "high", "max"], "reasoning_effort": "low",
                                     "context_window": 32768})
        self.runtime.providers.save({"id": "other", "model": "other-fixture", "base_url": self.server.url,
                                     "reasoning_efforts": ["low", "max"], "reasoning_effort": "max"})

    def turn(self, turn_id):
        return self.runtime.store.one("SELECT status,context FROM turns WHERE id=?", (turn_id,))

    def settled(self, turn_id):
        return self.wait_until(lambda: self.turn(turn_id), lambda row: row["status"] not in {"pending", "running"})

    def test_http_selection_is_validated_pinned_and_part_of_the_queue_retry_identity(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        invocations = []

        def complete(messages, *, model_id, limits, **_options):
            invocations.append((messages[-1]["content"], model_id, limits.window))
            if messages[-1]["content"] == "hold":
                entered.set()
                self.assertTrue(release.wait(5))
            return {"content": "Ready."}

        self.runtime.providers.complete = complete
        self.submit("hold", "hold")
        self.assertTrue(entered.wait(5))
        body = {"message": "Use requested effort", "client_turn_id": "queued-effort", "model_id": "shared",
                "role_models": {"planner": "shared", "coder": "other"}}
        for invalid in ([], {"extra": "high"}, {"main": True}, {"main": "unsupported"},
                        {"coder": "high"}, {"planner": "max", "coder": None}):
            with self.subTest(invalid=invalid):
                self.request("POST", self.message_path, {**body, "model_efforts": invalid}, status=400)
        self.request("POST", self.message_path, {**body, "model_id": None, "model_efforts": {"main": "max"}}, status=400)
        self.request("POST", self.message_path, {**body, "role_models": {}, "model_efforts": {"planner": "max"}}, status=400)
        chosen = {"main": "high", "planner": "low", "coder": "max"}
        sent = self.request("POST", self.message_path, {**body, "model_efforts": chosen}, status=202)["turn_id"]
        retry = self.request("POST", self.message_path, {**body, "model_efforts": dict(reversed(chosen.items()))}, status=202)
        self.assertEqual(retry["turn_id"], sent)
        self.request("POST", self.message_path, {**body, "model_efforts": {**chosen, "main": "max"}}, status=409)
        self.assertEqual(json.loads(self.turn(sent)["context"])["model_efforts"], chosen)
        release.set()
        self.assertEqual(self.settled(sent)["status"], "completed")
        self.assertEqual(invocations[-1], (body["message"], ModelSelection("shared", "high"), 32768))

    def test_a_changed_role_profile_rejects_a_queued_turn_before_model_dispatch(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        invocations = []

        def complete(messages, **_options):
            invocations.append(messages[-1]["content"])
            entered.set()
            self.assertTrue(release.wait(5))
            return {"content": "Done."}

        self.runtime.providers.complete = complete
        self.submit("hold", "hold")
        self.assertTrue(entered.wait(5))
        queued = self.request("POST", self.message_path, {"message": "New work", "client_turn_id": "stale",
            "role_models": {"planner": "other"}, "model_efforts": {"planner": "max"}}, status=202)["turn_id"]
        self.runtime.providers.save({"id": "other", "reasoning_efforts": ["low"], "reasoning_effort": "low"})
        release.set()
        self.assertEqual(self.settled(queued)["status"], "failed")
        self.assertEqual(invocations, ["hold"])

    def test_handoff_binds_model_effort_and_keeps_independent_ticket_roles(self):
        rt = self.runtime
        rt.actions.set_policy("confirm", expected_version=0)
        project = rt.save_contract(self.project_dir, {"python_check": "def check(source_dir, work_dir): return True"})["project"]
        invocations = []

        def complete(messages, *, purpose, model_id, **_options):
            invocations.append((purpose, model_id))
            if len(invocations) == 1:
                return calls(("delegate", {"outcome": "ongoing_research", "approval_reason": "Approve the work",
                                           "options": {"distill": False}}))
            if purpose == "ticket_coder":
                return calls(("finish", {"summary": "Inspection complete"}))
            if purpose == "ticket_planner":
                opening = next(row["content"] for row in reversed(messages) if row["role"] == "user")
                facts = json.loads(opening.removeprefix("Recorded inputs for this cycle:\n"))
                if "returns" in facts:
                    return calls(("finish", {"summary": "Review complete", "close_ticket": True}))
                return calls(("assign_work", {"role": "coder", "brief": "Review the implementation"}),
                             ("finish", {"summary": "Assigned inspection"}))
            return {"content": "The work is ready."}

        rt.providers.complete = complete
        efforts = {"main": "high", "planner": "low", "coder": "max"}
        body = {"message": "Inspect and verify the project.", "client_turn_id": "handoff", "project_id": project["id"],
                "model_id": "shared", "role_models": {"planner": "shared", "coder": "shared"}, "model_efforts": efforts}
        sent = self.request("POST", self.message_path, body, status=202)
        pending, = self.wait_until(lambda: rt.actions.list("pending"), bool)
        self.assertEqual(pending["bindings"]["model_efforts"], efforts)
        self.assertEqual(set(pending["bindings"]["model_effort_revisions"]), set(efforts))
        forged = {**pending["params"], "options": {**pending["params"]["options"], "model_efforts": {"main": "max"}}}
        with self.assertRaises(PermissionError):
            rt.actions.propose("create_ticket", forged, scope={"turn_id": sent["turn_id"]})
        self.request("POST", f'/api/approvals/{pending["id"]}/approve', {"expected_digest": pending["digest"]})
        ticket, = rt.store.tickets()
        self.assertEqual(ticket["spec"]["model_id"], "shared")
        self.assertEqual(ticket["spec"]["role_models"], body["role_models"])
        self.assertEqual(ticket["spec"]["model_efforts"], efforts)
        self.wait_until(lambda: rt.store.ticket(ticket["id"]), lambda item: item["status"] == "completed", timeout=10)
        self.assertEqual(invocations[0], ("main_chat", ModelSelection("shared", "high")))
        self.assertEqual([item for item in invocations if item[0].startswith("ticket_")], [
            ("ticket_planner", ModelSelection("shared", "low")), ("ticket_coder", ModelSelection("shared", "max")),
            ("ticket_planner", ModelSelection("shared", "low")),
        ])

    def test_missing_roles_use_the_workspace_default_without_inheriting_the_main_effort(self):
        options = {"model_id": "shared", "model_efforts": {"main": "high"}, "role_models": {"coder": "other"}}
        planner = ticket_role_model(options, "planner")
        coder = ticket_role_model(options, "coder")
        self.assertIsNone(planner)
        self.assertEqual(self.runtime.providers._select(planner)[0]["reasoning_effort"], "low")
        self.assertEqual(ticket_role_model(options, "main"), ModelSelection("shared", "high"))
        self.assertEqual(coder, "other")
        self.assertEqual(self.runtime.providers._select(coder)[0]["reasoning_effort"], "max")

    def test_model_profile_change_expires_an_approval_with_a_pinned_effort(self):
        rt = self.runtime
        rt.actions.set_policy("confirm", expected_version=0)
        project = rt.save_contract(self.project_dir, {"python_check": "def check(source_dir, work_dir): return True"})["project"]

        def complete(messages, **_options):
            if messages[-1]["role"] == "user":
                return calls(("delegate", {"outcome": "verified_delivery", "approval_reason": "Approve the work"}))
            return {"content": "Awaiting approval."}

        rt.providers.complete = complete
        self.request("POST", self.message_path, {"message": "Inspect the project", "client_turn_id": "expire-effort",
            "project_id": project["id"], "model_id": "shared", "model_efforts": {"main": "high"}}, status=202)
        pending, = self.wait_until(lambda: rt.actions.list("pending"), bool)
        rt.providers.save({"id": "shared", "model": "replacement"})
        self.request("POST", f'/api/approvals/{pending["id"]}/approve', {"expected_digest": pending["digest"]}, status=409)
        self.assertEqual(rt.actions.get(pending["id"])["status"], "expired")
        self.assertEqual(rt.store.tickets(), [])

    def test_temporary_conversation_tracks_main_and_rejects_a_different_or_expired_selection(self):
        invocations = []

        def complete(_messages, *, purpose, model_id, **_options):
            invocations.append((purpose, model_id))
            return {"content": "Temporary reply."}

        self.runtime.providers.complete = complete
        owner = {"owner_client": "temporary-fixture"}
        self.request("POST", "/api/side-chats", {**owner, "reasoning_effort": "max"}, status=400)
        self.request("POST", "/api/side-chats", {**owner, "model_id": "other", "reasoning_effort": "high"}, status=400)
        self.runtime.set_model_selection("main", "shared", "max")
        self.request("POST", "/api/side-chats", {**owner, "model_id": "other"}, status=409)
        side = self.request("POST", "/api/side-chats", {**owner, "model_id": "shared", "reasoning_effort": "max"}, status=201)
        path = f'/api/side-chats/{side["id"]}/messages'
        self.request("POST", path, {**owner, "message": "Check privately"})
        self.assertEqual(invocations, [("side_chat", ModelSelection("shared", "max"))])
        self.runtime.providers.save({"id": "shared", "reasoning_efforts": ["low", "high"]})
        self.request("POST", path, {**owner, "message": "Stale selection"}, status=409)
        self.assertEqual(len(invocations), 1)
