"""Offline journeys for the main chat, user replies and non-authorizing decisions."""

import json
import threading
import time
import unittest
from collections import deque
from unittest.mock import patch

import test_autonomous_work as jobs
from test_server import WorkspaceCase
from ascendfirst.store import TurnConflict


class ChatDecisions(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.replies = deque()
        def fake(messages, *, tools, **kwargs):
            self.calls.append((messages, tools))
            return self.replies.popleft() if self.replies else {"content": "收到"}
        self.runtime.providers.complete = fake

    def pending(self):
        return self.request("GET", "/api/decisions")["questions"]

    def wait(self):
        return self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
                               lambda x: x["turn"] and x["turn"]["status"] == "completed" and not x["active_turn"])

    def ask(self):
        question = {"question": "保留哪个版本？", "options": ["甲", "乙"], "fallback": "先保留两份副本。"}
        self.replies.append(jobs.tools(("ask_user", question), ("list_projects", {})))
        self.submit("比较两版", "original")
        page = self.wait()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([m["role"] for m in self.calls[1][0][-3:]], ["assistant", "tool", "tool"])
        notices = [m for m in page["messages"] if m["meta"].get("kind") == "notice"]
        self.assertEqual(len(notices), 1)
        q, = self.pending()
        self.assertEqual(q["id"], notices[0]["meta"]["question_id"])
        self.assertEqual(q["options"], ["甲", "乙"])
        return q

    def test_reply_is_atomic_idempotent_and_cannot_claim_an_approval(self):
        q = self.ask()
        card = self.runtime.memory.save({"topic": "my card", "body": "keep"})
        locked = self.runtime.request_approval("delete_memory", {"card_id": card["id"], "expected_version": 1})
        self.assertEqual(locked["status"], "pending")
        body = {"client_turn_id":"answer", "question_id": q["id"], "message": "都可以"}
        for invalid in (locked["id"], "does-not-exist"):
            self.request("POST", "/api/chat/messages", {**body,"question_id":invalid}, status=409)
        response = self.request("POST", "/api/chat/messages", body, status=202)
        self.wait()
        self.assertEqual(self.request("POST", "/api/chat/messages", body, status=202)["turn_id"], response["turn_id"])
        self.request("POST", "/api/chat/messages", {**body, "client_turn_id":"other-tab"}, status=409)
        self.assertFalse(self.pending())
        self.assertEqual(self.runtime.actions.get(locked["id"])["status"], "pending")
        wire = self.calls[-1][0][-1]
        self.assertEqual(wire["content"], "都可以")
        self.assertEqual(wire["input_context"]["answer_to"]["id"], q["id"])

    def test_regular_chat_can_match_a_response_without_inventing_its_contents(self):
        q = self.ask()
        self.submit("先问个别的", "unrelated")
        self.wait()
        self.assertEqual(self.pending(), [q])
        self.replies.append(jobs.tools(("workspace", {"operation":"answer_question","params":{"question_id":q["id"]}})))
        self.submit("还是保留乙", "free-text")
        self.wait()
        self.assertFalse(self.pending())
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_other_project_and_stale_epoch_cannot_claim_the_reply(self):
        q = self.ask()
        project = self.runtime.store.save_project({"root": str(self.project_dir), "name":"another"})
        with self.assertRaises(TurnConflict):
            self.runtime.submit_chat("甲", project_id=project["id"], question_id=q["id"])
        self.runtime.reset_chat()
        self.assertFalse(self.pending())
        with self.assertRaises(TurnConflict):
            self.runtime.submit_chat("乙", question_id=q["id"])

    def test_reworded_permission_reason_does_not_create_another_prompt_or_change_the_review(self):
        project = self.runtime.store.save_project({"root": str(self.project_dir), "name": "fixture"})
        args = {"command": "fixture", "workspace": "project"}
        self.replies.append(jobs.tools(("run_command", {**args, "approval_reason": "需要在原工程核对"})))
        self.replies.append(jobs.tools(("run_command", {**args, "approval_reason": "再次核对原工程"}),
                                       ("list_projects", {})))
        with patch("ascendfirst.runtime.run_command") as launch:
            self.runtime.submit_chat("请核对", project_id=project["id"])
            self.wait()
            original, = self.runtime.actions.list("pending")
            self.assertEqual(original["subject"], "需要在原工程核对")
            self.assertEqual(len(self.calls), 3)
            self.replies.append(jobs.tools(("run_command", {**args, "approval_reason": "新的请求"})))
            self.runtime.route("另一轮再核对", project_id=project["id"])
            self.assertEqual(len(self.runtime.actions.list("pending")), 2)
            self.assertEqual(self.runtime.actions.get(original["id"])["digest"], original["digest"])
            launch.assert_not_called()

    def test_question_fields_are_redacted_individually_before_the_notice_is_stored(self):
        sample = 'fixture"secret'
        fields = {"question": "确认 " + sample, "options": [sample, "其他"], "reason": sample, "fallback": sample}
        self.replies.append(jobs.tools(("ask_user", fields)))
        with patch.object(self.runtime, "_redact", side_effect=lambda text: text.replace(sample, "[hidden]")):
            self.runtime.route("需要决定")
        item, = self.pending()
        self.assertEqual(item["options"], ["[hidden]", "其他"])
        self.assertEqual(item["reason"], "[hidden]")
        self.assertEqual(item["fallback"], "[hidden]")
        notices = [row["content"] for row in self.request("GET", "/api/chat/messages")["messages"]
                   if row.get("meta", {}).get("kind") == "notice"]
        self.assertEqual(notices, ["确认 [hidden]"])

    def test_explicit_request_only_after_permission_feedback(self):
        project = self.runtime.store.save_project({"root": str(self.project_dir), "name":"fixture"})
        args = {"command":"fixture", "workspace":"project"}
        self.replies.append(jobs.tools(("run_command",args)))
        with patch("ascendfirst.runtime.run_command") as launch:
            self.runtime.route("看看现有工程", project_id=project["id"])
            result = json.loads(self.calls[-1][0][-1]["content"])
            self.assertEqual(result["code"], "outside_grant")
            self.assertEqual(result["execution_state"], "not_run")
            self.assertIn("approval_reason", result["next_step"])
            self.assertFalse(self.runtime.actions.list("pending"))
            self.replies.append(jobs.tools(("run_command",{**args, "approval_reason":"需要核对原工程运行情况"})))
            self.runtime.route("确实需要在原工程执行", project_id=project["id"])
            proposal, = self.runtime.actions.list("pending")
            self.assertEqual(proposal["params"]["command"], "fixture")
            launch.assert_not_called()


