"""Offline checks for one-shot, work-bound commands and their approvals."""

import json
import re
import shlex
import sys
import tarfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.feedback import ToolProblem
from ascendfirst.server import TOKEN_HEADER, WorkspaceHandler, WorkspaceServer
from ascendfirst.work_execution import execution_tools
from tests.test_work_execution import WorkExecutionFixture


def settled(tool):
    def submit(**arguments):
        receipt = tool(**arguments)
        deadline = time.monotonic() + 8
        while receipt.get("status") == "running" and time.monotonic() < deadline:
            time.sleep(.03)
            receipt = tool(receipt_id=receipt["receipt_id"])
        return receipt
    return submit


def launcher():
    return {"type": "custom", "command": [
        sys.executable, "-I", "-c",
        "import subprocess,sys;sys.exit(subprocess.call(sys.argv[1:]))", "{argv}"]}


class BoundCommands(WorkExecutionFixture):
    target = launcher()

    def command(self, role="planner", *, read_only=False):
        actor = self.actor(role, read_only=read_only)
        actor.contract = self.runtime.evaluator.contract(self.ticket)
        self.worker = actor
        return settled(self.tool(actor, "run_in_environment"))

    def public(self, receipt):
        handler = WorkspaceHandler.__new__(WorkspaceHandler)
        handler.server = SimpleNamespace(runtime=self.runtime)
        return handler._public_approval(self.runtime.actions.get(receipt["receipt_id"]))

    def test_repair_bad_input_and_run_in_a_disposable_copy_without_changing_verification(self):
        self.set_mode("unrestricted_turbo")
        run = self.command()
        for bad in (None, [], "run me", [""], [7], ["x", "\0"]):
            with self.assertRaises(ToolProblem) as error:
                run(argv=bad)
            self.assertEqual(error.exception.details["execution_state"], "not_run")
        self.assertEqual(self.runtime.store.query("SELECT id FROM actions WHERE kind='run_command'"), [])
        (self.worker.root / ".env").write_text("not-for-the-target")
        (self.worker.root / "private.pem").write_text("not-for-the-target")
        code = ("import sys,json,os;from pathlib import Path;"
                "print(json.dumps([sys.argv[1:],sorted(os.listdir()),Path('kernel.py').read_text()]));"
                "Path('kernel.py').write_text('discard');sys.exit(3)")
        literal = ["two words", "{python}", "{source_dir}", "$HOME", "quote'\"", "line\nbreak", ""]
        with patch("ascendfirst.work_execution.run_command", side_effect=AssertionError("host fallback")):
            receipt = run(argv=[sys.executable, "-I", "-c", code, *literal], timeout=12)
        self.assertEqual(receipt["status"], "failed", receipt)
        self.assertEqual(receipt["exit_code"], 3, receipt)
        self.assertEqual(receipt["execution_state"], "applied")
        self.assertEqual(receipt["execution_location"], "ticket_environment")
        self.assertEqual(receipt["cleanup"]["status"], "confirmed")
        self.assertEqual(json.loads(receipt["stdout"]), [literal, ["kernel.py", "verify.py"], "planner"])
        self.assertEqual((self.worker.root / "kernel.py").read_text(), "planner")
        self.assertEqual((self.project / "kernel.py").read_text(), "original")
        good = run(argv=[sys.executable, "-I", "-c", "print('recovered');print('v'*4000)"])
        self.assertEqual(good["status"], "succeeded", good)
        self.assertIn("recovered", good["stdout"])
        self.assertIn("run_in_environment", good["output_next_step"])
        page = run(receipt_id=good["receipt_id"], stream="stdout", offset=good["stdout_next_offset"])
        self.assertTrue(page["content"].startswith("v"))
        self.assertNotIn("measurement", good)
        self.assertEqual(self.runtime.store.runs(self.ticket), [])
        self.assertIsNone(self.runtime.store.ticket(self.ticket)["champion_run_id"])

    def test_approval_is_distinct_explains_the_destination_and_executes_the_exact_argv_once(self):
        run = self.command("coder")
        argv = [sys.executable, "-c", "print('hello')"]
        for mode in ("confirm", "project_turbo"):
            self.set_mode(mode)
            denied = run(argv=argv)
            self.assertEqual(denied["code"], "outside_grant")
            self.assertTrue(denied["requestable"])
        self.assertEqual(self.runtime.store.query("SELECT id FROM actions WHERE kind='run_command'"), [])
        request = run(argv=argv, approval_reason="验证依赖", timeout=8)
        self.assertEqual(request["status"], "pending")
        self.assertEqual(run(argv=argv, approval_reason="验证依赖")["receipt_id"], request["receipt_id"])
        public = self.public(request)
        self.assertEqual(public["execution_target"], {"type": "custom", "launcher": True, "target_id": "ticket"})
        self.assertEqual(json.loads(public["arguments"]["command"]), argv)
        self.assertEqual(public["arguments"]["timeout"], 8)
        self.assertIn("验证依赖", public["subject"])
        self.assertNotIn("subprocess.call", json.dumps(public))
        self.assertNotIn("command_target", public)
        self.assertNotIn("environment_argv", public["arguments"])
        self.assertNotIn(str(self.worker.root), str(public))
        self.confirm(request)
        result = run(receipt_id=request["receipt_id"])
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["stdout"].strip(), "hello")
        self.assertEqual(self.public(result)["receipt"]["execution_location"], "ticket_environment")
        self.assertEqual(self.worker.pending, [])
        with self.assertRaises(ToolProblem):
            self.command("planner")(receipt_id=request["receipt_id"])

    def test_changed_draft_and_unauthorized_session_do_not_run(self):
        run = self.command()
        denied = run(argv=["absent"], approval_reason="Check")
        (self.worker.root / "kernel.py").write_text("edited")
        with patch("ascendfirst.eval.run_command", side_effect=AssertionError("should not start")):
            with self.assertRaises(ActionConflict):
                self.confirm(denied)
        self.assertEqual(run(receipt_id=denied["receipt_id"])["status"], "expired")
        self.set_mode("unrestricted_turbo")
        self.worker.codex_generation = self.runtime.codex.generation
        with self.assertRaises(PermissionError):
            run(argv=["absent"])

    def test_no_raw_local_no_shell_text_no_read_only_and_no_host_receipt(self):
        run = self.command()
        host = self.tool(self.worker)(command="echo ok")
        with self.assertRaises(ToolProblem):
            run(receipt_id=host["receipt_id"])
        for target in ({"type": "local"}, {"type": "custom", "command": ["wrapper", "{command}"]},
                       {"type": "ssh", "host": "unpinned"}):
            self.worker.contract.target = target
            self.assertNotIn("run_in_environment", [tool.schema["name"] for tool in execution_tools(self.worker)])
        ro = self.actor("planner", read_only=True)
        ro.contract = self.runtime.evaluator.contract(self.ticket)
        self.assertEqual(execution_tools(ro), [])

    def test_manual_approval_returns_while_launcher_busy_and_preserves_frozen_copy(self):
        run = self.command()
        handler = self.tool(self.worker, "run_in_environment")
        started, release = threading.Event(), threading.Event()

        def operate(argv, source, *args, launcher_state, **options):
            launcher_state("unknown", "launcher_completion_unconfirmed")
            started.set()
            self.assertTrue(release.wait(5))
            launcher_state("confirmed", "launcher_exited")
            return {"exit_code": 0, "stdout": (source / "kernel.py").read_text(), "stderr": "",
                    "cancelled": False, "timed_out": False}

        with patch("ascendfirst.eval.run_command", side_effect=operate) as launch:
            receipt = handler(argv=["long-command"], approval_reason="Inspect dependencies")
            try:
                decision = self.confirm(receipt)
                self.assertTrue(started.wait(2))
                self.assertEqual(decision["approval"]["status"], "running")
                identifier = receipt["receipt_id"]
                self.assertEqual(handler(receipt_id=identifier)["status"], "running")
                (self.worker.root / "kernel.py").write_text("later")
                self.assertEqual(self.worker.pending, [identifier])
            finally:
                release.set()
            final = run(receipt_id=identifier)
            self.assertEqual(final["status"], "succeeded", final)
            self.assertEqual(final["stdout"], "planner")
            self.assertEqual(self.worker.pending, [])
            launch.assert_called_once()
            facts = self.runtime.work_execution.receipt_facts(
                {"id": self.worker.work_id, "result": {"command_receipts": [identifier]}})
            self.assertEqual(facts, {"environment_commands": {"tool": "run_in_environment", "receipts": [
                {"receipt_id": identifier, "status": "succeeded", "exit_code": 0}]}})

    def test_unknown_launcher_result_quarantines_and_deduplicates(self):
        self.set_mode("unrestricted_turbo")
        run = self.command("coder")
        argv = [sys.executable, "-c", "print(41)"]

        def disconnected(*_, launcher_state, **kwargs):
            launcher_state("unknown", "launcher_timed_out")
            return {"exit_code": None, "stdout": "partial", "stderr": "", "timed_out": True, "cancelled": False}

        with patch("ascendfirst.eval.run_command", side_effect=disconnected) as launch:
            first = run(argv=argv)
            self.assertEqual(first["status"], "unknown", first)
            self.assertEqual(first["code"], "cleanup_unknown")
            self.assertEqual(first["stdout"], "partial")
            self.assertEqual(run(argv=argv)["receipt_id"], first["receipt_id"])
            other = run(argv=[*argv, "different"])
            self.assertEqual(other["execution_state"], "not_run")
            self.assertEqual(other["code"], "cleanup_unknown")
            self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.runtime.evaluator.resource_status(self.worker.contract.target), "cleanup_unknown")
        cleanup = self.runtime.evaluator.command_cleanup
        command_id = first["receipt_id"]
        current = cleanup(self.ticket, command_id)
        self.assertEqual(current["receipt_id"], first["cleanup"]["receipt_id"])
        resolution = {"receipt_id": current["receipt_id"], "terminal_status": "failed", "evidence": "Job 1 exited."}
        with self.assertRaises(FileNotFoundError):
            cleanup("another", command_id, resolution)
        with self.assertRaises(ValueError):
            cleanup(self.ticket, command_id, {**resolution, "receipt_id": "other"})
        with self.assertRaises(ValueError):
            cleanup(self.ticket, other["receipt_id"], resolution)
        # Resolve through the real loopback API, then read the original
        # receipt via the normal approval endpoint and the worker's tool.
        from tests.test_server import WorkspaceCase as _ServerFixture
        server = WorkspaceServer(self.runtime, port=0, web_dir=self.project)
        self.server, self.token = server, server.token
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
        thread.start()
        try:
            path = f"/api/tickets/{self.ticket}/commands/{command_id}/cleanup"
            _ServerFixture.request(self, "GET", path, status=403)
            fetched = _ServerFixture.request(self, "GET", path, headers={TOKEN_HEADER: self.token})
            self.assertEqual(fetched["receipt_id"], current["receipt_id"])
            _ServerFixture.request(self, "POST", path, resolution, token=False, status=403)
            self.assertEqual(_ServerFixture.request(self, "POST", path, resolution)["status"], "released")
            public = _ServerFixture.request(self, "GET", "/api/approvals/" + command_id)
            self.assertEqual(public["receipt"]["cleanup"]["terminal_status"], "failed")
            self.assertNotIn("Job 1 exited.", str(public))
        finally:
            server.stopping.set()
            server.shutdown()
            thread.join(3)
            server.server_close()
        self.assertEqual(cleanup(self.ticket, command_id)["resolution_source"], "operator")
        self.assertEqual(self.runtime.evaluator.resource_status(self.worker.contract.target), "no_workspace_run")
        resolved = run(receipt_id=command_id)
        self.assertEqual(resolved["status"], "unknown")
        self.assertEqual(resolved["cleanup"]["terminal_status"], "failed")
        self.assertNotIn("Job 1 exited.", str(self.public(resolved)))
        self.assertEqual(self.public(resolved)["receipt"]["cleanup"]["status"], "released")
        retry = run(argv=argv)
        self.assertEqual(retry["status"], "succeeded", retry)
        self.assertNotEqual(retry["receipt_id"], command_id)

    def test_command_recovery_distinguishes_queue_from_possible_dispatch(self):
        run = self.command("coder")
        for dispatched in (False, True):
            args = [sys.executable, "-c", f"print({int(dispatched)})"]
            request = run(argv=args, approval_reason="Review startup recovery")
            identifier = request["receipt_id"]
            partial = {"background_work_command": True}
            if dispatched:
                # Match dispatch after taking the resource lock, followed by
                # a crash between removal of the marker and settlement.
                with self.runtime.evaluator._resource(self.worker.contract, None):
                    partial["environment_dispatch"] = "a" * 32
            self.runtime.store.write("UPDATE actions SET status='running',receipt=? WHERE id=?",
                                     (json.dumps(partial), identifier))
            self.runtime.actions.recover()
            recovered = run(receipt_id=identifier)
            if dispatched:
                self.assertEqual(recovered["status"], "unknown")
                self.assertEqual(run(argv=args)["receipt_id"], identifier)
                self.runtime.evaluator.command_cleanup(self.ticket, identifier, {
                    "receipt_id": "a" * 32, "terminal_status": "not_submitted", "evidence": "No job recorded."})
            else:
                self.assertEqual(recovered["execution_state"], "not_run")
                self.assertEqual(recovered["code"], "not_dispatched")
            self.assertEqual(run(argv=args)["status"], "outside_grant")

    def test_a_new_connection_cannot_reuse_the_previous_approval_after_restart(self):
        from ascendfirst.codex_cli import CodexConnection
        run = self.command()
        self.runtime.codex._save_mode("shared")
        self.worker.codex_generation = self.runtime.codex.generation
        pending = run(argv=["identify"], approval_reason="Check the tool version")
        self.assertEqual(pending["status"], "pending")
        restored = CodexConnection(self.runtime.state_dir)
        self.assertEqual(restored._saved_mode(), "shared")
        self.assertEqual(restored.generation, self.worker.codex_generation)
        self.runtime.actions.expire_work()
        self.assertEqual(self.runtime.actions.get(pending["receipt_id"])["status"], "pending")
        restored._save_mode("shared")
        self.runtime.actions.expire_work()
        self.assertEqual(self.runtime.actions.get(pending["receipt_id"])["status"], "expired")
        with self.assertRaises(ActionConflict):
            self.confirm(pending)

    def test_payload_credentials_are_rejected_before_creating_an_approval(self):
        run = self.command("planner")
        with self.assertRaises(ToolProblem) as error:
            run(argv=["diagnose", "--password=example-only"], approval_reason="Check")
        self.assertEqual(error.exception.code, "private_environment_input")
        self.assertEqual(self.runtime.store.query("SELECT id FROM actions WHERE kind='run_command'"), [])


