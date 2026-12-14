"""Natural-language research grants through main chat and the ticket controller."""

import json
import shutil
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.feedback import ToolProblem
from ascendfirst.runtime import Runtime
from ascendfirst.tickets import CycleLimit, _model_usage_scope


class Clock:
    def __init__(self):
        self.seconds = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()

    def time(self):
        return self.seconds

    def now(self):
        return datetime.fromtimestamp(self.seconds, timezone.utc).isoformat()

    def advance(self, seconds):
        self.seconds += seconds


class PersistentJourneysTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        project = root / "operator"
        example = Path(__file__).resolve().parents[1] / "examples" / "vector_add"
        shutil.copytree(example, project, ignore=shutil.ignore_patterns("__pycache__"))
        # Admission uses the real chat worker. The clock test advances claims
        # synchronously so the evaluator and model never race the fake clock.
        with patch("ascendfirst.tickets.Tickets.start"):
            self.runtime = Runtime(root / "state")
        self.addCleanup(self.runtime.close)
        self.project = self.runtime.store.save_project({"root": str(project)})["id"]

    def chat(self, text, *delegations):
        replies = iter([{
            "role": "assistant", "content": "", "tool_calls": [{
                "id": f"delegate-{index}", "name": "delegate", "arguments": arguments,
            }],
        } for index, arguments in enumerate(delegations)] + [{
            "role": "assistant", "content": "我已按这次委托处理。", "tool_calls": [],
        }])
        self.tool_replies = []
        self.active_turn = None

        def respond(messages, *, purpose, **kwargs):
            self.assertEqual(purpose, "main_chat")
            active = self.runtime._chat_active
            self.assertIsNotNone(active)
            if self.active_turn is None:
                self.active_turn = active
            self.assertEqual(self.active_turn, active)
            tail = messages[-1]
            if tail["role"] == "tool":
                self.tool_replies.append(json.loads(tail["content"]))
            return next(replies)

        self.runtime.providers.complete = respond
        return self.runtime.route(text, project_id=self.project)

    def tickets(self):
        return self.runtime.store.tickets()

    def grant(self, ticket):
        return ticket["spec"]["execution_grant"]["budget_grant"]

    def test_keep_working_on_the_active_project_without_inventing_a_total(self):
        text = "把现在这个算子继续优化，确认一版可用就保留，再接着研究。接口和验证标准别动。"
        result = self.chat(text, {"outcome": "ongoing_research"})
        ticket, = self.tickets()
        action, = self.runtime.actions.list()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(action["status"], "succeeded")
        self.assertEqual(ticket["grant_id"], action["id"])
        self.assertEqual(action["bindings"]["_authority"]["scope"]["turn_id"], self.active_turn)
        self.assertIn(self.active_turn, action["bindings"]["original_turns"])
        self.assertEqual([row["content"] for row in ticket["spec"]["originals"]], [text])
        self.assertTrue(ticket["spec"]["continue_research"])
        self.assertEqual(self.grant(ticket), {"max_model_calls_per_cycle": 40, "max_repairs_per_cycle": 1})
        info = self.runtime.tickets_service.detail(ticket["id"])
        self.assertIsNone(info["timing"]["deadline_at"])
        self.assertIsNone(info["physical_eval_ceiling"])
        self.assertEqual(self.runtime.actions.list("pending"), [])

    def test_one_quick_check_finishes_on_the_goal_without_an_invented_total(self):
        self.chat("这个版本帮我快速核对一下结果，核对完给我。", {"outcome": "verified_delivery"})
        ticket, = self.tickets()
        limits = self.grant(ticket)
        self.assertFalse(ticket["spec"].get("continue_research", False))
        self.assertEqual(limits, {"max_model_calls_per_cycle": 40, "max_repairs_per_cycle": 1})
        self.assertIsNone(self.runtime.ticket_details(ticket["id"])["physical_eval_ceiling"])
        self.assertEqual(self.runtime.actions.list("pending"), [])

    def test_old_explicit_limits_are_frozen_but_can_be_cleared_for_future_work(self):
        saved = {"max_chat_calls": 80, "max_cycles": 2, "max_evals": 5}
        self.runtime.store.set_setting("advanced_settings", saved)
        self.chat("核对先前版本", {"outcome": "verified_delivery"})
        first, = self.tickets()
        limits = self.grant(first)
        self.assertEqual((limits["max_cycles"], limits["max_evals"], limits["max_physical_runs"]), (2, 5, 5))
        self.assertEqual(self.runtime.advanced_settings()["max_chat_calls"], 80)
        self.runtime.set_advanced_settings({k: None for k in saved})
        self.chat("再核对新版本", {"outcome": "verified_delivery"})
        second, = [row for row in self.tickets() if row["id"] != first["id"]]
        self.assertFalse({"max_cycles", "max_evals", "max_physical_runs"} & self.grant(second).keys())
        self.assertEqual(self.runtime.ticket_details(first["id"])["budget"], limits)

    def test_explicit_ordinary_counter_can_narrow_an_open_allowance(self):
        self.chat("控制在九次评测内", {"outcome": "verified_delivery",
                                      "options": {"budget_grant": {"max_evals": 9}}})
        ticket, = self.tickets()
        self.assertEqual(self.grant(ticket)["max_physical_runs"], 9)
        self.assertNotIn("max_cycles", self.grant(ticket))
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_one_authorized_model_call_reaches_coder_with_the_original_request_and_baseline(self):
        self.assert_coder_gets_only_model_call()

    def test_explicit_replan_preserves_the_last_authorized_model_call_for_coder(self):
        self.assert_coder_gets_only_model_call(replan="请先用基线核对比较策略，再决定下一步。")

    def assert_coder_gets_only_model_call(self, *, replan=None):
        source = "核对现有算子基线结果，最多用一次模型调用。"
        self.chat(source, {"outcome": "verified_delivery", "options": {"budget_grant": {"max_model_calls": 1}}})
        ticket, = self.tickets()
        service = self.runtime.tickets_service
        calls = []
        if replan is not None:
            self.runtime.replan_ticket(ticket["id"], reason=replan)

        def respond(messages, *, purpose, **kwargs):
            self.assertEqual(purpose, "ticket_coder")
            calls.append(purpose)
            self.assertTrue(any(row.get("role") == "user" and row.get("content") == source for row in messages))
            detail = next(row["content"] for row in messages
                          if row.get("content", "").startswith("Recorded inputs for this cycle:"))
            baseline = self.runtime.ticket(ticket["id"])["baseline_run_id"]
            self.assertIsNotNone(baseline)
            self.assertEqual(json.loads(detail.split("\n", 1)[1])["baseline"]["id"], baseline)
            return {"content": "", "tool_calls": [{"id": "finish", "name": "finish",
                                                   "arguments": {"summary": "已核对基线。"}}]}

        self.runtime.providers.complete = respond
        claimed, cut = service._claim(ticket["id"])
        cancel = threading.Event()
        with _model_usage_scope(self.runtime, claimed):
            outcome = service._execute(claimed, cut, cancel)
        service._finish(claimed, cut, cancel, *outcome)
        final = service.detail(ticket["id"])
        self.assertEqual(final["status"], "completed")
        self.assertEqual(calls, ["ticket_coder"])
        self.assertEqual(final["consumed"]["evals"], 1)
        self.assertEqual(final["consumed"]["model_calls"], 1)
        self.assertEqual(final["model_usage"]["by_role"]["ticket_coder"]["logical_calls"], 1)
        plan = final["cycles"][-1]["plan"]
        self.assertEqual(plan["status"], "budget_reserved" if replan else "not_requested")
        if replan is not None:
            self.assertEqual(plan["reason"], replan)

    def test_timed_work_allows_optional_totals_without_short_defaults(self):
        timed = {"max_seconds": 6 * 3600}
        self.chat("这次给你六小时来跑这轮优化，保持原来的验证范围。",
                  {"outcome": "verified_delivery", "options": {"budget_grant": timed}})
        constrained = {**timed, "max_evals": 120, "max_model_calls": 300}
        self.chat("再委托一轮，可以持续六小时，最多评测一百二十次，模型调用最多三百次。",
                  {"outcome": "ongoing_research", "options": {"budget_grant": constrained}})
        tickets = self.tickets()
        self.assertEqual(len(tickets), 2)
        first = next(ticket for ticket in tickets if not ticket["spec"].get("continue_research"))
        second = next(ticket for ticket in tickets if ticket["spec"].get("continue_research"))
        self.assertEqual(self.grant(first), {
            **timed, "max_model_calls_per_cycle": 40, "max_repairs_per_cycle": 1,
        })
        self.assertEqual(self.grant(second), {
            **constrained, "max_physical_runs": 120, "max_model_calls_per_cycle": 40, "max_repairs_per_cycle": 1,
        })
        self.assertEqual(self.runtime.actions.list("pending"), [])

    def test_continuous_work_inherits_policy_limits_and_cannot_exceed_them_silently(self):
        cap = {"max_seconds": 6 * 3600, "max_evals": 80, "max_physical_runs": 85, "max_model_calls": 200}
        self.runtime.actions.set_policy("project_turbo", budget_grant=cap, expected_version=0)
        self.chat("用工作区已给的额度持续做这个算子，已有校验别放松。", {"outcome": "ongoing_research"})
        existing, = self.tickets()
        self.assertEqual(self.grant(existing), {
            **cap, "max_model_calls_per_cycle": 40, "max_repairs_per_cycle": 1,
        })
        for key, value in cap.items():
            with self.subTest(limit=key):
                result = self.chat("接着优化这个算子，仍按目前的工作区授权执行。",
                                   {"outcome": "ongoing_research", "options": {"budget_grant": {key: value + 1}}})
                denied, = self.tool_replies
                self.assertEqual(result["status"], "completed")
                self.assertEqual(denied["code"], "outside_grant")
                self.assertEqual(denied["available"]["budget"][key], value)
                self.assertEqual([ticket["id"] for ticket in self.tickets()], [existing["id"]])
        self.assertEqual(len(self.runtime.actions.list()), 1)
        self.assertEqual(self.runtime.actions.list("pending"), [])

    def test_contract_caps_apply_before_automatic_admission(self):
        path = Path(self.runtime.store.project(self.project)["root"]) / "ascendfirst.json"
        source = json.loads(path.read_text(encoding="utf-8"))
        for mode in ("project_turbo", "unrestricted_turbo"):
            policy = self.runtime.actions.policy()
            self.runtime.actions.set_policy(mode, expected_version=policy["revision"])
            for outcome, key, limit, proposed in (("verified_delivery", "max_evals", 1, 4),
                                                  ("ongoing_research", "max_model_calls", 2, 100)):
                with self.subTest(mode=mode, key=key):
                    path.write_text(json.dumps({**source, "budget": {key: limit}}), encoding="utf-8")
                    args = {"outcome": outcome, "options": {"budget_grant": {key: proposed}}}
                    self.chat(f"Retain the configured capacity for {key}.", args)
                    self.assertEqual(self.tool_replies[0]["code"], "outside_grant")
                    self.assertEqual(self.tool_replies[0]["available"]["budget"][key], limit)
                    self.assertEqual(self.tickets(), [])
                    self.assertEqual(self.runtime.actions.list("pending"), [])
        self.chat("Review the higher allowance before starting.", {**args, "approval_reason": "Extra work."})
        action, = self.runtime.actions.list("pending")
        ticket = self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])["result"]
        self.assertEqual(self.grant(ticket)["max_model_calls"], 100)

    def test_ordinary_work_inherits_a_larger_explicit_workspace_allocation(self):
        self.runtime.actions.set_policy("project_turbo", budget_grant={"max_cycles": 7, "max_evals": 12}, expected_version=0)
        self.chat("完成这项交付，使用工作区已设额度。", {"outcome": "verified_delivery"})
        ticket, = self.tickets()
        limits = self.grant(ticket)
        self.assertEqual((limits["max_cycles"], limits["max_evals"], limits["max_physical_runs"]), (7, 12, 12))

    def test_paused_ticket_extends_its_absolute_deadline_and_replans_at_the_new_version(self):
        deadline = int(Clock().time())
        ticket = self.runtime.create_ticket(self.project, "Review the baseline.",
                                            {"budget_grant": {"deadline_at": deadline}})
        paused = self.runtime.pause_ticket(ticket["id"])
        extended = self.runtime.extend_ticket_budget(ticket["id"], {"deadline_at": deadline + 3600},
                                                     expected_version=paused["version"])
        self.assertEqual(extended["budget"]["deadline_at"], deadline + 3600)
        self.assertEqual(extended["status"], "paused")
        with self.assertRaises(ActionConflict):
            self.runtime.replan_ticket(ticket["id"], expected_version=paused["version"])
        replanned = self.runtime.replan_ticket(ticket["id"], expected_version=extended["version"])
        self.assertEqual(replanned["status"], "queued")

    def test_repeated_or_changed_parameters_in_the_same_user_turn_cannot_issue_another_grant(self):
        self.runtime.actions.set_policy("project_turbo", budget_grant={"max_seconds": 10 * 3600}, expected_version=0)
        first = {"outcome": "ongoing_research", "options": {"budget_grant": {"max_seconds": 2 * 3600}}}
        shorter = {"outcome": "ongoing_research", "options": {"budget_grant": {"max_seconds": 3600}}}
        self.chat("接下来持续两小时改善这个算子，达标后还有时间就接着做。", first, first, shorter)
        ticket, = self.tickets()
        action, = self.runtime.actions.list()
        self.assertEqual(ticket["grant_id"], action["id"])
        accepted, replay, refused = self.tool_replies
        self.assertEqual(accepted["approval"]["receipt"]["id"], ticket["id"])
        self.assertEqual(replay["approval"]["id"], accepted["approval"]["id"])
        self.assertEqual(refused["code"], "outside_grant")
        # Even a replay below the chat boundary cannot spend the same turn twice.
        authority = action["bindings"]["_authority"]
        duplicate = self.runtime.actions.propose("create_ticket", action["params"], **authority)
        self.assertEqual(duplicate["id"], action["id"])
        options = {**action["params"]["options"], **shorter["options"]}
        with self.assertRaises(ToolProblem) as denied:
            self.runtime.actions.propose("create_ticket", {**action["params"], "options": options}, **authority)
        self.assertEqual(denied.exception.code, "outside_grant")
        self.assertEqual(self.tickets(), [ticket])
        self.assertEqual(self.grant(ticket)["max_seconds"], 2 * 3600)
        self.assertEqual(self.runtime.actions.list("pending"), [])

    def test_waiting_for_approval_and_requeueing_preserve_the_original_clock_and_used_quota(self):
        runtime = self.runtime
        service = runtime.tickets_service
        runtime.actions.set_policy("confirm", expected_version=0)
        clock = Clock()
        with ExitStack() as stack:
            for module in ("actions", "store", "tickets"):
                stack.enter_context(patch(f"ascendfirst.{module}.now", clock.now))
            stack.enter_context(patch("ascendfirst.tickets.time", clock))
            stack.enter_context(patch("ascendfirst.continuation.storage_available", return_value=True))
            submitted = clock.now()
            duration = 90 * 60
            proposal = self.chat("请持续做九十分钟，授权一次模型调用来核对优化方向。", {
                "outcome": "ongoing_research",
                "options": {"budget_grant": {"max_seconds": duration, "max_model_calls": 1}},
            })
            pending, = proposal["approvals"]
            self.assertEqual(pending["status"], "pending")
            self.assertEqual(self.tickets(), [])
            clock.advance(2 * 3600)
            approved_at = clock.now()
            approval = runtime.confirm_approval(pending["id"], expected_digest=pending["digest"])
            ticket_id = approval["result"]["id"]
            original = service.detail(ticket_id)
            self.assertEqual(approval["approval"]["created_at"], submitted)
            self.assertEqual(original["timing"]["approved_at"], approved_at)
            self.assertEqual(original["timing"]["remaining_seconds"], duration)
            self.assertEqual(original["timing"]["elapsed_seconds"], 0)
            deadline = original["timing"]["deadline_at"]

            clock.advance(60)
            first, cut = service._claim(ticket_id)
            self.assertEqual(first["status"], "running")
            service._reserve(ticket_id, first["attempt_no"], cut, threading.Event(),
                             "model_calls", "max_model_calls_per_cycle")
            runtime.pause_ticket(ticket_id)
            clock.advance(120)
            runtime.resume_ticket(ticket_id)
            queued = service.detail(ticket_id)
            self.assertEqual(queued["status"], "queued")
            self.assertEqual(queued["timing"]["deadline_at"], deadline)
            self.assertEqual(queued["timing"]["remaining_seconds"], duration - 180)
            self.assertEqual(queued["grant_id"], original["grant_id"])
            self.assertEqual(queued["consumed"]["model_calls"], 1)
            second, cut = service._claim(ticket_id)
            self.assertEqual(second["status"], "running")
            self.assertGreater(second["attempt_no"], first["attempt_no"])
            with self.assertRaisesRegex(CycleLimit, "total model calls"):
                service._reserve(ticket_id, second["attempt_no"], cut, threading.Event(),
                                 "model_calls", "max_model_calls_per_cycle")

            runtime.pause_ticket(ticket_id)
            clock.advance(duration)
            runtime.resume_ticket(ticket_id)
            blocked, _ = service._claim(ticket_id)
            self.assertEqual(blocked["status"], "blocked")
            final = service.detail(ticket_id)
            self.assertEqual(final["timing"]["deadline_at"], deadline)
            self.assertEqual(final["timing"]["remaining_seconds"], 0)
            self.assertIn("time budget", final["blocked_reason"])


if __name__ == "__main__":
    unittest.main()
