import hashlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from ascendfirst import delivery as archives
from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import (Evaluator, Probe, ProjectContract, compare_paired, device_lock, publish_snapshot,
                              run_command, safe_path, terminate)
from ascendfirst.feedback import ToolProblem, run_diagnostic
from ascendfirst.store import Store


class SnapshotPublicationTests(unittest.TestCase):
    def test_transient_windows_errors_retry_the_same_move_and_other_errors_propagate(self):
        with tempfile.TemporaryDirectory() as temporary:
            source, target = Path(temporary) / "staged", Path(temporary) / "draft"
            source.mkdir()
            for code, attempts in ((5, 4), (32, 4), (33, 4), (3, 1), (None, 1)):
                with self.subTest(code=code):
                    failure = PermissionError("rename fixture")
                    if code is not None:
                        failure.winerror = code
                    with (patch.object(Path, "rename", side_effect=failure) as rename,
                          patch("ascendfirst.eval.time.sleep") as delay,
                          self.assertRaises(PermissionError) as caught):
                        publish_snapshot(source, target)
                    self.assertIs(caught.exception, failure)
                    self.assertEqual(rename.call_count, attempts)
                    self.assertEqual(delay.call_count, attempts - 1)
                    self.assertTrue(source.is_dir())
                    self.assertFalse(target.exists())

    def test_retry_preserves_a_destination_created_while_waiting(self):
        with tempfile.TemporaryDirectory() as temporary:
            source, target = Path(temporary) / "staged", Path(temporary) / "draft"
            source.mkdir()
            failure = PermissionError("sharing violation fixture")
            failure.winerror = 32

            def publish_during_wait(_):
                target.mkdir()
                (target / "original.txt").write_text("keep me", encoding="utf-8")

            with (patch.object(Path, "rename", side_effect=failure) as rename,
                  patch("ascendfirst.eval.time.sleep", side_effect=publish_during_wait),
                  self.assertRaises(FileExistsError)):
                publish_snapshot(source, target)
            rename.assert_called_once()
            self.assertEqual((target / "original.txt").read_text(encoding="utf-8"), "keep me")
            self.assertTrue(source.is_dir())


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ascendfirst eval ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project with spaces"
        self.root.mkdir()
        self.store = Store(Path(temporary.name) / "state")
        self.addCleanup(self.store.close)
        self.evaluator = Evaluator(self.store, self.store.state_dir)
        self.project = self.store.save_project({"root": str(self.root)})
        self.kernel = self.root / "ref_my_kernel.py"
        self.kernel.write_text("SPEED = 100\n", encoding="utf-8")
        (self.root / "reference.txt").write_text("private reference\n", encoding="utf-8")
        (self.root / "probe.py").write_text('''
import json, sys
from pathlib import Path
from ref_my_kernel import SPEED
assert Path("reference.txt").read_text().strip() == "private reference"
Path(sys.argv[1]).write_text(json.dumps({
    "verified": True, "metrics": {"throughput_gflops": SPEED, "peak_mem_mb": 1536},
    "clocks": {"device": 10, "host": 20},
}))
''', encoding="utf-8")
        self.data = {
            "writable": ["ref_my_kernel.py", "src/**/*.txt"],
            "stages": {"my-check-and-measure": {
                "command": ["{python}", "{source_dir}/probe.py", "{result_path}"], "verify": True,
            }},
            "metrics": [{"name": "throughput_gflops", "unit": "GFLOPS", "direction": "max"},
                        {"name": "peak_mem_mb", "unit": "MiB", "direction": "min"}],
        }

    def ticket(self, goal="保持接口不变"):
        contract = ProjectContract.from_dict(self.data, self.root)
        contract.save()
        grant = ExecutionGrant.freeze(contract, {"max_evals": 10, "max_physical_runs": 60}, exclude=self.store.state_dir)
        return self.store.create_ticket(self.project["id"], goal, {"execution_grant": grant.as_dict()}, status="running")["id"]

    def test_checkout_publishes_after_transient_windows_rename_failure(self):
        ticket = self.ticket()
        real_rename = Path.rename
        checkouts = []

        def rename(source, target):
            if source.name == "checkout":
                checkouts.append((source, target))
                if len(checkouts) == 1:
                    problem = PermissionError("Windows access denied fixture")
                    problem.winerror = 5
                    raise problem
            return real_rename(source, target)

        with patch.object(Path, "rename", new=rename):
            draft = self.evaluator.prepare(ticket)
        self.assertEqual(len(checkouts), 2)
        self.assertEqual(checkouts[0], checkouts[1])
        self.assertEqual((draft / self.kernel.name).read_bytes(), self.kernel.read_bytes())
        self.assertEqual(len(self.store.runs(ticket)), 1)

    def test_developer_can_instrument_one_build_without_touching_the_draft_or_claiming_a_win(self):
        self.data["stages"] = {
            "inspect": {"command": ["{python}", "-c", "from ref_my_kernel import SPEED; print(SPEED)"]},
            **self.data["stages"]}
        self.data["acceptance"] = {"paired_pairs": 2}
        ticket_id = self.ticket()
        draft = self.evaluator.prepare(ticket_id)
        (draft / self.kernel.name).write_text("SPEED = 120\n", encoding="utf-8")
        before = self.store.ticket(ticket_id)
        original = self.evaluator._draft_origin(before)
        probe = Probe("inspect", {self.kernel.name: "SPEED = 999\n"})
        measured = self.evaluator.evaluate(ticket_id, probe=probe)
        self.assertEqual(measured["status"], "stages_passed")
        self.assertIsNone(run_diagnostic(measured))
        self.assertFalse(archives.source_available(measured))
        step, = measured["evidence"]["stages"]
        self.assertEqual((step["name"], step["stdout"].strip()), ("inspect", "999"))
        full = self.evaluator.evaluate(ticket_id, probe=Probe("my-check-and-measure", probe.files))
        self.assertTrue(full["evidence"]["stages"][-1]["report"]["verified"])
        self.assertEqual(full["evidence"]["metrics"]["throughput_gflops"], 999)
        for result in (measured, full):
            self.assertFalse(result["evidence"]["verified"])
            self.assertFalse(result["evidence"]["promoted"])
            self.assertIsNone(result["ref_run_id"])
            self.assertEqual(result["units"], 1)
        self.assertEqual(self.store.ticket(ticket_id), before)
        self.assertEqual(self.evaluator._draft_origin(before), original)
        self.assertEqual((draft / self.kernel.name).read_text(), "SPEED = 120\n")
        self.assertEqual(self.kernel.read_text(), "SPEED = 100\n")
        for blocked in (Probe("missing", {}), Probe("inspect", {"reference.txt": ""}),
                        Probe("inspect", {"../outside": ""}), Probe("inspect", {self.kernel.name: 0})):
            with self.subTest(probe=blocked), self.assertRaises(ToolProblem):
                self.evaluator.evaluate(ticket_id, probe=blocked)
        self.assertEqual(len(self.store.runs(ticket_id)), 3)
        actual = self.evaluator.evaluate(ticket_id)
        self.assertEqual(actual["units"], 4)
        self.assertEqual(actual["evidence"]["metrics"]["throughput_gflops"], 120)
        self.assertEqual(self.store.ticket(ticket_id)["champion_run_id"], actual["id"])

    def test_baseline_paired_champion_and_zip(self):
        self.data["acceptance"] = {"paired_pairs": 6, "comparison_anchor": "baseline", "max_metric": {"peak_mem_mb": 2048},
                                   "min_improvement_percent": 20}
        ticket_id = self.ticket()
        author = self.evaluator.prepare(ticket_id)
        baseline = self.store.ticket(ticket_id)["baseline_run_id"]
        self.assertEqual(self.store.ticket(ticket_id)["champion_run_id"], baseline)
        (author / self.kernel.name).write_text("SPEED = 150\n", encoding="utf-8")
        result = self.evaluator.evaluate(ticket_id, "baseline")
        self.assertEqual(self.store.ticket(ticket_id)["champion_run_id"], result["id"])
        self.assertEqual(len(self.store.runs(ticket_id)), 2)
        self.assertEqual(self.evaluator.evaluate(ticket_id)["id"], result["id"])
        self.assertEqual(len(self.store.runs(ticket_id)), 2)
        pairing = result["evidence"]["paired"]
        self.assertEqual([pair["order"] for pair in pairing["samples"]], ["AB", "BA"] * 3)
        self.assertEqual(pairing["median_improvement_percent"], 50)
        self.assertEqual(pairing["confidence_interval_95"], [50, 50])
        self.assertEqual(pairing["sign_p_value"], 0.03125)
        self.assertEqual(pairing["samples"][0]["b"]["stages"][0]["report"]["clocks"]["device"], 10)
        prepared = archives.prepare(self.store, self.store.ticket(ticket_id))
        with self.assertRaises(KeyError):
            self.evaluator.export_delivery_zip(ticket_id)
        with self.store.transaction() as db:
            published, _ = prepared.publish(db, self.store.ticket(ticket_id, db=db))
        content = self.evaluator.export_delivery_zip(ticket_id)
        self.assertEqual(hashlib.sha256(content).hexdigest(), published["digest"])
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            self.assertEqual(archive.read(f"source/{self.kernel.name}"), (author / self.kernel.name).read_bytes())
            self.assertIn(b"+SPEED = 150", archive.read("champion.diff"))
            delivery = json.loads(archive.read("evaluation.json"))
            self.assertEqual(delivery["ticket"]["goal"], "保持接口不变")
            for record in (delivery["champion"], delivery["champion"]["manifest"], delivery["manifest"]):
                self.assertEqual(record["source_dir"], "source")
            exported_manifest = {**result["manifest"], "source_dir": "source"}
            self.assertEqual(delivery["manifest"], exported_manifest)
            self.assertEqual(delivery["champion"], {**result, "manifest": exported_manifest, "source_dir": "source"})
        self.assertEqual(self.store.run(result["id"]), result)
        self.assertEqual(self.kernel.read_text(encoding="utf-8"), "SPEED = 100\n")

    def test_protected_changes_before_and_during_eval(self):
        probe = self.root / "probe.py"
        probe.write_text(probe.read_text(encoding="utf-8") + '\nif SPEED == 200:\n    Path("reference.txt").unlink()\n',
                         encoding="utf-8")
        ticket_id = self.ticket()
        author = self.evaluator.prepare(ticket_id)
        baseline = self.store.ticket(ticket_id)["champion_run_id"]
        (author / self.kernel.name).write_text("SPEED = 200\n", encoding="utf-8")
        during = self.evaluator.evaluate(ticket_id)
        self.assertEqual(during["evidence"]["status"], "protected_changed")
        (author / "reference.txt").write_text("tampered\n", encoding="utf-8")
        before = self.evaluator.evaluate(ticket_id)
        self.assertEqual(before["evidence"]["status"], "protected_changed")
        self.assertFalse(before["evidence"]["stages"])
        self.assertEqual(self.store.ticket(ticket_id)["champion_run_id"], baseline)

    def test_exit_zero_is_not_reference_verification(self):
        self.data["stages"]["my-check-and-measure"]["command"] = ["{python}", "-c", "pass"]
        ticket = self.ticket()
        self.evaluator.prepare(ticket)
        recorded = self.store.run(self.store.ticket(ticket)["baseline_run_id"])
        self.assertEqual(recorded["evidence"]["stages"][0]["exit_code"], 0)
        self.assertEqual(recorded["evidence"]["status"], "stages_passed")
        self.assertIsNone(self.store.ticket(ticket)["champion_run_id"])

    def test_changed_champion_snapshot_does_not_change_frozen_delivery(self):
        ticket = self.ticket()
        author = self.evaluator.prepare(ticket)
        champion = self.store.run(self.store.ticket(ticket)["champion_run_id"])
        package = archives.prepare(self.store, self.store.ticket(ticket))
        with self.store.transaction() as db:
            package.publish(db, self.store.ticket(ticket, db=db))
        original = self.evaluator.export_delivery_zip(ticket)
        (Path(champion["source_dir"]) / self.kernel.name).write_text("SPEED = 999\n", encoding="utf-8")
        self.assertEqual(self.evaluator.export_delivery_zip(ticket), original)
        (author / self.kernel.name).write_text("SPEED = 120\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "recorded source hash"):
            self.evaluator.evaluate(ticket, "champion")

    def test_scoped_globs_and_resolved_paths(self):
        contract = ProjectContract.from_dict(self.data, self.root)
        self.assertTrue(contract.allows("src/top.txt"))
        self.assertTrue(contract.allows("src/nested/top.txt"))
        self.assertFalse(contract.allows("other/src/top.txt"))
        self.assertFalse(contract.allows("reference.txt"))
        with self.assertRaises(ValueError):
            safe_path(self.root, "../outside.txt")


class ProcessAndPairTests(unittest.TestCase):
    def test_initializing_a_new_lock_cannot_race_a_status_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "first.lock"
            path.touch()
            with device_lock(path, inspect=True):
                with self.assertRaises(InterruptedError):
                    with device_lock(path, cancel=lambda: True):
                        self.fail("cancelled owner entered the critical section")
                self.assertEqual(path.stat().st_size, 0)
            with device_lock(path):
                with self.assertRaises(BlockingIOError):
                    with device_lock(path, inspect=True):
                        self.fail("observer entered during evaluation")
            self.assertEqual(path.read_bytes(), b"\0")

    def test_device_locks_exclude_and_cancel_waiters(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "device.lock"
            entering, acquired, cancel = (threading.Event() for _ in range(3))

            def compete():
                entering.set()
                try:
                    with device_lock(path, cancel.is_set):
                        acquired.set()
                except InterruptedError:
                    pass

            with device_lock(path):
                worker = threading.Thread(target=compete)
                worker.start()
                self.assertTrue(entering.wait(2))
                self.assertFalse(acquired.wait(0.15))
                cancel.set()
                worker.join(2)
                self.assertFalse(worker.is_alive())
            cancel.clear()
            with device_lock(path):
                self.assertFalse(acquired.is_set())

    def test_timeout_kills_process_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "escaped"
            ready = Path(tmp) / "started"
            child = f"import time; from pathlib import Path; time.sleep(1); Path({str(marker)!r}).touch()"
            parent = (f"import subprocess, sys, time; from pathlib import Path; "
                      f"subprocess.Popen([sys.executable, '-c', {child!r}]); Path({str(ready)!r}).touch(); time.sleep(5)")
            final = run_command([sys.executable, "-c", parent], tmp, timeout=0.6)
            self.assertTrue(final["timed_out"])
            self.assertTrue(ready.is_file())
            self.assertEqual(final["cleanup_mode"], "windows_job" if os.name == "nt" else "posix_process_group")
            self.assertNotIn("cleanup_error", final)
            threading.Event().wait(0.9)
            self.assertFalse(marker.exists())

    def test_windows_requests_tree_cleanup(self):
        process = Mock(pid=12345)
        process.poll.return_value = None
        taskkill = subprocess.CompletedProcess([], 1, b"", b"access denied")
        with patch("ascendfirst.eval.os.name", "nt"), patch("ascendfirst.eval.subprocess.run", return_value=taskkill) as run:
            self.assertEqual(terminate(process), "access denied")
        self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "12345", "/T", "/F"])
        process.kill.assert_called_once()

    def test_pair_order_and_overflow(self):
        order = []

        def measure(side, value):
            order.append(side)
            return {"status": "independent_reference_verified", "verified": True, "metrics": {"rate": value}}

        stats = compare_paired(lambda: measure("A", 1e-300), lambda: measure("B", 1e300), 6, "rate", True)
        self.assertEqual(order, list("ABBA" * 3))
        self.assertTrue(math.isfinite(stats["median_improvement_percent"]))
        self.assertTrue(math.isfinite(stats["samples"][0]["log_ratio"]))
        self.assertEqual(stats["sign_p_value"], 0.03125)
