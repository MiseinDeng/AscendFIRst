"""HTTP contract tests for connecting Codex CLI and selecting work roles."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from ascendfirst.codex_cli import CODEX_ID, EFFORT, MODEL
from ascendfirst.providers import ProviderError
from ascendfirst.runtime import Runtime
from ascendfirst.server import CLIENT_HEADER, TOKEN_HEADER, WorkspaceServer
from ascendfirst.store import new_id

if __package__:
    from .test_codex_cli import FakeCodex
    from .test_server import WorkspaceCase
else:
    from test_codex_cli import FakeCodex
    from test_server import WorkspaceCase


class CodexSettingsTests(WorkspaceCase):
    def setUp(self):
        fake = type("SettingsCodex", (FakeCodex,), {
            "requests": [], "processes": [], "login_completed": Event(), "model_started": Event(),
        })
        self.fake = fake
        mock_process = patch("ascendfirst.codex_cli.CodexProcess", fake)
        mock_process.start()
        self.addCleanup(mock_process.stop)
        super().setUp()
        self.profile = self.root / "existing-codex"
        self.profile.mkdir()
        self.fixture_auth = self.profile / "auth.json"
        self.fixture_auth.write_bytes(b"fake original profile contents")
        profile_env = patch.dict(os.environ, {"CODEX_HOME": str(self.profile)})
        profile_env.start()
        self.addCleanup(profile_env.stop)

    def status(self, *, token=None, status=200):
        return self.request("GET", "/api/codex", headers={TOKEN_HEADER: self.token if token is None else token},
                            status=status)

    def wait_status(self, expected):
        return self.wait_until(self.status, lambda result: result["status"] == expected)

    def connect(self, body=None):
        result = self.request("POST", "/api/codex/connect", body)
        self.assertEqual(result["status"], "checking")
        return result

    def select(self, role, model, *, status=200, effort=None):
        body = {"role": role, "model_id": model}
        if effort is not None:
            body["reasoning_effort"] = effort
        return self.request("POST", "/api/models/selection", body, status=status)

    @contextmanager
    def another_workspace(self, state_dir):
        runtime = Runtime(state_dir)
        server = WorkspaceServer(runtime, port=0, web_dir=self.web)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        server_before, token_before = self.server, self.token
        worker.start()
        try:
            self.server = server
            session = self.request("GET", "/api/session")
            self.token = session["csrf_token"]
            yield session
        finally:
            self.server, self.token = server_before, token_before
            server.shutdown()
            worker.join(2)
            server.server_close()
            runtime.close()

    def test_codex_routes_require_token_and_reject_credentials_or_executable_override(self):
        self.request("GET", "/api/codex", status=403)
        self.status(token="invalid-workspace-token", status=403)
        self.request("GET", "/api/codex", status=403, headers={"Origin": "https://other.invalid", TOKEN_HEADER: self.token})
        for operation in ("connect", "login", "cancel", "disconnect"):
            path = f"/api/codex/{operation}"
            self.request("POST", path, {}, token=False, status=403)
            self.request("POST", path, {"api_key": "fake-private-key"}, status=400)
        for body in ({"mode": "shared"}, {"mode": "shared", "confirm_reuse": "true"},
                     {"executable": str(self.root / "untrusted-codex")}, {"mode": "unsupported"}):
            with self.subTest(body=body):
                self.request("POST", "/api/codex/connect", body, status=400)
        self.assertEqual(self.status()["status"], "disconnected")
        self.assertEqual(self.fake.processes, [])

    def test_isolated_login_emits_settings_update_and_exposes_url_only_once(self):
        self.assertEqual(self.connect()["mode"], "isolated")
        self.assertEqual(self.wait_status("login_required")["enabled"], False)
        _, events = self.open_events()
        result, headers = self.request("POST", "/api/codex/login", {}, with_headers=True)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["login_url"], self.fake.auth_url)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertNotIn("login_url", self.status())
        self.assertNotIn("login_url", self.request("POST", "/api/codex/login", {}))
        self.fake.signed_in = True
        self.fake.login_completed.set()
        ready = self.wait_status("ready")
        self.assertEqual(ready, {"status": "ready", "enabled": True, "mode": "isolated",
                                 "model": MODEL, "effort": EFFORT})
        self.assertEqual(self.event(events)["type"], "settings.updated")
        self.assertNotIn("fake-private", json.dumps(self.request("GET", "/api/session")))
        self.assertEqual({process.home for process in self.fake.processes}, {self.runtime.codex.home})
        self.assertEqual(self.fixture_auth.read_bytes(), b"fake original profile contents")

    def test_shared_reuse_uses_its_profile_and_is_scoped_to_workspace_directory(self):
        self.connect({"mode": "shared", "confirm_reuse": True})
        self.assertEqual(self.wait_status("login_required")["mode"], "shared")
        self.assertNotIn("login_url", self.request("POST", "/api/codex/login", {}))
        self.assertEqual(self.fake.requests, [("account/read", {"refreshToken": False})])
        self.fake.signed_in = True
        self.connect({"mode": "shared", "confirm_reuse": True})
        self.assertEqual(self.wait_status("ready")["mode"], "shared")
        first_token = self.token
        with self.another_workspace(self.root / "other-state") as other:
            self.assertNotEqual(other["workspace_id"], self.session["workspace_id"])
            self.assertNotEqual(other["state_dir"], self.session["state_dir"])
            self.status(token=first_token, status=403)
            self.assertEqual(self.status()["status"], "disconnected")
            self.assertEqual(other["models"], [])
        self.runtime.close()
        with self.another_workspace(self.runtime.state_dir) as reopened:
            self.assertEqual(reopened["workspace_id"], self.session["workspace_id"])
            self.assertNotEqual(self.token, first_token)
            self.status(token=first_token, status=403)
            self.assertEqual(self.wait_status("ready")["mode"], "shared")
            self.request("POST", "/api/codex/disconnect", {})
        expected_home = self.profile.resolve()
        self.assertEqual({Path(process.home).resolve() for process in self.fake.processes}, {expected_home})
        self.assertEqual({process.mode for process in self.fake.processes}, {"shared"})
        self.assertEqual(self.fixture_auth.read_bytes(), b"fake original profile contents")
        self.assertNotIn("account/logout", [method for method, _ in self.fake.requests])

    def test_pending_connection_reserves_codex_id_in_both_provider_routes(self):
        self.fake.signed_in = True
        release = Event()
        original_call = self.fake.call

        def gate(process, method, params, timeout=15):
            if method == "model/list":
                self.fake.model_started.set()
                if not release.wait(3):
                    raise AssertionError("Timed out waiting for the competing model saves")
            return original_call(process, method, params, timeout)

        with patch.object(self.fake, "call", gate):
            try:
                self.connect()
                self.assertTrue(self.fake.model_started.wait(1))
                self.request("POST", "/api/models", {
                    "id": CODEX_ID, "model": "ordinary-fixture", "base_url": self.server.url,
                }, status=400)
                self.request("POST", "/api/model-providers", {
                    "name": "Fixture account", "base_url": self.server.url, "protocol": "openai_compatible",
                    "models": [{"id": CODEX_ID, "model": "ordinary-fixture"}],
                }, status=400)
            finally:
                release.set()
            self.wait_status("ready")
        models = self.request("GET", "/api/session")["models"]
        self.assertEqual([(row["id"], row["model"]) for row in models], [(CODEX_ID, MODEL)])

    def test_legacy_model_with_reserved_id_can_still_be_edited(self):
        fixture = {"id": CODEX_ID, "model": "previous-provider-model", "base_url": self.server.url}
        self.runtime.providers.save(fixture)
        self.request("POST", "/api/codex/connect", {}, status=409)
        self.request("POST", "/api/models", {**fixture, "name": "Edited fixture"})
        model, = self.request("GET", "/api/models")["models"]
        self.assertEqual(model["name"], "Edited fixture")
        self.assertEqual(model["model"], fixture["model"])
        self.assertEqual(self.fake.processes, [])

    def test_legacy_model_request_never_falls_back_to_a_provider(self):
        self.fake.signed_in = True
        self.connect()
        self.wait_status("ready")
        with patch.object(self.runtime.providers, "complete") as complete:
            with self.assertRaises(ProviderError) as error:
                self.runtime.complete([], model_id=CODEX_ID, purpose="ticket_planner")
            self.assertEqual(error.exception.code, "codex_executor_required")
            complete.assert_not_called()

    def test_only_work_roles_accept_codex_and_disconnect_clears_their_choices(self):
        for model in ("chat-fixture", "coder-fixture"):
            self.request("POST", "/api/models", {"id": model, "model": model, "base_url": self.server.url})
        self.request("POST", "/api/models/default", {"id": "chat-fixture"})
        self.select("main", "chat-fixture")
        self.select("coder", "coder-fixture")
        self.select("planner", CODEX_ID, status=400)
        self.fake.signed_in = True
        self.connect()
        self.wait_status("ready")
        codex, = [row for row in self.request("GET", "/api/models")["models"] if row["id"] == CODEX_ID]
        self.assertEqual(codex["model"], MODEL)
        self.assertEqual(set(codex["roles"]), {"planner", "coder"})
        self.assertFalse(codex["default"])
        self.select("main", CODEX_ID, status=400)
        self.select("planner", CODEX_ID, status=400, effort="low")
        self.select("planner", CODEX_ID)
        self.select("coder", CODEX_ID)
        self.select("coder", "coder-fixture")
        choices = {"model_id": "chat-fixture", "role_models": {"planner": CODEX_ID, "coder": "coder-fixture"}}
        self.assertEqual(self.request("GET", "/api/session")["model_selection"], choices)
        self.request("POST", "/api/chat/messages", {"message": "Wrong role", "client_turn_id": new_id(),
                                                   "model_id": CODEX_ID}, status=400)
        self.request("POST", "/api/side-chats", {"model_id": CODEX_ID}, status=409,
                     headers={CLIENT_HEADER: "fixture-client"})
        with patch.object(self.runtime.providers, "complete", return_value={"content": "Fixture response."}) as model:
            turn = self.submit("Use the normal main chat model.", new_id())["turn_id"]
            saved = self.wait_until(lambda: self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn,)),
                                    lambda row: row["status"] not in {"pending", "running"})
            self.assertEqual(saved["status"], "completed")
            model.assert_called_once()
            self.assertEqual(model.call_args.kwargs["model_id"], "chat-fixture")
        disconnected = self.request("POST", "/api/codex/disconnect", {})
        self.assertEqual(disconnected["status"], "disconnected")
        self.assertFalse(disconnected["enabled"])
        catalog = self.request("GET", "/api/models")
        self.assertEqual({row["id"] for row in catalog["models"]}, {"chat-fixture", "coder-fixture"})
        remaining = {"model_id": "chat-fixture", "role_models": {"coder": "coder-fixture"}}
        self.assertEqual(catalog["model_selection"], remaining)
        self.connect()
        self.wait_status("ready")
        self.assertEqual(self.request("GET", "/api/models")["model_selection"], remaining)
