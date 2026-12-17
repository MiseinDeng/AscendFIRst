import json
import unittest
from types import SimpleNamespace

from ascendfirst.evidence import run_view
from ascendfirst.feedback import ToolProblem, run_diagnostic


def recorded_run(execution, *, status="failed", **evidence):
    return {
        "id": "run-1",
        "source_hash": "frozen-source",
        "status": status,
        "evidence": {"execution": execution, **evidence},
        "manifest": {"artifacts": [{"sample": 1, "stage": "build", "name": "stderr", "hash": "log"}],
                     "source": {"kernel.c": {"hash": "draft"}, "checker.py": {"hash": "protected"}}},
    }


class ExecutionDiagnosticTests(unittest.TestCase):
    def test_pre_stage_failure_does_not_inherit_previous_success(self):
        run = recorded_run({"target": "ssh", "phase": "create_stage", "stage": "verify", "exit_code": 1,
                            "error": "mkdir: Permission denied"}, status="environment_unavailable",
                           stages=[{"name": "build", "exit_code": 0, "stderr": "unrelated warning"}])
        diagnostic = run_diagnostic(run, include_stderr=True)
        self.assertEqual((diagnostic["stage"], diagnostic["exit_code"]), ("verify", 1))
        self.assertNotIn("artifacts", diagnostic)
        self.assertNotIn("stderr_excerpt", diagnostic)
        self.assertEqual(diagnostic["error"], "mkdir: Permission denied")
        self.assertIn("main chat", diagnostic["next_step"])

    def test_retrieval_failure_does_not_attribute_the_last_stage(self):
        run = recorded_run({"target": "ssh", "phase": "retrieve", "error": "Incomplete archive"},
                           status="environment_unavailable", stages=[{"name": "build", "exit_code": 0}])
        diagnostic = run_diagnostic(run)
        self.assertEqual(diagnostic["execution"]["phase"], "retrieve")
        self.assertNotIn("stage", diagnostic)
        self.assertNotIn("artifacts", diagnostic)

    def test_cleanup_status_preserves_cause_and_blocks_retries(self):
        run = recorded_run({"target": "ssh", "phase": "run_stage", "stage": "build", "exit_code": 255,
                            "error": "Connection dropped while compiling"}, status="cleanup_unknown",
                           error="SSH resource cleanup could not be verified",
                           stages=[{"name": "build", "exit_code": 255,
                                    "stderr": "token=private-token " + "x" * 800 + " transport lost"}])
        diagnostic = run_diagnostic(run, include_stderr=True)
        self.assertEqual(diagnostic["code"], "cleanup_unknown")
        self.assertIn("cleanup could not be verified", diagnostic["error"])
        self.assertIn("Connection dropped", diagnostic["execution"]["error"])
        self.assertIn("Do not retry", diagnostic["next_step"])
        self.assertEqual(diagnostic["artifacts"], ["1/build/stderr"])
        self.assertIn("transport lost", diagnostic["stderr_excerpt"])
        self.assertNotIn("private-token", diagnostic["stderr_excerpt"])
        self.assertLessEqual(len(diagnostic["stderr_excerpt"]), 700)
        self.assertNotIn("stderr_excerpt", run_diagnostic(run))

    def test_stage_failure_can_suggest_a_probe_on_writable_draft(self):
        run = recorded_run({"target": "custom", "phase": "run_stage", "stage": "build", "exit_code": 1},
                           stages=[{"name": "build", "exit_code": 1}])
        diagnostic = run_diagnostic(run)
        self.assertIn("writable draft", diagnostic["next_step"])
        self.assertIn("run_probe", diagnostic["next_step"])
        self.assertIn("main chat", diagnostic["next_step"])

    def test_report_failure_preserves_report_error_code(self):
        run = recorded_run({"target": "custom", "phase": "read_report", "stage": "build",
                            "error": "Output was not valid JSON"}, report_error=True,
                           stages=[{"name": "build", "exit_code": 0}])
        diagnostic = run_diagnostic(run)
        self.assertEqual(diagnostic["code"], "invalid_stage_report")
        self.assertEqual(diagnostic["stage"], "build")
        self.assertIn("frozen checker", diagnostic["next_step"])

    def test_run_index_projects_and_redacts_execution_without_expanding_file_access(self):
        run = recorded_run({"target": "ssh", "phase": "prepare", "timed_out": True,
                            "error": "Bootstrap failed: configured-key https://report.invalid password=secret-value",
                            "host": "private-host", "command": "private-command", "env": {"PATH": "private-env"}},
                           status="environment_unavailable")
        contract = SimpleNamespace(root=None, allows=lambda path: path == "kernel.c")
        store = SimpleNamespace(read_object=lambda digest: b"compile output")

        def redact(text):
            return text.replace("configured-key", "[redacted]")

        index = run_view(store, run, {}, contract, redact=redact)
        self.assertEqual(index["execution"], index["diagnostic"]["execution"])
        self.assertEqual(set(index["execution"]), {"target", "phase", "timed_out", "error"})
        self.assertEqual(index["artifacts"], ["1/build/stderr"])
        self.assertEqual(index["source_files"], ["source/kernel.c"])
        for private in ("configured-key", "https://report.invalid", "secret-value", "private-host",
                        "private-command", "private-env"):
            self.assertNotIn(private, json.dumps(index))
        with self.assertRaises(ToolProblem):
            run_view(store, run, {}, contract, redact=redact, artifact="source/checker.py")
        artifact = run_view(store, run, {}, contract, redact=redact, artifact="1/build/stderr")
        self.assertEqual(artifact["content"], "compile output")
        self.assertNotIn("diagnostic", artifact)
