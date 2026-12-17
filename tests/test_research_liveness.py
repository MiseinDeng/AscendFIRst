"""Ticket decisions at idle boundaries and the status actually visible to main chat."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import unittest
from unittest.mock import patch

import test_autonomous_work as fixture
from ascendfirst.workboard import WorkBoard


class ResearchLiveness(unittest.TestCase):
    def setUp(self):
        self.bench = fixture.AutonomousWork()
        self.addCleanup(self.bench.doCleanups)
        self.bench.setUp()
        self.app = self.bench.app

    def test_unattended_return_gets_one_review_even_if_both_messages_say_done(self):
        self.bench.submit(lambda *_: fixture.tools(fixture.finish("Done. 已完成。")))
        detail = self.bench.wait()
        self.assertEqual(detail["status"], "queued")
        self.assertEqual([r["kind"] for r in detail["work_items"]], ["review", "initial"])
        self.assertEqual(len(self.bench.calls), 2)
        result = self.app.router.read_ticket(self.bench.ticket, status_only=True)
        self.assertFalse(result["ticket"]["wait_detail"]["explicit"])

    def test_question_answer_is_not_review_of_the_subsequent_measurement(self):
        def respond(data, messages, role, scope):
            if role == "ticket_coder":
                if data.get("returned_work"):
                    return fixture.tools(fixture.write(74), ("run_eval", {}), fixture.finish("Measured"))
                return fixture.tools(("request_plan", {"question": "Which tradeoff?", "reply_to": "issuer"}),
                                     fixture.finish("Asked", wait_for="Decision"))
            if not data["can_conclude"]:
                return fixture.tools(fixture.finish("Prioritize latency"))
            if data.get("returns"):
                self.assertEqual(data["assessment"]["status"], "met")
                self.assertEqual(data["draft_run_id"], data["champion_run_id"])
                self.assertEqual(data["workspace"]["from_work"], data["related_work"])
                self.assertIn(data["champion_run_id"], data["review_run_ids"])
                return fixture.tools(fixture.finish("Reviewed", wait_for="New measurements"))
            return fixture.tools(fixture.delegate("Test the candidate"), fixture.finish("Delegated"))

        self.bench.submit(respond)
        detail = self.bench.wait()
        self.assertEqual(detail["summary"], "New measurements")
        self.assertEqual(detail["work_counts"]["running"], 0)
        self.assertCountEqual([r["kind"] for r in detail["work_items"]], ["initial", "delegation", "question", "review"])

    def test_fast_return_to_released_session_reaches_a_fresh_planner(self):
        settled = threading.Event()
        original = WorkBoard.settle

        def observe(board, item, status, result):
            original(board, item, status, result)
            if item["role"] == "coder":
                settled.set()

        def respond(data, messages, role, scope):
            if role == "ticket_coder":
                return fixture.tools(fixture.write(81), fixture.finish("Candidate ready"))
            if data.get("returns"):
                return fixture.tools(("run_eval", {}), fixture.finish("Reviewed", close_ticket=True))
            if messages[-1]["role"] == "tool":
                self.assertTrue(settled.wait(5))
                return fixture.tools(fixture.finish("Sent", keep_context=False, wait_for="Candidate"))
            return fixture.tools(fixture.delegate("Prepare files", reply_to="issuer"))

        with patch.object(WorkBoard, "settle", observe):
            self.bench.submit(respond)
            detail = self.bench.wait("completed")
        self.assertEqual(self.app.store.run(detail["champion_run_id"])["evidence"]["metrics"]["cost"], 81)
        self.assertEqual(detail["work_counts"]["total"], 3)

    def test_explicit_wait_is_visible_and_repeated_main_chat_reads_refresh(self):
        def respond(*_):
            return fixture.tools(fixture.write(76), ("run_eval", {}),
                                 fixture.finish("两组输入通过，等待复测。", wait_for="新的设备测量"))
        ticket = self.bench.submit(respond)
        self.bench.wait()
        self.assertEqual(len(self.bench.calls), 1)
        self.assertEqual(self.app.router.list_tickets()[0]["wait_reason"], "no_new_evidence")
        observed = []

        def chat(messages, *, purpose, **kwargs):
            self.assertEqual(purpose, "main_chat")
            if messages[-1]["role"] == "tool":
                observed.append(json.loads(messages[-1]["content"]))
                if len(observed) == 2:
                    return {"content": "当前已暂停。", "tool_calls": []}
                self.app.pause_ticket(ticket)
            return fixture.tools(("read_ticket", {"ticket_id": ticket, "status_only": True}))

        self.app.providers.complete = chat
        with (patch("ascendfirst.agent.ticket_run_view", side_effect=AssertionError("Unexpected evidence load")),
              patch.object(self.app.store, "read_object", side_effect=AssertionError("Unexpected raw file read"))):
            self.app.route("这项工作现在为什么等着？", project_id=self.bench.project)
        waiting, paused = observed
        self.assertNotIn("runs", waiting)
        self.assertEqual(waiting["assessment"]["status"], "met")
        self.assertTrue(waiting["assessment"]["continue_research"])
        self.assertEqual(waiting["assessment"]["criteria"][0]["measured"], 76)
        self.assertEqual(waiting["ticket"]["wait_detail"],
                         {"role": "planner", "explicit": True, "waiting_for": "新的设备测量",
                          "scope": "current_decision", "on_unchanged_check": "stay_asleep"})
        self.assertEqual(waiting["ticket"]["summary"], "两组输入通过，等待复测。")
        self.assertIsNotNone(waiting["ticket"]["retry_at"])
        self.assertGreater(waiting["ticket"]["next_check_in_seconds"], 0)
        self.assertLess(waiting["ticket"]["observed_at"], waiting["ticket"]["retry_at"])
        self.assertEqual(paused["ticket"]["status"], "paused")
        self.assertEqual(paused["ticket"]["summary"], waiting["ticket"]["summary"])
        self.assertIsNone(paused["ticket"]["wait_reason"])
        self.assertNotIn("wait_detail", paused["ticket"])
        self.assertNotIn("check_schedule", paused["ticket"])
        self.assertNotIn("next_check_in_seconds", paused["ticket"])
        self.assertEqual(len(self.bench.calls), 1)

    def test_wait_reason_survives_reopen_and_unchanged_check_without_calling_planner(self):
        ticket = self.bench.submit(lambda *_: fixture.tools(fixture.finish("Audited", wait_for="Fresh data")))
        self.bench.wait()
        first = self.app.router.read_ticket(ticket, status_only=True)["ticket"]
        self.assertEqual(first["check_schedule"]["type"], "backoff")
        initial, following = first["check_schedule"]["intervals_seconds"][:2]
        self.assertLessEqual(first["next_check_in_seconds"], initial)
        # Let the scheduler check now instead of waiting for the actual timer.
        _, cut = self.app.tickets_service._claim(ticket)
        self.assertIsNone(cut)
        self.app.close()
        self.bench.open()
        current = self.bench.app.router.read_ticket(ticket, status_only=True)["ticket"]
        self.assertEqual(current["wait_detail"], first["wait_detail"])
        self.assertEqual(current["wait_detail"]["waiting_for"], "Fresh data")
        self.assertGreater(current["next_check_in_seconds"], initial)
        self.assertLessEqual(current["next_check_in_seconds"], following)
        self.assertEqual(len(self.bench.calls), 1)

    def test_status_distinguishes_the_last_trial_from_the_accepted_comparison(self):
        def respond(*_):
            evaluate = ("run_eval", {"paired_with": "champion"})
            return fixture.tools(fixture.write(75), evaluate, fixture.write(81), evaluate,
                                 fixture.finish("Reviewed", wait_for="More data"))

        ticket = self.bench.submit(respond)
        self.bench.wait()
        report = self.app.router.read_ticket(ticket, status_only=True)
        verdict, latest = report["assessment"], report["latest_run"]
        self.assertEqual(report["ticket"]["summary_source"], "planner")
        self.assertEqual(verdict["evidence_run_id"], report["ticket"]["champion_run_id"])
        criterion, = verdict["criteria"]
        self.assertEqual(criterion["aggregation"], "median_of_paired_improvements")
        self.assertEqual((criterion["baseline"], criterion["measured"], criterion["actual"]), (100, 75, 25))
        self.assertNotEqual(latest["id"], verdict["evidence_run_id"])
        self.assertFalse(latest["promoted"])
        self.assertEqual(latest["paired"]["reference_run_id"], verdict["evidence_run_id"])
        self.assertEqual(latest["paired"]["median_effect"], "regressed")
        self.assertAlmostEqual(latest["paired"]["median_improvement_percent"], -8)

    def test_user_control_wins_if_idle_review_has_not_been_dispatched(self):
        original = WorkBoard.dispatch

        for action, expected in (("pause_ticket", "paused"), ("stop_ticket", "stopped")):
            idle, release = threading.Event(), threading.Event()

            def dispatch(board, *args, **kwargs):
                if kwargs.get("kind") == "review":
                    idle.set()
                    self.assertTrue(release.wait(6))
                return original(board, *args, **kwargs)

            with self.subTest(action=action), patch.object(WorkBoard, "dispatch", dispatch):
                ticket = self.bench.submit(lambda *_: fixture.tools(fixture.finish("Returned")))
                try:
                    self.assertTrue(idle.wait(5))
                    getattr(self.app, action)(ticket)
                finally:
                    release.set()
                with self.app._condition:
                    self.assertTrue(self.app._condition.wait_for(lambda: self.app._active is None, timeout=5))
                self.assertEqual(self.app.ticket(ticket)["status"], expected)
                self.assertEqual(self.app.ticket_details(ticket)["work_counts"]["total"], 1)
        self.assertEqual(len(self.bench.calls), 2)

    def test_approved_command_is_not_still_waiting_for_permission(self):
        entered, release = threading.Event(), threading.Event()

        def execute(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(6))
            return {"stdout": "check", "stderr": "", "exit_code": 0}

        def respond(data, *_):
            if data.get("command_receipts"):
                return fixture.tools(fixture.finish("Reviewed", wait_for="External measurements"))
            return fixture.tools(("run_command", {"command": "private-command", "approval_reason": "Need host data"}),
                                 fixture.finish("Requested"))

        with patch("ascendfirst.work_execution.run_command", side_effect=execute), ThreadPoolExecutor(1) as pool:
            ticket = self.bench.submit(respond)
            self.bench.wait("work_approval")
            action, = self.app.actions.list("pending")
            waiting = self.app.router.read_ticket(ticket, status_only=True)["ticket"]["wait_detail"]
            self.assertEqual(waiting["scope"], "ticket")
            self.assertEqual(waiting["pending_approvals"], 1)
            self.assertEqual(waiting["running_commands"], 0)
            self.assertEqual(waiting["questions_under_review"], 0)
            self.assertEqual(waiting["commands"][0]["requested_at"], action["created_at"])
            self.assertIn("without executing", waiting["approval_effects"]["reject"])
            self.assertNotIn("private-command", str(waiting))
            self.assertIn("Need host data", str(waiting))
            task = pool.submit(self.app.confirm_approval, action["id"], True, expected_digest=action["digest"])
            try:
                self.assertTrue(entered.wait(5))
                running = self.app.router.read_ticket(ticket, status_only=True)["ticket"]["wait_detail"]
                self.assertEqual(running["pending_approvals"], 0)
                self.assertNotIn("approval_effects", running)
                self.assertEqual(running["running_commands"], 1)
            finally:
                release.set()
            task.result(5)
            self.bench.wait()
            self.assertEqual(self.app.router.read_ticket(ticket, status_only=True)["ticket"]["wait_detail"]["waiting_for"],
                             "External measurements")
