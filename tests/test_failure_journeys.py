"""Hand a project to the workbench and follow failures back to the model."""

import json

from ascendfirst.agent import AgentLoop, MainChatAgent, tool
from ascendfirst.eval import manifest

if __package__:
    from .test_comparison_context import RUNNER, observation
    from .test_server import WorkspaceCase
else:
    from test_comparison_context import RUNNER, observation
    from test_server import WorkspaceCase


def unavailable(error):
    return {"status": "environment_unavailable", "verified": False, "error": error, "metrics": {"latency": 1}}


class FailureJourneys(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.plan = self.root / "device.json"
        (self.project_dir / "kernel.txt").write_text("100", encoding="utf8")
        (self.project_dir / "runner.py").write_text(RUNNER, encoding="utf8")
        contract = {
            "writable": ["kernel.txt"], "trusted_execution": ["runner.py"],
            "metrics": [{"name": "latency", "direction": "min", "unit": "us"}],
            "stages": {"qualification": {"command": ["{python}", "runner.py", "{result_path}"],
                                         "artifacts": ["test-evidence.json"], "verify": True}},
            "target": {"type": "local", "env": {"AF_TEST_PLAN": str(self.plan), "TOKEN": "local-only"}},
            "acceptance": {"paired_pairs": 2, "primary_metric": "latency"},
        }
        self.project = self.runtime.save_contract(self.project_dir, contract)["project"]
        self.calls = []
        self.reply = {"action": "retry_baseline", "reason": "The other job released the device."}

        def model(messages, *, purpose, **kwargs):
            self.calls.append((purpose, json.loads(messages[-1]["content"])))
            if purpose != "ticket_planner":
                raise AssertionError("Coder must not run before a baseline exists")
            return {"content": json.dumps(self.reply)}
        self.runtime.providers.complete = model

    def perform(self, rows, *, protocol=1, **budget):
        # The historical reply fixture emits the v1 JSON retry_baseline action.
        self.runtime.work_protocol = protocol
        self.plan.write_text(json.dumps(rows), encoding="utf8")
        self.original = manifest(self.project_dir)
        ticket = self.request("POST", "/api/tickets", {
            "project_id": self.project["id"], "goal": "用现成的脚本验证原始版本，能过就交付。",
            "options": {"criteria": {"checked": {"op": "verified"}}, "budget_grant": budget}})
        self.ticket_id = ticket["id"]
        return self.wait_until(lambda: self.runtime.ticket_details(self.ticket_id),
                               lambda t: t["status"] not in {"queued", "running"})

    def test_v2_failed_baseline_cannot_be_completed_by_a_summary_or_an_unfunded_retry(self):
        records = []
        def model(messages, *, purpose, **kwargs):
            self.assertEqual(purpose, "ticket_planner")
            if messages[-1]["role"] == "user":
                return {"content": "", "tool_calls": [
                    {"name": "remeasure_baseline", "arguments": {}, "id": "retry"}]}
            records.append(json.loads(messages[-1]["content"]))
            return {"content": "Reviewed available observations."}
        self.runtime.providers.complete = model
        result = self.perform([unavailable("Temporary outage"), observation()], protocol=2, max_evals=1)
        self.assertEqual((result["status"], result["consumed"]["physical_runs"]), ("blocked", 1))
        self.assertEqual(result["consumed"]["repairs"], 0)
        self.assertIn("Temporary outage", result["summary"])
        self.assertEqual(result["stop_reason"], "baseline_unavailable")
        self.assertEqual(result["deliveries"], [])
        self.assertEqual(records[0]["code"], "evaluation_budget_exhausted")
        self.assertEqual(records[0]["execution_state"], "not_run")
        self.assertIn("read_run", records[0]["next_step"])

    def test_planner_can_recover_a_busy_resource_without_rewriting_the_project(self):
        result = self.perform([unavailable("Device busy. Previous job just released it."), observation()])
        self.assertEqual(result["status"], "delivered", result["summary"])
        self.assertEqual(len(self.calls), 1)
        role, facts = self.calls[0]
        self.assertEqual((role, facts["phase"]), ("ticket_planner", "baseline_recovery"))
        failure, = facts["evidence"]
        self.assertEqual(failure["stage"], "qualification")
        self.assertIn("Device busy", failure["error"])
        self.assertNotIn("local-only", json.dumps(facts))
        self.assertNotIn(str(self.plan), json.dumps(facts))
        first, second = result["runs"]
        self.assertEqual(first["diagnostic"], failure)
        self.assertEqual(first["metrics"], {})
        self.assertEqual((first["source_hash"], second["id"]), (second["source_hash"], result["baseline_run_id"]))
        self.assertEqual(result["champion_run_id"], second["id"])
        self.assertEqual(result["consumed"]["repairs"], 1)
        self.assertEqual(result["consumed"]["physical_runs"], 2)
        self.assertEqual(result["cycles"][-1]["progress"]["baseline_recovery"]["failed_run_id"], first["id"])
        self.assertEqual(self.original, manifest(self.project_dir))

    def test_wrong_sdk_needs_a_new_approval_and_the_main_chat_receives_the_specific_cause(self):
        self.reply = {"action": "blocked", "reason": "请从探测结果选择与工程兼容的安装目录。"}
        result = self.perform([unavailable("Configured SDK differs from installed SDK. token=local-only"), observation()])
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["baseline_run_id"])
        self.assertFalse(result["can_resume_draft"])
        self.assertEqual(result["consumed"]["physical_runs"], 1)
        chat = MainChatAgent(self.runtime).read_ticket(self.ticket_id)
        self.assertIn("Configured SDK differs", chat["ticket"]["blocked_reason"])
        self.assertIn("安装目录", chat["ticket"]["blocked_reason"])
        self.assertIn("Re-probe", chat["runs"][0]["diagnostic"]["next_step"])
        self.assertNotIn("local-only", json.dumps([chat, self.calls]))
        self.assertEqual(len(json.loads(self.plan.read_text(encoding="utf8"))), 1)
        self.assertEqual(result["deliveries"], [])

    def test_no_baseline_retry_when_it_would_consume_an_unapproved_run(self):
        result = self.perform([unavailable("Temporary outage"), observation()], max_evals=1)
        self.assertEqual((result["status"], result["consumed"]["physical_runs"]), ("blocked", 1))
        self.assertIn("Temporary outage", result["summary"])
        self.assertEqual(self.calls, [])

    def test_same_failure_does_not_loop_even_if_more_budget_was_authorized(self):
        result = self.perform([unavailable("Temporary outage"), unavailable("Temporary outage"), observation()],
                              max_repairs_per_cycle=4)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("Temporary outage", result["summary"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["consumed"]["physical_runs"], 2)
        self.assertIsNone(result["baseline_run_id"])
        self.assertEqual(result["deliveries"], [])

    def test_different_recoverable_failures_may_use_the_remaining_authorized_repairs(self):
        result = self.perform([unavailable("Temporary pool timeout"), unavailable("Device just released"), observation()],
                              max_repairs_per_cycle=2)
        self.assertEqual(result["status"], "delivered", result["summary"])
        self.assertEqual((len(self.calls), result["consumed"]["physical_runs"]), (2, 3))
        self.assertEqual(result["consumed"]["repairs"], 2)
        self.assertEqual(self.calls[1][1]["evidence"][0]["error"], "Device just released")
        self.assertEqual(len({item["source_hash"] for item in result["runs"]}), 1)

    def test_failure_in_second_reference_reports_the_right_sample_in_ba_order(self):
        self.plan.write_text(json.dumps([observation(), observation(), observation(), observation(),
                                         unavailable("Reference lost device access")]), encoding="utf8")
        model_steps = iter([("write_file", {"path": "kernel.txt", "content": "75"}),
                            ("run_eval", {"paired_with": "baseline"}), ("finish", {"summary": "No comparison."})])
        tools = []

        def model(messages, *, purpose, **kwargs):
            if purpose == "ticket_planner":
                return {"content": '{"steps":["Measure the new implementation."]}'}
            if messages[-1]["role"] == "tool":
                tools.append(json.loads(messages[-1]["content"]))
            name, args = next(model_steps)
            return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": args}]}

        self.runtime.providers.complete = model
        ticket = self.runtime.create_ticket(self.project["id"], "Improve latency.")
        result = self.wait_until(lambda: self.runtime.ticket_details(ticket["id"]),
                                 lambda t: t["status"] not in {"queued", "running"})
        self.assertEqual(result["status"], "completed", result["summary"])
        self.assertEqual(len(result["runs"]), 2)
        failed = result["runs"][-1]
        detail = failed["diagnostic"]
        self.assertEqual(detail["failed_side"], "reference")
        self.assertEqual(detail["error"], "Reference lost device access")
        self.assertEqual(tools[-1]["error"], detail["error"])
        self.assertIn("4/qualification/files/test-evidence.json", detail["artifacts"])
        self.assertEqual(failed["metrics"], {})
        self.assertEqual(result["champion_run_id"], result["baseline_run_id"])
        self.assertEqual(result["consumed"]["physical_runs"], 5)

    def test_retaking_an_inspection_does_not_replay_a_cached_error(self):
        attempts = []

        def inspect_target():
            attempts.append(1)
            if len(attempts) == 1:
                return {"error": "temporary", "next_step": "Retry after reconnect"}
            return {"ready": True}

        loop = AgentLoop(self.runtime, "test", "Investigate.", [tool(inspect_target, "", cache=True)])
        cache = {}
        signature = ("inspect_target", "{}")
        self.assertIn("error", loop._invoke("inspect_target", {}, signature, cache))
        self.assertTrue(loop._invoke("inspect_target", {}, signature, cache)["ready"])
        self.assertEqual(len(attempts), 2)

    def test_polling_a_progressing_job_does_not_trigger_the_identical_call_guard(self):
        phases = iter(("waiting", "compiling", "checking", "delivered"))

        def poll():
            return {"status": next(phases)}

        def complete(messages, **kwargs):
            previous = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            if previous and previous[-1]["status"] == "delivered":
                return {"content": "Done."}
            return {"content": "", "tool_calls": [{"id": str(len(previous)), "name": "poll", "arguments": {}}]}

        self.runtime.providers.complete = complete
        loop = AgentLoop(self.runtime, "poll-job", "Follow progress.", [tool(poll, "")])
        loop.record("user", "Stay until delivery.")
        self.assertEqual(loop.run(max_turns=5)["content"], "Done.")
