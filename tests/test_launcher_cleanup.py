import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import BaselineUnavailable, CleanupUnknown, Evaluator, ProjectContract
from ascendfirst.evidence import ticket_run_view
from ascendfirst.feedback import tool_failure
from ascendfirst.server import TOKEN_HEADER, WorkspaceServer
from ascendfirst.store import Store


class LauncherCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.locks = self.root / "locks"
        self.evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=self.locks)
        self.project = self.store.save_project({"root": str(self.project_root)})
        self.submissions = self.root / "fixture-submissions"
        (self.project_root / "launcher.py").write_text(
            "import subprocess, sys, time\n"
            "path, mode, *argv = sys.argv[1:]\n"
            "with open(path, 'a', encoding='utf-8') as log:\n"
            "    log.write(mode + '\\n')\n"
            "if mode == 'wait':\n"
            "    time.sleep(30)\n"
            "if mode == 'fail':\n"
            "    raise SystemExit(17)\n"
            "raise SystemExit(subprocess.call(argv))\n",
            encoding="utf-8",
        )
        (self.project_root / "verify.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "Path(sys.argv[1]).write_text('{\"verified\": true}', encoding='utf-8')\n",
            encoding="utf-8",
        )

    def ticket(self, mode="pass", *, kind="custom", resource="cpu:shared", timeout=3):
        command = [sys.executable, "launcher.py", str(self.submissions), mode, "{argv}"]
        if mode == "missing":
            command = [str(self.root / "unused-launcher.exe"), "{argv}"]
        field = "command" if kind == "custom" else "stage_launcher"
        contract = ProjectContract({
            "target": {"type": kind, field: command, "resource_id": resource},
            "stages": {"verify": {"command": ["{python}", "verify.py", "{result_path}"], "timeout": timeout}},
        }, self.project_root)
        contract.save()
        grant = ExecutionGrant.freeze(contract, {"max_evals": 5, "max_physical_runs": 5})
        return self.store.create_ticket(self.project["id"], "Run the synthetic fixture",
                                        {"execution_grant": grant.as_dict()}, status="running")["id"]

    def run_for(self, ticket_id):
        return self.store.run(self.store.runs(ticket_id)[0]["id"])

    def test_timeout_blocks_same_resource_across_launcher_types_until_attested(self):
        original = self.ticket("wait", timeout=1.0)
        with self.assertRaisesRegex(BaselineUnavailable, "cleanup_unknown") as failure:
            self.evaluator.prepare(original)
        run = self.run_for(original)
        receipt = run["evidence"]["cleanup"]
        self.assertEqual(receipt["reason"], "launcher_timed_out")
        self.assertTrue(run["evidence"]["stages"][0]["timed_out"])
        self.assertEqual(tool_failure(failure.exception)["cleanup"]["receipt_id"], receipt["receipt_id"])
        view_runtime = SimpleNamespace(store=self.store, evaluator=self.evaluator, _redact=lambda value: value)
        observed = ticket_run_view(view_runtime, original, run["id"])
        self.assertEqual(observed["evidence"]["cleanup"]["receipt_id"], receipt["receipt_id"])
        self.assertEqual(observed["execution_checks"]["cleanup"]["state"], "unknown")
        # Open a new evaluator to exercise the durable quarantine rather than the first object's state.
        evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=self.locks)
        other = self.ticket(kind="local")
        with self.assertRaisesRegex(CleanupUnknown, "quarantined") as blocked:
            evaluator.prepare(other)
        self.assertEqual(tool_failure(blocked.exception)["execution_state"], "not_run")
        self.assertEqual(tool_failure(blocked.exception)["cleanup"]["run_id"], run["id"])
        self.assertEqual(self.store.runs(other), [])
        self.assertEqual(self.submissions.read_text(encoding="utf-8").splitlines(), ["wait"])
        self.assertEqual(evaluator.launcher_cleanup(original, run["id"]), receipt)
        separate_store = Store(self.root / "other-state")
        self.addCleanup(separate_store.close)
        separate = Evaluator(separate_store, separate_store.state_dir, lock_dir=self.locks)
        with self.assertRaises(CleanupUnknown) as elsewhere:
            with separate._resource(evaluator.contract(other), None):
                self.fail("A separate workspace acquired the quarantined physical resource")
        self.assertNotIn("run_id", tool_failure(elsewhere.exception)["cleanup"])

        record = {"receipt_id": receipt["receipt_id"], "terminal_status": "cancelled",
                  "evidence": "Fixture job 1 has a terminal cancellation receipt."}
        invalid = ({**record, "receipt_id": "another-receipt"}, {**record, "evidence": " "},
                   {**record, "terminal_status": "running"})
        for request in invalid:
            with self.assertRaises(ValueError):
                evaluator.launcher_cleanup(original, run["id"], request)
        with self.assertRaises(FileNotFoundError):
            evaluator.launcher_cleanup(other, run["id"], record)
        self.assertEqual(evaluator.launcher_cleanup(original, run["id"]), receipt)
        audit = evaluator.launcher_cleanup(original, run["id"], record)
        self.assertEqual(audit["status"], "released")
        self.assertEqual(audit["resolution_source"], "operator")
        self.assertEqual(evaluator.launcher_cleanup(original, run["id"], record), audit)
        self.assertEqual(evaluator.launcher_cleanup(original, run["id"]), audit)
        self.assertEqual(self.store.run(run["id"])["status"], "cleanup_unknown")
        evaluator.prepare(other)
        completed = self.run_for(other)
        self.assertTrue(completed["evidence"]["verified"])
        observed = ticket_run_view(view_runtime, other, completed["id"])
        self.assertEqual(observed["execution_checks"]["file_transfer"]["state"], "not_applicable")
        self.assertEqual(observed["execution_checks"]["cleanup"]["evidence"], "launcher_exited")
        self.assertFalse(list(self.locks.glob("*.unknown")))
        self.assertEqual(self.submissions.read_text(encoding="utf-8").splitlines(), ["wait", "pass"])

        newer = self.ticket("wait", timeout=1.0)
        with self.assertRaises(BaselineUnavailable):
            evaluator.prepare(newer)
        self.assertEqual(evaluator.launcher_cleanup(original, run["id"], record), audit)
        new_receipt = self.run_for(newer)["evidence"]["cleanup"]
        self.assertEqual(evaluator.launcher_cleanup(newer, new_receipt["run_id"]), new_receipt)

    def test_cancelled_after_spawn_remains_unknown_and_cannot_be_released_in_flight(self):
        ticket = self.ticket("wait", timeout=10)
        cancelled = threading.Event()
        errors = []

        def run():
            try:
                self.evaluator.prepare(ticket, cancelled.is_set)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not self.submissions.exists() and time.monotonic() < deadline:
                time.sleep(.025)
            self.assertTrue(self.submissions.exists())
            running = self.run_for(ticket)
            self.assertEqual(self.evaluator.launcher_cleanup(ticket, running["id"])["status"], "in_use")
            self.assertEqual(self.evaluator.resource_status(self.evaluator.contract(ticket).target), "in_use")
            marker = json.loads(next(self.locks.glob("*.unknown")).read_text(encoding="utf-8"))
            with self.assertRaisesRegex(RuntimeError, "resource lock"):
                self.evaluator.launcher_cleanup(ticket, running["id"], {"receipt_id": marker["receipt_id"],
                    "terminal_status": "cancelled", "evidence": "Fixture assertion while still running."})
        finally:
            cancelled.set()
            thread.join(timeout=12)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(errors[0], BaselineUnavailable)
        run = self.run_for(ticket)
        self.assertEqual(run["status"], "cleanup_unknown")
        self.assertEqual(run["evidence"]["cleanup"]["reason"], "launcher_cancelled")

    def test_unconfirmed_process_cleanup_is_not_treated_as_ordinary_exit(self):
        ticket = self.ticket()
        with (patch("ascendfirst.eval.WindowsJob.terminate", side_effect=OSError("fixture cleanup failed")),
              patch("ascendfirst.eval.terminate", return_value="fixture cleanup failed")):
            with self.assertRaisesRegex(BaselineUnavailable, "cleanup_unknown"):
                self.evaluator.prepare(ticket)
        run = self.run_for(ticket)
        self.assertFalse(run["evidence"]["verified"])
        self.assertEqual(run["evidence"]["cleanup"]["reason"], "process_cleanup_unconfirmed")
        self.assertEqual(run["evidence"]["stages"][0]["cleanup_error"], "fixture cleanup failed")

    def test_interrupted_after_start_keeps_a_recoverable_receipt(self):
        ticket = self.ticket("wait")

        def interrupted():
            if self.submissions.exists():
                raise RuntimeError("fixture lost contact with the launcher")
            return False

        with self.assertRaisesRegex(RuntimeError, "lost contact"):
            self.evaluator.prepare(ticket, interrupted)
        run = self.run_for(ticket)
        self.assertEqual(run["status"], "cleanup_unknown")
        receipt = self.evaluator.launcher_cleanup(ticket, run["id"])
        self.assertEqual(receipt["reason"], "launcher_completion_unconfirmed")
        self.assertEqual(receipt["receipt_id"], run["evidence"]["cleanup"]["receipt_id"])

    def test_normal_failure_and_proven_failure_to_start_do_not_quarantine(self):
        failed = self.ticket("fail")
        self.evaluator.prepare(failed)
        run = self.run_for(failed)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["evidence"]["stages"][0]["exit_code"], 17)
        self.assertEqual(run["evidence"]["cleanup"]["status"], "confirmed")

        missing = self.ticket("missing")
        with self.assertRaisesRegex(BaselineUnavailable, "environment_unavailable"):
            self.evaluator.prepare(missing)
        self.assertEqual(self.run_for(missing)["evidence"]["cleanup"]["status"], "not_started")
        self.assertFalse(list(self.locks.glob("*.unknown")))
        self.assertEqual(self.submissions.read_text(encoding="utf-8").splitlines(), ["fail"])

    def test_no_launch_on_pre_start_cancellation_and_no_release_if_audit_fails(self):
        cancelled = self.ticket()
        with self.assertRaises(InterruptedError):
            self.evaluator.prepare(cancelled, lambda: True)
        self.assertFalse(self.submissions.exists())
        self.assertFalse(list(self.locks.glob("*.unknown")))

        after_arming = self.ticket()
        cancel = threading.Event()
        write_record = self.evaluator._write_launcher_record

        def commit_then_cancel(path, record):
            write_record(path, record)
            cancel.set()

        with patch.object(self.evaluator, "_write_launcher_record", side_effect=commit_then_cancel):
            with self.assertRaises(BaselineUnavailable):
                self.evaluator.prepare(after_arming, cancel.is_set)
        stopped = self.run_for(after_arming)
        self.assertEqual(stopped["evidence"]["cleanup"]["status"], "not_started")
        self.assertFalse(self.submissions.exists())
        self.assertFalse(list(self.locks.glob("*.unknown")))

        ticket = self.ticket("wait", timeout=1.0)
        with self.assertRaises(BaselineUnavailable):
            self.evaluator.prepare(ticket)
        run = self.run_for(ticket)
        request = {"receipt_id": run["evidence"]["cleanup"]["receipt_id"], "terminal_status": "completed",
                   "evidence": "Fixture authority confirmed job completion."}
        with patch.object(self.evaluator, "_write_launcher_record", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.evaluator.launcher_cleanup(ticket, run["id"], request)
        self.assertEqual(self.evaluator.launcher_cleanup(ticket, run["id"])["status"], "unknown")

    def test_cleanup_api_requires_workspace_token_and_matches_the_run(self):
        ticket = self.ticket("wait", timeout=1.0)
        with self.assertRaises(BaselineUnavailable):
            self.evaluator.prepare(ticket)
        run = self.run_for(ticket)
        scratch_runtime = SimpleNamespace(store=self.store, evaluator=self.evaluator, memory=None, knowledge=None, providers=None)
        server = WorkspaceServer(scratch_runtime, port=0, web_dir=self.root)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        path = f"/api/tickets/{ticket}/runs/{run['id']}/launcher-cleanup"

        def request(method, expected_status, *, body=None, authenticated=False):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {"Content-Type": "application/json"}
            if authenticated:
                headers[TOKEN_HEADER] = server.token
            try:
                connection.request(method, path, json.dumps(body) if body is not None else None, headers=headers)
                response = connection.getresponse()
                data = json.loads(response.read())
                self.assertEqual(response.status, expected_status, data)
                return data
            finally:
                connection.close()

        receipt = request("GET", 200, authenticated=True)
        fields = {"receipt_id": receipt["receipt_id"], "terminal_status": "completed", "evidence": "Fixture terminal event."}
        request("GET", 403)
        request("POST", 403, body=fields)
        request("POST", 400, body={**fields, "receipt_id": "wrong"}, authenticated=True)
        self.assertEqual(request("POST", 200, body=fields, authenticated=True)["status"], "released")
