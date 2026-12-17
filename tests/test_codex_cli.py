import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from ascendfirst import codex_cli


STDIO_SERVER = r'''
import json
import subprocess
import sys
import time

def send(message):
    print(json.dumps(message), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    request_id = request.get("id")
    if method == "initialize":
        assert request["params"]["capabilities"]["experimentalApi"] is True
        send({"id": request_id, "result": {}})
    elif method == "initialized":
        send({"method": "fake/initialized"})
    elif method == "thread/start":
        assert request["params"]["dynamicTools"]
        send({"method": "fake/notification", "params": {"example": 1}})
        send({"id": request_id, "method": "item/tool/call", "params": {"tool": "example"}})
        send({"id": request_id, "result": {"thread": "fake"}})
    elif method is None and request.get("result") == {"success": True}:
        send({"method": "fake/replied", "params": {"id": request_id}})
    elif method == "fake/error":
        print("fake-private-stderr", file=sys.stderr)
        send({"id": request_id, "error": {"message": "fake-private-token"}})
    elif method == "fake/late":
        time.sleep(0.12)
        send({"id": request_id, "result": {"stale": True}})
    elif method == "fake/child":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        send({"id": request_id, "result": {"pid": child.pid}})
    elif method == "fake/stop_root":
        send({"id": request_id, "result": {}})
        sys.exit(0)
    elif method == "fake/exit":
        sys.exit(0)
    else:
        send({"id": request_id, "result": {"ok": True}})
'''


