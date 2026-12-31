import tempfile
import unittest
from pathlib import Path

from ascendfirst.actions import ExecutionGrant
from ascendfirst.agent import MainChatAgent
from ascendfirst.eval import Evaluator, ProjectContract
from ascendfirst.feedback import ToolProblem, run_diagnostic, tool_failure
from ascendfirst.runtime import Runtime


class MeasurementGuidanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "project"
        self.source.mkdir()
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)
        self.store = self.runtime.store
        self.project_id = self.store.save_project({"root": str(self.source)})["id"]

    def test_ticket_intake_exposes_observed_protocol_requirements(self):
        chat = MainChatAgent(self.runtime)
        chat.material_project = self.project_id
        chat.intake = {"project_id": self.project_id}
        project, = chat.list_projects()
        self.assertIn("acceptance.require_comparison_context", project["new_check"])
        self.assertIn("每个产出指标的阶段", project["new_check"])
        self.assertIn("comparison_context.protocol", project["new_check"])
        self.assertIn("JSON 顶层", project["existing_commands"])

        schema, = (tool.schema for tool in chat.schemas(intake=True) if tool.schema["name"] == "create_ticket")
        contract = schema["parameters"]["properties"]["contract"]["description"]
        self.assertIn("remote or resource-bound comparisons", contract)
        self.assertIn("matching actual comparison_context.protocol", contract)

    def test_blocked_comparison_explains_how_to_fix_the_frozen_checker(self):
        evaluator = Evaluator(self.store, self.store.state_dir, lock_dir=self.root / "locks")
        (self.source / "implementation.py").write_text("answer = 42\n", encoding="utf-8")
        for observed in ({}, {"protocol": "another-protocol"}):
            with self.subTest(observed=observed):
                report = {"verified": True, "metrics": {"cost": 1.0},
                          "comparison_context": {"inputs": "fixture", **observed}}
                data = {"writable": ["implementation.py"], "metrics": [{"name": "cost", "direction": "min"}],
                        "acceptance": {"require_comparison_context": True, "paired_pairs": 1},
                        "measurement_protocol": "agreed-protocol",
                        "python_check": f"def check(source_dir, work_dir):\n    return {report!r}\n"}
                contract = ProjectContract.from_dict(data, self.source)
                grant = ExecutionGrant.freeze(contract, {"max_evals": 2, "max_physical_runs": 3},
                                              exclude=self.store.state_dir)
                ticket = self.store.create_ticket(self.project_id, "Measure cost", {"execution_grant": grant.as_dict()},
                                                  status="running")["id"]
                evaluator.prepare(ticket)
                baseline = self.store.run(self.store.ticket(ticket)["baseline_run_id"])
                self.assertTrue(baseline["evidence"]["verified"])
                self.assertIn("measurement protocol", run_diagnostic(baseline)["error"])

                with self.assertRaises(ToolProblem) as caught:
                    evaluator.evaluate(ticket, "baseline")
                receipt = tool_failure(caught.exception)
                self.assertEqual((receipt["code"], receipt["execution_state"]), ("reference_incomplete", "not_run"))
                self.assertEqual(receipt["run_id"], baseline["id"])
                self.assertIn("matching actual comparison_context.protocol", receipt["next_step"])
                self.assertIn("fresh approval for frozen checker changes", receipt["next_step"])
                self.assertTrue(receipt["next_step"].endswith("Retry after fixing the evidence."))
                self.assertEqual(len(self.store.runs(ticket)), 1)

    def test_missing_context_points_at_metric_producers(self):
        run = {"id": "baseline", "status": "independent_reference_verified", "evidence": {
            "verified": True, "measurement_issues": ["Run has no observed comparison context"],
        }}
        result = run_diagnostic(run, reader="read_ticket")
        self.assertEqual(result["code"], "measurement_incomplete")
        self.assertIn("read_ticket", result["next_step"])
        self.assertIn("each metric stage's observed comparison_context", result["next_step"])


if __name__ == "__main__":
    unittest.main()
