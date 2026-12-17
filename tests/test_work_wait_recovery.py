"""Waiting decisions and directed messages survive unrelated work and controls."""

import threading
import unittest
from unittest.mock import patch

import test_autonomous_work as fixture
import test_unattended_dependencies as dependency_fixture

from ascendfirst import work
from ascendfirst.actions import ActionConflict
from ascendfirst.question_review import _event as record_question
from ascendfirst.store import new_id
from ascendfirst.workboard import WorkBoard


class WorkWaitRecovery(unittest.TestCase):
    def setUp(self):
        self.bench = fixture.AutonomousWork()
        self.addCleanup(self.bench.doCleanups)
        self.bench.setUp()
        self.app = self.bench.app

    def check_read_only_return(self, *, continuous, helper_role):
        waiting = threading.Event()
        original = WorkBoard.settle

        def settle(board, item, status, result):
            original(board, item, status, result)
            if item["context"]["kind"] == "initial" and status == "waiting":
                waiting.set()

        def respond(facts, messages, role, scope):
            if facts["read_only"]:
                self.assertTrue(waiting.wait(5))
                return fixture.tools(fixture.finish("Documentation checklist returned."))
            self.assertNotIn("returns", facts)
            return fixture.tools(fixture.delegate("Read documentation", role=helper_role, read_only=True),
                                 fixture.finish("No measurement yet.", wait_for="Independent measurement"))

        with patch.object(WorkBoard, "settle", settle):
            self.bench.submit(respond, continuous=continuous)
            result = self.bench.wait("no_new_evidence")
        self.assertEqual(result["assessment"]["status"], "unmet")
        self.assertEqual(result["summary"], "Independent measurement")
        self.assertEqual(len(self.bench.calls), 2)

    def test_read_only_planner_does_not_complete_the_waiting_coders_ticket(self):
        self.check_read_only_return(continuous=False, helper_role="planner")

    def test_read_only_coder_does_not_wake_the_waiting_planners_ticket(self):
        self.check_read_only_return(continuous=True, helper_role="coder")

    def test_resume_keeps_explicit_evidence_wait_until_a_distinct_measurement(self):
        measured = new_id()

        def respond(facts, messages, role, scope):
            if "returns" in facts:
                self.assertEqual(facts["review_run_ids"], [measured])
                return fixture.tools(fixture.finish("Reviewed the new measurement.", wait_for="Another measurement"))
            return fixture.tools(fixture.finish("No independent evidence.", wait_for="Independent measurement"))

        ticket = self.bench.submit(respond, continuous=True)
        waiting = self.bench.wait("no_new_evidence")
        self.app.pause_ticket(ticket)
        self.app.resume_ticket(ticket)
        self.app.resume_ticket(ticket)
        current = self.bench.wait("no_new_evidence")
        self.assertEqual(current["summary"], waiting["summary"])
        self.assertEqual(current["consumed"]["model_calls"], 1)

        with self.app._condition:
            self.app.store.write("""INSERT INTO runs(id,ticket_id,attempt_no,parent_run_id,ref_run_id,
                source_hash,eval_key,status,units,manifest,result,created_at)
                SELECT ?,ticket_id,attempt_no,parent_run_id,ref_run_id,source_hash,?,status,units,manifest,
                       json_set(result,'$.metrics.cost',99),created_at FROM runs WHERE id=?""",
                (measured, "d" * 64, waiting["baseline_run_id"]))
            self.app._condition.notify_all()
        with self.app._condition:
            self.assertTrue(self.app._condition.wait_for(
                lambda: self.app.store.ticket(ticket)["summary"] == "Another measurement", timeout=5))
        reviewed = self.bench.wait("no_new_evidence")
        self.assertEqual(reviewed["consumed"]["model_calls"], 2)

    def check_directed_return_with_pending_approval(self, *, planner_first):
        waiting = threading.Event()
        planner_returned = threading.Event()
        approvals = []
        original = WorkBoard.settle

        def settle(board, item, status, result):
            original(board, item, status, result)
            if item["role"] == "coder" and status == "waiting":
                approvals.extend(result["pending"])
                waiting.set()
            if item["role"] == "planner":
                planner_returned.set()

        def respond(facts, messages, role, scope):
            if role == "ticket_planner":
                if not planner_first:
                    self.assertTrue(waiting.wait(5))
                return fixture.tools(fixture.finish("Use the local alternative."))
            if facts.get("returned_work"):
                action, = facts["command_approvals"]
                self.assertEqual(approvals, [action["id"]])
                self.assertEqual(self.app.actions.get(action["id"])["status"], "pending")
                return fixture.tools(("withdraw_approval", {"action_id": action["id"], "reason": "Use local alternative"}),
                                     fixture.finish("Used the local alternative."))
            finish = fixture.finish("Waiting for a command or an alternative.")
            if messages[-1]["role"] == "tool":
                self.assertTrue(planner_returned.wait(5))
                return fixture.tools(finish)
            requests = [
                ("run_command", {"command": "fixture-command", "approval_reason": "Optional remote diagnostic"}),
                ("request_plan", {"question": "Find a local alternative", "reply_to": "issuer"})]
            if not planner_first:
                requests.append(finish)
            return fixture.tools(*requests)

        with patch("ascendfirst.work_execution.run_command") as launch, patch.object(WorkBoard, "settle", settle):
            ticket = self.bench.submit(respond, continuous=False)
            self.bench.wait("completed")
        receipt = self.app.store.one("""SELECT claimed_at FROM work_events WHERE ticket_id=?
            AND operation_key GLOB 'return:*' AND recipient_id IS NOT NULL""", (ticket,))
        self.assertTrue(receipt["claimed_at"])
        self.assertTrue(self.app.actions.get(approvals[0])["receipt"]["withdrawn"])
        self.assertFalse(self.app.actions.list("pending"))
        launch.assert_not_called()

    def test_directed_return_after_the_worker_waits_for_approval(self):
        self.check_directed_return_with_pending_approval(planner_first=False)

    def test_directed_return_before_the_worker_waits_for_approval(self):
        self.check_directed_return_with_pending_approval(planner_first=True)


