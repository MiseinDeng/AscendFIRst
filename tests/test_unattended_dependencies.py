"""Autonomous work and directed dependency receipts with no external execution."""

import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import test_autonomous_work as fixture
from ascendfirst.actions import ActionConflict
from ascendfirst import work


MISSING = "Need a measurement on another device before comparing hardware."


def answer_choice(report, decision="require_user"):
    return "resolve_dependency", {"dependency_id": report["id"], "decision": decision,
                                  "reason": "Existing evidence determines which part still needs work."}


class UnattendedDependencies(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("ascendfirst.question_review.review_waiting"))
        self.workbench = fixture.AutonomousWork()
        self.addCleanup(self.workbench.doCleanups)
        self.workbench.setUp()
        self.app = self.workbench.app

    def submit(self, respond, **budget):
        self.ticket = self.workbench.submit(respond, **budget)

    def show_wait(self, reason, *, cost=86):
        detail = self.workbench.wait(reason)
        self.assertEqual(detail["last_delivery"]["run_id"], detail["champion_run_id"])
        run = self.app.store.run(detail["champion_run_id"])
        self.assertEqual(run["evidence"]["metrics"]["cost"], cost)
        return detail

    def test_legacy_question_is_reviewed_and_discarded_in_one_coder_flow(self):
        access = self.app.actions.policy()
        self.app.actions.set_policy("unrestricted_turbo", expected_version=access["revision"])

        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return fixture.tools(fixture.write(86), ("run_eval", {}), ("ask_user", {"question": MISSING}))
            if facts.get("returns"):
                report, = facts["dependencies"]
                return fixture.tools(answer_choice(report, "abandoned"), fixture.finish("Existing evidence suffices."))
            return fixture.tools(fixture.delegate("candidate"), fixture.finish(keep_context=False))

        self.submit(respond)
        detail = self.show_wait("no_new_evidence")
        self.assertEqual(detail["consumed"]["model_calls"], 3)
        for role, _, _, names in self.workbench.calls:
            self.assertIn("report_dependency", names, role)
            self.assertNotIn("ask_user", names, role)
        self.assertFalse(work.pending_dependencies(self.app))
        self.assertEqual(self.app.store.one("SELECT count(*) AS n FROM work_events WHERE kind='dependency_decision'")["n"], 1)

    def test_legacy_question_from_initial_planner_gets_internal_review(self):
        def respond(facts, messages, role, scope):
            self.assertEqual(role, "ticket_planner")
            if facts.get("dependencies"):
                report, = facts["dependencies"]
                return fixture.tools(answer_choice(report, "abandoned"), fixture.finish("Use the existing setup."))
            return fixture.tools(("ask_user", {"question": MISSING}))

        self.submit(respond)
        detail = self.workbench.wait("no_new_evidence")
        self.assertEqual(detail["consumed"]["model_calls"], 2)
        self.assertNotIn(MISSING, str(detail.get("work_items")))
        self.assertFalse(work.pending_dependencies(self.app))
        report, = work.dependencies(self.app.store, ticket_id=self.ticket)
        self.assertEqual(report["status"], "abandoned")

    def test_different_questions_and_evidence_survive_a_shared_missing_label(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                assignment = facts["assignment"]
                report = ("report_dependency", {"question": f"Choose settings for {assignment}.", "missing": "Test device"})
                return fixture.tools(fixture.write(int(assignment)), ("run_eval", {}), report, report, fixture.finish())
            if facts.get("returns"):
                reports = facts["dependencies"]
                self.assertEqual({r["question"] for r in reports}, {"Choose settings for 86.", "Choose settings for 78."})
                self.assertEqual(len({tuple(r["evidence_refs"]) for r in reports}), 2)
                return fixture.tools(*(answer_choice(r, "abandoned") for r in reports), fixture.finish())
            return fixture.tools(fixture.delegate("86"), fixture.delegate("78"), fixture.finish())

        self.submit(respond)
        self.show_wait("no_new_evidence", cost=78)
        self.assertEqual(len(work.dependencies(self.app.store, ticket_id=self.ticket)), 2)

    def test_only_coder_waiting_on_supplement_still_gets_independent_review(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return fixture.tools(fixture.write(86), ("run_eval", {}),
                     ("run_command", {"command": "fixture", "approval_reason": MISSING}), fixture.finish())
            if facts.get("returns"):
                action, = facts["command_approvals"]
                return fixture.tools(("withdraw_approval", {"action_id": action["id"], "reason": "Supplement unnecessary"}),
                                     fixture.finish())
            return fixture.tools(fixture.delegate("candidate"), fixture.finish(keep_context=False))

        with patch("ascendfirst.work_execution.run_command") as launch:
            self.submit(respond)
            detail = self.show_wait("no_new_evidence")
            self.assertEqual(detail["consumed"]["model_calls"], 3)
            self.assertFalse(self.app.actions.list("pending"))
            launch.assert_not_called()

    def test_final_review_can_close_after_returned_workers_asked_to_wait_for_review(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return fixture.tools(fixture.write(86), ("run_eval", {}),
                                     fixture.finish("Verified the candidate.", wait_for="Independent Planner review"))
            if "returns" in facts:
                return fixture.tools(("deliver", {"summary": "Save the verified source."}),
                                     fixture.finish("Independent evidence reviewed. Complete the ticket.", close_ticket=True))
            return fixture.tools(fixture.delegate("candidate"),
                                 fixture.finish("Waiting for the Coder's return.", wait_for="Candidate verification"))

        self.submit(respond)
        detail = self.show_wait("completed")
        self.assertEqual(detail["consumed"]["model_calls"], 3)
        self.assertEqual(len(detail["deliveries"]), 1)
        self.assertEqual({row["status"] for row in detail["work_items"]}, {"finished"})

    def test_close_reports_the_original_hard_blockers_and_retries_after_settling_them(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return fixture.tools(fixture.write(86), ("run_eval", {}),
                    ("report_dependency", {"question": MISSING, "missing": "A second device"}),
                    ("run_command", {"command": "fixture diagnostic", "approval_reason": MISSING}), fixture.finish())
            if "returns" in facts:
                action, = facts["command_approvals"]
                report, = facts["dependencies"]
                if messages[-1]["role"] == "tool":
                    receipt = json.loads(messages[-1]["content"])
                    self.assertEqual(receipt["code"], "unfinished_work")
                    self.assertEqual(receipt["execution_state"], "not_run")
                    self.assertEqual(receipt["work"], [{"id": report["source_id"], "status": "waiting"}])
                    self.assertEqual(receipt["pending"], [{"id": action["id"], "status": "pending"}])
                    self.assertEqual(receipt["dependencies"], [{"id": report["id"], "status": "reported"}])
                    self.assertIn("resolve_dependency", receipt["next_step"])
                    return fixture.tools(answer_choice(report, "abandoned"),
                        ("withdraw_approval", {"action_id": action["id"], "reason": "Supplemental command unnecessary"}),
                        fixture.finish("Independent evidence suffices.", close_ticket=True))
                return fixture.tools(fixture.finish("Independent evidence suffices.", close_ticket=True))
            return fixture.tools(fixture.delegate("candidate"), fixture.finish())

        with patch("ascendfirst.work_execution.run_command") as launch:
            self.submit(respond)
            detail = self.show_wait("completed")
            self.assertEqual(detail["consumed"]["model_calls"], 4)
            self.assertFalse(self.app.actions.list("pending"))
            launch.assert_not_called()

    def test_unapproved_command_neither_runs_nor_delays_independent_review_and_delivery(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                if facts["assignment"] == "candidate":
                    return fixture.tools(fixture.write(86), ("run_eval", {}), fixture.finish())
                return fixture.tools(("run_command", {"command": "fixture", "approval_reason": MISSING}),
                                     fixture.finish("Await the extra device."))
            if facts.get("returns"):
                self.assertEqual(len(facts["command_approvals"]), 1)
                return fixture.tools(fixture.finish("Independent candidate verified."))
            return fixture.tools(fixture.delegate("candidate"), fixture.delegate("extra"), fixture.finish())

        with patch("ascendfirst.work_execution.run_command") as launch:
            self.submit(respond)
            detail = self.show_wait("work_approval")
            self.assertEqual(detail["consumed"]["model_calls"], 4)
            self.assertEqual(len(self.app.actions.list("pending")), 1)
            launch.assert_not_called()

    def test_planner_withdraws_the_exact_optional_approval_without_another_model_round(self):
        approval_ids = []

        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                if facts["assignment"] == "candidate":
                    return fixture.tools(fixture.write(86), ("run_eval", {}), fixture.finish())
                return fixture.tools(("run_command", {"command": "fixture", "approval_reason": MISSING}), fixture.finish())
            if facts.get("returns"):
                action, = facts["command_approvals"]
                approval_ids.append(action["id"])
                return fixture.tools(("withdraw_approval", {"action_id": action["id"], "reason": "Diagnostic superseded"}),
                                     fixture.finish("Independent evidence already resolves the diagnostic."))
            return fixture.tools(fixture.delegate("candidate"), fixture.delegate("extra"), fixture.finish())

        with patch("ascendfirst.work_execution.run_command") as launch:
            self.submit(respond)
            detail = self.show_wait("no_new_evidence")
            action = self.app.actions.get(approval_ids[0])
            self.assertEqual(action["status"], "expired")
            self.assertEqual(action["receipt"], {"started": False, "withdrawn": True, "error": "Diagnostic superseded"})
            with self.assertRaises(ActionConflict):
                self.app.confirm_approval(action["id"], True, expected_digest=action["digest"])
            self.assertEqual(detail["consumed"]["model_calls"], 4)
            launch.assert_not_called()

    def test_unverified_candidate_remains_a_draft_while_command_is_pending(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                if facts["assignment"] == "candidate":
                    return fixture.tools(fixture.write(-1), ("run_eval", {}), fixture.finish())
                return fixture.tools(("run_command", {"command": "fixture", "approval_reason": MISSING}), fixture.finish())
            if facts.get("returns"):
                return fixture.tools(fixture.finish("Established that the edited version failed verification."))
            return fixture.tools(fixture.delegate("candidate"), fixture.delegate("extra"), fixture.finish())

        with patch("ascendfirst.work_execution.run_command") as launch:
            self.submit(respond)
            detail = self.workbench.wait("work_approval")
            self.assertNotEqual(detail["assessment"]["status"], "met")
            self.assertIsNone(detail["last_delivery"])
            self.assertEqual(self.workbench.drafts(detail)["candidate"], "-1")
            launch.assert_not_called()

    def test_one_command_receipt_wakes_the_owner_while_another_waits(self):
        self.check_partial_command_wait()

    def test_other_command_keeps_its_original_approval_across_funded_slices(self):
        self.check_partial_command_wait(sliced=True)

    def check_partial_command_wait(self, *, sliced=False):
        received = {}
        first_received = threading.Event()

        def respond(facts, messages, role, scope):
            if role == "ticket_planner":
                if "returns" in facts:
                    return fixture.tools(fixture.finish("Diagnostic returns considered."))
                return fixture.tools(fixture.delegate("diagnostics"), fixture.finish())
            if receipts := facts.get("command_receipts"):
                identifier, = receipts
                if messages[-1]["role"] != "tool":
                    return fixture.tools(("run_command", {"receipt_id": identifier}))
                received[identifier] = json.loads(messages[-1]["content"])["status"]
                first_received.set()
                return fixture.tools(fixture.finish())
            return fixture.tools(*[("run_command", {"command": command, "approval_reason": MISSING})
                                    for command in ("first diagnostic", "second diagnostic")], fixture.finish())

        fixture_command = {"stdout": "diagnostic output", "stderr": "", "exit_code": 0}
        with patch("ascendfirst.work_execution.run_command", return_value=fixture_command) as launch:
            self.submit(respond, **({"max_model_calls_per_cycle": 1, "max_cycles": 10} if sliced else {}))
            self.workbench.wait("work_approval")
            actions = sorted(self.app.actions.list("pending"), key=lambda a: a["params"]["command"])
            first, second = actions
            self.app.confirm_approval(first["id"], False, expected_digest=first["digest"])
            self.assertTrue(first_received.wait(5))
            self.assertEqual(received, {first["id"]: "rejected"})
            self.assertEqual(self.app.actions.get(second["id"])["status"], "pending")
            if sliced:
                self.workbench.wait("work_approval")
                owner = self.app.store.one("SELECT attempt_no FROM work_items WHERE id=?", (second["bindings"]["work"]["work_id"],))
                self.assertGreater(owner["attempt_no"], second["bindings"]["work"]["attempt_no"])
            self.app.confirm_approval(second["id"], sliced, expected_digest=second["digest"])
            self.workbench.wait("no_new_evidence")
            self.assertEqual(received, {first["id"]: "rejected", second["id"]: "succeeded" if sliced else "rejected"})
            self.assertEqual(launch.call_count, int(sliced))

    def external(self, *, keep_context, expected_source, before_answer=None):
        observations = []

        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return fixture.tools(fixture.write(86), ("run_eval", {}),
                                     ("report_dependency", {"question": MISSING, "missing": "Second device"}),
                                     fixture.finish("Preserved the independently verified candidate."))
            rows = facts.get("dependencies", ())
            if rows:
                report, = rows
                observations.append((scope, report["status"]))
                if report["status"] == "answered":
                    self.assertEqual(report["response_source"], expected_source)
                    key = "advice" if expected_source == "main_chat_advice" else "answer"
                    self.assertEqual(report[key], "Use the original device.")
                    return fixture.tools(answer_choice(report, "resolved"), fixture.finish())
                return fixture.tools(answer_choice(report), fixture.finish(keep_context=keep_context))
            return fixture.tools(fixture.delegate("candidate"), fixture.finish())

        if before_answer:
            original = work._dependency_wait

            def early_answer(board, detail, reports):
                record = original(board, detail, reports)
                report, = reports
                self.assertEqual(board.store.ticket(self.ticket)["status"], "running")
                with board.store.transaction() as db:
                    work.advice_dependency(self.app, db, report["id"], "Use the original device.")
                return record

            self.enterContext(patch.object(work, "_dependency_wait", side_effect=early_answer))
        return respond, observations

    def test_answer_before_wait_reaches_fresh_planner_when_original_released_context(self):
        respond, observations = self.external(keep_context=False, expected_source="main_chat_advice", before_answer=True)
        self.submit(respond)
        detail = self.show_wait("no_new_evidence")
        self.assertEqual(detail["consumed"]["model_calls"], 4)
        self.assertEqual([status for _, status in observations], ["reported", "answered"])
        self.assertNotEqual(observations[0][0], observations[1][0])
        self.assertFalse(work.pending_dependencies(self.app))

    def test_user_answer_is_once_only_and_can_use_a_fresh_funded_slice(self):
        respond, observations = self.external(keep_context=True, expected_source="user")
        self.submit(respond, max_model_calls_per_cycle=3)
        detail = self.show_wait("work_dependency")
        self.assertEqual(detail["consumed"]["cycles"], 2)
        report, = work.pending_dependencies(self.app)
        self.assertEqual(report["project_id"], self.workbench.project)
        self.assertNotIn(MISSING, detail["summary"])
        with self.app.store.transaction() as db:
            self.assertTrue(work.reserve_dependency_review(self.app, db, report["id"]))
            work.answer_dependency(self.app, db, report["id"], "Use the original device.", "test-turn")
            with self.assertRaises(ActionConflict):
                work.answer_dependency(self.app, db, report["id"], "Duplicate answer", "other-turn")
        with self.app._condition:
            self.app._condition.notify_all()
        end = self.show_wait("no_new_evidence")
        self.assertEqual(end["consumed"]["model_calls"], 5)
        self.assertEqual([status for _, status in observations], ["reported", "answered"])
        self.assertEqual(observations[0][0], observations[1][0])
        self.assertEqual(json.loads(self.app.store.one("SELECT payload FROM work_events WHERE kind='dependency_answer'")[
            "payload"])["turn_id"], "test-turn")
        self.assertFalse(work.pending_dependencies(self.app))

    def test_old_question_cannot_be_answered_after_steering(self):
        respond, _ = self.external(keep_context=True, expected_source="user")
        self.submit(respond)
        self.show_wait("work_dependency")
        report, = work.pending_dependencies(self.app)
        self.workbench.script = lambda *_: fixture.tools(fixture.finish("The revised goal needs no further decision."))
        self.app.steer_ticket(self.ticket, "Use only the project's existing test results.")
        with self.app.store.transaction() as db:
            self.assertFalse(work.reserve_dependency_review(self.app, db, report["id"]))
            with self.assertRaises(ActionConflict):
                work.answer_dependency(self.app, db, report["id"], "This answer is stale.", "test-turn")
        self.assertFalse(work.pending_dependencies(self.app))

    def test_waiting_dependency_survives_restart_and_wakes_the_same_session(self):
        respond, observations = self.external(keep_context=True, expected_source="user")
        self.submit(respond)
        self.show_wait("work_dependency")
        report, = work.pending_dependencies(self.app)
        self.app.close()
        self.workbench.open()
        self.app = self.workbench.app
        self.assertEqual(work.pending_dependencies(self.app), [report])
        self.assertEqual(len(self.workbench.calls), 3)
        with self.app.store.transaction() as db:
            work.answer_dependency(self.app, db, report["id"], "Use the original device.", "restart-turn")
        with self.app._condition:
            self.app._condition.notify_all()
        detail = self.show_wait("no_new_evidence")
        self.assertEqual(detail["consumed"]["model_calls"], 4)
        self.assertEqual(observations[0][0], observations[1][0])

    def test_deadline_retires_the_question_and_preserves_the_delivered_version(self):
        respond, _ = self.external(keep_context=True, expected_source="user")
        self.submit(respond, max_seconds=120)
        current = self.show_wait("work_dependency")
        report, = work.pending_dependencies(self.app)
        elapsed = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
        with self.app.store.transaction() as db:
            db.execute("UPDATE tickets SET spec=json_set(spec,'$.approved_at',?) WHERE id=?",
                       (elapsed, self.ticket))
            db.execute("UPDATE cycles SET progress=json_set(progress,'$.retry_at',0) WHERE ticket_id=?",
                       (self.ticket,))
            with self.assertRaises(ActionConflict):
                work.answer_dependency(self.app, db, report["id"], "Arrived after cutoff.", "late-turn")
        with self.app._condition:
            self.app._condition.notify_all()
        stopped = self.show_wait("blocked")
        self.assertEqual(stopped["last_delivery"]["id"], current["last_delivery"]["id"])
        self.assertEqual(stopped["consumed"]["model_calls"], current["consumed"]["model_calls"])
        self.assertFalse(work.pending_dependencies(self.app))

    def test_insufficient_budget_for_review_and_follow_up_does_not_leave_a_question(self):
        respond, _ = self.external(keep_context=True, expected_source="user")
        self.submit(respond, max_model_calls=4)
        detail = self.show_wait("delivered")
        self.assertEqual(detail["consumed"]["model_calls"], 3)
        self.assertIn("dependency review and follow-up", detail["stop_reason"])
        self.assertFalse(work.pending_dependencies(self.app))

    def test_delivered_version_preserves_the_budget_suspended_worker(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return fixture.tools(fixture.write(86), ("run_eval", {}))
            return fixture.tools(fixture.delegate("candidate"), fixture.finish())

        self.submit(respond, max_model_calls=2)
        detail = self.show_wait("delivered")
        coder, = [item for item in detail["work_items"] if item["role"] == "coder"]
        self.assertEqual(coder["status"], "suspended")
        self.assertEqual(detail["consumed"]["model_calls"], 2)
