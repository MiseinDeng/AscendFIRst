"""Performance provenance from actual evaluator runs in a local CPU fixture."""

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from ascendfirst import delivery
from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import VERIFIED, Evaluator, ProjectContract
from ascendfirst.objectives import assess
from ascendfirst.store import Store


RUNNER = """
import json, sys
from pathlib import Path

implementation = Path("implementation.txt").read_text(encoding="utf-8").strip()
if not implementation:
    result = {"verified": False, "error": "No initial implementation"}
elif implementation == "missing-timer":
    result = {"verified": True}
else:
    result = {"verified": True, "metrics": {"latency": int(implementation)}}
Path(sys.argv[1]).write_text(json.dumps(result), encoding="utf-8")
"""


class FirstPerformanceBaselineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.project = root / "project"
        self.project.mkdir()
        (self.project / "runner.py").write_text(RUNNER, encoding="utf-8")
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=root / "locks")
        self.project_id = self.store.save_project({"root": str(self.project)})["id"]

    def start(self, implementation):
        self.edit(self.project, implementation)
        contract = ProjectContract.from_dict({
            "writable": ["implementation.txt"],
            "stages": {"verify": {"command": ["{python}", "{source_dir}/runner.py", "{result_path}"]}},
            "metrics": [{"name": "latency", "direction": "min"}],
            "acceptance": {"require_verify": True, "paired_pairs": 1, "comparison_anchor": "baseline"},
        }, self.project)
        contract.save()
        grant = ExecutionGrant.freeze(contract, {"max_evals": 10, "max_physical_runs": 20})
        ticket = self.store.create_ticket(self.project_id, "Improve latency from the first working implementation", {
            "contract": contract.as_dict(),
            "execution_grant": grant.as_dict(),
            "criteria": {"gain": {"metric": "latency", "op": "improve_percent", "value": 10}},
        }, status="running")
        return ticket["id"], self.evaluator.prepare(ticket["id"])

    def edit(self, root, data):
        (root / "implementation.txt").write_text(data, encoding="utf-8")

    def test_first_qualified_implementation_is_fixed_before_comparing_later_drafts(self):
        ticket_id, draft = self.start("")
        initial_id = self.store.ticket(ticket_id)["baseline_run_id"]
        self.assertEqual(self.store.run(initial_id)["status"], "failed")

        self.edit(draft, "100")
        first = self.evaluator.evaluate(ticket_id)
        self.assertEqual(first["status"], VERIFIED)
        self.assertEqual(first["evidence"]["performance_baseline"],
                         {"basis": "first_qualified_repair", "initial_run_id": initial_id})
        self.assertEqual(self.store.ticket(ticket_id)["baseline_run_id"], first["id"])

        self.edit(draft, "80")
        winner = self.evaluator.evaluate(ticket_id)
        self.assertEqual(winner["ref_run_id"], first["id"])
        self.assertTrue(winner["evidence"]["promoted"])
        ticket = self.store.ticket(ticket_id)
        report = assess(ticket, [], self.store.runs(ticket_id))
        self.assertEqual(report["status"], "met")
        self.assertEqual(report["criteria"][0]["actual"], 20)
        self.assertEqual(report["initial_run_id"], initial_id)
        self.assertEqual(report["performance_baseline"]["run_id"], first["id"])

        prepared = delivery.prepare(self.store, ticket)
        with zipfile.ZipFile(io.BytesIO(self.store.read_object(prepared.manifest["hash"]))) as archive:
            frozen = json.loads(archive.read("evaluation.json"))
            self.assertEqual(frozen["initial"]["id"], initial_id)
            self.assertEqual(frozen["baseline"]["id"], first["id"])
            self.assertEqual(frozen["champion"]["id"], winner["id"])
            self.assertTrue(any(name.startswith("initial/artifacts/") for name in archive.namelist()))
            self.assertTrue(any(name.startswith("baseline/artifacts/") for name in archive.namelist()))
        with self.assertRaises(ValueError):
            self.evaluator.remeasure_baseline(ticket_id, use_draft=True)
        self.assertEqual(self.store.ticket(ticket_id)["baseline_run_id"], first["id"])

    def test_explicit_draft_remeasurement_can_establish_first_qualified_implementation(self):
        ticket_id, draft = self.start("")
        initial_id = self.store.ticket(ticket_id)["baseline_run_id"]
        self.edit(draft, "100")
        first = self.evaluator.remeasure_baseline(ticket_id, use_draft=True)
        self.assertEqual(first["evidence"]["performance_baseline"],
                         {"basis": "first_qualified_repair", "initial_run_id": initial_id})
        self.assertEqual(self.store.ticket(ticket_id)["baseline_run_id"], first["id"])
        report = assess(self.store.ticket(ticket_id), [], self.store.runs(ticket_id))
        self.assertEqual(report["status"], "unmet")  # The first implementation has no 10% gain over itself.
        self.assertEqual(report["performance_baseline"]["basis"], "first_qualified_repair")

    def test_correct_source_with_missing_timer_cannot_be_replaced_as_the_baseline(self):
        ticket_id, draft = self.start("missing-timer")
        initial_id = self.store.ticket(ticket_id)["baseline_run_id"]
        initial = self.store.run(initial_id)
        self.assertEqual(initial["status"], VERIFIED)
        self.assertTrue(initial["evidence"]["measurement_issues"])
        self.edit(draft, "80")
        with self.assertRaises(ValueError):
            self.evaluator.remeasure_baseline(ticket_id, use_draft=True)
        self.assertEqual(self.store.ticket(ticket_id)["baseline_run_id"], initial_id)
        self.assertIsNone(self.store.ticket(ticket_id)["champion_run_id"])


if __name__ == "__main__":
    unittest.main()
