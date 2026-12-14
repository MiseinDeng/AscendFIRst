"""Reusing recorded objects does not weaken snapshot integrity."""

import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ascendfirst import delivery, store as storage
from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import Evaluator, ProjectContract, VERIFIED


class ObjectReuseTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = storage.Store(self.root / "state")
        self.addCleanup(self.store.close)

    def test_existing_bytes_and_known_source_are_verified_without_a_temporary_write(self):
        data = b"same file contents"
        source = self.root / "copy"
        source.write_bytes(data)
        obj = self.store.put_object(data)
        expected = obj["hash"]
        with patch.object(storage, "NamedTemporaryFile", side_effect=AssertionError("Unexpected object write")):
            self.assertEqual(self.store.put_object(data), obj)
            self.assertEqual(self.store.put_object(source, expected_hash=expected), obj)
            source.write_bytes(b"evil file contents")
            with self.assertRaisesRegex(storage.StoreError, "source.*expected hash"):
                self.store.put_object(source, expected_hash=expected)
            self.assertEqual(self.store.read_object(expected), data)

            source.write_bytes(data)
            self.store.object_path(expected).write_bytes(b"evil file contents")
            for value in (data, source):
                with self.subTest(input=type(value).__name__):
                    with self.assertRaisesRegex(storage.StoreError, "Stored object failed integrity verification"):
                        self.store.put_object(value, expected_hash=expected)
            self.assertEqual(self.store.object_path(expected).read_bytes(), b"evil file contents")

    def test_missing_object_with_wrong_expected_hash_does_not_publish_any_bytes(self):
        source = self.root / "copy"
        source.write_bytes(b"changed")
        expected = hashlib.sha256(b"frozen").hexdigest()
        with self.assertRaisesRegex(storage.StoreError, "source.*expected hash"):
            self.store.put_object(source, expected_hash=expected)
        self.assertEqual(list(self.store.objects_dir.iterdir()), [])

    def test_evaluation_reuses_files_but_preserves_local_snapshots_and_delivery(self):
        root = self.root / "project"
        root.mkdir()
        static = b"immutable test inputs"
        (root / "cases.bin").write_bytes(static)
        (root / "kernel.txt").write_text("100", encoding="utf-8")
        contract = ProjectContract.from_dict({
            "writable": ["kernel.txt"],
            "stages": {"verify": {"command": ["{python}", "-c", "pass"], "verify": True}},
            "metrics": [{"name": "latency_ns", "direction": "min"}],
        }, root)
        contract.save()
        grant = ExecutionGrant.freeze(contract, {"max_evals": 4, "max_physical_runs": 4}, exclude=self.store.state_dir)
        project = self.store.save_project({"root": str(root)})
        ticket = self.store.create_ticket(project["id"], "Reduce latency", {
            "execution_grant": grant.as_dict(),
        }, status="running")["id"]
        evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=self.root / "locks")

        def sample(_contract, snapshot, _sealed, _directory, _cancel, _deadline, preserve, *, on_start):
            self.assertTrue(on_start())
            preserve("verify", "stdout", b"stable checker output")
            return {"status": VERIFIED, "verified": True, "metrics": {
                "latency_ns": float((snapshot / "kernel.txt").read_text(encoding="utf-8")),
            }, "stages": []}

        with patch("ascendfirst.eval.run_snapshot", side_effect=sample):
            draft = evaluator.prepare(ticket)
            before = self.store.ticket(ticket)
            baseline = self.store.run(before["baseline_run_id"])
            (draft / "kernel.txt").write_text("80", encoding="utf-8")
            with patch.object(storage, "NamedTemporaryFile", wraps=storage.NamedTemporaryFile) as put:
                winner = evaluator.evaluate(ticket)
            self.assertEqual(put.call_count, 1)
            self.assertTrue(winner["evidence"]["promoted"])

            original = Path(baseline["source_dir"])
            selected = Path(winner["source_dir"])
            self.assertEqual((original / "kernel.txt").read_bytes(), b"100")
            self.assertEqual((selected / "kernel.txt").read_bytes(), b"80")
            self.assertEqual((selected / "cases.bin").read_bytes(), static)
            self.assertEqual(winner["manifest"]["source"]["cases.bin"], baseline["manifest"]["source"]["cases.bin"])
            with zipfile.ZipFile(io.BytesIO(delivery.candidate_zip(self.store, winner))) as archive:
                self.assertEqual(archive.read("source/cases.bin"), static)
                self.assertEqual(archive.read("source/kernel.txt"), b"80")

            package = delivery.prepare(self.store, self.store.ticket(ticket))
            with self.store.transaction() as db:
                published, _ = package.publish(db, self.store.ticket(ticket, db=db))
            old_archive = evaluator.export_delivery_zip(ticket, published["id"])
            self.store.object_path(winner["manifest"]["source"]["cases.bin"]["hash"]).write_bytes(b"corrupt")
            (draft / "kernel.txt").write_text("70", encoding="utf-8")
            with self.assertRaisesRegex(storage.StoreError, "Stored object failed integrity verification"):
                evaluator.evaluate(ticket)
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], winner["id"])
        self.assertEqual(self.store.runs(ticket)[-1]["status"], "failed")
        self.assertEqual((draft / "kernel.txt").read_bytes(), b"70")
        self.assertEqual((selected / "cases.bin").read_bytes(), static)
        self.assertEqual(evaluator.export_delivery_zip(ticket, published["id"]), old_archive)


if __name__ == "__main__":
    unittest.main()
