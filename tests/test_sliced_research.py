"""Long-running research across small model budgets, with a scripted model."""

import json
import shutil
import threading
from pathlib import Path

from ascendfirst.providers import ProviderError

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def call(name, identifier, **arguments):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"name": name, "id": identifier, "arguments": arguments},
    ]}


class SlicedResearchTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        source = Path(__file__).resolve().parents[1] / "examples" / "vector_add"
        shutil.copytree(source, self.project_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})["id"]

    def settled(self, ticket_id):
        return self.wait_until(lambda: self.request("GET", f"/api/tickets/{ticket_id}"),
                               lambda detail: detail["wait_reason"] == "no_new_evidence"
                               or detail["status"] not in {"queued", "running"})

    def test_a_coder_can_end_after_reusing_measurements_across_small_slices(self):
        self.check_reused_measurement(2)

    def test_a_coder_can_end_after_reusing_measurements_in_an_ordinary_cycle(self):
        self.check_reused_measurement(40)

    def check_reused_measurement(self, cap):
        reviews = []
        receipts = {}
        coder_calls = 0
        wait_for = "Need a different input family or an actionable new candidate."

        def model(messages, *, purpose, **_):
            nonlocal coder_calls
            if purpose == "ticket_planner":
                reviews.append(messages)
                return {"content": json.dumps({"wait_for": wait_for})}
            self.assertEqual(purpose, "ticket_coder")
            coder_calls += 1
            for row in messages:
                if row["role"] == "tool" and row.get("tool_call_id", "").startswith("eval-"):
                    receipts[row["tool_call_id"]] = json.loads(row["content"])
            if coder_calls <= 4:
                return call("run_eval", f"eval-{coder_calls}")
            self.assertEqual(coder_calls, 5)
            return call("finish", "done", summary="I reviewed the repeated result and found no other useful test.")

        self.runtime.providers.complete = model
        ticket = self.runtime.create_ticket(self.project, "持续优化算子，保留已验证的成果。", {
            "continue_research": True, "distill": False, "budget_grant": {"max_model_calls_per_cycle": cap},
        })
        detail = self.settled(ticket["id"])
        self.assertEqual(detail["wait_reason"], "no_new_evidence", detail["summary"])
        self.assertEqual(detail["status"], "queued")
        self.assertEqual(detail["summary"], wait_for)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(coder_calls, 5)
        self.assertIsNone(detail["timing"]["deadline_at"])
        measured = [receipt for receipt in receipts.values() if not receipt["reused"]]
        cached = [receipt for receipt in receipts.values() if receipt["reused"]]
        self.assertTrue(cached)
        run, = measured
        for receipt in cached:
            self.assertEqual((receipt["id"], receipt["source_hash"], receipt["evidence"]["metrics"]),
                             (run["id"], run["source_hash"], run["evidence"]["metrics"]))
            self.assertEqual(receipt["physical_runs_added"], 0)
        self.assertIn(run["id"], [row["id"] for row in detail["runs"]])

    def test_last_authorized_tool_group_publishes_verified_work_without_an_extra_call(self):
        calls = []

        def model(messages, *, purpose, **_):
            calls.append(purpose)
            return call("run_eval", "last-funded-check")

        self.runtime.providers.complete = model
        ticket = self.runtime.create_ticket(self.project, "在现有额度内持续优化，如有通过验证的版本先保留。", {
            "continue_research": True, "distill": False, "budget_grant": {"max_model_calls": 1}})
        detail = self.settled(ticket["id"])
        self.assertEqual(calls, ["ticket_coder"])
        self.assertEqual(detail["consumed"]["model_calls"], 1)
        self.assertIn("total model calls", detail["stop_reason"])
        self.assertEqual(detail["status"], "delivered", detail["summary"])
        self.assertEqual(detail["last_delivery"]["run_id"], detail["champion_run_id"])

    def test_exhausted_device_budget_still_allows_an_evidence_review(self):
        roles = []
        advice = "The recorded check is sufficient to document the current limit."

        def model(messages, *, purpose, **_):
            roles.append(purpose)
            if purpose == "ticket_planner":
                self.assertIn("Review the recorded baseline without another run", json.dumps(messages))
                return {"content": advice}
            if len(roles) == 1:
                context = next(json.loads(row["content"].split("\n", 1)[1]) for row in messages
                               if row["role"] == "user" and row["content"].startswith("Recorded inputs"))
                return call("request_plan", "review", reason="Review the recorded baseline without another run",
                            evidence_refs=[context["baseline"]["id"]], unresolved="Describe the tested conditions.")
            self.assertIn(advice, json.dumps(messages))
            return call("finish", "finish-review", summary="Recorded conditions reviewed.")

        self.runtime.providers.complete = model
        ticket = self.runtime.create_ticket(self.project, "保留基线并核对现有证据。", {
            "continue_research": True, "distill": False, "budget_grant": {"max_evals": 1}})
        detail = self.settled(ticket["id"])
        self.assertEqual(roles, ["ticket_coder", "ticket_planner", "ticket_coder"])
        self.assertEqual(detail["consumed"]["evals"], 1)
        self.assertEqual(detail["status"], "delivered", detail["summary"])

    def test_repeated_planner_reads_can_end_with_real_advice(self):
        roles = []
        observations = []
        advice = "Use the verified shape checks when evaluating another implementation."

        def model(messages, *, purpose, **_):
            roles.append(purpose)
            self.assertLessEqual(len(roles), 8)
            if purpose == "ticket_planner":
                if roles.count("ticket_planner") <= 5:
                    return call("read_file", f"again-{len(roles)}", path="vector_add.py")
                return {"content": advice}
            observations.append(next(json.loads(row["content"].split("\n", 1)[1]) for row in messages
                                     if row["role"] == "user" and row["content"].startswith("Recorded inputs")))
            if len(observations) == 1:
                return call("deliver", "publish", summary="已验证原始实现。")
            return call("finish", "done", summary="保留已验证的快照，等待新输入。")

        self.runtime.providers.complete = model
        with self.runtime._condition:
            ticket = self.runtime.create_ticket(self.project, "请持续核查向量加法的实现。", {
                "continue_research": True, "criteria": {"correct": {"op": "verified"}}, "distill": False,
                "budget_grant": {"max_model_calls_per_cycle": 1}})
            self.runtime.replan_ticket(ticket["id"], reason="先看现有实现还能不能改进。")
        detail = self.settled(ticket["id"])
        self.assertEqual(detail["wait_reason"], "no_new_evidence", detail["summary"])
        self.assertEqual(roles, ["ticket_planner"] * 6 + ["ticket_coder"] * 2)
        self.assertEqual(observations[0]["plan"]["approach"], advice)

    def test_repeating_the_question_after_a_generation_limit_can_obtain_real_advice(self):
        advice = "The measured baseline is sufficient for this check."
        attempts = []
        observations = []

        def model(messages, *, purpose, **_):
            if purpose == "ticket_planner":
                attempts.append(purpose)
                if len(attempts) == 1:
                    raise ProviderError("No visible completion", "output_incomplete", "length")
                return {"content": advice}
            observations.append(json.loads(messages[-1]["content"].split("\n", 1)[1]))
            return call("finish", "done", summary="检查已结束。")

        self.runtime.providers.complete = model
        reason = "请核对基线是否足以支持结论。"
        with self.runtime._condition:
            ticket = self.runtime.create_ticket(self.project, "检查现有基线。", {"distill": False})
            self.runtime.replan_ticket(ticket["id"], reason=reason)
        self.assertEqual(self.settled(ticket["id"])["status"], "completed")
        self.assertEqual(observations[-1]["consultation"]["status"], "output_limit")
        self.runtime.replan_ticket(ticket["id"], reason=reason)
        self.assertEqual(self.settled(ticket["id"])["status"], "completed")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(observations[-1]["plan"]["approach"], advice)

    def test_new_question_during_private_consultation_discards_the_unfinished_answer(self):
        waiting, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        planner = []
        coder = []
        first = "先独立核对循环边界。"
        second = "改成只判断空向量语义。"
        advice = "Empty vectors are allowed by this interface."

        def model(messages, *, purpose, conversation, **_):
            if purpose == "ticket_planner":
                planner.append((conversation, json.dumps(messages, ensure_ascii=False)))
                if len(planner) == 1:
                    return call("read_file", "private-inspection", path="vector_add.py")
                if len(planner) == 2:
                    waiting.set()
                    self.assertTrue(release.wait(5))
                    return {"content": "Discard this obsolete decision."}
                return {"content": advice}
            coder.append(json.dumps(messages, ensure_ascii=False))
            return call("finish", "answer", summary="已按新问题完成核查。")

        self.runtime.providers.complete = model
        with self.runtime._condition:
            ticket = self.runtime.create_ticket(self.project, "请核对接口。", {"distill": False,
                "budget_grant": {"max_cycles": 6, "max_model_calls_per_cycle": 1}})
            self.runtime.replan_ticket(ticket["id"], reason=first)
        try:
            self.assertTrue(waiting.wait(5))
            self.runtime.replan_ticket(ticket["id"], reason=second)
        finally:
            release.set()
        done = self.settled(ticket["id"])
        self.assertEqual(done["status"], "completed", done["summary"])
        self.assertEqual(len(planner), 3)
        self.assertEqual(planner[0][0], planner[1][0])
        self.assertNotEqual(planner[1][0], planner[2][0])
        self.assertIn("private-inspection", planner[1][1])
        self.assertIn(second, planner[2][1])
        answer, = coder
        self.assertIn(advice, answer)
        self.assertNotIn("private-inspection", planner[2][1] + answer)
        self.assertNotIn("obsolete decision", answer)
        self.assertEqual(done["consumed"]["evals"], 1)

    def test_explicit_replan_can_read_evidence_before_returning_advice_to_coder(self):
        for cap in (1, 2):
            with self.subTest(max_model_calls_per_cycle=cap):
                roles = []
                advice = "Keep equal-length checks and try a different iteration strategy."
                reason = "请先重新判断哪种循环方案值得试验。"
                coder_calls = 0

                def model(messages, *, purpose, **_):
                    nonlocal coder_calls
                    roles.append(purpose)
                    if purpose == "ticket_planner":
                        receipts = [row for row in messages if row["role"] == "tool"
                                    and row.get("tool_call_id") == "inspect-implementation"]
                        if not receipts:
                            self.assertIn(reason, json.dumps(messages, ensure_ascii=False))
                            self.assertEqual(roles, ["ticket_planner"])
                            return call("read_file", "inspect-implementation", path="vector_add.py")
                        self.assertIn("Vectors must have equal lengths", receipts[-1]["content"])
                        return {"content": json.dumps({"approach": advice})}
                    self.assertEqual(purpose, "ticket_coder")
                    coder_calls += 1
                    if coder_calls == 1:
                        self.assertEqual(roles, ["ticket_planner", "ticket_planner", "ticket_coder"])
                        self.assertIn(advice, json.dumps(messages, ensure_ascii=False))
                        return call("deliver", "stage", summary="已保留通过核验的阶段成果。")
                    self.assertEqual(coder_calls, 2)
                    return call("finish", "finish-review", summary="已完成重新规划后的核对。")

                self.runtime.providers.complete = model
                with self.runtime._condition:
                    ticket = self.runtime.create_ticket(self.project, "持续优化，先保留通过校验的版本。", {
                        "continue_research": True, "distill": False, "criteria": {"verified": {"op": "verified"}},
                        "budget_grant": {"max_model_calls_per_cycle": cap},
                    })
                    self.runtime.replan_ticket(ticket["id"], reason=reason)
                detail = self.settled(ticket["id"])
                self.assertEqual(detail["wait_reason"], "no_new_evidence", detail["summary"])
                self.assertEqual(roles, ["ticket_planner", "ticket_planner", "ticket_coder", "ticket_coder"])
                self.assertEqual(detail["last_delivery"]["run_id"], detail["champion_run_id"])
                self.assertTrue(all(cycle["progress"].get("model_calls", 0) <= cap for cycle in detail["cycles"]))
