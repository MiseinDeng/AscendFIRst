import json
import shlex
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.briefing import PlannerView
from ascendfirst.eval import CleanupUnknown, ProjectContract, manifest, protected, run_snapshot
from ascendfirst.feedback import ToolProblem, run_diagnostic

if __package__:
    from . import test_remote_snapshot as remote_snapshot
else:
    import test_remote_snapshot as remote_snapshot


class LaunchRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = remote_snapshot.RemoteSnapshotTest(
            "test_connection_lost_after_upload_keeps_local_work_and_old_delivery",
        )
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.contract = self.fixture.evaluator.contract(self.fixture.ticket)

    def test_local_preflight_failure_does_not_quarantine_an_untouched_resource(self):
        fixture = self.fixture
        (fixture.draft / remote_snapshot.KERNEL).write_bytes(b"70")
        with patch("ascendfirst.eval.ssh_client", side_effect=FileNotFoundError("OpenSSH missing")), \
                patch("ascendfirst.eval.run_command") as command:
            failure = fixture.evaluator.evaluate(fixture.ticket)
        command.assert_not_called()
        self.assertEqual(failure["status"], "environment_unavailable")
        self.assertEqual(failure["evidence"]["execution"]["phase"], "resolve")
        self.assertEqual(failure["evidence"]["cleanup"]["status"], "not_started")
        self.assertTrue(fixture.evaluator.evaluate(fixture.ticket)["evidence"]["verified"])

    def test_route_changes_and_resolution_timeouts_stop_before_remote_work(self):
        data = self.contract.as_dict()
        data["target"] = {**data["target"], "route_digest": "approved"}
        contract = ProjectContract(data, self.fixture.project)
        cases = ["changed", subprocess.TimeoutExpired(["ssh", "private.example"], 10)]
        with patch("ascendfirst.eval.ssh_route", side_effect=cases), patch("ascendfirst.eval.run_command") as command:
            for number in range(len(cases)):
                directory = self.fixture.root / f"preflight-{number}"
                directory.mkdir()
                record = run_snapshot(contract, self.fixture.project, protected(contract, manifest(self.fixture.project)),
                                      directory, None)
                self.assertEqual(record["status"], "environment_unavailable")
                self.assertEqual(record["execution"]["phase"], "resolve")
                self.assertNotIn("private.example", json.dumps(record))
            command.assert_not_called()

    def test_upload_disconnect_keeps_its_cause_and_quarantines_physical_resource(self):
        fixture = self.fixture
        failed = fixture.evaluate_fault("upload_disconnect", "cleanup_unknown")
        stored = fixture.store.run(failed["id"])
        execution = stored["evidence"]["execution"]
        self.assertEqual((execution["target"], execution["phase"], execution["exit_code"]), ("ssh", "upload", 255))
        self.assertIn("connection lost after archive upload", execution["error"])
        self.assertNotIn("remote cleanup", execution["error"])

        runtime = SimpleNamespace(store=fixture.store, evaluator=fixture.evaluator, _redact=lambda text: text)
        ticket = fixture.store.ticket(fixture.ticket)
        reader = PlannerView(runtime, ticket, fixture.draft, None, None)
        view = reader.read_run(failed["id"])
        self.assertEqual(view["execution"], view["diagnostic"]["execution"])
        self.assertEqual(view["diagnostic"]["code"], "cleanup_unknown")
        self.assertNotIn("ssh-double.invalid", json.dumps(view))
        self.assertEqual(view["source_files"], ["source/kernel.txt"])
        self.assertEqual(reader.read_run(failed["id"], "source/kernel.txt")["content"], "70")
        with self.assertRaises(ToolProblem):
            reader.read_run(failed["id"], "source/runner.py")
        other_reader = PlannerView(runtime, {**ticket, "id": "different-ticket"}, fixture.draft, None, None)
        with self.assertRaisesRegex(ValueError, "No such run in this ticket"):
            other_reader.read_run(failed["id"])

        alias_target = {**self.contract.target, "host": "other-alias.invalid"}
        alias = ProjectContract.from_dict({**self.contract.as_dict(), "target": alias_target}, fixture.project)
        with self.assertRaisesRegex(CleanupUnknown, "quarantined"):
            with fixture.evaluator._resource(alias, None):
                self.fail("SSH alias bypassed the physical resource quarantine")
        other_target = {**alias_target, "resource_id": "other-test-worker"}
        other = ProjectContract.from_dict({**self.contract.as_dict(), "target": other_target}, fixture.project)
        with fixture.evaluator._resource(other, None) as (resource, _):
            self.assertEqual(resource, "other-test-worker")

    def test_retrieval_failure_does_not_blame_the_completed_stage(self):
        failed = self.fixture.evaluate_fault("missing_workspace", "environment_unavailable")
        self.assertTrue(failed["evidence"]["stages"][0]["report"]["verified"])
        diagnostic = run_diagnostic(failed, include_stderr=True)
        execution = diagnostic["execution"]
        self.assertEqual((execution["phase"], execution["exit_code"]), ("retrieve", 2))
        self.assertIn("remote temporary directory no longer exists", execution["error"])
        self.assertNotIn("stage", diagnostic)
        self.assertNotIn("stderr_excerpt", diagnostic)

    def test_stage_error_survives_later_retrieval_and_cleanup_failures(self):
        fixture = self.fixture
        compiler_error = "compiler did not accept the source"

        def remote(command, *args, **kwargs):
            result = fixture.remote(command, *args, **kwargs)
            if "runner.py" in command[-1]:
                receipt = result["stderr"].replace("exited 0", "exited 17")
                return {**result, "exit_code": 17, "stderr": compiler_error + receipt}
            return result

        with patch("ascendfirst.eval.run_command", side_effect=remote):
            failed = fixture.evaluate_fault("result_disconnect", "cleanup_unknown")
        summary = run_diagnostic(failed)
        self.assertNotIn(compiler_error, json.dumps(summary))
        self.assertNotIn(compiler_error, json.dumps(failed["evidence"]["execution"]))
        diagnostic = run_diagnostic(failed, include_stderr=True)
        execution = diagnostic["execution"]
        self.assertEqual(summary["execution"], execution)
        self.assertEqual((execution["phase"], execution["stage"], execution["exit_code"]), ("run_stage", "measure", 17))
        self.assertIn(compiler_error, diagnostic["stderr_excerpt"])
        self.assertEqual(diagnostic["code"], "cleanup_unknown")
        self.assertIn("1/measure/stderr", diagnostic["artifacts"])

    def test_cleanup_is_primary_only_when_no_earlier_operation_failed(self):
        fixture = self.fixture
        (fixture.draft / remote_snapshot.KERNEL).write_bytes(b"70")

        def remote(command, *args, **kwargs):
            result = fixture.remote(command, *args, **kwargs)
            if "ascendfirst-cleanup:" in command[-1]:
                return {**result, "exit_code": 1, "stdout": "", "stderr": "temporary directory is still locked"}
            return result

        with patch("ascendfirst.eval.run_command", side_effect=remote):
            failed = fixture.evaluator.evaluate(fixture.ticket)
        self.assertEqual(failed["status"], "cleanup_unknown")
        self.assertFalse(failed["evidence"]["verified"])
        self.assertTrue(failed["evidence"]["stages"][0]["report"]["verified"])
        diagnostic = run_diagnostic(failed)
        self.assertEqual((diagnostic["execution"]["phase"], diagnostic["execution"]["exit_code"]), ("cleanup", 1))
        self.assertNotIn("stage", diagnostic)

    def test_ssh_stage_launcher_preserves_argv_and_leaves_management_unwrapped(self):
        fixture = self.fixture
        calls = []
        arguments = ["has spaces", "mixed'\"quotes", "$HOME; literal"]
        launcher = ["/bin/bash", "enter.sh", "{argv}"]
        data = self.contract.as_dict()
        data["target"] = {**data["target"], "stage_launcher": launcher}
        measure = data["stages"]["measure"]
        data["stages"] = {"measure": {**measure, "command": [*measure["command"], *arguments]}}
        contract = ProjectContract.from_dict(data, fixture.project)
        directory = fixture.root / "launcher-run"
        directory.mkdir()

        def remote(command, *args, **kwargs):
            calls.append(command[-1])
            return fixture.remote(command, *args, **kwargs)

        with patch("ascendfirst.eval.run_command", side_effect=remote):
            record = run_snapshot(contract, fixture.project, protected(contract, manifest(fixture.project)), directory, None)
        self.assertTrue(record["verified"])
        stage_argv = []
        for command in calls:
            if "ascendfirst-group:" in command and "exec env -i" in command:
                remote_script = shlex.split(command)[-1]
                stage_argv.append(shlex.split(shlex.split(remote_script)[-1]))
        self.assertEqual([argv[0] for argv in stage_argv], ["mkdir", "/bin/bash", "cat"])
        mkdir, payload, read = stage_argv
        self.assertEqual(payload[:3], ["/bin/bash", "enter.sh", "python3"])
        self.assertTrue(payload[3].endswith("/source/runner.py"))
        self.assertEqual(payload[4], read[1])
        self.assertEqual(mkdir, ["mkdir", "-p", read[1].removesuffix("/result.json")])
        self.assertEqual(payload[5:], arguments)
        self.assertEqual(sum("enter.sh" in command for command in calls), 1)
