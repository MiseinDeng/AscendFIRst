import hashlib
import io
import json
import re
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ascendfirst import delivery
from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import (VERIFIED, CleanupUnknown, EvaluationBlocked, Evaluator, ProjectContract, evaluation_identity,
                             measurement_issues, run_snapshot)
from ascendfirst.feedback import tool_failure
from ascendfirst.runtime import Runtime
from ascendfirst.store import Store


class EvaluatorInvariantTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=self.root / "resource-locks")
        self.project = self.store.save_project({"root": str(self.project_root)})
        (self.project_root / "candidate.txt").write_text("100", encoding="utf-8")
        (self.project_root / "runner.py").write_text(
            r'''
import json, sys
from pathlib import Path
value = int(Path("candidate.txt").read_text())
result = Path(sys.argv[1])
result.with_name("trace.bin").write_bytes(b"\x00\xff")
result.write_text(json.dumps({"verified": value > 0, "metrics": {"latency": value}}))
print("measured", value)
sys.stdout.buffer.write(b"\xff")
''', encoding="utf-8")
        self.contract = {"writable": ["**"], "trusted_execution": ["runner.py"],
                         "stages": {"measure": {"command": ["{python}", "{source_dir}/runner.py", "{result_path}"],
                                                "verify": True, "artifacts": ["trace.bin"]}},
                         "metrics": [{"name": "latency", "direction": "min"}],
                         "acceptance": {"min_improvement_percent": 5}}

    def ticket(self, physical=30):
        contract = ProjectContract.from_dict(self.contract, self.project_root)
        contract.save()
        grant = ExecutionGrant.freeze(contract, {"max_evals": 15, "max_physical_runs": physical},
                                      exclude=self.store.state_dir)
        return self.store.create_ticket(self.project["id"], "Reduce latency", {"execution_grant": grant.as_dict()},
                                        status="running")

    @staticmethod
    def write(draft, value):
        (draft / "candidate.txt").write_text(str(value), encoding="utf-8")

    def test_anchor_counterexample_and_physical_cost(self):
        self.contract["acceptance"]["paired_pairs"] = 1
        ticket = self.ticket()["id"]
        draft = self.evaluator.prepare(ticket)
        self.write(draft, 90)
        champion = self.evaluator.evaluate(ticket, "champion")
        self.assertTrue(champion["evidence"]["promoted"])
        self.write(draft, 89)
        old_ref = self.evaluator.evaluate(ticket, "baseline")
        new_ref = self.evaluator.evaluate(ticket, "champion")
        self.assertEqual(old_ref["source_hash"], new_ref["source_hash"])
        self.assertNotEqual(old_ref["eval_key"], new_ref["eval_key"])
        self.assertAlmostEqual(old_ref["evidence"]["paired"]["median_improvement_percent"], 11)
        self.assertAlmostEqual(new_ref["evidence"]["paired"]["median_improvement_percent"], 100 / 90)
        self.assertFalse(old_ref["evidence"]["promoted"])
        self.assertFalse(new_ref["evidence"]["promoted"])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], champion["id"])
        self.assertEqual(self.evaluator.evaluate(ticket, "champion")["id"], new_ref["id"])
        self.assertEqual([run["units"] for run in self.store.runs(ticket)], [1, 2, 2, 2])

    def test_failed_baseline_unpaired_repair(self):
        (self.project_root / "candidate.txt").write_text("0", encoding="utf-8")
        self.contract["acceptance"]["paired_pairs"] = 1
        self.contract["acceptance"]["comparison_anchor"] = "baseline"
        ticket = self.ticket()["id"]
        draft = self.evaluator.prepare(ticket)
        baseline = self.store.ticket(ticket)
        self.assertIsNotNone(baseline["baseline_run_id"])
        self.assertIsNone(baseline["champion_run_id"])
        self.write(draft, 90)
        repaired = self.evaluator.evaluate(ticket)
        self.assertNotIn("paired", repaired["evidence"])
        self.assertTrue(repaired["evidence"]["promoted"])
        self.assertEqual(repaired["evidence"]["performance_baseline"]["initial_run_id"], baseline["baseline_run_id"])
        with self.assertRaisesRegex(ValueError, "incomplete evidence"):
            self.evaluator.remeasure_baseline(ticket, use_draft=True)
        self.assertEqual(self.store.ticket(ticket)["baseline_run_id"], repaired["id"])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], repaired["id"])
        self.assertIsNotNone(self.store.run(baseline["baseline_run_id"]))
        self.write(draft, 80)
        compared = self.evaluator.evaluate(ticket)
        self.assertEqual(compared["ref_run_id"], repaired["id"])
        self.assertTrue(compared["evidence"]["promoted"])

    def test_correct_baseline_with_missing_metric_can_be_remeasured(self):
        self.contract["acceptance"].update(paired_pairs=1, comparison_anchor="baseline")
        ticket = self.ticket()["id"]

        def omit_latency(*args, **kwargs):
            result = run_snapshot(*args, **kwargs)
            result["metrics"].pop("latency")
            return result

        with patch("ascendfirst.eval.run_snapshot", side_effect=omit_latency):
            draft = self.evaluator.prepare(ticket)
        initial = self.store.run(self.store.ticket(ticket)["baseline_run_id"])
        self.assertTrue(initial["evidence"]["verified"])
        self.assertIn("Run is missing finite metric latency", initial["evidence"]["measurement_issues"])
        self.assertIsNone(self.store.ticket(ticket)["champion_run_id"])
        self.write(draft, 90)
        with self.assertRaisesRegex(ValueError, "latency.*remeasure_baseline"):
            self.evaluator.evaluate(ticket)
        with self.assertRaisesRegex(ValueError, "No repair budget"):
            self.evaluator.remeasure_baseline(ticket, reserve_repair=lambda: False)
        self.assertEqual([run["units"] for run in self.store.runs(ticket)], [1])

        repairs = []

        def reserve_repair():
            repairs.append(ticket)
            return True

        measured = self.evaluator.remeasure_baseline(ticket, reserve_repair=reserve_repair)
        with self.assertRaisesRegex(ValueError, "incomplete evidence"):
            self.evaluator.remeasure_baseline(ticket, reserve_repair=reserve_repair)
        self.assertEqual(repairs, [ticket])
        self.assertEqual(measured["source_hash"], initial["source_hash"])
        self.assertEqual(measured["parent_run_id"], initial["id"])
        self.assertEqual(measured["units"], 1)
        self.assertEqual(self.store.run(initial["id"]), initial)
        cycle = self.store.one("SELECT progress FROM cycles WHERE ticket_id=?", (ticket,))
        self.assertNotIn("draft_parent_run_id", json.loads(cycle["progress"]))
        candidate = self.evaluator.evaluate(ticket)
        self.assertEqual(candidate["ref_run_id"], measured["id"])
        self.assertTrue(candidate["evidence"]["promoted"])

    def test_missing_timer_never_allows_a_slower_first_champion_under_default_settings(self):
        # The user only specified "at least 5% faster". There is no champion to compare with yet.
        runner = self.project_root / "runner.py"
        runner.write_text(runner.read_text(encoding="utf-8").replace(
            '{"latency": value}', '({"latency": value} if value != 100 else {})'), encoding="utf-8")
        for pairs in (0, 1):
            with self.subTest(pairs=pairs):
                self.contract["acceptance"]["paired_pairs"] = pairs
                ticket = self.ticket()["id"]
                draft = self.evaluator.prepare(ticket)
                self.write(draft, 120)
                with self.assertRaisesRegex(ValueError, "latency.*remeasure_baseline"):
                    self.evaluator.evaluate(ticket)
                self.assertIsNone(self.store.ticket(ticket)["champion_run_id"])
                self.assertEqual(len(self.store.runs(ticket)), 1)

    def test_remeasured_baseline_is_a_valid_control_even_if_over_the_delivery_limit(self):
        self.contract["acceptance"].update(comparison_anchor="baseline", max_metric={"latency": 90})
        ticket = self.ticket()["id"]
        def no_timer(*args, **kwargs):
            result = run_snapshot(*args, **kwargs)
            result["metrics"].clear()
            return result

        with patch("ascendfirst.eval.run_snapshot", side_effect=no_timer):
            draft = self.evaluator.prepare(ticket)
        control = self.evaluator.remeasure_baseline(ticket)
        detail = self.store.ticket(ticket)
        self.assertEqual(detail["baseline_run_id"], control["id"])
        self.assertIsNone(detail["champion_run_id"])
        self.write(draft, 80)
        candidate = self.evaluator.evaluate(ticket)
        self.assertEqual(candidate["ref_run_id"], control["id"])
        self.assertTrue(candidate["evidence"]["promoted"])

    def test_incomplete_pair_is_neither_promoted_nor_reused(self):
        self.contract["acceptance"]["comparison_anchor"] = "baseline"
        ticket = self.ticket()["id"]
        draft = self.evaluator.prepare(ticket)
        baseline = self.store.ticket(ticket)["baseline_run_id"]
        self.write(draft, 90)
        incumbent = self.evaluator.evaluate(ticket)
        self.assertTrue(incumbent["evidence"]["promoted"])
        self.write(draft, 80)
        reference_samples = 0

        def missing_one_metric(contract, source, *args, **kwargs):
            nonlocal reference_samples
            result = run_snapshot(contract, source, *args, **kwargs)
            if (source / "candidate.txt").read_text(encoding="utf-8") == "100":
                reference_samples += 1
                if reference_samples == 2:
                    result["metrics"].pop("latency")
            return result

        with patch("ascendfirst.eval.run_snapshot", side_effect=missing_one_metric):
            incomplete = self.evaluator.evaluate(ticket, "baseline")
        self.assertEqual(incomplete["ref_run_id"], baseline)
        self.assertTrue(incomplete["evidence"]["verified"])
        self.assertEqual(incomplete["evidence"]["paired"]["valid_pairs"], 2)
        self.assertEqual(incomplete["evidence"]["measurement_issues"], ["Pair 2 reference is missing finite metric latency"])
        self.assertFalse(incomplete["evidence"]["promoted"])
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], incumbent["id"])

        complete = self.evaluator.evaluate(ticket, "baseline")
        self.assertNotEqual(complete["id"], incomplete["id"])
        self.assertEqual(complete["eval_key"], incomplete["eval_key"])
        self.assertEqual(complete["evidence"]["paired"]["valid_pairs"], 3)
        self.assertTrue(complete["evidence"]["promoted"])
        self.assertEqual(self.evaluator.evaluate(ticket, "baseline")["id"], complete["id"])
        self.assertEqual([run["units"] for run in self.store.runs(ticket)], [1, 1, 6, 6])

    def test_correctness_only_evaluation_needs_no_metrics(self):
        self.contract.update(metrics=[], acceptance={})
        ticket = self.ticket()["id"]
        self.evaluator.prepare(ticket)
        row = self.store.ticket(ticket)
        self.assertEqual(row["champion_run_id"], row["baseline_run_id"])
        self.assertEqual(self.store.run(row["champion_run_id"])["evidence"]["metrics"], {})

    def test_pair_completeness_uses_planned_count_and_computable_primary_metric(self):
        contract = ProjectContract.from_dict(self.contract, self.project_root)
        candidate = {"status": VERIFIED, "verified": True, "metrics": {"latency": 80}}
        reference = {**candidate, "metrics": {"latency": 100}}
        pair = {"a": reference, "b": candidate}
        evidence = {**candidate, "paired": {"metric": "latency", "samples": [pair]}}
        self.assertEqual(measurement_issues(contract, evidence, 1), [])
        self.assertEqual(measurement_issues(contract, evidence, 2), ["Expected 2 complete comparison pairs"])
        reference["metrics"]["latency"] = 0
        self.assertEqual(measurement_issues(contract, evidence, 1), ["Pair 1 has no comparable change for latency"])

    def test_user_ticket_recovers_omitted_latency_and_delivers_verified_cpu_optimization(self):
        slow = ("def add(left, right):\n"
                "    for _ in range(50000):\n"
                "        result = tuple(a + b for a, b in zip(left, right))\n"
                "    return result\n")
        fast = "def add(left, right):\n    return tuple(a + b for a, b in zip(left, right))\n"
        kernel = self.project_root / "kernel.py"
        kernel.write_text(slow, encoding="utf-8")
        timer_ready = self.root / "timer-ready"
        (self.project_root / "runner.py").write_text(
            f"""import json, sys
from pathlib import Path
from time import perf_counter_ns
from kernel import add

path = Path(sys.argv[1])
elapsed = 0
verified = True
for left, right, expected in [((2, 5, -9), (-1, 3, 9), (1, 8, 0)), ((0,), (7,), (7,))]:
    start = perf_counter_ns()
    actual = add(left, right)
    elapsed += perf_counter_ns() - start
    verified &= actual == expected
metrics = {{"latency": elapsed}} if Path({str(timer_ready)!r}).is_file() else {{}}
path.with_name("trace.bin").write_bytes(b"cpu vector addition")
path.write_text(json.dumps({{"verified": verified, "metrics": metrics}}))
""", encoding="utf-8")
        self.contract.update(writable=["kernel.py"], acceptance={
            "require_verify": True, "primary_metric": "latency", "min_improvement_percent": 10,
            "paired_pairs": 1, "comparison_anchor": "baseline",
        })
        runtime = Runtime(self.root / "workflow-state")

        def completion(content="", *calls):
            return {"role": "assistant", "content": content, "tool_calls": [
                {"id": call_id, "name": name, "arguments": arguments}
                for call_id, name, arguments in calls]}

        def result(messages, call_id):
            return json.loads(next(row["content"] for row in messages if row.get("tool_call_id") == call_id))

        def try_candidate(messages):
            context = next(row["content"] for row in messages if row["content"].startswith("Recorded inputs for this cycle:"))
            baseline = json.loads(context.split("\n", 1)[1])["baseline"]["evidence"]
            self.assertTrue(baseline["verified"])
            self.assertIn("Run is missing finite metric latency", baseline["measurement_issues"])
            return completion("", ("incomplete", "run_eval", {}))

        def measure_again(messages):
            self.assertRegex(result(messages, "incomplete")["error"], "latency.*remeasure_baseline")
            timer_ready.touch()
            return completion("", ("reference", "remeasure_baseline", {}))

        references = []

        def optimize(messages):
            reference = result(messages, "reference")
            self.assertGreater(reference["evidence"]["metrics"]["latency"], 0)
            references.append(reference["id"])
            return completion("", ("edit", "write_file", {"path": "kernel.py", "content": fast}),
                              ("candidate", "run_eval", {}))

        def deliver(messages):
            candidate = result(messages, "candidate")
            self.assertTrue(candidate["evidence"]["promoted"])
            self.assertEqual(candidate["ref_run_id"], references[0])
            return completion("", ("delivery", "deliver", {"summary": "The paired CPU test verified a faster kernel."}))

        scripted = iter((try_candidate, measure_again, optimize, deliver))

        def fake_model(messages, **options):
            if options.get("purpose") == "ticket_planner":
                return completion('{"approach":"Measure and verify the CPU vector-add optimization."}')
            return next(scripted)(messages)

        with patch.object(runtime.providers, "complete", side_effect=fake_model):
            try:
                project = runtime.save_contract(self.project_root, self.contract)["project"]
                ticket = runtime.create_ticket(project["id"], "Reduce CPU vector-add latency by at least 10%", {
                    "budget_grant": {"max_cycles": 1, "max_repairs_per_cycle": 1, "max_evals": 3,
                                     "max_physical_runs": 4, "max_model_calls_per_cycle": 10},
                })["id"]
                with runtime._condition:
                    ended = runtime._condition.wait_for(lambda: runtime.ticket(ticket)["status"] in {
                        "delivered", "completed", "blocked", "failed", "paused"}, timeout=10)
                view = runtime.ticket_details(ticket)
                self.assertTrue(ended, view)
                self.assertEqual(view["status"], "delivered", view)
                self.assertEqual(view["baseline_run_id"], references[0])
                self.assertEqual({key: view["consumed"][key] for key in ("evals", "repairs", "physical_runs")},
                                 {"evals": 3, "repairs": 1, "physical_runs": 4})
                delivery = view["last_delivery"]
                self.assertEqual(delivery["run_id"], view["champion_run_id"])
                archive_bytes = runtime.evaluator.export_delivery_zip(ticket, delivery["id"])
                with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                    self.assertEqual(archive.read("source/kernel.py").decode(), fast)
                    evidence = json.loads(archive.read("evaluation.json"))["champion"]["evidence"]
                    self.assertGreaterEqual(evidence["paired"]["median_improvement_percent"], 10)
                    self.assertEqual(evidence["paired"]["reference_run_id"], references[0])
                    self.assertEqual(archive.read("artifacts/1/measure/files/trace.bin"), b"cpu vector addition")
                self.assertEqual(kernel.read_text(encoding="utf-8"), slow)
            finally:
                runtime.close()

    def test_budget_refuses_unaffordable_pair_before_launch(self):
        self.contract["acceptance"]["paired_pairs"] = 2
        ticket = self.ticket(physical=4)["id"]
        draft = self.evaluator.prepare(ticket)
        self.write(draft, 90)
        with self.assertRaisesRegex(EvaluationBlocked, "budget exhausted") as failure:
            self.evaluator.evaluate(ticket)
        self.assertEqual([run["units"] for run in self.store.runs(ticket)], [1])
        receipt = tool_failure(failure.exception, check_effect=True)
        self.assertEqual(receipt["execution_state"], "not_run")
        self.assertEqual(receipt["shortfall"], {"max_physical_runs": 1})
        self.assertEqual(receipt["planned_physical_runs"], 4)
        self.assertIn("read_run", receipt["next_step"])
        self.assertNotIn("retry", receipt)

    def test_single_run_references_the_comparison_anchor_separately_from_source_parent(self):
        ticket = self.ticket()["id"]
        draft = self.evaluator.prepare(ticket)
        self.write(draft, 90)
        champion = self.evaluator.evaluate(ticket)
        self.write(draft, 89)
        rejected = self.evaluator.evaluate(ticket)
        self.assertFalse(rejected["evidence"]["promoted"])
        self.write(draft, 80)
        candidate = self.evaluator.evaluate(ticket)
        self.assertEqual(candidate["parent_run_id"], rejected["id"])
        self.assertEqual(candidate["ref_run_id"], champion["id"])
        identity = candidate["manifest"]["identity"]
        self.assertEqual(identity["reference_source_hash"], champion["source_hash"])
        self.assertEqual(identity["comparison_mode"], "single")
        self.assertNotIn("paired", candidate["evidence"])
        self.assertTrue(candidate["evidence"]["promoted"])

    def test_transient_failure_retries_the_same_key(self):
        ticket = self.ticket()["id"]
        draft = self.evaluator.prepare(ticket)
        self.write(draft, 90)
        with patch("ascendfirst.eval.run_snapshot", return_value={
            "status": "timed_out", "verified": False, "metrics": {}, "stages": [],
        }):
            timed_out = self.evaluator.evaluate(ticket)
        repaired = self.evaluator.evaluate(ticket)
        self.assertEqual(timed_out["eval_key"], repaired["eval_key"])
        self.assertNotEqual(timed_out["id"], repaired["id"])
        self.assertTrue(repaired["evidence"]["promoted"])

    def test_late_result_leaves_current_champion_and_new_draft_intact(self):
        ticket = self.ticket()["id"]
        draft = self.evaluator.prepare(ticket)
        saved = self.store.ticket(ticket)
        self.write(draft, 50)
        entered, release = threading.Event(), threading.Event()
        results = []

        def finish_stage(*args, **kwargs):
            self.assertTrue(kwargs["on_start"]())
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test stage waited too long")
            return {"status": "independent_reference_verified", "verified": True,
                    "metrics": {"latency": 50}, "stages": []}

        with patch("ascendfirst.eval.run_snapshot", side_effect=finish_stage):
            worker = threading.Thread(target=lambda: results.append(self.evaluator.evaluate(ticket)))
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                self.store.advance_attempt(ticket, status="paused")
                self.store.advance_attempt(ticket, status="running")
            finally:
                release.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        late = results[0]
        self.assertEqual((late["status"], late["attempt_no"], late["units"]), ("stale", saved["attempt_no"], 1))
        self.assertEqual(self.store.ticket(ticket)["champion_run_id"], saved["champion_run_id"])
        new_draft = self.evaluator.prepare(ticket)
        self.assertNotEqual(new_draft, draft)
        self.assertEqual((new_draft / "candidate.txt").read_text(), "100")

    def test_immutable_delivery_and_raw_stage_artifact(self):
        def publish():
            package = delivery.prepare(self.store, self.store.ticket(ticket))
            with self.store.transaction() as db:
                return package.publish(db, self.store.ticket(ticket, db=db))[0]

        ticket = self.ticket()["id"]
        self.evaluator.prepare(ticket)
        first = publish()
        initial = self.evaluator.export_delivery_zip(ticket, first["id"])
        self.assertEqual(hashlib.sha256(initial).hexdigest(), first["digest"])
        with zipfile.ZipFile(io.BytesIO(initial)) as archive:
            self.assertEqual(archive.read("artifacts/1/measure/files/trace.bin"), b"\x00\xff")
            self.assertIn(b"measured 100", archive.read("artifacts/1/measure/stdout"))
            self.assertIn(b"\xff", archive.read("artifacts/1/measure/stdout"))
            self.assertEqual(archive.read("source/candidate.txt"), b"100")
        self.store.advance_attempt(ticket, status="running")
        draft = self.evaluator.prepare(ticket)
        self.write(draft, 80)
        self.evaluator.evaluate(ticket)
        second = publish()
        self.assertNotEqual(first["digest"], second["digest"])
        self.assertEqual(self.evaluator.export_delivery_zip(ticket, first["id"]), initial)
        run = self.store.run(second["run_id"])
        path = Path(run["source_dir"]).parent / "manifest.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["eval_key"], run["eval_key"])

    def test_environment_protocol_and_sampling_identity(self):
        contract = ProjectContract.from_dict(self.contract, self.project_root)
        grant = ExecutionGrant.freeze(contract, {"max_evals": 3, "max_physical_runs": 3})
        fields, original = evaluation_identity(contract, grant, grant.baseline_source_hash, "single")
        self.assertEqual(len(fields), 12)
        self.assertNotEqual(fields["source_identity"], original)
        changed = ProjectContract.from_dict({**self.contract, "measurement_protocol": {"cache": "cold"}},
                                            self.project_root)
        changed_grant = ExecutionGrant.freeze(changed, grant.budget_grant)
        self.assertNotEqual(evaluation_identity(changed, changed_grant, grant.baseline_source_hash, "single")[1],
                            original)
        self.assertNotEqual(evaluation_identity(contract, grant, grant.baseline_source_hash,
                                               "single", repeat_id="fresh-measurement")[1], original)

    def test_ssh_cleanup_unknown_quarantines_physical_aliases(self):
        self.contract["target"] = {"type": "ssh", "host": "alias-a", "resource_id": "rack-board-7"}
        first = self.ticket()["id"]
        ssh_calls = []

        def disconnected(command, *args, **kwargs):
            shell = command[-1]
            ssh_calls.append(shell)
            result = {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False, "cancelled": False}
            if shell.startswith("mktemp -d "):
                result["stdout"] = shell.split(maxsplit=2)[2].removesuffix("XXXXXXXX") + "deadbeef\n"
            elif "runner.py" in shell:
                self.assertEqual(len(list((self.root / "resource-locks").glob("*.unknown"))), 1)
                result.update(exit_code=255, timed_out=True)
            elif token := re.search(r"ascendfirst-group:[a-z0-9-]+", shell):
                result["stderr"] = f"\n{token.group()} exited 0\n"
            return result

        with patch("ascendfirst.eval.run_command", side_effect=disconnected):
            with self.assertRaisesRegex(RuntimeError, "Baseline unavailable: cleanup_unknown"):
                self.evaluator.prepare(first)
            status = self.store.runs(first)[0]
            self.assertEqual(status["status"], "cleanup_unknown")
            self.assertIsNone(self.store.ticket(first)["champion_run_id"])
            before = len(ssh_calls)
            self.contract["target"]["host"] = "alias-b"
            second = self.ticket()["id"]
            with self.assertRaisesRegex(CleanupUnknown, "quarantined"):
                self.evaluator.prepare(second)
            self.assertEqual(len(ssh_calls), before)