class ReviewJourney(unittest.TestCase):
    def setUp(self):
        self.bench = jobs.AutonomousWork()
        self.addCleanup(self.bench.doCleanups)
        self.bench.setUp()
        self.app = self.bench.app
        self.seen = []
        self.routed = []
        self.foreground = []
        self.reviewing = threading.Event()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def run_job(self, choice, *, next_assignment=False):
        self.unrelated = []
        def worker(facts, messages, role, scope):
            if role == "ticket_coder":
                if facts["assignment"] == "unrelated":
                    self.unrelated.extend(facts.get("dependencies", []))
                    return jobs.tools(jobs.finish())
                return jobs.tools(jobs.write(86), ("run_eval", {}),
                    ("report_dependency", {"question":"Internal-only question","missing":"primary selection"}),
                    jobs.finish())
            if facts.get("dependencies"):
                report, = facts["dependencies"]
                result = report["status"] == "answered"
                if result:
                    if "answer" in report or "advice" in report:
                        self.routed.append(report)
                        if next_assignment:
                            return jobs.tools(jobs.delegate("unrelated"), jobs.finish(keep_context=False))
                return jobs.tools(("resolve_dependency",{"dependency_id":report["id"],
                                    "decision":"resolved" if result else "require_user","reason":"需要确认偏好"}),
                                   jobs.finish(keep_context=False))
            return jobs.tools(jobs.delegate("measure"),jobs.finish())
        native = self.app.providers.complete
        def complete(messages, *, tools, purpose, conversation, **kwargs):
            if purpose != "main_chat":
                return native(messages, tools=tools, purpose=purpose, conversation=conversation, **kwargs)
            if conversation == "router":
                self.foreground.append(messages)
                return {"content":"收到"}
            self.seen.append((messages,tools))
            self.reviewing.set()
            self.release.wait(10)
            return jobs.tools(choice)
        self.app.providers.complete = complete
        self.bench.submit(worker, max_model_calls=8)
        self.assertTrue(self.reviewing.wait(10))
        self.assertFalse(self.app.questions.pending())
        self.assertTrue(self.app.ticket_details(self.bench.ticket)["last_delivery"])
        self.assertNotIn("Internal-only", str(self.app.chat_messages()["messages"]))

    def wait_for_question(self):
        end = time.monotonic()+10
        while time.monotonic()<end:
            if items := self.app.questions.pending():
                return items[0]
            time.sleep(.02)
        self.fail("Reviewed question was not offered")

    def test_private_decision_can_leave_one_message_without_a_user_turn(self):
        self.run_job(("advise_work", {"advice":"使用已有约定", "note":"已沿用之前的选择继续。"}))
        self.release.set()
        detail = self.bench.wait("no_new_evidence")
        self.assertEqual(detail["consumed"]["model_calls"],5)
        self.assertEqual(len(self.seen),1)
        self.assertEqual(self.routed[0]["response_source"],"main_chat_advice")
        self.assertEqual(self.routed[0]["advice"],"使用已有约定")
        self.assertFalse(self.app.questions.pending())
        note, = self.app.chat_messages()["messages"]
        self.assertEqual((note["role"], note["content"]), ("assistant","已沿用之前的选择继续。"))
        self.assertFalse(self.app.store.handoff_messages(self.bench.project))

    def test_only_reviewed_question_is_visible_and_reply_wakes_the_right_work(self):
        self.run_job(("ask_user",{"question":"要优先降低哪项开销？", "options":["时间","空间"],
                                   "fallback":"我会保留已验证版本。"}), next_assignment=True)
        snapshot = self.app.router.read_ticket(self.bench.ticket, status_only=True)["ticket"]["wait_detail"]
        self.assertEqual((snapshot["questions_under_review"], snapshot["awaiting_user_answer"]), (1, 0))
        self.assertNotIn("Internal-only", str(snapshot))
        self.app.route("独立聊天")
        self.assertEqual(len(self.foreground),1)
        self.release.set()
        question = self.wait_for_question()
        self.assertEqual(question["question"],"要优先降低哪项开销？")
        published = self.app.router.read_ticket(self.bench.ticket, status_only=True)["ticket"]["wait_detail"]
        self.assertEqual((published["questions_under_review"], published["awaiting_user_answer"]), (0, 1))
        self.assertEqual(published["questions"][0]["question"], question["question"])
        self.assertEqual(question["ticket_id"], self.bench.ticket)
        self.assertEqual(len(self.seen),1)
        source = next(m for m in self.app.chat_messages()["messages"] if m["content"] == "独立聊天")
        answer = {"client_turn_id": "ticket-reply", "project_id": self.bench.project, "question_id": question["id"]}
        with self.assertRaisesRegex(ValueError, "工单问题"):
            self.app.submit_chat("空间", quotes=[{"message_id": source["id"], "text": "独立聊天"}], **answer)
        self.assertEqual(self.app.questions.pending(), [question])
        self.assertFalse(self.routed)
        submitted = self.app.submit_chat("空间", **answer)
        self.assertEqual(submitted["status"], "completed")
        with self.assertRaises(TurnConflict):
            self.app.submit_chat("时间", project_id=self.bench.project, question_id=question["id"])
        self.bench.wait("no_new_evidence")
        self.assertEqual(self.routed[0]["response_source"],"user")
        current = self.app.router.read_ticket(self.bench.ticket, status_only=True)
        self.assertNotIn(question["question"], str(current))
        self.assertEqual(self.routed[0]["answer"],"空间")
        self.assertEqual(len(self.foreground), 1)
        self.assertTrue(any(row["content"] == "空间" for row in self.app.chat_messages()["messages"]))
        unrelated, = self.unrelated
        self.assertEqual(unrelated["id"], question["id"])
        self.assertNotIn("answer", unrelated)
        self.assertNotIn("turn_id", unrelated)
        self.assertNotIn("空间", str(self.app.store.chat_context(submitted["turn_id"])))
        self.assertFalse(self.app.questions.pending())

    def test_two_pending_dependencies_share_the_available_followup_budget(self):
        self.check_followup_budget(6)

    def test_last_funded_call_remains_available_for_an_already_offered_question(self):
        self.check_followup_budget(7)

    def check_followup_budget(self, total):
        reviewed = []
        answered = threading.Event()

        def worker(facts, messages, role, scope):
            if role == "ticket_coder":
                reports = [("report_dependency", {"question": name, "missing": name}) for name in ("Choice A", "Choice B")]
                return jobs.tools(jobs.write(86), ("run_eval", {}), *reports, jobs.finish())
            if reports := facts.get("dependencies"):
                if any(item.get("answer") == "Input for A" for item in reports):
                    answered.set()
                choices = [("resolve_dependency", {"dependency_id": report["id"],
                            "decision": "resolved" if report["status"] == "answered" else "require_user",
                            "reason": "Only the user knows the choice."}) for report in reports]
                return jobs.tools(*choices, jobs.finish())
            return jobs.tools(jobs.delegate("candidate"), jobs.finish())

        native = self.app.providers.complete

        def provider(messages, *, tools, purpose, conversation, **kwargs):
            if purpose != "main_chat":
                return native(messages, tools=tools, purpose=purpose, conversation=conversation, **kwargs)
            report = json.loads(messages[-1]["content"])["report"]
            reviewed.append(report["question"])
            return jobs.tools(("ask_user", {"question": report["question"], "fallback": "Keep the verified source."}))

        self.app.providers.complete = provider
        self.bench.submit(worker, max_model_calls=total)
        self.bench.wait("work_dependency")
        question = self.wait_for_question()
        self.assertEqual(question["question"], "Choice A")
        if total == 7:
            deadline = time.monotonic() + 5
            while len(self.app.questions.pending()) < 2 and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(len(self.app.questions.pending()), 2)
        self.app.submit_chat("Input for A", project_id=self.bench.project, question_id=question["id"])
        if total == 7:
            self.assertTrue(answered.wait(5))
            self.bench.wait("work_dependency")
            remaining, = self.app.questions.pending()
            self.assertEqual(remaining["question"], "Choice B")
            self.app.submit_chat("Input for B", project_id=self.bench.project, question_id=remaining["id"])
        detail = self.bench.wait("delivered")
        self.assertEqual(reviewed, ["Choice A"] if total == 6 else ["Choice A", "Choice B"])
        self.assertEqual(detail["consumed"]["model_calls"], 5 if total == 6 else 7)
        self.assertFalse(self.app.questions.pending())

    def test_stop_during_private_review_never_creates_a_late_question(self):
        self.run_job(("ask_user",{"question":"过期问题？"}))
        self.app.stop_ticket(self.bench.ticket)
        self.release.set()
        self.app.route("新请求")
        self.assertFalse(self.app.questions.pending())
        self.assertNotIn("过期问题", str(self.app.chat_messages()["messages"]))
