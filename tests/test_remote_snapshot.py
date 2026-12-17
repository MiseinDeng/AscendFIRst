"""An operator author can recover their local work across remote evaluation failures."""

import io
import json
import re
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ascendfirst import delivery
from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import Evaluator, ProjectContract, manifest, source_identity
from ascendfirst.probe_status import execution_checks
from ascendfirst.store import Store


KERNEL = "kernel.txt"
CONTEXT = {"device": "simulated-ssh-worker", "protocol": "operator-evaluation-test"}


class RemoteSnapshotTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / KERNEL).write_bytes(b"100")
        (self.project / "runner.py").write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "ns = int(Path('kernel.txt').read_text())\n"
            f"context = {CONTEXT!r}\n"
            "Path(sys.argv[1]).write_text(json.dumps({"
            "'verified': ns > 0, 'metrics': {'latency_ns': ns}, 'comparison_context': context}))\n",
            encoding="utf-8",
        )
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=self.root / "resource-locks")
        project = self.store.save_project({"root": str(self.project)})
        contract = ProjectContract.from_dict({
            "writable": [KERNEL],
            "trusted_execution": ["runner.py"],
            "target": {"type": "ssh", "host": "ssh-double.invalid", "resource_id": "test-worker"},
            "stages": {"measure": {
                "command": ["{python}", "{source_dir}/runner.py", "{result_path}"], "verify": True,
            }},
            "metrics": [{"name": "latency_ns", "direction": "min"}],
            "acceptance": {"min_improvement_percent": 5},
        }, self.project)
        contract.save()
        grant = ExecutionGrant.freeze(
            contract, {"max_evals": 10, "max_physical_runs": 10}, exclude=self.store.state_dir,
        )
        self.ticket = self.store.create_ticket(project["id"], "Make the operator faster", {
            "execution_grant": grant.as_dict(),
        }, status="running")["id"]
        self.uploads = []
        self.fault = None
        self.stage_runs = 0
        self.last_report = None
        ssh = patch("ascendfirst.eval.run_command", side_effect=self.remote)
        ssh.start()
        self.addCleanup(ssh.stop)
        self.draft = self.evaluator.prepare(self.ticket)
        (self.draft / KERNEL).write_bytes(b"85")
        self.champion = self.evaluator.evaluate(self.ticket)
        self.assertTrue(self.champion["evidence"]["promoted"])
        self.before = self.store.ticket(self.ticket)
        package = delivery.prepare(self.store, self.before)
        with self.store.transaction() as db:
            self.published = package.publish(db, self.store.ticket(self.ticket, db=db))[0]
        self.original_zip = self.evaluator.export_delivery_zip(self.ticket, self.published["id"])
        self.baseline = self.store.run(self.before["baseline_run_id"])

    def remote(self, command, directory, timeout, cancel=None, **options):
        self.assertEqual(command[0], "ssh")
        shell = command[-1]
        result = {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False, "cancelled": False}
        if shell.startswith("mktemp -d "):
            result["stdout"] = shell.split(maxsplit=2)[2].removesuffix("XXXXXXXX") + "deadbeef\n"
            return result
        if shell.startswith("tar -xmf - "):
            with tarfile.open(fileobj=options["stdin"], mode="r:") as archive:
                uploaded = {member.name: archive.extractfile(member).read() for member in archive if member.isfile()}
            self.uploads.append(uploaded)
            if self.fault:
                # Resolve the durable copy independently of the shorter staging directory.
                running, = [r for r in self.store.runs(self.ticket) if r["status"] == "running"]
                frozen = self.store.state_dir / "tickets" / self.ticket / "runs" / running["id"] / "source"
                self.assertTrue(frozen.is_dir())
                self.assertNotEqual(frozen, Path(directory) / "source")
                self.assertEqual(source_identity(manifest(frozen)), running["source_hash"])
                self.assertNotEqual(frozen, self.draft)
                self.assertEqual((frozen / KERNEL).read_bytes(), b"70")
                self.assertEqual((self.draft / KERNEL).read_bytes(), b"70")
                self.assertEqual(uploaded["source/" + KERNEL], b"70")
                self.assertEqual(uploaded["source/runner.py"], (self.project / "runner.py").read_bytes())
                self.assertEqual(self.store.ticket(self.ticket)["champion_run_id"], self.champion["id"])
            if self.fault == "upload_disconnect":
                result.update(exit_code=255, stderr="connection lost after archive upload")
            return result
        if shell.startswith("tar -cf - "):
            if self.fault == "result_disconnect":
                return {**result, "exit_code": 255, "stderr": "connection lost while retrieving results"}
            if self.fault == "missing_workspace":
                return {**result, "exit_code": 2, "stderr": "remote temporary directory no longer exists"}
            entries = dict(self.uploads[-1])
            if self.fault == "changed_source":
                entries["source/" + KERNEL] = b"4"
            entries["stages/measure/result.json"] = json.dumps(self.last_report).encode()
            with tarfile.open(fileobj=options["stdout"], mode="w") as archive:
                for name, data in entries.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))
            return result
        if "ascendfirst-cleanup:" in shell:
            if self.fault in {"upload_disconnect", "result_disconnect"}:
                return {**result, "exit_code": 255, "stderr": "remote cleanup could not be reached"}
            result["stdout"] = re.search(r"ascendfirst-cleanup:[a-z0-9-]+", shell).group() + "\n"
            return result
        token = re.search(r"ascendfirst-group:[a-z0-9-]+", shell).group()
        result["stderr"] = f"\n{token} exited 0\n"
        if "mkdir -p" in shell:
            return result
        if "runner.py" in shell:
            self.stage_runs += 1
            operator = self.uploads[-1]["source/" + KERNEL]
            self.last_report = {
                "verified": True,
                "metrics": {"latency_ns": 4 if self.fault == "changed_source" else int(operator)},
                "comparison_context": CONTEXT,
            }
            return result
        if "result.json" in shell and "cat " in shell:
            return {**result, "stdout": json.dumps(self.last_report)}
        self.fail(f"Unexpected simulated SSH operation: {shell}")

    def evaluate_fault(self, fault, expected_status):
        (self.draft / KERNEL).write_bytes(b"70")
        self.fault = fault
        uploads_before, stages_before = len(self.uploads), self.stage_runs
        failed = self.evaluator.evaluate(self.ticket)
        self.assertEqual(len(self.uploads), uploads_before + 1)
        self.assertEqual(self.stage_runs, stages_before + (fault != "upload_disconnect"))
        self.assertEqual(failed["status"], expected_status)
        self.assertFalse(failed["evidence"]["verified"])
        self.assertFalse(failed["evidence"]["promoted"])
        frozen = Path(failed["source_dir"])
        self.assertEqual((frozen / KERNEL).read_bytes(), b"70")
        self.assertEqual(failed["source_hash"], source_identity(manifest(frozen)))
        self.assertEqual((self.draft / KERNEL).read_bytes(), b"70")
        self.assertEqual((self.project / KERNEL).read_bytes(), b"100")
        self.assertEqual((Path(self.baseline["source_dir"]) / KERNEL).read_bytes(), b"100")
        self.assertEqual((Path(self.champion["source_dir"]) / KERNEL).read_bytes(), b"85")
        after = self.store.ticket(self.ticket)
        self.assertEqual(after["baseline_run_id"], self.baseline["id"])
        self.assertEqual(after["champion_run_id"], self.champion["id"])
        exported = self.evaluator.export_delivery_zip(self.ticket, self.published["id"])
        self.assertEqual(exported, self.original_zip)
        with zipfile.ZipFile(io.BytesIO(exported)) as archive:
            self.assertEqual(archive.read("source/" + KERNEL), b"85")
            old_report = json.loads(archive.read("artifacts/1/measure/files/result.json"))
            self.assertEqual(old_report["metrics"]["latency_ns"], 85)
        return failed

    def test_connection_lost_after_upload_keeps_local_work_and_old_delivery(self):
        failed = self.evaluate_fault("upload_disconnect", "cleanup_unknown")
        observed = execution_checks("ssh", failed["evidence"], status=failed["status"])
        self.assertEqual(observed["connection"]["evidence"], "evaluation_workspace_response")
        self.assertEqual(observed["file_transfer"]["upload"]["state"], "unknown")
        self.assertEqual(observed["cleanup"]["state"], "unknown")

    def test_connection_lost_after_execution_does_not_publish_the_candidate(self):
        failed = self.evaluate_fault("result_disconnect", "cleanup_unknown")
        self.assertTrue(failed["evidence"]["stages"][0]["report"]["verified"])
        observed = execution_checks("ssh", failed["evidence"], status=failed["status"])
        self.assertEqual(observed["file_transfer"]["upload"]["state"], "verified")
        self.assertEqual(observed["file_transfer"]["download"]["state"], "unknown")
        self.assertEqual(observed["workload"]["evidence"], "stage_report_present_without_verified_evaluation")

    def test_disappearing_work_directory_leaves_a_local_draft_that_can_be_resumed(self):
        failed = self.evaluate_fault("missing_workspace", "environment_unavailable")
        self.assertTrue(failed["evidence"]["stages"][0]["report"]["verified"])
        resumed = self.store.advance_attempt(self.ticket, status="running")
        self.store.write("UPDATE cycles SET progress=? WHERE ticket_id=? AND attempt_no=?", (
            json.dumps({"resumed_from_attempt": self.before["attempt_no"],
                        "draft_parent_run_id": self.champion["id"]}),
            self.ticket, resumed["attempt_no"],
        ))
        with patch("ascendfirst.eval.run_command", side_effect=AssertionError("Resume tried to contact SSH")):
            restored = self.evaluator.prepare(self.ticket)
        self.assertNotEqual(restored, self.draft)
        self.assertEqual((restored / KERNEL).read_bytes(), b"70")
        self.assertEqual(manifest(restored), manifest(self.draft))

    def test_returned_changes_to_a_writable_source_invalidate_the_received_measurement(self):
        failed = self.evaluate_fault("changed_source", "snapshot_changed")
        self.assertEqual(failed["evidence"]["stages"][0]["report"]["metrics"]["latency_ns"], 4)


if __name__ == "__main__":
    unittest.main()