class CodexTransportTests(unittest.TestCase):
    def test_launch_uses_absolute_path_and_isolates_personal_environment(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cwd = root / "work"
            bin_dir = root / "bin"
            cwd.mkdir()
            bin_dir.mkdir()
            name = "codex.exe" if os.name == "nt" else "codex"
            local = cwd / name
            trusted = bin_dir / name
            for executable in (local, trusted):
                executable.touch()
                executable.chmod(0o700)
            profile = root / "personal"
            home = root / "isolated"
            supplied = {
                "PATH": os.pathsep.join((".", str(cwd), str(bin_dir))),
                "HOME": str(profile), "USERPROFILE": str(profile), "CODEX_HOME": str(profile / ".codex"),
                "LOCALAPPDATA": str(profile / "Local"),
                "OPENAI_API_KEY": "personal-key", "ANTHROPIC_API_KEY": "personal-provider",
                "HTTPS_PROXY": "http://proxy.invalid:8080", "NO_PROXY": "localhost,127.0.0.1",
                "http_proxy": "http://proxy.invalid:8081", "https_proxy": "http://proxy.invalid:8082",
                "all_proxy": "http://proxy.invalid:8083", "no_proxy": "localhost,::1",
                "SSL_CERT_FILE": str(root / "ca.pem"),
            }
            # Exercise the supplied case variants even on Windows, where os.environ uppercases keys.
            with patch.object(os, "environ", supplied):
                command, environment = codex_cli._launch_spec(home, cwd.resolve(), mode="isolated")
                shared_command, shared_env = codex_cli._launch_spec(profile, cwd.resolve(), mode="shared")
                trusted.unlink()
                with self.assertRaises(codex_cli._MissingCLI):
                    codex_cli._launch_spec(home, cwd.resolve(), mode="isolated")
            self.assertEqual(Path(command[0]), trusted.resolve())
            self.assertEqual(command[1:3], ["app-server", "--stdio"])
            for setting in ("agents.enabled=false", "features.hooks=false", "features.plugins=false",
                            "memories.use_memories=false", "memories.generate_memories=false",
                            "project_doc_max_bytes=0", "skills.bundled.enabled=false",
                            'shell_environment_policy.filters={"*_PROXY"="exclude","CODEX_HOME"="exclude"}',
                            "skills.include_instructions=false", f'default_permissions="{codex_cli.READ_PROFILE}"',
                            f'permissions.{codex_cli.WRITE_PROFILE}.network.enabled=false'):
                self.assertIn(setting, command)
                self.assertIn(setting, shared_command)
            if os.name == "nt":
                self.assertIn('windows.sandbox="unelevated"', command)
                self.assertEqual(environment["LOCALAPPDATA"], supplied["LOCALAPPDATA"])
            self.assertEqual(environment["CODEX_HOME"], str(home))
            self.assertEqual(environment["USERPROFILE"], str(home))
            self.assertEqual(environment["HOME"], str(home))
            self.assertEqual(environment["PATH"], str(bin_dir.resolve()))
            self.assertEqual(shared_env["USERPROFILE"], str(profile))
            self.assertNotIn('cli_auth_credentials_store="file"', shared_command)
            self.assertNotIn('forced_login_method="chatgpt"', shared_command)
            for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
                self.assertNotIn(key, environment)
                self.assertNotIn(key, shared_env)
            for key in ("HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE"):
                self.assertEqual(environment[key], supplied[key])
                self.assertEqual(shared_env[key], supplied[key])

    def test_local_servers_are_disabled_by_name_without_copying_configuration_values(self):
        with TemporaryDirectory() as folder:
            home = Path(folder)
            config = home / "config.toml"
            config.write_text('[mcp_servers."custom.tool"]\ncommand="private-example"\n'
                              '[profiles.work.mcp_servers.other]\nurl="http://local.invalid"\n', encoding="utf-8")
            overrides = codex_cli._disable_personal_servers(home)
            self.assertEqual(overrides, ('mcp_servers={"custom.tool"={enabled=false},"other"={enabled=false}}',))
            self.assertIn("private-example", config.read_text(encoding="utf-8"))
            config.write_text('bad = "unterminated', encoding="utf-8")
            with self.assertRaises(codex_cli._ProfileError):
                codex_cli._disable_personal_servers(home)

    def test_preserves_events_and_routes_request_with_same_id_as_response(self):
        with TemporaryDirectory() as directory, patch.object(
            codex_cli, "_launch_spec", return_value=([sys.executable, "-u", "-c", STDIO_SERVER], os.environ.copy())
        ):
            root = Path(directory)
            process = codex_cli.CodexProcess(root / "home", root)
            with process:
                self.assertEqual(process.call("thread/start", {"dynamicTools": [{"name": "example"}]}),
                                 {"thread": "fake"})
                self.assertEqual(process.receive()["method"], "fake/initialized")
                self.assertEqual(process.receive()["method"], "fake/notification")
                tool_call = process.receive()
                self.assertEqual(tool_call["method"], "item/tool/call")
                process.reply(tool_call["id"], {"success": True})
                self.assertEqual(process.receive()["params"], {"id": tool_call["id"]})
                self.assertIsNone(process.receive(0.01))
                with self.assertRaisesRegex(codex_cli.CodexError, "rejected") as failure:
                    process.call("fake/error", {})
                self.assertNotIn("fake-private", str(failure.exception))
                with self.assertRaisesRegex(codex_cli.CodexError, "timed out"):
                    process.call("fake/late", {}, timeout=0.01)
                self.assertEqual(process.call("fake/ok", {}), {"ok": True})
                self.assertIsNone(process.receive(0.01))
                with self.assertRaisesRegex(codex_cli.CodexError, "exited"):
                    process.call("fake/exit", {})
                with self.assertRaisesRegex(codex_cli.CodexError, "exited"):
                    process.receive()
            process.close()

    @unittest.skipUnless(os.name == "nt", "Windows npm layout")
    def test_npm_install_invokes_node_directly(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            npm, node_bin, work = (root / name for name in ("npm", "node", "work"))
            for path in (npm, node_bin, work):
                path.mkdir()
            shim = npm / "codex.cmd"
            shim.write_text("This file should never be executed.", encoding="utf-8")
            package = npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            package.parent.mkdir(parents=True)
            package.touch()
            node = node_bin / "node.exe"
            node.touch()
            with patch.dict(os.environ, {"PATH": os.pathsep.join((str(npm), str(node_bin)))}):
                argv, _ = codex_cli._launch_spec(root / "home", work.resolve(), mode="isolated")
            self.assertEqual(argv[:4], [str(node.resolve()), str(package.resolve()), "app-server", "--stdio"])

    @unittest.skipUnless(os.name == "nt", "Windows process job containment")
    def test_closes_descendants_when_server_exits_before_cleanup(self):
        from ctypes import WinDLL, wintypes

        kernel = WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        with TemporaryDirectory() as directory, patch.object(
            codex_cli, "_launch_spec", return_value=([sys.executable, "-u", "-c", STDIO_SERVER], os.environ.copy())
        ):
            root = Path(directory)
            with codex_cli.CodexProcess(root / "home", root) as process:
                child = process.call("fake/child", {})["pid"]
                handle = kernel.OpenProcess(0x00100000, False, child)  # SYNCHRONIZE
                self.assertTrue(handle)
                self.addCleanup(kernel.CloseHandle, handle)
                self.assertEqual(kernel.WaitForSingleObject(handle, 0), 0x102)  # WAIT_TIMEOUT
                process.call("fake/stop_root", {})
                process._process.wait(timeout=2)
            self.assertEqual(kernel.WaitForSingleObject(handle, 2000), 0)  # WAIT_OBJECT_0


class FakeCodex:
    signed_in = False
    auth_url = "https://auth.openai.com/oauth/authorize?state=fake-private-state"
    effort = "high"
    model_failures = 0
    requests = []
    processes = []
    login_completed = Event()
    model_started = Event()
    block_models = False

    def __init__(self, home, cwd, *, mode="isolated"):
        self.home = home
        self.cwd = cwd
        self.mode = mode
        self.closed = Event()
        self.processes.append(self)

    def __enter__(self):
        return self

    def close(self):
        self.closed.set()

    def call(self, method, params, timeout=15):
        self.requests.append((method, params))
        if method == "account/read":
            return {"account": {"type": "chatgpt", "email": "fake-private"} if self.signed_in else None}
        if method == "command/exec":
            assert params["permissionProfile"] == codex_cli.WRITE_PROFILE
            assert params["cwd"] == str(self.cwd)
            return {"exitCode": 0, "stdout": "ASCENDFIRST_SANDBOX_OK\n"}
        if method == "model/list":
            self.model_started.set()
            if self.block_models:
                self.closed.wait(timeout)
                raise codex_cli.CodexError("fake-private-upstream-error")
            if self.model_failures:
                type(self).model_failures -= 1
                raise codex_cli.CodexError("fake-private-upstream-error")
            return {"data": [{"model": codex_cli.MODEL, "supportedReasoningEfforts": [
                {"reasoningEffort": self.effort},
            ]}]}
        if method == "account/login/start":
            return {"type": "chatgpt", "loginId": "attempt-1", "authUrl": self.auth_url}
        if method == "account/login/cancel":
            return {"status": "canceled"}
        raise AssertionError(method)

    def receive(self, timeout=0.2):
        if self.login_completed.wait(0.01):
            return {"method": "account/login/completed", "params": {"loginId": "attempt-1", "success": True}}
        return None


class CodexConnectionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.changes = []
        fake = type("TestCodex", (FakeCodex,), {
            "requests": [], "processes": [], "login_completed": Event(), "model_started": Event(),
        })
        self.fake = fake
        patcher = patch.object(codex_cli, "CodexProcess", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        retry = patch.object(codex_cli, "_PROBE_RETRY_DELAYS", (0, 0.01, 0.02))
        retry.start()
        self.addCleanup(retry.stop)

        def notify(enabled):
            self.changes.append((enabled, self.connection.status()["status"]))

        self.connection = codex_cli.CodexConnection(self.root / "state", on_change=notify)
        self.addCleanup(self.connection.close)

    def wait_for(self, expected):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            result = self.connection.status()
            if result["status"] == expected:
                return result
            time.sleep(0.01)
        self.fail(f"Expected {expected}, got {result}")

    def test_isolated_login_verifies_before_enabling_and_excludes_private_data(self):
        self.assertFalse(self.connection.home.exists())
        self.assertEqual(self.connection.status()["status"], "disconnected")
        self.assertEqual(self.connection.connect()["status"], "checking")
        self.wait_for("login_required")
        pending = self.connection.login()
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["login_url"], self.fake.auth_url)
        self.assertFalse(pending["enabled"])
        self.assertNotIn("login_url", self.connection.status())
        self.assertNotIn("login_url", self.connection.login())
        self.fake.signed_in = True
        self.fake.login_completed.set()
        ready = self.wait_for("ready")
        self.assertEqual(ready, {"status": "ready", "enabled": True, "mode": "isolated",
                                 "model": codex_cli.MODEL, "effort": codex_cli.EFFORT})
        self.assertTrue(self.connection.ready)
        self.assertTrue(all(process.closed.is_set() for process in self.fake.processes))
        restored = codex_cli.CodexConnection(self.root / "state")
        self.addCleanup(restored.close)
        self.assertTrue(restored.enabled)
        self.assertEqual(restored.process(self.root).home, self.connection.home)
        self.assertEqual(self.connection.disconnect()["status"], "disconnected")
        self.assertFalse(restored.enabled)
        self.assertEqual(self.changes, [(True, "ready"), (False, "disconnected")])

    def test_shared_reuse_checks_original_profile_and_persists_mode(self):
        personal = self.root / "personal"
        personal.mkdir()
        with patch.dict(os.environ, {"CODEX_HOME": str(personal)}):
            self.assertEqual(self.connection.connect("shared")["mode"], "shared")
            self.wait_for("login_required")
            self.assertEqual(self.connection.login()["status"], "login_required")
            self.assertFalse(any(method.startswith("account/login") for method, _ in self.fake.requests))
            self.fake.signed_in = True
            self.connection.connect("shared")
            self.assertEqual(self.wait_for("ready")["mode"], "shared")
            restored = codex_cli.CodexConnection(self.root / "state")
            self.addCleanup(restored.close)
            worker = restored.process(self.root)
            self.assertEqual((worker.home, worker.mode), (personal, "shared"))
            self.connection.disconnect()
            self.assertTrue(personal.is_dir())
            self.assertFalse(self.fake.requests.count(("account/logout", {})))

    def test_no_sandbox_means_no_connection_even_with_eligible_account(self):
        self.fake.signed_in = True
        original = self.fake.call

        def without_sandbox(process, method, params, **kwargs):
            if method == "command/exec":
                return {"exitCode": 1, "stderr": "private CLI diagnostic"}
            return original(process, method, params, **kwargs)

        with patch.object(self.fake, "call", without_sandbox):
            self.connection.connect()
            status = self.wait_for("error")
        self.assertFalse(status["enabled"])
        self.assertIn("沙箱", status["message"])
        self.assertNotIn("private", str(status))
        self.assertFalse(self.connection._marker.exists())
        self.assertEqual(self.changes, [])

    def test_transient_failure_retries_and_unusable_model_keeps_existing_selection(self):
        self.fake.signed_in = True
        self.fake.model_failures = 2
        self.connection.connect()
        self.assertTrue(self.wait_for("ready")["enabled"])
        self.assertEqual(sum(method == "model/list" for method, _ in self.fake.requests), 3)
        self.connection.status()
        self.assertEqual(len(self.fake.processes), 3)
        self.fake.effort = "medium"
        self.connection.connect()
        failed = self.wait_for("error")
        self.assertTrue(failed["enabled"])
        self.assertFalse(self.connection.ready)
        self.assertIn(codex_cli.MODEL, failed["message"])

    def test_mode_switch_requires_disconnect_and_changes_generation(self):
        personal = self.root / "personal"
        personal.mkdir()
        self.fake.signed_in = True
        self.assertEqual(self.connection.generation, 0)
        self.connection.connect()
        self.assertEqual(self.wait_for("ready")["mode"], "isolated")
        self.assertEqual(self.connection.generation, 1)
        with self.assertRaisesRegex(codex_cli.CodexError, "Disconnect"):
            self.connection.connect("shared")
        self.assertEqual(len(self.fake.processes), 1)
        self.assertEqual(self.connection.status()["mode"], "isolated")
        self.assertEqual(self.connection.process(self.root).mode, "isolated")
        self.connection.connect()
        self.wait_for("ready")
        self.assertEqual(self.connection.generation, 1)
        self.connection.disconnect()
        self.assertEqual(self.connection.generation, 2)
        self.connection.disconnect()
        self.assertEqual(self.connection.generation, 2)
        with patch.dict(os.environ, {"CODEX_HOME": str(personal)}):
            self.connection.connect("shared")
            self.assertEqual(self.wait_for("ready")["mode"], "shared")
            self.assertEqual(self.connection.process(self.root).mode, "shared")
        self.assertEqual(self.connection.generation, 3)

    def test_cancel_recheck_restores_ready_and_leaves_generation_unchanged(self):
        self.fake.signed_in = True
        self.connection.connect()
        previous = self.wait_for("ready")
        generation = self.connection.generation
        self.fake.block_models = True
        self.fake.model_started.clear()
        self.connection.connect()
        self.assertTrue(self.fake.model_started.wait(1))
        self.assertEqual(self.connection.status()["status"], "checking")
        self.assertEqual(self.connection.cancel(), previous)
        self.assertTrue(self.fake.processes[-1].closed.is_set())
        self.assertTrue(self.connection.ready)
        self.assertEqual(self.connection.generation, generation)
        self.assertEqual(self.connection.status(), previous)

    def test_cancel_probe_cannot_enable_connection_after_disconnect(self):
        self.fake.signed_in = True
        self.fake.block_models = True
        self.connection.connect()
        self.assertTrue(self.fake.model_started.wait(1))
        self.assertEqual(self.connection.disconnect()["status"], "disconnected")
        self.assertTrue(self.fake.processes[0].closed.is_set())
        self.assertFalse(self.connection.enabled)
        self.assertEqual(self.changes, [])

    def test_cancel_login_releases_process_and_rejects_late_completion(self):
        self.assertEqual(self.connection.login()["status"], "pending")
        self.assertEqual(self.connection.cancel()["status"], "login_required")
        self.fake.signed_in = True
        self.fake.login_completed.set()
        self.assertIn(("account/login/cancel", {"loginId": "attempt-1"}), self.fake.requests)
        self.assertTrue(self.fake.processes[0].closed.is_set())
        self.assertFalse(self.connection.enabled)

    def test_login_url_rejects_other_origins_and_credentials(self):
        for url in ("http://auth.openai.com/oauth", "https://auth.openai.com@example.com/oauth",
                    "https://chatgpt.com.evil.example/oauth", "https://auth.openai.com:8080/oauth",
                    "https://auth.openai.com/\\example.com", "https://auth.openai.com/\nlogin"):
            with self.subTest(url=url), self.assertRaises(codex_cli.CodexError):
                codex_cli._login_url(url)
        self.fake.auth_url = "https://example.invalid/fake-private-token"
        result = self.connection.login()
        self.assertEqual(result["status"], "error")
        self.assertNotIn("login_url", result)
        self.assertNotIn("fake-private", str(result))
        self.assertTrue(self.fake.processes[0].closed.is_set())


if __name__ == "__main__":
    unittest.main()
