import tempfile
import unittest
from pathlib import Path

from ascendfirst.delivery import source_available
from ascendfirst.eval import VERIFIED
from ascendfirst.feedback import run_diagnostic
from ascendfirst.objectives import assess
from ascendfirst.store import Store, encode


def _digest(char):
    return char * 64


BIG_LOG = "raw repeated measurement output\n" * 3000


class RunSummaryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name) / "state")
        self.addCleanup(self.store.close)
        project = Path(root.name) / "project"
        project.mkdir()
        self.project = self.store.save_project({"root": str(project)})["id"]
        self.ticket = self.store.create_ticket(self.project, "Test a long research ticket", {
            "contract": {"target": {"type": "ssh"}, "metrics": [{"name": "latency", "direction": "min"}]},
            "criteria": {
                "accuracy": {"op": "verified"},
                "speed": {"op": "improve_percent", "metric": "latency", "value": 10},
                "cap": {"op": "at_most", "metric": "latency", "value": 90},
            },
            "execution_grant": {"baseline_source_hash": _digest("a"), "contract_digest": _digest("c")},
        }, status="running")["id"]

    def add_run(self, key, source_hash, evidence, *, ref=None, nested=False, mode="single", artifacts=()):
        manifest = {
            "source": {"kernel.asc": {"hash": source_hash, "mode": 0, "size": 120}},
            "source_dir": "recorded/path",
            "diff": BIG_LOG,
            "identity": {"source_identity": source_hash, "comparison_mode": mode},
            "contract_digest": _digest("c"),
            "observation": evidence,
            "artifacts": list(artifacts),
        }
        result = {"evidence": evidence, "diff": BIG_LOG} if nested else evidence
        self.store.write("""INSERT INTO runs(id,ticket_id,attempt_no,parent_run_id,ref_run_id,source_hash,eval_key,
                         status,units,manifest,result,created_at) VALUES (?,?,1,NULL,?,?,?,?,1,?,?,?)""",
                         (key, self.ticket, ref, source_hash, _digest("b"), evidence["status"], encode(manifest),
                          encode(result), "2026-01-01T00:00:00+00:00"))
        return key

    def select(self, baseline, champion):
        self.store.write("UPDATE tickets SET baseline_run_id=?,champion_run_id=? WHERE id=?",
                         (baseline, champion, self.ticket))
        return self.store.ticket(self.ticket)

    @staticmethod
    def observed(latency, **extra):
        return {
            "status": VERIFIED, "verified": True, "metrics": {"latency": latency},
            "comparison_context": {"device": "test device", "protocol": "timing"},
            **extra,
        }

    def test_assessment_uses_only_the_compact_observations_of_the_selected_source(self):
        baseline = self.add_run("01", _digest("a"), self.observed(100), mode="baseline")
        champion = self.add_run("02", _digest("b"), self.observed(82, promoted=True), ref=baseline)
        pair = {"samples": [
            {"a": self.observed(100, stages=[{"stdout": BIG_LOG}]), "b": self.observed(83)},
            {"a": self.observed(100), "b": self.observed(92, stages=[{"stderr": BIG_LOG}])},
        ], "reference_run_id": baseline, "mixed_directions": False, "paired_improvements": [17, 8]}
        comparison = self.add_run("03", _digest("b"), self.observed(87.5, paired=pair), ref=baseline)
        unrelated = self.add_run("04", _digest("d"), self.observed(65, paired=pair), ref=baseline)
        ticket = self.select(baseline, champion)

        by_id = {row["id"]: row for row in self.store.run_summaries(self.ticket, include_comparisons=True)}
        expected = assess(ticket, [], self.store.runs(self.ticket))
        self.assertEqual(expected["evidence_run_id"], comparison)
        self.assertEqual(next(row for row in expected["criteria"] if row["id"] == "cap")["actual"], 92)
        self.assertEqual(assess(ticket, [], list(by_id.values())), expected)
        self.assertNotIn("samples", by_id[unrelated]["evidence"]["paired"])
        self.assertNotIn("stages", by_id[comparison]["evidence"]["paired"]["samples"][0]["a"])
        self.assertIn("stdout", self.store.run(comparison)["evidence"]["paired"]["samples"][0]["a"]["stages"][0])
        for summary in self.store.run_summaries(self.ticket):
            self.assertNotIn("samples", summary["evidence"].get("paired", {}))
        self.select(baseline, unrelated)
        pinned = self.store.run_summaries(self.ticket, include_comparisons=True, comparison_run_id=champion)
        self.assertEqual(assess(ticket, [], pinned), expected)

    def test_first_qualified_repair_keeps_original_failure_proof(self):
        initial = self.add_run("01", _digest("a"), {
            "status": "failed", "verified": False,
            "stages": [{"name": "verify", "exit_code": 0, "report": {"verified": False}, "stderr": BIG_LOG}],
        }, mode="baseline")
        repair = self.add_run("02", _digest("b"), self.observed(82, performance_baseline={
            "basis": "first_qualified_repair", "initial_run_id": initial,
        }))
        ticket = self.select(repair, repair)
        observed = assess(ticket, [], self.store.run_summaries(self.ticket, include_comparisons=True))
        self.assertEqual(observed["performance_baseline"]["initial_run_id"], initial)
        self.assertEqual(observed, assess(ticket, [], self.store.runs(self.ticket)))

    def test_summary_preserves_diagnostics_source_availability_and_legacy_shapes(self):
        fail = self.add_run("01", _digest("a"), {
            "status": "failed", "verified": False, "failed_sample": 2, "failed_side": "reference",
            "stages": [{"name": "verify", "exit_code": 0, "timed_out": False, "cancelled": False,
                        "report": {"verified": False}, "report_excerpt": "case 4 failed",
                        "stdout": BIG_LOG}],
        }, artifacts=[
            {"sample": 1, "stage": "verify", "name": "stdout"},
            {"sample": 2, "stage": "verify", "name": "files/result.json"},
        ])
        probe = self.add_run("02", _digest("b"), {
            "status": "stages_passed", "verified": False, "probe": {"through_stage": "build"},
            "stages": {"build": {"exit_code": 0, "cancelled": False, "stderr": BIG_LOG}},
        }, nested=True)
        by_id = {run["id"]: run for run in self.store.run_summaries(self.ticket)}
        diagnostics = run_diagnostic(by_id[fail])
        self.assertEqual(diagnostics, run_diagnostic(self.store.run(fail)))
        self.assertEqual(diagnostics["artifacts"], ["2/verify/files/result.json"])
        self.assertEqual(diagnostics["report_excerpt"], "case 4 failed")
        self.assertEqual(by_id[probe]["evidence"]["stages"], {"build": {"exit_code": 0, "cancelled": False}})
        self.assertEqual(by_id[fail]["source_available"], source_available(self.store.run(fail)))
        self.assertFalse(by_id[probe]["source_available"])
        self.assertNotIn("source_dir", by_id[fail]["manifest"])
        self.assertNotIn(BIG_LOG, encode(by_id))
        self.assertIn(BIG_LOG, self.store.run(fail)["evidence"]["stages"][0]["stdout"])

    def test_a_recent_window_keeps_chronological_tie_breaking_and_scope(self):
        for key in ("02", "01", "03"):
            self.add_run(key, _digest("a"), self.observed(100))
        for method in (self.store.runs, self.store.run_summaries):
            self.assertEqual([row["id"] for row in method(self.ticket, limit=2)], ["02", "03"])
            self.assertEqual(method(self.ticket, limit=0), [])
            self.assertEqual(method("different ticket"), [])
            with self.assertRaises(ValueError):
                method(self.ticket, limit=-1)


if __name__ == "__main__":
    unittest.main()
