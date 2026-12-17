"""Whole-ticket scenarios with fixed measurements. No platform timings are asserted."""

import io
import json
import threading
import zipfile
from collections import deque

from ascendfirst.providers import ProviderError

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class OutcomeTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        (self.project_dir / "variant").write_text("100", encoding="utf-8")
        (self.project_dir / "measure.py").write_text(
            'from pathlib import Path\nimport json,sys\n'
            'n = int(Path("variant").read_text())\n'
            'Path(sys.argv[1]).write_text(json.dumps({"verified": n>0, "metrics": '
            '{"latency": n, "small": n+1, "large": 2*n}}))\n', encoding="utf-8")
        self.contract = {"writable": ["variant"], "stages": {"measure": {
            "command": ["{python}", "{source_dir}/measure.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": name, "unit": "us", "direction": "min"} for name in ("latency", "small", "large")],
            "acceptance": {"paired_pairs": 1, "comparison_anchor": "champion"}}
        self.target = {"metric": "latency", "op": "improve_percent", "value": 10}
        self.actions = deque()
        self.plans = []
        self.coder_inputs = []
        self.exchanges = []
        self.runtime.providers.complete = self.complete
        self.allow = threading.Event()
        self.ready = threading.Event()
        self.addCleanup(self.allow.set)

    def complete(self, messages, *, purpose, **kwargs):
        if purpose == "ticket_planner":
            self.plans.append(json.loads(messages[-1]["content"]))
            return {"content": '{"steps":["Compare implementations."]}'}
        self.assertEqual(purpose, "ticket_coder")
        self.exchanges.append(messages)
        self.coder_inputs.append(json.loads(next(m["content"].split("\n", 1)[1] for m in reversed(messages)
                                           if m.get("content", "").startswith("Recorded inputs for this cycle:"))))
        action = self.actions.popleft()
        if isinstance(action, Exception):
            raise action
        if action == "progress":
            return {"content": "已读对照结果，下一步调整实现。"}
        if action == "clarify":
            return {"content": "", "tool_calls": [{"id": "decision", "name": "ask_user",
                    "arguments": {"question": "Proceed with more iterations?"}}]}
        if action == "diagnose":
            last = self.coder_inputs[-1]["recent_runs"][-1]
            return {"content": "", "tool_calls": [{"id": "inspect", "name": "read_run",
                    "arguments": {"run_id": last["id"]}}]}
        if action == "gate":
            self.ready.set()
            self.allow.wait(12)
            action = self.actions.popleft()
        if action == "edit":
            calls = [("write_file", {"path": "variant", "content": "82"})]
        elif action == "evaluate":
            calls = [("run_eval", {})]
        elif isinstance(action, int):
            calls = [("write_file", {"path": "variant", "content": str(action)}), ("run_eval", {})]
        else:
            calls = [(action, {"summary": "Review the performance evidence."})]
        return {"content": "", "tool_calls": [
            {"id": name + str(len(self.actions)), "name": name, "arguments": args} for name, args in calls]}

    def start(self, *steps, criteria=None, ongoing=False, evals=6, calls=10):
        self.actions.extend(steps)
        project = self.runtime.save_contract(self.project_dir, self.contract)["project"]
        ticket = self.request("POST", "/api/tickets", {
            "project_id": project["id"], "goal": "降低耗时，和初始版比。", "options": {
                "criteria": criteria if criteria is not None else {"total": self.target}, "continue_research": ongoing,
                "budget_grant": {"max_cycles": 3, "max_evals": evals, "max_model_calls_per_cycle": calls}}})
        self.path = "/api/tickets/" + ticket["id"]
        self.ticket_id = ticket["id"]

    def settled(self, status):
        done = self.wait_until(lambda: self.request("GET", self.path),
                               lambda t: t["status"] not in {"running", "queued"})
        self.assertEqual(done["status"], status, done["summary"])
        return done

    def archive(self, delivery):
        content = self.request("GET", self.path + "/deliveries/" + delivery["id"], raw=True)
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            report = json.loads(archive.read("evaluation.json"))
            self.assertEqual(report["assessment"], delivery["manifest"]["assessment"])
            return report, archive.read("source/variant")

    def test_one_extra_comparison_measures_the_winner_not_the_last_draft(self):
        self.start(94, 89, 110, "finish")
        done = self.settled("delivered")
        baseline, middle, winner, regression, comparison = done["runs"]
        self.assertEqual(winner["ref_run_id"], middle["id"])
        self.assertEqual(comparison["ref_run_id"], baseline["id"])
        self.assertEqual(comparison["parent_run_id"], winner["id"])
        self.assertEqual(comparison["source_hash"], winner["source_hash"])
        self.assertNotEqual(comparison["source_hash"], regression["source_hash"])
        self.assertEqual(done["champion_run_id"], winner["id"])
        self.assertEqual(done["consumed"]["physical_runs"], 9)
        verdict = done["assessment"]
        self.assertEqual(verdict["status"], "met")
        self.assertEqual(verdict["evidence_run_id"], comparison["id"])
        self.assertEqual(verdict["criteria"][0]["actual"], 11)
        self.assertEqual(self.runtime.router.read_ticket(self.ticket_id)["assessment"], verdict)
        report, source = self.archive(done["last_delivery"])
        self.assertEqual(source, b"89")
        self.assertEqual(report["assessment"], verdict)
        self.assertEqual(report["evidence"]["id"], comparison["id"])
        self.assertEqual(report["baseline"]["id"], baseline["id"])

    def test_exhausted_budget_never_composes_intermediate_gains(self):
        self.start(94, 89, "deliver", evals=3)
        done = self.settled("delivered")
        self.assertEqual(done["assessment"]["status"], "insufficient")
        self.assertTrue(done["assessment"]["needs_baseline_pair"])
        self.assertEqual(done["comparison_budget"]["shortfall"]["max_evals"], 1)
        self.assertEqual(len(done["runs"]), 3)
        report, source = self.archive(done["last_delivery"])
        self.assertEqual(source, b"89")
        self.assertEqual(report["assessment"]["status"], "insufficient")

    def test_direct_pair_is_reused_and_per_input_failures_are_visible(self):
        self.start(90, "finish", criteria={
            case: {**self.target, "metric": case} for case in ["small", "large"]})
        done = self.settled("completed")
        self.assertEqual(len(done["runs"]), 2)
        rows = {row["id"]: row for row in done["assessment"]["criteria"]}
        self.assertEqual(rows["small"]["state"], "unmet")
        self.assertEqual(rows["large"]["state"], "met")
        self.assertEqual(done["assessment"]["status"], "unmet")
        self.assertIsNone(done["last_delivery"])

    def test_explicit_continuation_publishes_a_retrievable_stage_then_keeps_working(self):
        self.start(89, "deliver", "gate", 84, "deliver", "finish", ongoing=True, evals=4)
        try:
            self.assertTrue(self.ready.wait(5))
            running = self.request("GET", self.path)
            self.assertEqual(running["status"], "running")
            first = running["last_delivery"]
            after_stage, source = self.archive(first)
            self.assertEqual(after_stage["assessment"]["status"], "met")
            self.assertEqual(source, b"89")
        finally:
            self.allow.set()
        done = self.settled("delivered")
        self.assertEqual(done["consumed"]["cycles"], 1)
        self.assertEqual(len(done["deliveries"]), 2)
        self.assertEqual(len({d["attempt_no"] for d in done["deliveries"]}), 1)
        self.assertEqual(self.archive(first), (after_stage, b"89"))
        self.assertEqual(self.archive(done["last_delivery"])[1], b"84")
        self.assertIn("budget", done["cycles"][-1]["progress"]["stop_reason"])

    def test_pending_acceptance_change_does_not_interrupt_continuous_research(self):
        policy = self.runtime.actions.set_policy("confirm", expected_version=0)
        self.start("gate", 89, "deliver", 84, "deliver", "finish", ongoing=True, evals=4)
        try:
            self.assertTrue(self.ready.wait(5))
            before = self.request("GET", self.path)
            self.assertEqual(before["status"], "running")
            self.assertEqual(before["deliveries"], [])
            changes = {"continue_research": False, "criteria": {"total": {**self.target, "value": 50}}}
            replies = iter([
                {"content": "", "tool_calls": [{
                    "id": "revise", "name": "steer_ticket",
                    "arguments": {"ticket_id": self.ticket_id, "changes": changes},
                }]},
                {"content": "验收修订等你确认。", "tool_calls": []},
            ])

            def complete(messages, *, purpose, **kwargs):
                if purpose == "main_chat":
                    return next(replies)
                return self.complete(messages, purpose=purpose, **kwargs)

            self.runtime.providers.complete = complete
            self.request("POST", "/api/chat/messages", {
                "message": "把验收目标提高到改善 50%，达标后收尾。修改前请让我确认。",
                "project_id": before["project_id"], "client_turn_id": "revise-running-work",
            }, status=202)
            pending, = self.wait_until(lambda: self.request("GET", "/api/approvals?status=pending")["approvals"], bool)
            action = self.runtime.actions.get(pending["id"])
            self.assertEqual(action["kind"], "steer_ticket")
            self.assertEqual(action["params"]["ticket_id"], self.ticket_id)
            self.assertEqual(action["params"]["changes"], changes)
        finally:
            self.allow.set()

        done = self.settled("delivered")
        self.assertEqual(done["grant_id"], before["grant_id"])
        self.assertEqual(done["budget"], before["budget"])
        self.assertEqual(done["attempt_no"], before["attempt_no"])
        self.assertTrue(done["assessment"]["continue_research"])
        self.assertEqual(done["assessment"]["revision"], before["assessment"]["revision"])
        self.assertEqual(done["assessment"]["criteria"][0]["value"], self.target["value"])
        self.assertEqual(done["assessment"]["status"], "met")
        self.assertEqual([self.archive(item)[1] for item in done["deliveries"]], [b"84", b"89"])
        self.assertTrue(all(item["action_id"] != pending["id"] for item in done["inputs"]))
        still_pending, = self.request("GET", "/api/approvals?status=pending")["approvals"]
        self.assertEqual(still_pending["id"], pending["id"])
        self.assertIsNone(self.runtime.actions.get(pending["id"])["receipt"])
        self.assertEqual(self.runtime.actions.policy(), policy)

    def test_finish_with_a_negative_result_then_change_only_one_target(self):
        self.start(94, "finish", "finish", criteria={
            "time": self.target, "cap": {"metric": "large", "op": "at_most", "value": 190, "unit": "us"}})
        completed = self.settled("completed")
        first = self.request("POST", self.path + "/deliveries", {"expected_version": completed["version"]})
        self.assertEqual(self.archive(first)[0]["assessment"]["status"], "unmet")
        self.request("POST", self.path + "/steer", {
            "message": "只把总目标调成 5%，逐例要求不动。",
            "changes": {"criteria": {"time": {**self.target, "value": 5}}}})
        after = self.settled("delivered")
        self.assertEqual(len(after["runs"]), 2)
        self.assertEqual(after["assessment"]["status"], "met")
        self.assertEqual(self.plans[-1]["assessment"]["revision"], after["inputs"][-1]["seq"])
        self.assertEqual({row["id"] for row in after["assessment"]["criteria"]}, {"time", "cap"})
        self.assertEqual(self.archive(first)[0]["assessment"]["status"], "unmet")
        self.assertEqual(self.archive(after["last_delivery"])[0]["assessment"], after["assessment"])

    def test_existing_source_meets_contract_even_with_model_offline(self):
        self.runtime.providers.complete = lambda *a, **k: self.fail("Already accepted, should not call the model")
        self.start(criteria={"cap": {"metric": "latency", "op": "at_most", "value": 100}})
        done = self.settled("delivered")
        self.assertEqual(done["consumed"]["model_calls"], 0)
        self.assertEqual(len(done["runs"]), 1)
        self.assertEqual(self.archive(done["last_delivery"])[1], b"100")

    def test_implement_only_stops_after_first_verified_and_measured_candidate(self):
        (self.project_dir / "variant").write_text("0", encoding="utf-8")
        self.start(90, 80, criteria={"correct": {"op": "verified"}})
        done = self.settled("delivered")
        self.assertEqual(done["assessment"]["status"], "met")
        self.assertEqual(len(done["runs"]), 2)
        self.assertEqual(done["consumed"]["model_calls"], 1)
        self.assertEqual(list(self.actions), [80])
        self.assertEqual(self.archive(done["last_delivery"])[1], b"90")

    def test_progress_and_an_unnecessary_question_do_not_stop_the_research(self):
        self.start("progress", "clarify", 81)
        done = self.settled("delivered")
        self.assertEqual(self.coder_inputs[-1]["previous_cycle"]["note"], "已读对照结果，下一步调整实现。")
        self.assertEqual(self.archive(done["last_delivery"])[1], b"81")
        self.assertEqual(self.plans, [])

    def test_last_failed_measurement_can_be_investigated_in_a_later_cycle(self):
        self.start(-1, "diagnose", "finish", calls=2, evals=2)
        done = self.settled("completed")
        self.assertEqual(done["consumed"]["cycles"], 2)
        self.assertEqual(done["consumed"]["evals"], 2)
        self.assertEqual(len(done["runs"]), 2)
        self.assertEqual(done["runs"][0]["id"], done["champion_run_id"])
        self.assertFalse(done["last_delivery"])
        self.assertEqual(list(self.actions), [])

    def test_short_cycles_carry_an_unmeasured_edit_without_user_intervention(self):
        # One call for editing, then another cycle to measure that exact draft.
        self.start("edit", "evaluate", calls=1)
        done = self.settled("delivered")
        self.assertEqual([c["progress"]["model_calls"] for c in done["cycles"]], [1, 1])
        self.assertEqual(self.plans, [])
        self.assertEqual(done["cycles"][-1]["progress"]["resumed_from_attempt"], 1)
        before, after = self.exchanges
        self.assertEqual(before, after[:len(before)])
        self.assertEqual([m["role"] for m in after[len(before):]], ["assistant", "tool"])
        self.assertTrue(json.loads(after[-1]["content"])["changed"])
        self.assertEqual(self.archive(done["last_delivery"])[1], b"82")
        self.assertEqual((self.project_dir / "variant").read_text(), "100")

    def test_funded_continuation_keeps_the_coders_note_and_draft(self):
        self.start("edit", "continue_cycle", "evaluate")
        done = self.settled("delivered")
        self.assertEqual(self.coder_inputs[-1]["previous_cycle"]["note"], "Review the performance evidence.")
        self.assertEqual(self.archive(done["last_delivery"])[1], b"82")

    def test_no_new_cycle_after_the_funded_limit(self):
        self.start("edit", "edit", "edit", "evaluate", calls=1)
        done = self.settled("blocked")
        self.assertIn("cycle budget", done["blocked_reason"])
        self.assertEqual(done["consumed"]["model_calls"], 3)
        self.assertEqual(list(self.actions), ["evaluate"])
        self.assertFalse(done["deliveries"])

    def test_context_limit_preserves_unmeasured_work_across_funded_cycles(self):
        self.start("edit", ProviderError("Input budget reached", "input_overflow"), "evaluate")
        done = self.settled("delivered")
        self.assertEqual(done["consumed"]["cycles"], 2)
        self.assertEqual(self.plans, [])
        self.assertEqual(self.coder_inputs[-1]["resumed_from_attempt"], 1)
        self.assertEqual(self.archive(done["last_delivery"])[1], b"82")

    def test_exhausting_output_after_edit_preserves_draft_in_next_funded_cycle(self):
        self.start("edit", ProviderError("Truncated reply", "output_incomplete", "length"), "evaluate")
        done = self.settled("delivered")
        self.assertEqual(done["consumed"]["cycles"], 2)
        self.assertEqual(self.archive(done["last_delivery"])[1], b"82")
        self.assertEqual(done["consumed"]["evals"], 2)
        self.assertEqual(self.coder_inputs[-1]["resumed_from_attempt"], 1)

    def test_initial_context_too_small_stops_once_and_keeps_champion_available(self):
        self.start(ProviderError("Input budget reached", "input_overflow"))
        done = self.settled("blocked")
        self.assertEqual(done["consumed"]["cycles"], 1)
        self.assertFalse(done["deliveries"])
        delivery = self.request("POST", self.path + "/deliveries", {"expected_version": done["version"]})
        report, source = self.archive(delivery)
        self.assertEqual((source, report["assessment"]["status"]), (b"100", "unmet"))
        self.assertEqual(self.settled("blocked")["consumed"], done["consumed"])

    def test_explicit_download_after_model_failure_recovers_only_the_winner(self):
        self.start(94, "edit", ProviderError("Disconnected", "transient"))
        done = self.settled("failed")
        self.request("GET", self.path + "/delivery", status=404)
        delivery = self.request("POST", self.path + "/deliveries", {"expected_version": done["version"]})
        self.assertEqual(self.archive(delivery)[1], b"94")
        self.assertEqual(self.settled("failed")["consumed"], done["consumed"])

    def test_consultation_spent_output_on_thinking_but_the_coder_can_use_the_brief(self):
        def limited(messages, *, purpose, **kwargs):
            if purpose == "ticket_planner":
                raise ProviderError("No answer", "output_incomplete", "length")
            if self.actions[0] == "consult":
                self.actions.popleft()
                initial = json.loads(messages[-1]["content"].split("\n", 1)[1])
                return {"content": "", "tool_calls": [{"id": "consult", "name": "request_plan", "arguments": {
                    "reason": "The baseline shows different costs by size.",
                    "evidence_refs": [initial["baseline"]["id"]], "unresolved": "Which cost dominates?"}}]}
            return self.complete(messages, purpose=purpose)

        self.runtime.providers.complete = limited
        self.start("consult", 83)
        done = self.settled("delivered")
        self.assertEqual(done["cycles"][1]["plan"]["status"], "output_limit")
        self.assertEqual(self.coder_inputs[0]["consultation"]["status"], "output_limit")
        self.assertEqual(self.coder_inputs[0]["plan"], {})
        self.assertEqual(self.archive(done["last_delivery"])[1], b"83")
