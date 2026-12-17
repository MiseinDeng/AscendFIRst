"""Optional editor discovery must not determine normal execution capability."""

import importlib.abc
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


def _python_command(source):
    argv = [sys.executable, "-u", "-c", source]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def _stdout(report):
    value = report.get("stdout", "")
    return value["text"] if isinstance(value, dict) else value


def _without_vscode(directory):
    class MissingEditorModule(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "ascendfirst.vscode":
                attempted.append(fullname)
                raise ModuleNotFoundError("Optional editor module is unavailable", name=fullname)

    attempted = []
    sys.meta_path.insert(0, MissingEditorModule())
    from ascendfirst.runtime import Runtime

    root = Path(directory)
    project_root = root / "project"
    project_root.mkdir()
    runtime = Runtime(root / "state", enable_terminal=True)
    try:
        assert not attempted, "Starting the workbench tried to load the editor integration"
        project = runtime.store.save_project({"root": str(project_root)})
        policy = runtime.actions.policy()
        runtime.actions.set_policy("unrestricted_turbo", expected_version=policy["revision"])

        def scenario():
            discovered = yield "probe_environment", {}
            assert any(item["id"] == "local" for item in discovered["targets"]), discovered
            assert discovered["discovery"]["exhaustive"] is False, discovered
            assert discovered["discovery"]["remote_contacted"] is False, discovered
            discovery_attempts = list(attempted)

            wrote = yield "save_file", {"path": "fixture.txt", "content": "offline file available"}
            assert wrote["approval"]["status"] == "succeeded", wrote
            read = yield "read_file", {"path": "fixture.txt"}
            assert "offline file available" in read["content"], read
            command = yield "run_command", {"command": _python_command("print('offline command available')")}
            assert command["approval"]["status"] == "succeeded", command
            assert "offline command available" in _stdout(command["result"]), command
            opened = yield "terminal", {"operation": "start",
                                        "command": _python_command("import time; print('offline terminal', flush=True); time.sleep(10)")}
            assert opened["approval"]["status"] == "succeeded", opened
            session = opened["result"]["session_id"]
            output = _stdout(opened["result"])
            for _ in range(8):
                if "offline terminal" in output:
                    break
                page = yield "terminal", {"operation": "read", "session_id": session, "wait_ms": 300}
                output += _stdout(page)
            assert "offline terminal" in output, output
            closed = yield "terminal", {"operation": "close", "session_id": session}
            assert closed["closed"], closed
            assert attempted == discovery_attempts, "An ordinary workbench tool tried to load the editor integration"

        program = scenario()
        calls = []

        def complete(messages, *, tools, **_):
            assert {"probe_environment", "save_file", "read_file", "run_command", "terminal"} <= {
                tool["name"] for tool in tools}
            try:
                if not calls:
                    name, args = next(program)
                else:
                    reply = next(row for row in reversed(messages) if row.get("tool_call_id") == calls[-1])
                    name, args = program.send(json.loads(reply["content"]))
            except StopIteration:
                return {"content": "All ordinary tools worked with editor integration unavailable."}
            identifier = f"offline-{len(calls)}"
            calls.append(identifier)
            return {"content": "", "tool_calls": [{"id": identifier, "name": name, "arguments": args}]}

        runtime.providers.complete = complete
        report = runtime.route("Read and write a test file, then run the local fixtures.", project_id=project["id"])
        assert report["status"] == "completed", report
        assert "All ordinary tools worked" in report["content"], report
        assert (project_root / "fixture.txt").read_text(encoding="utf8") == "offline file available"
        assert "ascendfirst.vscode" not in sys.modules
    finally:
        runtime.close()


class OptionalDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_missing_editor_module_keeps_startup_files_commands_and_terminal_available(self):
        script = "import runpy,sys;runpy.run_path(sys.argv[1])['_without_vscode'](sys.argv[2])"
        file = Path(__file__).resolve()
        run = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(file), str(self.directory)],
                             cwd=file.parents[1], capture_output=True, encoding="utf8", timeout=25)
        self.assertEqual(run.returncode, 0, run.stderr or run.stdout)

    def make_runtime(self):
        from ascendfirst.runtime import Runtime

        runtime = Runtime(self.directory / "state")
        self.addCleanup(runtime.close)
        return runtime

    def test_local_script_only_does_not_attempt_environment_discovery_or_execution(self):
        runtime = self.make_runtime()
        replies = iter([{"content": "", "tool_calls": [{"id": "file", "name": "save_file",
                          "arguments": {"path": "hello.py", "content": "print('hello')\n"}}]},
                        {"content": "Saved."}])
        runtime.providers.complete = lambda *_args, **_kwargs: next(replies)
        with patch("ascendfirst.environments.discover_ssh_targets") as discover, \
                patch("ascendfirst.environments._inspect") as inspect, \
                patch("ascendfirst.runtime.run_command") as command:
            runtime.route("Write hello.py locally without running it.", project_id=None)
        self.assertEqual((runtime.default_workspace / "hello.py").read_text(encoding="utf-8"), "print('hello')\n")
        discover.assert_not_called()
        inspect.assert_not_called()
        command.assert_not_called()

    def test_empty_or_failing_discovery_preserves_configured_candidates_without_contact(self):
        runtime = self.make_runtime()
        runtime.store.set_setting("targets", [{"id": "configured", "name": "Configured", "type": "ssh",
                                               "host": "offline-fixture"}])
        for error in (None, RuntimeError("discovery provider is unavailable")):
            with (
                self.subTest(error=error),
                patch("ascendfirst.environments.discover_ssh_targets", return_value=[], side_effect=error) as discover,
                patch("ascendfirst.environments.ssh_route") as route,
                patch("ascendfirst.environments._inspect") as inspect,
            ):
                report = runtime.environments.probe()
                candidates = {entry["id"]: entry for entry in report["targets"]}
                self.assertTrue({"local", "saved:configured"} <= candidates.keys(), report)
                self.assertEqual(candidates["saved:configured"]["authorization"], "workspace")
                self.assertNotIn("offline-fixture", json.dumps(report))
                self.assertFalse(report["discovery"]["exhaustive"])
                self.assertFalse(report["discovery"]["remote_contacted"])
                discover.assert_called_once()
                route.assert_not_called()
                inspect.assert_not_called()

    def test_explicit_selection_reuses_saved_ssh_and_custom_launchers_without_discovering(self):
        from ascendfirst.eval import ProjectContract

        runtime = self.make_runtime()
        root = self.directory / "project"
        root.mkdir()
        contract = ProjectContract({"name": "Portable fixtures", "stages": {"check": [sys.executable, "-V"]}}, root)
        wrapper = ["offline-launcher", "--task", "{argv}"]
        runtime.store.set_setting("targets", [
            {"id": "connected", "name": "Configured SSH", "type": "ssh", "host": "offline-fixture"},
            {"id": "wrapped", "name": "Non-standard method", "type": "custom", "command": wrapper},
        ])
        facts = {"interpreters": [{"path": "/fixture/python"}], "cann": {}}
        environments = runtime.environments
        with (
            patch("ascendfirst.environments.discover_ssh_targets",
                  side_effect=AssertionError("Explicit selection entered discovery")) as discover,
            patch("ascendfirst.environments.ssh_route", return_value="approved-route") as route,
            patch("ascendfirst.environments._inspect", return_value=facts) as inspect,
        ):
            self.assertEqual(environments.bind(contract, None).target, contract.target)
            self.assertEqual(environments.probe("local")["connection"], "verified")
            inspect.assert_called_once()
            inspect.reset_mock()
            selected = environments.probe("saved:connected")
            self.assertEqual(selected["connection"], "verified")
            bound = environments.bind(contract, selected["ticket_options"]["environment"])
            self.assertEqual(bound.target["host"], "offline-fixture")
            self.assertEqual(bound.target["route_digest"], "approved-route")
            inspect.assert_called_once()
            self.assertEqual({call.args[0] for call in route.call_args_list}, {"offline-fixture"})

            with self.subTest(target="saved:wrapped"):
                custom = environments.probe("saved:wrapped")
                bound = environments.bind(contract, custom["ticket_options"]["environment"])
                self.assertEqual(bound.target["command"], wrapper)
                self.assertNotIn("receipt_id", custom)
                inspect.assert_called_once()
            discover.assert_not_called()

    def test_discovered_alias_cannot_bypass_a_projects_approved_route(self):
        from ascendfirst.eval import ProjectContract
        from ascendfirst.feedback import ToolProblem

        runtime = self.make_runtime()
        root = self.directory / "project"
        root.mkdir()
        contract = ProjectContract({
            "name": "Pinned route", "target": {"type": "ssh", "host": "offline-route", "route_digest": "approved-route"},
            "stages": {"check": [sys.executable, "-V"]},
        }, root)
        contract.save()
        project = runtime.store.save_project({"root": str(root)})
        runtime.router.material_root = root
        runtime.router.material_project = project["id"]
        revision = runtime.actions.policy()["revision"]
        runtime.actions.set_policy("project_turbo", expected_version=revision)

        hint = {"id": "route-fixture", "host": "offline-route", "source": "fixture"}
        with (
            patch("ascendfirst.environments.discover_ssh_targets", return_value=[hint]) as discover,
            patch("ascendfirst.environments.ssh_route", return_value="changed-route") as route,
            patch("ascendfirst.environments._inspect") as inspect,
        ):
            report = runtime.router.probe_environment()
            candidate, = [entry for entry in report["targets"] if entry["source"] == "fixture"]
            self.assertEqual(candidate["authorization"], "unconfirmed")
            route.assert_not_called()
            discover.reset_mock()

            with self.assertRaises(ToolProblem) as caught:
                runtime.router.probe_environment(target_id=candidate["id"])
            self.assertEqual(caught.exception.code, "ssh_route_changed")
            discover.assert_called_once()
            route.assert_called_once_with("offline-route")
            inspect.assert_not_called()