class BoundSSH(WorkExecutionFixture):
    target = {"type": "ssh", "host": "test-device", "python": "absent-python",
              "packages": ["numpy==2.1.0"], "stage_launcher": ["fake-launch", "{argv}"],
              "env": {"TEST_EVALUATOR_KEY": "fixture-only", "LD_LIBRARY_PATH": "/test/lib"}}

    def setUp(self):
        self.enterContext(patch("ascendfirst.environments.ssh_route", return_value="fixed-route"))
        self.route = self.enterContext(patch("ascendfirst.eval.ssh_route", return_value="fixed-route"))
        self.client = self.enterContext(patch("ascendfirst.eval.ssh_client", return_value=(["mock-ssh"], {})))
        self.transport = self.enterContext(patch("ascendfirst.eval.run_command", side_effect=self.fake_ssh))
        self.enterContext(patch("ascendfirst.work_execution.run_command", side_effect=AssertionError("unexpected host command")))
        super().setUp()
        self.set_mode("unrestricted_turbo")
        self.actor_one = self.actor("coder")
        self.actor_one.contract = self.runtime.evaluator.contract(self.ticket)
        self.run_bound = settled(self.tool(self.actor_one, "run_in_environment"))
        self.jobs, self.copies = [], []
        self.disconnect = False

    def fake_ssh(self, command, cwd, timeout, *args, **options):
        self.assertEqual(command[0], "mock-ssh")
        self.assertGreater(timeout, 0)
        cmd = command[-1]
        result = {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False, "cancelled": False}
        if cmd.startswith("mktemp -d"):
            result["stdout"] = cmd.split()[-1].replace("XXXXXXXX", "12345678") + "\n"
        elif cmd.startswith("tar -xmf"):
            with tarfile.open(fileobj=options["stdin"]) as archive:
                self.copies.append(archive.getnames())
                self.assertEqual(archive.extractfile("source/kernel.py").read(), b"coder")
        elif "ascendfirst-cleanup:" in cmd:
            result["stdout"] = re.search(r"ascendfirst-cleanup:[a-f0-9]+", cmd).group() + "\n"
        else:
            self.assertIn("ascendfirst-group:", cmd)
            self.jobs.append(shlex.split(cmd)[-1])
            if self.disconnect:
                return {**result, "exit_code": 255, "stderr": "lost connection"}
            code = 127 if len(self.jobs) == 1 else 0
            token = re.search(r"ascendfirst-group:[a-f0-9]+", cmd).group()
            result.update(exit_code=code, stdout="" if code else "ok\n",
                          stderr=("Unknown executable\n" if code else "") + f"\n{token} exited {code}\n")
        return result

    def test_no_python_diagnosis_literal_arguments_draft_transfer_and_cleanup(self):
        self.runtime.codex._save_mode("isolated")
        self.actor_one.codex_generation = self.runtime.codex.generation
        bad = self.run_bound(argv=["absent-python", "--version"])
        self.assertEqual(bad.get("exit_code"), 127, bad)
        self.assertIn("Unknown executable", bad["stderr"])
        self.assertEqual(bad["execution_target"]["type"], "ssh")
        self.assertNotIn("test-device", str(bad))
        action = self.runtime.actions.get(bad["receipt_id"])
        self.assertEqual(action["bindings"]["execution_target"]["name"], "test-device")
        argv = ["sh", "kernel.py", "{source_dir}", "two words", "${literal}"]
        good = self.run_bound(argv=argv)
        self.assertEqual(good["status"], "succeeded", good)
        self.assertEqual(good["cleanup"]["status"], "confirmed")
        self.assertEqual(good["stdout"].strip(), "ok")
        self.assertEqual(len(self.jobs), 2)
        self.assertNotIn("fixture-only", str(self.jobs))
        self.assertIn("LD_LIBRARY_PATH=/test/lib", self.jobs[-1])
        self.assertEqual(shlex.split(shlex.split(self.jobs[-1])[-1]), ["fake-launch", *argv])
        for copy in self.copies:
            self.assertEqual(set(copy), {"source", "source/kernel.py", "source/verify.py"})
        self.assertEqual(self.client.call_count, 2)
        self.client.assert_called_with("test-device")

    def test_changed_route_never_contacts_target_or_holds_resource(self):
        self.route.return_value = "different"
        result = self.run_bound(argv=["inventory"])
        self.assertEqual(result["execution_state"], "not_run", result)
        self.assertEqual(result["status"], "failed")
        self.client.assert_not_called()
        self.transport.assert_not_called()
        self.assertEqual(self.runtime.evaluator.resource_status(self.actor_one.contract.target), "no_workspace_run")

    def test_lost_execution_remains_unknown_even_after_directory_cleanup(self):
        self.disconnect = True
        result = self.run_bound(argv=["inventory"])
        self.assertEqual(result["status"], "unknown", result)
        self.assertEqual(result["cleanup"]["status"], "unknown")
        self.assertEqual(self.run_bound(argv=["inventory"])["receipt_id"], result["receipt_id"])
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(self.runtime.evaluator.resource_status(self.actor_one.contract.target), "cleanup_unknown")
        cleanup = self.runtime.evaluator.command_cleanup
        record = cleanup(self.ticket, result["receipt_id"])
        self.assertIn(record["workspace_prefix"], self.jobs[0])
        cleanup(self.ticket, result["receipt_id"], {"receipt_id": record["receipt_id"],
                "terminal_status": "completed", "evidence": "Confirmed completion by job ID."})
        self.assertEqual(self.run_bound(argv=["inventory"])["receipt_id"], result["receipt_id"])
        self.assertEqual(len(self.jobs), 1)

    def test_waiting_for_an_evaluation_respects_deadline_before_contact(self):
        with self.runtime.evaluator._resource(self.actor_one.contract, None):
            blocked = self.run_bound(argv=["inventory"], timeout=.1)
        self.assertEqual(blocked["execution_state"], "not_run")
        self.assertEqual(blocked["phase"], "resource")
        self.client.assert_not_called()
        self.transport.assert_not_called()
