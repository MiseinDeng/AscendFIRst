import math
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.eval import CleanupUnknown, ExecutionTrace, execution
from ascendfirst.ssh_lifecycle import observe_group, supervised_command


class SshLifecycleTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "source").mkdir()
        self.contract = SimpleNamespace(target={"type": "ssh", "host": "test.invalid", "route_digest": "pinned"})
        patch_route = patch("ascendfirst.eval.ssh_route", return_value="pinned")
        self.route = patch_route.start()
        self.addCleanup(patch_route.stop)
        self.result = {}
        self.calls = []
        self.cancelled = False

    def remote(self, args, cwd, timeout, cancel=None, **options):
        command = args[-1]
        self.calls.append((command, timeout, cancel))
        result = {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False, "cancelled": False}
        if command.startswith("mktemp -d "):
            result["stdout"] = command.split()[-1].replace("XXXXXXXX", "deadbeef") + "\n"
        elif token := re.search(r"ascendfirst-cleanup:[a-z0-9-]+", command):
            self.assertIn("/.ssh-run.*", command)
            result["stdout"] = token.group() + "\n"
        elif token := re.search(r"ascendfirst-group:[a-z0-9-]+", command):
            result.update(self.result)
            result["stderr"] = result["stderr"].replace("TOKEN", token.group())
        return result

    def test_deadline_and_cancel_are_checked_before_resolving_route(self):
        for deadline, cancelled in [(time.time() - 1, False), (math.inf, True)]:
            with self.subTest(cancelled=cancelled), patch("ascendfirst.eval.run_command") as run:
                trace = ExecutionTrace("ssh")
                with self.assertRaises(OSError), execution(self.contract, self.root, lambda: cancelled, deadline, trace):
                    self.fail("A closed execution entered the SSH context")
                self.assertEqual(trace.cleanup["status"], "not_started")
                self.route.assert_not_called()
                run.assert_not_called()

    def test_cancelled_before_payload_gets_independent_workspace_cleanup(self):
        trace = ExecutionTrace("ssh")
        with patch("ascendfirst.eval.run_command", side_effect=self.remote):
            with execution(self.contract, self.root, lambda: self.cancelled, trace=trace) as (_, invoke, _):
                self.cancelled = True
                result = invoke("sleep 100", 30)
                self.assertTrue(result["cancelled"])
                self.assertFalse(result["started"])
                self.assertFalse(any("ascendfirst-group:" in call[0] for call in self.calls))
        self.assertEqual(self.calls[-1][1:], (10, None))
        self.assertEqual(trace.cleanup["status"], "confirmed")

    def test_remote_timeout_with_receipt_can_release_resource(self):
        self.result = {"exit_code": 124, "stderr": "build output\nTOKEN timed_out 124\n"}
        trace = ExecutionTrace("ssh")
        with patch("ascendfirst.eval.run_command", side_effect=self.remote):
            with execution(self.contract, self.root, None, trace=trace) as (_, invoke, _):
                result = invoke("build", math.inf)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["stderr"], "build output")
        self.assertEqual(result["cleanup_mode"], "ssh_process_group")
        self.assertEqual(self.calls[-2][1], 300)
        self.assertEqual(trace.cleanup["status"], "confirmed")

    def test_setup_failure_is_known_to_have_no_payload(self):
        self.result = {"exit_code": 125, "stderr": "setsid unavailable\n\nTOKEN not_started 125\n"}
        trace = ExecutionTrace("ssh")
        with patch("ascendfirst.eval.run_command", side_effect=self.remote):
            with execution(self.contract, self.root, None, trace=trace) as (_, invoke, _):
                result = invoke("build", 10)
        self.assertEqual(result["cleanup_mode"], "ssh_not_started")
        self.assertIn("setsid unavailable", result["stderr"])
        self.assertFalse(self.calls[-1][0].startswith("flock"))
        self.assertEqual(trace.cleanup["status"], "confirmed")

    def test_disconnect_or_missing_receipt_stays_unknown_after_workspace_cleanup(self):
        for result in [{"exit_code": 255, "stderr": "\nTOKEN exited 0\n"}, {"exit_code": 0}, {"timed_out": True}]:
            with self.subTest(result=result), patch("ascendfirst.eval.run_command", side_effect=self.remote):
                trace = ExecutionTrace("ssh")
                self.result = result
                with self.assertRaises(CleanupUnknown), execution(self.contract, self.root, None, trace=trace) as (_, invoke, _):
                    invoke("build", 5)
                self.assertIn("ascendfirst-cleanup:", self.calls[-1][0])
                self.assertEqual(trace.cleanup["status"], "unknown")


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(tool) for tool in ("setsid", "flock", "ps")),
                     "requires Linux process groups in the local test environment")
class LocalProcessGroupTests(unittest.TestCase):
    def test_timeout_and_normal_exit_reap_same_group_children_only(self):
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            unrelated = subprocess.Popen(["sleep", "30"], start_new_session=True)
            try:
                for wait, expected in [("wait", 124), ("exit 7", 7)]:
                    with self.subTest(wait=wait):
                        child = directory / "child.pid"
                        token = "process-group-test"
                        payload = (f"sleep 30 & printf '%s\\n' \"$!\" > {shlex.quote(str(child))}; "
                                   f"printf '%s' 'stage stderr' >&2; {wait}")
                        command = supervised_command(shlex.quote(str(directory / "lock")), str(directory), payload, 2, token)
                        process = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=8)
                        result = {"exit_code": process.returncode, "stderr": process.stderr}
                        observe_group(result, token)
                        self.assertIsNone(result.get("cleanup_error"), process.stderr)
                        self.assertEqual(result["exit_code"], expected)
                        self.assertEqual(result["timed_out"], expected == 124)
                        self.assertEqual(result["stderr"], "stage stderr")
                        self.assertEqual(list(directory.glob(".ssh-run.*")), [])
                        stat = Path(f"/proc/{int(child.read_text())}/stat")
                        try:
                            state = stat.read_text().rpartition(") ")[2].split()[0]
                        except FileNotFoundError:
                            state = "Z"
                        self.assertEqual(state, "Z")
                        self.assertIsNone(unrelated.poll())
            finally:
                if unrelated.poll() is None:
                    unrelated.terminate()
                unrelated.wait(timeout=3)

    def test_stopped_leader_keeps_marker_and_does_not_notify_payload(self):
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            notice = shlex.quote(str(directory / "payload-notified"))
            payload = (f"NOTICE={notice}; trap 'touch \"$NOTICE\"' USR1; sleep 30 & child=$!; "
                       'kill -s STOP $(ps -o pgid= -p "$$"); '
                       'printf "%s" "stage stderr" >&2; wait "$child"')
            command = supervised_command(shlex.quote(str(directory / "lock")), str(directory), payload, 2, "stopped-test")
            process = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=8)
            self.assertEqual(process.returncode, 254)
            self.assertEqual(process.stderr, "stage stderr")
            self.assertFalse((directory / "payload-notified").exists())
            self.assertEqual(len(list(directory.glob(".ssh-run.*"))), 1)