class DependencyPauseRecovery(unittest.TestCase):
    def setUp(self):
        self.harness = dependency_fixture.UnattendedDependencies()
        self.addCleanup(self.harness.doCleanups)
        self.harness.setUp()
        self.bench = self.harness.workbench
        self.app = self.harness.app

    def submit_waiting(self):
        respond, observations = self.harness.external(keep_context=True, expected_source="user")
        self.harness.submit(respond)
        waiting = self.harness.show_wait("work_dependency")
        report, = work.pending_dependencies(self.app)
        return self.harness.ticket, report, observations, waiting

    def test_resume_restores_the_same_question_and_delivers_the_answer_to_its_planner(self):
        ticket, report, observations, waiting = self.submit_waiting()
        with self.app.store.transaction() as db:
            record_question(db, report, "chat-question", {"question": report["question"]})
        visible, = self.app.questions.pending()
        self.app.pause_ticket(ticket)
        self.assertFalse(work.pending_dependencies(self.app))
        self.assertFalse(self.app.questions.pending())
        self.app.resume_ticket(ticket)
        resumed = self.harness.show_wait("work_dependency")
        self.assertEqual(work.pending_dependencies(self.app), [report])
        self.assertEqual(self.app.questions.pending(), [visible])
        self.assertEqual(resumed["consumed"]["model_calls"], waiting["consumed"]["model_calls"])
        with self.app.store.transaction() as db:
            bound = self.app.questions.bind_input(db, question_id=report["id"], turn_id="after-resuming",
                                                  message="Use the original device.", project_id=self.bench.project)
            self.assertEqual(bound["answer_to"]["id"], report["id"])
        with self.app._condition:
            self.app._condition.notify_all()
        finished = self.harness.show_wait("no_new_evidence")
        self.assertEqual(finished["consumed"]["model_calls"], 4)
        self.assertEqual([status for _, status in observations], ["reported", "answered"])
        self.assertEqual(observations[0][0], observations[1][0])
        self.assertFalse(work.pending_dependencies(self.app))

    def test_new_measurement_after_dependency_wait_reaches_one_planner(self):
        ticket, report, _, waiting = self.submit_waiting()
        seen = []
        measured = new_id()

        def respond(facts, messages, role, scope):
            self.assertEqual(facts["review_run_ids"], [measured])
            self.assertIn(report["id"], [d["id"] for d in facts["dependencies"]])
            seen.append((role, facts["run_count"]))
            return fixture.tools(fixture.finish("Measured independently", wait_for="More evidence"))

        self.bench.script = respond
        with self.app._condition:
            self.app.store.write("""INSERT INTO runs(id,ticket_id,attempt_no,parent_run_id,ref_run_id,
                source_hash,eval_key,status,units,manifest,result,created_at)
                SELECT ?,ticket_id,attempt_no,parent_run_id,ref_run_id,?,?,status,units,manifest,result,created_at
                FROM runs WHERE id=?""", (measured, "c" * 64, "d" * 64, waiting["baseline_run_id"]))
            self.app._condition.notify_all()
            self.assertTrue(self.app._condition.wait_for(lambda: len(seen) or self.bench.errors, timeout=5))
        detail = self.bench.wait("work_dependency")
        self.assertEqual(seen, [("ticket_planner", waiting["consumed"]["evals"] + 1)])
        self.assertEqual(work.pending_dependencies(self.app)[0]["id"], report["id"])
        self.assertEqual(detail["consumed"]["model_calls"], waiting["consumed"]["model_calls"] + 1)

    def test_steering_while_paused_still_invalidates_the_old_question(self):
        ticket, report, _, _ = self.submit_waiting()
        self.app.pause_ticket(ticket)
        self.bench.script = lambda *_: fixture.tools(fixture.finish("Revised task requires no follow-up."))
        self.app.steer_ticket(ticket, "Use only the existing measurements.")
        self.app.resume_ticket(ticket)
        self.harness.show_wait("no_new_evidence")
        self.assertFalse(work.pending_dependencies(self.app))
        with self.app.store.transaction() as db:
            with self.assertRaises(ActionConflict):
                work.answer_dependency(self.app, db, report["id"], "Use the original device.", "after-steering")
