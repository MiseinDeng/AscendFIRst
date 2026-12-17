import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ascendfirst.actions import ExecutionGrant
from ascendfirst.agent import ChatCalls, MainChatAgent
from ascendfirst.consult import ConsultationView, consult_ticket
from ascendfirst.eval import ProjectContract
from ascendfirst.feedback import ToolProblem, tool_failure
from ascendfirst.runtime import Runtime
from ascendfirst.store import encode, new_id, now


def calls(*entries):
    return {"content": "", "tool_calls": [{"id": str(index), "name": name, "arguments": args}
                                           for index, (name, args) in enumerate(entries)]}


class ForegroundConsultation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        with patch("ascendfirst.tickets.Tickets.start"):
            self.runtime = Runtime(self.home / "state")
        self.addCleanup(self.runtime.close)
        self.store = self.runtime.store
        self.root = self.home / "project"
        self.root.mkdir()
        (self.root / "kernel.txt").write_text("working original", encoding="utf-8")
        self.other = self.home / "elsewhere"
        self.other.mkdir()
        (self.other / "kernel.txt").write_text("unrelated project secret", encoding="utf-8")
        self.project = self.store.save_project({"root": str(self.root), "name": "Selected project"})["id"]
        self.foreign = self.store.save_project({"root": str(self.other), "name": "Unrelated project"})["id"]
        self.contract = ProjectContract({"writable": ["kernel.txt"], "stages": {"check": ["{python}", "test.py"]}}, self.root)
        grant = ExecutionGrant.freeze(self.contract, {"max_model_calls": 3}).as_dict()
        self.ticket = self.store.create_ticket(self.project, "Keep the original interface", {
            "role_models": {"planner": "obsolete-model"},
            "contract": self.contract.as_dict(), "execution_grant": grant}, status="running")["id"]
        self.other_ticket = self.store.create_ticket(self.foreign, "Unrelated private goal", status="paused")["id"]
        self.chat = MainChatAgent(self.runtime)
        self.chat.material_project = self.project
        self.chat.model_id = "foreground-model"
        self.runtime.providers.save({"id": "review-model", "model": "review-model",
                                     "base_url": "http://127.0.0.1:1/v1"})
        self.runtime.set_model_selection("planner", "review-model")
        row = self.store.add_message("router", "user", {"role": "user", "content": "Unrelated chat transcript"})
        self.chat.chat_calls = ChatCalls(self.runtime, row["turn_id"])
        self.turn = row["turn_id"]
        self.calls = []
        self.steps = []
        self.runtime.providers.complete = self.complete
        self.runtime.evaluator.prepare = Mock(side_effect=AssertionError("Consultation cannot prepare a run"))
        self.runtime.evaluator.evaluate = Mock(side_effect=AssertionError("Consultation cannot start an evaluation"))
        self.runtime.tickets_service._interrupt = Mock(side_effect=AssertionError("Consultation cannot interrupt a ticket"))

    def complete(self, messages, *, purpose, tools, model_id, conversation, **kwargs):
        self.assertEqual(purpose, "ticket_planner")
        self.assertEqual(model_id, "review-model")
        self.assertTrue(conversation.startswith("plan:"))
        names = {tool["name"] for tool in tools}
        self.assertTrue({"read_run", "read_work", "read_ticket_input"} <= names)
        self.assertFalse({"replan", "create_ticket", "finish", "write_file", "edit_file", "run_command", "run_eval",
                          "run_probe", "delegate", "python_calculate", "workspace"} & names)
        self.assertNotIn("Unrelated chat transcript", json.dumps(messages))
        self.assertNotIn("Unrelated private goal", json.dumps(messages))
        self.calls.append(conversation)
        return self.steps.pop(0)(messages, names)

    def work(self, *, ticket=None, role="coder", content=None, summary=""):
        ticket = ticket or self.ticket
        work_id, stamp = new_id(), now()
        self.store.write("""INSERT INTO work_items(id,ticket_id,role,status,input_cut,attempt_no,session_id,
                         brief,context,result,created_at,updated_at) VALUES(?,?,?,'running',0,1,?,?,'{}',?,?,?)""",
                         (work_id, ticket, role, new_id(), "Earlier work request", encode({"summary": summary}), stamp, stamp))
        if content is not None:
            draft = self.store.state_dir / "tickets" / ticket / "work" / work_id / "draft"
            draft.mkdir(parents=True)
            (draft / "kernel.txt").write_text(content, encoding="utf-8")
        return work_id

    def test_no_draft_or_run_reads_original_and_prior_advice_only_on_demand(self):
        prior = {"status": "succeeded", "draft_hash": "earlier-source", "result": {"approach": "Prior suggestion marker"}}
        self.store.write("UPDATE cycles SET plan=? WHERE ticket_id=?", (encode(prior), self.ticket))
        current = threading.Event()
        with patch.object(self.runtime, "_active", (self.ticket, current)):
            before = self.store.ticket(self.ticket)
            cycle = self.store.one("SELECT * FROM cycles WHERE ticket_id=?", (self.ticket,))

            def first(messages, names):
                facts = json.loads(messages[-1]["content"])
                self.assertEqual(facts["question"], "What is available before baseline?")
                self.assertEqual(facts["workspace"]["location"], "original_project")
                self.assertNotIn("Prior suggestion marker", json.dumps(messages))
                self.advice = facts["earlier_advice"]["field"]
                return calls(("read_run", {}), ("read_file", {"path": "kernel.txt"}),
                             ("read_file", {"path": "../elsewhere/kernel.txt"}),
                             ("read_ticket_input", {"field": self.advice}))

            def second(messages, names):
                runs, original, denied, history = (json.loads(msg["content"]) for msg in messages[-4:])
                self.assertEqual(runs["runs"], [])
                self.assertEqual(original["content"], "working original")
                self.assertIn("error", denied)
                self.assertNotIn("unrelated project secret", json.dumps(denied))
                entry, = json.loads(history["content"])
                self.assertEqual(entry["author"], "Planner")
                self.assertEqual(entry["draft_hash"], "earlier-source")
                return calls(("read_ticket_input", {"field": entry["field"]}))

            def third(messages, names):
                original_advice = json.loads(json.loads(messages[-1]["content"])["content"])
                self.assertEqual(original_advice["approach"], "Prior suggestion marker")
                return {"content": "Only the registered original is available. No measurement has been recorded."}

            self.steps = [first, second, third]
            answer = self.chat.workspace("consult", {"ticket_id": self.ticket, "question": "What is available before baseline?"})
            self.assertEqual(answer["status"], "completed")
            self.assertEqual(self.store.ticket(self.ticket), before)
            self.assertEqual(self.store.one("SELECT * FROM cycles WHERE ticket_id=?", (self.ticket,)), cycle)
            self.assertFalse(current.is_set())
            self.assertFalse((self.store.state_dir / "tickets" / self.ticket).exists())
        self.assertEqual(self.chat.chat_calls.used, 3)
        count = self.store.one("SELECT json_extract(context,'$.chat_calls') AS used FROM turns WHERE id=?", (self.turn,))
        self.assertEqual(count["used"], 3)
        self.assertEqual(len(set(self.calls)), 1)
        self.assertEqual(self.store.messages(self.calls[0]), [])

    def test_uses_current_draft_and_existing_failure_evidence_within_same_ticket(self):
        draft = self.store.state_dir / "tickets" / self.ticket / "attempts" / "1" / "draft"
        draft.mkdir(parents=True)
        (draft / "kernel.txt").write_text("latest ticket version", encoding="utf-8")
        log = self.store.put_object(b"failed check for known fixture")
        evidence = {"status": "environment_unavailable", "verified": False,
                    "execution": {"target": "custom", "phase": "run_stage", "stage": "check", "error": "Bad fixture"}}
        manifest = {"artifacts": [{"sample": 1, "stage": "check", "name": "stderr", **log}]}
        self.store.write("""INSERT INTO runs(id,ticket_id,attempt_no,source_hash,eval_key,status,units,manifest,result,created_at)
                         VALUES ('failed-run',?,1,?,?,'environment_unavailable',1,?,?,'2026-12-15T11:00:00+00:00')""",
                         (self.ticket, "a" * 64, "b" * 64, encode(manifest), encode(evidence)))

        def inspect(messages, names):
            facts = json.loads(messages[-1]["content"])
            self.assertEqual(facts["workspace"]["location"], "current_draft")
            self.assertEqual(facts["evidence"]["references"]["latest"], "failed-run")
            return calls(("read_run", {"run_id": "failed-run", "artifact": "1/check/stderr"}),
                         ("read_file", {"path": "kernel.txt"}))

        def explain(messages, names):
            log, file = (json.loads(msg["content"]) for msg in messages[-2:])
            self.assertEqual(log["content"], "failed check for known fixture")
            self.assertEqual(file["content"], "latest ticket version")
            return {"content": "The frozen stderr in failed-run reports a bad fixture."}

        self.steps = [inspect, explain]
        self.assertEqual(consult_ticket(self.chat, self.ticket, "Why did check fail?")["status"], "completed")
        with self.assertRaises(PermissionError) as failure:
            consult_ticket(self.chat, self.other_ticket, "Inspect the other project")
        receipt = tool_failure(failure.exception, check_effect=True)
        self.assertEqual((receipt["code"], receipt["execution_state"]), ("consultation_scope", "not_run"))
        self.assertIn("selected project", receipt["next_step"])
        self.assertNotIn("approval", receipt["next_step"])
        self.assertNotIn(self.other_ticket, json.dumps(receipt))
        self.assertEqual(self.chat.chat_calls.used, 2)
        self.assertEqual(len(self.store.runs(self.ticket)), 1)
        self.runtime.evaluator.evaluate.assert_not_called()
        self.runtime.evaluator.prepare.assert_not_called()

    def test_cancellation_during_model_call_and_chat_budget_end_without_ticket_effects(self):
        cancellation = threading.Event()
        self.chat._cancel_probe = cancellation.is_set

        def interrupted(messages, names):
            cancellation.set()
            return calls(("read_run", {}))

        self.steps = [interrupted]
        self.assertEqual(consult_ticket(self.chat, self.ticket, "Check the situation")["status"], "interrupted")
        self.assertEqual(self.chat.chat_calls.used, 1)
        cancellation.clear()
        self.chat.chat_calls.limit = 2
        self.steps = [lambda *_: calls(("read_run", {}))]
        limited = consult_ticket(self.chat, self.ticket, "Check the situation again")
        self.assertEqual((limited["status"], limited["stop_reason"]), ("paused", "turn_limit"))
        self.assertEqual(self.chat.chat_calls.used, 2)
        self.assertEqual(len(set(self.calls)), 2)
        self.assertEqual(self.runtime.tickets_service.detail(self.ticket)["consumed"]["model_calls"], 0)
        self.assertEqual(self.store.runs(self.ticket), [])
        self.assertEqual(self.store.ticket(self.ticket)["status"], "running")

    def test_unavailable_workspace_still_answers_from_ticket_instructions(self):
        self.root.rename(self.home / "relocated-project")

        def answer(messages, names):
            facts = json.loads(messages[-1]["content"])
            self.assertNotIn("workspace", facts)
            self.assertEqual(facts["goal"], "Keep the original interface")
            self.assertFalse({"list_files", "read_file", "search_files"} & names)
            return {"content": "The interface requirement is recorded. No source or measurement is available."}

        self.steps = [answer]
        self.assertEqual(consult_ticket(self.chat, self.ticket, "What do we know?")["status"], "completed")
        self.assertFalse((self.store.state_dir / "tickets" / self.ticket).exists())
        self.runtime.evaluator.prepare.assert_not_called()

    def test_multi_work_consultation_selects_only_explicit_ticket_draft_and_pages_the_index(self):
        first = self.work(content="first independent candidate", summary="Earlier unverified opinion")
        for _ in range(7):
            self.work()
        second = self.work(role="planner", content="second independent candidate")
        foreign = self.work(ticket=self.other_ticket, content="foreign work draft")
        inherited = self.store.state_dir / "tickets" / self.ticket / "attempts" / "1" / "draft"
        inherited.mkdir(parents=True)
        (inherited / "kernel.txt").write_text("stale attempt-wide draft", encoding="utf-8")

        def index(messages, names):
            facts = json.loads(messages[-1]["content"])
            self.assertEqual(facts["workspace"]["location"], "original_project")
            self.assertEqual(facts["work"]["read"], "read_work")
            self.assertNotIn("Earlier unverified opinion", json.dumps(messages))
            return calls(("read_work", {}), ("read_file", {"path": "kernel.txt"}))

        def first_page(messages, names):
            page, original = (json.loads(msg["content"]) for msg in messages[-2:])
            self.assertEqual(len(page["work"]), 8)
            self.assertEqual(page["work"][0]["id"], second)
            self.assertEqual(original["content"], "working original")
            self.assertNotIn("Earlier work request", json.dumps(page))
            return calls(("read_work", {"offset": page["next_offset"]}), ("read_work", {"work_id": foreign}),
                         ("read_file", {"path": "kernel.txt", "work_id": foreign}))

        def second_page(messages, names):
            page, denied_work, denied_file = (json.loads(msg["content"]) for msg in messages[-3:])
            self.assertEqual([item["id"] for item in page["work"]], [first])
            self.assertEqual(denied_work["code"], "work_unavailable")
            self.assertEqual(denied_file["code"], "work_unavailable")
            return calls(("read_work", {"work_id": first, "field": "summary"}),
                         ("read_file", {"path": "kernel.txt", "work_id": first}),
                         ("list_files", {"work_id": second}),
                         ("search_files", {"query": "candidate", "work_id": second}))

        def compare(messages, names):
            work, file, listed, search = (json.loads(msg["content"]) for msg in messages[-4:])
            self.assertEqual(work["content"], "Earlier unverified opinion")
            self.assertTrue(work["draft_available"])
            self.assertEqual(work["runs"], [])
            self.assertEqual((file["location"], file["work_id"], file["content"]),
                             ("work_draft", first, "first independent candidate"))
            self.assertEqual(listed["entries"], [{"path": "kernel.txt", "directory": False}])
            self.assertEqual(search["work_id"], second)
            self.assertIn("second independent candidate", json.dumps(search["entries"]))
            return {"content": "The two work drafts differ. No run is recorded for either draft."}

        self.steps = [index, first_page, second_page, compare]
        answer = consult_ticket(self.chat, self.ticket, "Compare the drafts")
        self.assertEqual(answer["content"], "The two work drafts differ. No run is recorded for either draft.")
        self.assertEqual(self.store.runs(self.ticket), [])
        self.assertEqual(self.chat.chat_calls.used, 4)
        self.runtime.evaluator.prepare.assert_not_called()
        self.runtime.tickets_service._interrupt.assert_not_called()

    def test_inline_policy_revocation_stops_consultation_before_reading_the_work_draft(self):
        work_id = self.work(content="private work draft")
        spec = {**self.store.ticket(self.ticket)["spec"], "contract_source": "inline", "read_basis": "policy"}
        self.store.write("UPDATE tickets SET spec=? WHERE id=?", (encode(spec), self.ticket))
        revision = self.runtime.actions.set_policy("project_turbo", roots=[self.root], expected_version=0)["revision"]

        def revoke(messages, names):
            self.runtime.actions.set_policy("project_turbo", roots=[], expected_version=revision)
            return calls(("read_file", {"path": "kernel.txt", "work_id": work_id}))

        self.steps = [revoke]
        with patch.object(ConsultationView, "_work_item", side_effect=AssertionError("Revoked draft was resolved")) as read:
            response = consult_ticket(self.chat, self.ticket, "Inspect the current draft")
            self.assertEqual(response["status"], "interrupted")
            self.assertIn("授权已撤回", response["content"])
            read.assert_not_called()
        with self.assertRaises(ToolProblem) as denied:
            consult_ticket(self.chat, self.ticket, "Still inspect the draft")
        self.assertEqual(denied.exception.code, "consultation_scope_revoked")
        self.assertEqual(self.chat.chat_calls.used, 1)
        self.assertEqual(self.store.ticket(self.ticket)["status"], "running")
        self.runtime.tickets_service._interrupt.assert_not_called()
