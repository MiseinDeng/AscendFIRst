import tempfile
import unittest
from pathlib import Path

from ascendfirst.actions import ExecutionGrant
from ascendfirst.eval import Evaluator, ProjectContract, VERIFIED, manifest, protected, run_snapshot
from ascendfirst.feedback import ToolProblem, run_diagnostic, tool_failure
from ascendfirst.measurements import command_measurement
from ascendfirst.runtime import Runtime
from ascendfirst.stages import read_stdout
from ascendfirst.store import Store


class MeasurementFeedbackTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "project"
        self.source.mkdir()

    def register(self):
        runtime = Runtime(self.root / "intake")
        self.addCleanup(runtime.close)
        runtime.store.save_project({"root": str(self.source)})
        return runtime

    def test_incomplete_explicit_mapping_is_rejected_before_approval(self):
        runtime = self.register()
        data = {"metrics": [{"name": "cost", "direction": "min"}], "stages": [
            {"name": "check", "command": ["{python}", "checks.py"], "verify": True,
             "stdout_json": {"verified": "matches"}},
        ]}
        arguments = {"root": str(self.source), "goal": "Measure cost", "contract": data}
        with self.assertRaises(ToolProblem) as caught:
            runtime.request_approval("create_ticket", arguments)
        receipt = tool_failure(caught.exception, arguments=arguments)
        self.assertEqual(receipt["code"], "unmapped_metrics")
        self.assertEqual(receipt["execution_state"], "not_run")
        self.assertEqual(receipt["missing_metrics"], ["cost"])
        self.assertEqual(receipt["argument_issues"][0]["field"], "arguments.contract.metrics[0].name")
        self.assertIn("stdout_json.metrics", receipt["next_step"])
        self.assertEqual(runtime.actions.list("pending"), [])
        self.assertEqual(runtime.store.tickets(), [])

        data["stages"].append({"name": "measure", "command": ["{python}", "measure.py"],
                               "stdout_json": {"metrics": {"cost": "metrics.score"}}})
        self.assertEqual(runtime.request_approval("create_ticket", arguments)["status"], "pending")

    def test_invalid_mapping_identifies_the_stage_argument(self):
        data = {"metrics": [{"name": "cost", "direction": "min"}], "stages": [
            {"name": "measure", "command": ["{python}", "measure.py"],
             "stdout_json": {"metrics": {"score": "metrics.score"}}},
        ]}
        with self.assertRaises(ToolProblem) as caught:
            ProjectContract(data, self.source)
        receipt = tool_failure(caught.exception)
        self.assertEqual((receipt["code"], receipt["execution_state"]), ("invalid_stdout_mapping", "not_run"))
        self.assertEqual(receipt["argument_issues"], [{"kind": "unknown_metric",
                         "field": "arguments.contract.stages[0].stdout_json.metrics", "unknown_metrics": ["score"],
                         "available_metrics": ["cost"]}])

    def test_stdout_reads_explicit_nested_metric_and_preserves_literal_key_priority(self):
        stage = {"stdout_json": {"verified": "matches", "metrics": {"cost": "metrics.score"}}}
        for stdout, cost in (
            ('{"matches":true,"metrics":{"score":12}}', 12),
            ('{"matches":true,"metrics.score":7,"metrics":{"score":12}}', 7),
        ):
            with self.subTest(stdout=stdout):
                self.assertEqual(read_stdout(stage, stdout), {"verified": True, "metrics": {"cost": cost}})
        with self.assertRaisesRegex(ValueError, "'metrics.score'.*missing"):
            read_stdout(stage, '{"matches":true,"metrics":{"other":12}}')
        with self.assertRaisesRegex(ValueError, "'metrics.score'.*finite JSON number"):
            read_stdout(stage, '{"matches":true,"metrics.score":null,"metrics":{"score":12}}')
        with self.assertRaisesRegex(ValueError, "stdout_json.verified.*top-level field 'matches'"):
            read_stdout(stage, '{"metrics":{"matches":true,"score":12}}')

    def test_existing_script_reports_specific_missing_stdout_field(self):
        script = self.source / "measure.py"
        script.write_text('print(\'{"matches": true, "metrics": {"other": 12}}\')\n', encoding="utf-8")
        contract = ProjectContract({"metrics": [{"name": "cost", "direction": "min"}], "stages": {
            "measure": {"command": ["{python}", "measure.py"], "verify": True,
                        "stdout_json": {"verified": "matches", "metrics": {"cost": "metrics.score"}}},
        }}, self.source)
        observed = run_snapshot(contract, self.source, protected(contract, manifest(self.source)), self.root / "run", None)
        problem = run_diagnostic({"id": "observation", "status": observed["status"], "evidence": observed})
        self.assertFalse(observed["verified"])
        self.assertEqual((problem["code"], problem["stage"]), ("invalid_stage_report", "measure"))
        self.assertIn("'cost' to JSON field 'metrics.score', which is missing", problem["error"])

        script.write_text('print(\'{"matches": true, "metrics": {"score": 12}}\')\n', encoding="utf-8")
        corrected = run_snapshot(contract, self.source, protected(contract, manifest(self.source)),
                                 self.root / "full-report", None)
        self.assertEqual(corrected["status"], VERIFIED)
        self.assertEqual(corrected["metrics"], {"cost": 12.0})

    def test_failed_verification_can_skip_timing_without_losing_the_reason(self):
        stage = {"stdout_json": {"verified": "ok", "metrics": {"cost": "time"}}}
        report = read_stdout(stage, '{"ok":false,"error":"different output"}')
        self.assertEqual(report, {"verified": False, "metrics": {}, "error": "different output"})
        reported = read_stdout(stage, '{"ok":true,"time":2,"metric_units":{"time":"s"}}')
        self.assertEqual(reported["metric_units"], {"cost": "s"})

    def test_dynamic_result_file_can_pass_correctness_with_incomplete_measurement(self):
        runtime = self.register()
        (self.source / "answer.txt").write_text("21", encoding="utf-8")
        data = {"writable": ["answer.txt"], "metrics": [{"name": "cost", "direction": "min"}],
                "python_check": "def check(source_dir, work_dir):\n"
                                "    return 2 * int((source_dir / 'answer.txt').read_text()) == 42\n"}
        _, contract = runtime._inline_contract(self.source, data)
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        evaluator = Evaluator(store, store.state_dir, lock_dir=self.root / "locks")
        project = store.save_project({"root": str(self.source)})
        contract.save()
        grant = ExecutionGrant.freeze(contract, {"max_evals": 2, "max_physical_runs": 2}, exclude=store.state_dir)
        ticket = store.create_ticket(project["id"], "Measure cost", {"execution_grant": grant.as_dict()}, status="running")
        evaluator.prepare(ticket["id"])
        run = store.run(store.ticket(ticket["id"])["baseline_run_id"])
        self.assertEqual(run["status"], VERIFIED)
        self.assertTrue(run["evidence"]["verified"])
        self.assertIsNone(store.ticket(ticket["id"])["champion_run_id"])
        problem = run_diagnostic(run)
        self.assertEqual(problem["code"], "measurement_incomplete")
        self.assertEqual(problem["missing_metrics"], ["cost"])
        self.assertIn("metrics object in {result_path}", problem["next_step"])
        self.assertIn("fresh approval", problem["next_step"])
        with self.assertRaises(ToolProblem) as caught:
            evaluator.evaluate(ticket["id"], "baseline")
        response = tool_failure(caught.exception)
        self.assertEqual(response["code"], "reference_incomplete")
        self.assertEqual(response["execution_state"], "not_run")
        self.assertEqual(response["missing_metrics"], ["cost"])
        self.assertEqual(response["run_id"], run["id"])
        self.assertEqual(len(store.runs(ticket["id"])), 1)

    def test_only_finished_unambiguous_command_reports_are_indexed(self):
        output = '{"metrics":{"score":21}}'
        for invalid in ("21 ms", "log\n" + output, output + "\n" + output, "{}", "[]",
                        '{"metrics":{"score":1,"score":2}}', '{"metrics":{"score":false}}',
                        '{"metrics":{"score":1e500}}', '{"metrics":{"score":NaN}}',
                        '{"metrics":{"score":"21 ms"}}', '{"metrics":{"":1}}',
                        r'{"metrics":{"\ud800":1}}'):
            receipt = {"stdout": invalid, "exit_code": 0}
            command_measurement(receipt, str)
            self.assertEqual(receipt, {"stdout": invalid, "exit_code": 0})
        for flags in ({"exit_code": 1}, {"timed_out": True}, {"cancelled": True}, {"stdout_omitted_bytes": 1},
                      {"truncated": True}, {"session_id": "open"}, {"running": True}, {"cleanup_error": "unknown"}):
            receipt = {"exit_code": 0, "stdout": output, **flags}
            command_measurement(receipt, str)
            self.assertNotIn("measurement", receipt)

    def test_arbitrary_numeric_names_can_describe_the_experiment(self):
        receipt = {"exit_code": 0, "stdout": '{"metrics":{"ms_per_token":0.5,"api_key":123,"max_error":0}}'}
        command_measurement(receipt, str)
        report = receipt["measurement"]
        self.assertEqual(report["metrics"], {"ms_per_token": 0.5, "max_error": 0})
        self.assertEqual(report["metric_units"], {"ms_per_token": None, "max_error": None})
        self.assertIsNone(report["reported_verified"])
        self.assertNotIn("verified", report)

    def test_old_measurement_record_remains_actionable(self):
        run = {"id": "older", "status": VERIFIED, "evidence": {
            "verified": True, "measurement_issues": ["Run is missing finite metric cost"],
        }}
        problem = run_diagnostic(run)
        self.assertEqual(problem["code"], "measurement_incomplete")
        self.assertNotIn("missing_metrics", problem)
        self.assertIn("read_run", problem["next_step"])
