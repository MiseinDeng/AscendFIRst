import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import EvaluationBlocked, Evaluator, Probe, ProjectContract, VERIFIED, run_snapshot
from ascendfirst.evidence import ticket_run_view
from ascendfirst.store import Store


RUNNER = """
import json, os, sys
from pathlib import Path

plan = Path(os.environ["AF_TEST_PLAN"])
pending = json.loads(plan.read_text(encoding="utf-8"))
report = pending.pop(0)
plan.write_text(json.dumps(pending), encoding="utf-8")
if report.get("status") is None:
    report.update(verified=True, metrics={"latency": int(Path("kernel.txt").read_text(encoding="utf-8"))})
result = Path(sys.argv[1])
result.write_text(json.dumps(report), encoding="utf-8")
result.with_name("test-evidence.json").write_text(json.dumps({"original": report}), encoding="utf-8")
"""


def observation(*, device="fixture-device", toolchain="fixture-v1", cases="fixture-cases", protocol="AB"):
    return {"comparison_context": {
        "environment": {"device": device, "toolchain": toolchain}, "inputs": cases, "protocol": protocol,
    }}


class ComparisonContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.project = root / "source"
        self.project.mkdir()
        self.plan = root / "test-observations.json"
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=root / "locks")
        self.project_id = self.store.save_project({"root": str(self.project)})["id"]
        (self.project / "kernel.txt").write_text("100", encoding="utf-8")
        (self.project / "runner.py").write_text(RUNNER, encoding="utf-8")
        self.data = {
            "writable": ["kernel.txt"],
            "trusted_execution": ["runner.py"],
            "target": {"type": "local", "environment_fingerprint": "configured-declaration",
                       "env": {"AF_TEST_PLAN": str(self.plan)}},
            "stages": {"verify": {"command": ["{python}", "{source_dir}/runner.py", "{result_path}"],
                                  "verify": True, "artifacts": ["test-evidence.json"]}},
            "metrics": [{"name": "latency", "direction": "min"}],
            "acceptance": {"require_verify": True, "require_comparison_context": True, "paired_pairs": 2},
        }

    def ticket(self, observations):
        self.plan.write_text(json.dumps(observations), encoding="utf-8")
        contract = ProjectContract.from_dict(self.data, self.project)
        contract.save()
        grant = ExecutionGrant.freeze(contract, {"max_evals": 10, "max_physical_runs": 30},
                                      exclude=self.store.state_dir)
        return self.store.create_ticket(self.project_id, "Reduce latency", {"execution_grant": grant.as_dict()},
                                        status="running")["id"]

    def edit(self, draft, value):
        (draft / "kernel.txt").write_text(str(value), encoding="utf-8")

    def read(self, ticket, run=None, **kwargs):
        runtime = SimpleNamespace(store=self.store, evaluator=self.evaluator, _redact=str)
        return ticket_run_view(runtime, ticket, run, **kwargs)

    def test_measurement_and_conditions_are_frozen_and_artifacts_stay_lazy(self):
        self.data["metrics"][0]["unit"] = "us"
        self.data.update(input_set=[{"n": 1024}], repeat_spec={"warmups": 2, "repeats": 5})
        observed = observation(cases="n1024")
        observed["comparison_context"]["environment"]["password"] = "not-for-previews"
        ticket = self.ticket([observed])
        self.evaluator.prepare(ticket)
        run_id = self.store.ticket(ticket)["baseline_run_id"]
        run = self.store.run(run_id)
        saved = self.store.state_dir / "tickets" / ticket / "runs" / run_id / "manifest.json"
        header = run["manifest"]["measurement"]
        self.assertEqual(header, json.loads(saved.read_text(encoding="utf-8"))["measurement"])
        self.assertEqual(header["schema_version"], 1)
        self.data["metrics"][0]["unit"] = "ms"
        self.data["input_set"] = [{"n": 512}]
        ProjectContract.from_dict(self.data, self.project).save()
        with patch.object(self.store, "read_object", side_effect=AssertionError("loaded file bytes")):
            index = self.read(ticket)["runs"][0]
            detail = self.read(ticket, run_id)
        self.assertEqual(index["metric_units"], {"latency": "us"})
        self.assertEqual(index["metrics"], {"latency": 100})
        self.assertEqual(detail["kind"], "formal")
        self.assertEqual(detail["primary_metric"], "latency")
        self.assertEqual(detail["directions"], {"latency": "min"})
        self.assertEqual(detail["metric_units"], index["metric_units"])
        declared = detail["conditions"]["declared"]
        self.assertEqual(declared["input_set"], [{"n": 1024}])
        self.assertEqual(declared["repeat_spec"], self.data["repeat_spec"])
        self.assertEqual(detail["conditions"]["reported"]["inputs"], "n1024")
        self.assertNotIn("not-for-previews", str(detail["conditions"]))
        self.assertNotIn("AF_TEST_PLAN", str(detail["conditions"]))
        raw = self.read(ticket, run_id, artifact="1/verify/files/result.json")
        self.assertEqual(json.loads(raw["content"])["metrics"], index["metrics"])

        # Legacy runs can inherit the matching grant, never the live project or an unrelated grant.
        self.store.write("UPDATE runs SET manifest=json_remove(manifest,'$.measurement') WHERE id=?", (run_id,))
        self.assertEqual(self.read(ticket)["runs"][0]["metric_units"], index["metric_units"])
        self.store.write("UPDATE runs SET manifest=json_remove(manifest,'$.contract_digest') WHERE id=?", (run_id,))
        self.assertEqual(self.read(ticket)["runs"][0]["metric_units"], {"latency": None})
        legacy = self.read(ticket, run_id)
        self.assertNotIn("input_set", legacy["conditions"]["declared"])
        self.assertEqual(legacy["metric_units"], {"latency": None})

    def test_interrupted_diagnostic_keeps_its_kind_and_cannot_promote(self):
        ticket = self.ticket([observation()])
        self.evaluator.prepare(ticket)
        champion = self.store.ticket(ticket)["champion_run_id"]
        with patch("ascendfirst.eval.run_snapshot", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.evaluator.evaluate(ticket, probe=Probe("verify", {}))
        index = self.read(ticket, kind="probe")["runs"]
        self.assertEqual(len(index), 1)
        self.assertEqual(index[0]["status"], "failed")
        detail = self.read(ticket, index[0]["run_id"])
        self.assertEqual(detail["kind"], "probe")
        self.assertFalse(detail["evidence"]["verified"])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], champion)

    def test_unit_conflict_preserves_the_report_without_claiming_a_speedup(self):
        self.data["metrics"][0]["unit"] = "us"
        wrong = {**observation(), "metric_units": {"latency": "ms"}}
        ticket = self.ticket([observation(), observation(), wrong, wrong, observation()])
        draft = self.evaluator.prepare(ticket)
        champion = self.store.ticket(ticket)["champion_run_id"]
        self.edit(draft, 2)
        result = self.evaluator.evaluate(ticket)
        detail = self.read(ticket, result["id"])
        self.assertTrue(detail["evidence"]["verified"])
        self.assertEqual(detail["evidence"]["metrics"]["latency"], 2)
        self.assertEqual(detail["metric_units"], {"latency": "ms"})
        self.assertEqual(detail["conditions"]["declared"]["metric_units"], {"latency": "us"})
        self.assertIn("contract specifies 'us'", str(detail["evidence"]["measurement_issues"]))
        self.assertIsNone(detail["evidence"]["paired"]["median_improvement_percent"])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], champion)

    def test_script_units_without_a_declared_unit_follow_the_checkpoint(self):
        same = {**observation(), "metric_units": {"latency": "custom"}}
        ticket = self.ticket([same] * 5)
        draft = self.evaluator.prepare(ticket)
        self.edit(draft, 75)
        result = self.evaluator.evaluate(ticket)
        self.assertTrue(result["evidence"]["promoted"])
        self.assertEqual(self.read(ticket)["runs"][0]["metric_units"], {"latency": "custom"})

    def test_mixed_candidate_units_are_retained_per_sample_but_not_averaged(self):
        us = {**observation(), "metric_units": {"latency": "us"}}
        ms = {**observation(), "metric_units": {"latency": "ms"}}
        ticket = self.ticket([us, us, us, ms, ms])
        draft = self.evaluator.prepare(ticket)
        self.edit(draft, 1)
        run = self.evaluator.evaluate(ticket)
        evidence = run["evidence"]
        self.assertTrue(evidence["verified"])
        self.assertNotIn("latency", evidence["metrics"])
        self.assertNotIn("missing_metrics", evidence)
        self.assertEqual([s["b"]["unit_overrides"]["latency"] for s in evidence["paired"]["samples"]], ["us", "ms"])
        self.assertIn("cannot aggregate latency", str(evidence["measurement_issues"]))
        self.assertFalse(evidence["promoted"])

    def test_missing_environment_keeps_no_baseline_and_can_retry(self):
        unavailable = {"status": "environment_unavailable", "verified": False, "error": "missing installed SDK",
                       "metrics": {"latency": 1}}
        ticket = self.ticket([unavailable, observation()])
        with self.assertRaisesRegex(EvaluationBlocked, "environment_unavailable"):
            self.evaluator.prepare(ticket)
        self.assertIsNone(self.store.ticket(ticket)["baseline_run_id"])
        blocked = self.store.run(self.store.one("SELECT id FROM runs WHERE ticket_id=?", (ticket,))["id"])
        self.assertEqual(blocked["evidence"]["error"], "missing installed SDK")
        self.assertFalse(blocked["evidence"]["metrics"])
        saved = next(item for item in blocked["manifest"]["artifacts"] if item["name"] == "files/test-evidence.json")
        self.assertEqual(json.loads(self.store.object_path(saved["hash"]).read_bytes())["original"], unavailable)
        self.evaluator.prepare(ticket)
        self.assertTrue(self.store.ticket(ticket)["baseline_run_id"])

    def test_matching_each_other_does_not_override_the_agreed_timing_protocol(self):
        self.data["measurement_protocol"] = "sync-v2"
        ok = observation(protocol={"id": "sync-v2", "warmups": 20, "cache": {"eviction": "no"}})
        wrong = observation(protocol={"id": "sync-v1", "warmups": 0})
        ticket = self.ticket([ok] + [wrong] * 4)
        draft = self.evaluator.prepare(ticket)
        initial = self.store.ticket(ticket)["champion_run_id"]
        self.assertIsNotNone(initial)
        self.edit(draft, 60)
        run = self.evaluator.evaluate(ticket, "baseline")
        self.assertTrue(run["evidence"]["verified"])
        self.assertIsNone(run["evidence"]["paired"]["median_improvement_percent"])
        self.assertIn("differs from the project contract", str(run["evidence"]["measurement_issues"]))
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], initial)

    def test_observed_timing_settings_are_required_when_frozen(self):
        self.data["measurement_protocol"] = {"id": "sync", "cache": {"bytes": 1024}, "warmups": 2}
        for value in (None, {"id": "sync", "cache": {"bytes": 0}, "warmups": 2},
                      {"id": "sync", "cache": {"bytes": 1024}, "warmups": 0}):
            with self.subTest(protocol=value):
                ticket = self.ticket([observation(protocol=value)])
                self.evaluator.prepare(ticket)
                self.assertIsNone(self.store.ticket(ticket)["champion_run_id"])

    def test_declared_environment_cannot_supply_missing_observations(self):
        for unsupported in ({}, {"comparison_context": {}}, {"comparison_context": ["device"]}):
            with self.subTest(unsupported=unsupported):
                ticket = self.ticket([unsupported])
                self.evaluator.prepare(ticket)
                detail = self.store.ticket(ticket)
                self.assertIsNone(detail["champion_run_id"])
                initial = self.store.run(detail["baseline_run_id"])
                self.assertEqual(initial["status"], VERIFIED)
                self.assertTrue(any("no observed comparison context" in issue
                                    for issue in initial["evidence"]["measurement_issues"]))
                with self.assertRaisesRegex(ValueError, "remeasure_baseline"):
                    self.evaluator.evaluate(ticket)

    def test_fresh_abba_runs_are_comparable_without_reusing_historical_environment(self):
        changed = observation(device="after-restart")
        ticket = self.ticket([observation(), *([changed] * 8)])
        draft = self.evaluator.prepare(ticket)
        reference = self.store.ticket(ticket)["baseline_run_id"]
        self.edit(draft, 80)
        first = self.evaluator.evaluate(ticket, "baseline")
        self.assertTrue(first["evidence"]["promoted"])
        self.assertEqual(first["ref_run_id"], reference)
        context = first["evidence"]["comparison_context"]
        self.assertEqual(context, changed["comparison_context"])
        self.assertEqual(first["evidence"]["paired"]["median_improvement_percent"], 20.0)
        samples = first["evidence"]["paired"]["samples"]
        self.assertEqual([row["order"] for row in samples], ["AB", "BA"])
        self.assertTrue(all(row[side]["comparison_context"] == context for row in samples for side in ("a", "b")))
        replay = self.evaluator.evaluate(ticket, "baseline")
        self.assertNotEqual(replay["id"], first["id"])
        self.assertEqual(replay["eval_key"], first["eval_key"])
        self.assertEqual(replay["units"], 4)
        self.assertEqual(json.loads(self.plan.read_text(encoding="utf-8")), [])

    def test_repeating_the_exact_implementation_does_not_win_against_itself_by_noise(self):
        ticket = self.ticket([observation() for _ in range(5)])
        self.evaluator.prepare(ticket)
        initial = self.store.ticket(ticket)["champion_run_id"]
        original = self.store.run(initial)
        with patch("ascendfirst.eval.run_snapshot", wraps=run_snapshot) as sample:
            def noisy(*args, **kwargs):
                report = run_snapshot(*args, **kwargs)
                report["metrics"]["latency"] = (100, 75, 75, 100)[sample.call_count - 1]
                return report
            sample.side_effect = noisy
            repeat = self.evaluator.evaluate(ticket, "baseline")
        self.assertEqual(repeat["source_hash"], original["source_hash"])
        self.assertEqual(repeat["units"], 4)
        self.assertAlmostEqual(repeat["evidence"]["paired"]["median_improvement_percent"], 25)
        self.assertFalse(repeat["evidence"]["promoted"])
        self.assertIn("same source", repeat["evidence"]["promotion_issues"][0])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], initial)

    def test_mixed_observations_invalidate_whole_pairing_and_preserve_raw_results(self):
        initial = observation()
        changed = observation(protocol="different-clock")
        # Individual AB and BA sides agree. The two pairs were made with different protocols.
        ticket = self.ticket([initial, initial, initial, changed, changed])
        draft = self.evaluator.prepare(ticket)
        initial_id = self.store.ticket(ticket)["champion_run_id"]
        self.edit(draft, 80)
        result = self.evaluator.evaluate(ticket)
        evidence = result["evidence"]
        self.assertTrue(evidence["verified"])
        self.assertFalse(evidence["promoted"])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], initial_id)
        self.assertEqual(evidence["paired"]["valid_pairs"], 0)
        self.assertIsNone(evidence["paired"]["median_improvement_percent"])
        self.assertTrue(any("different observed comparison conditions" in issue
                            for issue in evidence["measurement_issues"]))
        self.assertEqual(evidence["paired"]["samples"][1]["a"]["comparison_context"], changed["comparison_context"])
        conditions = self.read(ticket, result["id"])["conditions"]
        self.assertTrue(conditions["comparison_context_unconfirmed"])
        self.assertIsNone(conditions["reported"])
        originals = [row for row in result["manifest"]["artifacts"] if row["name"] == "files/test-evidence.json"]
        self.assertEqual(len(originals), 4)

    def test_pair_with_observed_device_drift_between_control_and_candidate_cannot_promote(self):
        a, b = observation(), observation(device="other-fixture")
        ticket = self.ticket([a, a, b, b, a])
        draft = self.evaluator.prepare(ticket)
        self.edit(draft, 50)
        result = self.evaluator.evaluate(ticket)
        self.assertEqual(result["evidence"]["paired"]["valid_pairs"], 0)
        self.assertFalse(result["evidence"]["promoted"])

    def test_historical_champion_is_not_compared_across_conditions(self):
        self.data["acceptance"]["comparison_anchor"] = "baseline"
        a, b = observation(), observation(cases="another-fixture-input-set")
        ticket = self.ticket([a, *([a] * 4), *([b] * 4)])
        draft = self.evaluator.prepare(ticket)
        self.edit(draft, 90)
        incumbent = self.evaluator.evaluate(ticket)
        self.assertTrue(incumbent["evidence"]["promoted"])
        self.edit(draft, 70)
        challenger = self.evaluator.evaluate(ticket)
        self.assertFalse(challenger["evidence"]["promoted"])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], incumbent["id"])
        self.assertEqual(challenger["evidence"]["paired"]["valid_pairs"], 2)
        self.assertEqual(challenger["evidence"]["paired"]["median_improvement_percent"], 30.0)
        self.assertIn("Recorded champion has different observed comparison conditions",
                      challenger["evidence"]["promotion_issues"])

    def test_unpaired_candidate_requires_the_historical_reference_conditions(self):
        self.data["acceptance"]["paired_pairs"] = 0
        ticket = self.ticket([observation(), observation(toolchain="fixture-v2")])
        draft = self.evaluator.prepare(ticket)
        baseline = self.store.ticket(ticket)["baseline_run_id"]
        self.edit(draft, 60)
        result = self.evaluator.evaluate(ticket)
        self.assertFalse(result["evidence"]["promoted"])
        self.assertEqual(result["ref_run_id"], baseline)
        self.assertIn("Recorded reference has different observed comparison conditions",
                      result["evidence"]["promotion_issues"])


if __name__ == "__main__":
    unittest.main()
