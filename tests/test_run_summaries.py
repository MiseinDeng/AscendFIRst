import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.agent import MainChatAgent, _ticket_snapshot
from ascendfirst.delivery import source_available
from ascendfirst.eval import VERIFIED
from ascendfirst.feedback import run_diagnostic
from ascendfirst.objectives import assess
from ascendfirst.store import Store, encode
from ascendfirst.tickets import Tickets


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
        self.runtime = SimpleNamespace(store=self.store, complete=lambda *_: None, _redact=lambda text: text)
        self.runtime.tickets_service = self.service = Tickets(self.runtime)

    def add_run(self, key, source_hash, evidence, *, ref=None, nested=False, mode="single", artifacts=(), padding=BIG_LOG):
        manifest = {
            "source": {"kernel.asc": {"hash": source_hash, "mode": 0, "size": 120}},
            "source_dir": "recorded/path",
            "diff": padding,
            "identity": {"source_identity": source_hash, "comparison_mode": mode},
            "contract_digest": _digest("c"),
            "observation": evidence,
            "artifacts": list(artifacts),
        }
        result = {"evidence": evidence, "diff": padding} if nested else evidence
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

    def test_focused_status_keeps_old_qualifying_paired_evidence_and_counts_all_runs(self):
        padding = "old sources and logs" * 200
        baseline = self.add_run("000-baseline", _digest("a"), self.observed(100), mode="baseline")
        champion = self.add_run("001-champion", _digest("b"), self.observed(86), ref=baseline)
        draft = self.add_run("002-draft", _digest("f"), self.observed(91))
        pair = {"reference_run_id": baseline, "samples": [{"a": self.observed(100), "b": self.observed(80)}]}
        accepted = self.add_run("003-pair", _digest("b"), self.observed(80, paired=pair), ref=baseline, nested=True)
        wrong_context = self.observed(78, comparison_context={"device": "other device"})
        bad_pair = {**pair, "samples": [{"a": self.observed(100), "b": wrong_context}]}
        for i in range(18):
            self.add_run(f"100-pair-{i:02}", _digest("b"), self.observed(78, paired=bad_pair), ref=baseline, padding=padding)
        for i in range(100):
            self.add_run(f"200-other-{i:03}", _digest("d"), self.observed(79), padding=padding)
        self.add_run("300-probe", _digest("f"), self.observed(55, status="stages_passed", probe={"through_stage": "check"}),
                     padding=padding)
        self.add_run("301-stale", _digest("f"), self.observed(51, status="stale"), padding=padding)
        latest = self.add_run("302-running", _digest("f"), self.observed(49, status="running"), padding=padding)
        self.select(baseline, champion)
        self.store.write("UPDATE runs SET units=4 WHERE id=?", (accepted,))
        self.store.write("INSERT INTO deliveries VALUES (?, ?, 1, ?, ?, ?, ?)",
                         ("delivery", self.ticket, champion, _digest("e"), "{}", "2026-01-01T00:00:00+00:00"))
        full = self.service.detail(self.ticket)
        self.assertEqual(full["assessment"]["evidence_run_id"], accepted)
        self.assertEqual(self.store.latest_draft_run_id(self.ticket, _digest("f")), draft)

        summaries = self.store.run_summaries
        decoded = []

        def observe(ticket_id, **options):
            result = summaries(ticket_id, **options)
            decoded.extend(row["id"] for row in result)
            return result

        with patch.object(self.store, "run_summaries", side_effect=observe):
            status = MainChatAgent(self.runtime).read_ticket(self.ticket, status_only=True)
        self.assertEqual(status, _ticket_snapshot(status["ticket"], {**full, "delivery_count": len(full["deliveries"])}))
        self.assertEqual(status["latest_run"]["id"], latest)
        self.assertEqual(status["delivery_count"], 1)
        self.assertEqual(status["consumed"], full["consumed"])
        self.assertIn(accepted, decoded)
        self.assertNotIn("200-other-001", decoded)
        self.assertLess(len(decoded), 40)
        decision = self.service.decision_detail(self.ticket)
        self.assertEqual(decision["assessment"], full["assessment"])
        self.assertEqual(decision["consumed"], full["consumed"])
        self.assertEqual(decision["last_delivery"], full["last_delivery"])
        self.assertEqual({r["id"] for r in decision["runs"]}, {baseline, champion, latest})
        with_draft = self.service.decision_detail(self.ticket, draft_hash=_digest("f"))
        self.assertEqual({r["id"] for r in with_draft["runs"]}, {baseline, champion, latest, draft})
        self.assertEqual(with_draft["assessment"], full["assessment"])

    def put_to_sleep(self, *, reason="no_new_evidence", snapshot=None):
        detail = snapshot or self.service.decision_detail(self.ticket)
        progress = {"wait_reason": reason, "retry_at": 10**10, **self.service._wait_snapshot(detail)}
        self.store.write("UPDATE cycles SET progress=? WHERE ticket_id=?", (encode(progress), self.ticket))
        self.store.write("UPDATE tickets SET status='queued' WHERE id=?", (self.ticket,))

    def assert_sleeping(self):
        self.assertIsNone(self.service._claim(self.ticket)[1])
        self.assertGreater(self.service._queue_head()["wake"], 0)

    def test_closed_out_of_order_and_before_settlement_is_observed_once(self):
        self.add_run("baseline", _digest("a"), self.observed(100), mode="baseline")
        self.select("baseline", "baseline")
        self.add_run("pending", _digest("a"), self.observed(91, status="running"))
        self.add_run("later", _digest("a"), self.observed(100))
        detail = self.service.decision_detail(self.ticket)
        self.assertEqual(detail["_wait_cursor"]["wait_running"], ["pending"])
        self.store.write("UPDATE runs SET status=?,result=? WHERE id='pending'", (VERIFIED, encode(self.observed(91))))
        self.put_to_sleep(snapshot=detail)
        self.assertEqual(self.service._queue_head()["wake"], 0)
        self.assertIsNotNone(self.service._claim(self.ticket)[1])

    def test_same_result_outside_window_and_duplicate_batch_stay_asleep_without_polling_history(self):
        self.add_run("001", _digest("a"), self.observed(100), mode="baseline")
        self.select("001", "001")
        self.add_run("002", _digest("c"), self.observed(91))
        for i in range(50):
            self.add_run(f"old-{i}", _digest("b"), self.observed(i), padding="")
        self.put_to_sleep()
        self.add_run("repeat", _digest("c"), self.observed(91), nested=True)
        self.add_run("repeat2", _digest("c"), self.observed(91))
        self.add_run("probe", _digest("d"), self.observed(77, probe={"through_stage": "test"}))
        with patch.object(self.service, "_observations", side_effect=AssertionError("full history")):
            self.assert_sleeping()
            with patch.object(self.store, "run_summaries", side_effect=AssertionError("no new run")):
                self.assert_sleeping()
                self.assert_sleeping()
            self.add_run("changed", _digest("c"), self.observed(90))
            self.assertIsNotNone(self.service._claim(self.ticket)[1])

    def test_old_wait_is_upgraded_once_and_anchors_compare_sources_not_receipt_ids(self):
        self.add_run("a", _digest("a"), self.observed(100), mode="baseline")
        self.add_run("alias", _digest("a"), self.observed(100))
        self.add_run("b", _digest("b"), self.observed(80))
        self.select("a", "a")
        self.put_to_sleep(snapshot=self.service.detail(self.ticket))
        self.store.write("UPDATE cycles SET progress=json_remove(progress,'$.wait_running') WHERE ticket_id=?",
                         (self.ticket,))
        with patch.object(self.service, "_observations", wraps=self.service._observations) as reads:
            self.assert_sleeping()
            self.assert_sleeping()
            self.assertEqual(reads.call_count, 1)
        self.select("a", "alias")
        self.assertEqual(self.service._queue_head()["wake"], 0)
        self.assert_sleeping()
        self.select("a", "b")
        self.assertIsNotNone(self.service._claim(self.ticket)[1])

    def test_remeasurement_checks_the_exact_values_after_index_lookup(self):
        self.add_run("baseline", _digest("a"), self.observed(100), mode="baseline")
        self.select("baseline", "baseline")
        for i in range(100):
            self.add_run(f"old-{i}", _digest("b"), self.observed(i), padding="")
        prefix = {"extended-" + "x" * 180: 42}
        first = self.observed(0, metrics={**prefix, "tail": 8})
        self.add_run("previous", _digest("b"), first, padding="")
        self.put_to_sleep()
        self.add_run("duplicate", _digest("b"), first, nested=True, padding="")
        decoded = []
        summaries = self.store.run_summaries

        def read(*args, **kwargs):
            rows = summaries(*args, **kwargs)
            decoded.extend(r["id"] for r in rows)
            return rows

        with patch.object(self.store, "run_summaries", side_effect=read):
            self.assert_sleeping()
            self.assertIn("previous", decoded)
            self.assertLess(len(decoded), 12)
        changed = self.observed(0, metrics={**prefix, "tail": 7})
        self.add_run("changed", _digest("b"), changed, padding="")
        self.assertIsNotNone(self.service._claim(self.ticket)[1])

    def test_dependency_wait_preserves_reference_failure_and_coarse_comparison_semantics(self):
        self.add_run("a", _digest("a"), self.observed(100), mode="baseline")
        self.select("a", "a")
        failure = {"status": "failed", "failed_side": "reference", "verified": False,
                   "paired": {"reference_run_id": "a"}, "stages": [{"name": "verify", "exit_code": 1}]}
        self.add_run("b", _digest("b"), failure, ref="a")
        self.put_to_sleep(reason="work_dependency")
        self.add_run("c", _digest("c"), failure, ref="a")
        self.add_run("a-repeat", _digest("a"), self.observed(97))
        self.assert_sleeping()
        with patch.object(self.store, "run_summaries", side_effect=AssertionError("no new run")):
            self.assert_sleeping()
        self.add_run("d", _digest("d"), {**failure, "failed_side": "candidate"}, ref="a")
        self.assertIsNotNone(self.service._claim(self.ticket)[1])

    def test_focused_repair_proof_rejects_an_older_verified_original_with_measurement_issues(self):
        initial = self.add_run("001-failed", _digest("a"), {
            "status": "failed", "verified": False, "stages": [{"exit_code": 1}],
        }, mode="baseline")
        repair = self.add_run("002-repair", _digest("b"), self.observed(82, performance_baseline={
            "basis": "first_qualified_repair", "initial_run_id": initial,
        }))
        self.select(repair, repair)
        for i in range(20):
            self.add_run(f"003-later-{i:02}", _digest("c"), self.observed(75), padding="")
        self.assertEqual(self.service.focused_detail(self.ticket)["assessment"]["initial_run_id"], initial)
        self.add_run("000-before", _digest("a"), self.observed(101, measurement_issues=["unusable timing"]), nested=True)
        with patch.object(self.store, "run_summaries", wraps=self.store.run_summaries) as summaries:
            focused = self.service.focused_detail(self.ticket)
        full = self.service.detail(self.ticket)
        self.assertNotIn("performance_baseline", focused["assessment"])
        self.assertEqual(focused["assessment"], full["assessment"])
        self.assertEqual(summaries.call_count, 3)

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
