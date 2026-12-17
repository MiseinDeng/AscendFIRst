"""A user pauses after an edit, then decides whether to keep that work."""

import json
import shutil
import threading
from pathlib import Path

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class DraftResumeTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        sample = Path(__file__).parents[1] / "examples" / "vector_add"
        shutil.copytree(sample, self.project_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        self.runtime.providers.complete = self.model
        self.ready, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.release.set)
        self.turn = 0
        self.prompt = ""
        self.original = (self.project_dir / "vector_add.py").read_text(encoding="utf-8")
        self.edit = self.original + "\n# unfinished draft\n"

    def model(self, messages, *, purpose, **kwargs):
        if purpose == "ticket_planner":
            return {"content": '{"steps":["Check both results."]}'}
        self.assertEqual(purpose, "ticket_coder")
        self.turn += 1
        if self.turn == 1:
            return {"content": "", "tool_calls": [{"id": "edit", "name": "write_file",
                    "arguments": {"path": "vector_add.py", "content": self.edit}}]}
        if self.turn == 2:
            self.ready.set()
            self.release.wait(8)
            return {"content": "", "tool_calls": [{"id": "late", "name": "run_eval", "arguments": {}}]}
        self.prompt = json.dumps(messages, ensure_ascii=False)
        return {"content": "", "tool_calls": [{"id": "done", "name": "finish", "arguments": {"summary": "Done"}}]}

    def pause_during_edit(self):
        initial = self.request("POST", "/api/tickets", {
            "project_id": self.project["id"], "goal": "Check the implementation, keep the interface."})
        self.route = "/api/tickets/" + initial["id"]
        self.attempts = self.runtime.store.state_dir / "tickets" / initial["id"] / "attempts"
        try:
            self.assertTrue(self.ready.wait(5))
            self.request("POST", self.route + "/pause", {})
        finally:
            self.release.set()
        with self.runtime._condition:
            self.assertTrue(self.runtime._condition.wait_for(lambda: self.runtime._active is None, 5))
        saved = self.request("GET", self.route)
        self.first = self.attempts / str(saved["attempt_no"]) / "draft"
        self.assertEqual((self.first / "vector_add.py").read_text(encoding="utf-8"), self.edit)
        self.assertEqual(saved["status"], "paused")
        self.assertEqual(len(saved["runs"]), 1)
        return saved

    def continue_ticket(self, action):
        self.request("POST", self.route + "/" + action, {})
        return self.wait_until(lambda: self.request("GET", self.route),
                               lambda item: item["status"] not in {"running", "queued"})

    def test_resume_keeps_edits_separate_from_champion(self):
        before = self.pause_during_edit()
        after = self.continue_ticket("resume")
        self.assertEqual(after["status"], "completed")
        draft = self.attempts / str(after["attempt_no"]) / "draft"
        self.assertNotEqual(draft, self.first)
        self.assertEqual((draft / "vector_add.py").read_text(encoding="utf-8"), self.edit)
        self.assertEqual(before["champion_run_id"], after["champion_run_id"])
        self.assertEqual(len(after["runs"]), 1)
        self.assertEqual(after["cycles"][-1]["progress"]["resumed_from_attempt"], before["attempt_no"])
        self.assertIn("resumed_from_attempt", self.prompt)
        self.assertEqual((self.project_dir / "vector_add.py").read_text(encoding="utf-8"), self.original)

    def test_asking_for_a_review_does_not_discard_unmeasured_edits(self):
        before = self.pause_during_edit()
        inspected = []

        def review(messages, *, purpose, **options):
            if purpose == "ticket_planner":
                if messages[-1]["role"] == "user":
                    return {"content": "", "tool_calls": [{"id": "inspect", "name": "read_file",
                            "arguments": {"path": "vector_add.py"}}]}
                inspected.append(json.loads(messages[-1]["content"])["content"])
            return self.model(messages, purpose=purpose, **options)

        self.runtime.providers.complete = review
        self.request("POST", self.route + "/replan", {"reason": "请再看看未提交的改动，接口还兼容吗？"})
        after = self.wait_until(lambda: self.request("GET", self.route),
                                lambda row: row["status"] not in {"running", "queued"})
        self.assertEqual(after["status"], "completed", after["summary"])
        self.assertEqual(len(inspected), 1)
        self.assertIn("# unfinished draft", inspected[0])
        self.assertEqual(after["cycles"][-1]["progress"]["resumed_from_attempt"], before["attempt_no"])
        self.assertEqual(after["champion_run_id"], before["champion_run_id"])
        self.assertEqual(len(after["runs"]), 1)

    def test_restart_uses_the_approved_version(self):
        self.pause_during_edit()
        after = self.continue_ticket("restart")
        self.assertEqual(after["status"], "completed")
        draft = self.attempts / str(after["attempt_no"]) / "draft"
        self.assertEqual((draft / "vector_add.py").read_text(encoding="utf-8"), self.original)
        self.assertEqual((self.first / "vector_add.py").read_text(encoding="utf-8"), self.edit)

    def test_worker_loss_after_edit_recovers_from_the_local_draft_with_no_remote_result(self):
        def disrupted(messages, *, purpose, **options):
            if purpose == "ticket_coder" and self.turn == 1:
                self.turn += 1
                raise ConnectionError("Connection lost after the last successful edit")
            return self.model(messages, purpose=purpose, **options)

        self.runtime.providers.complete = disrupted
        initial = self.request("POST", "/api/tickets", {
            "project_id": self.project["id"], "goal": "Keep my edits if the connection drops."})
        self.route = "/api/tickets/" + initial["id"]
        first = self.wait_until(lambda: self.request("GET", self.route),
                                lambda row: row["status"] not in {"queued", "running"})
        self.assertEqual(first["status"], "failed")
        self.assertTrue(first["can_resume_draft"])
        self.assertEqual(len(first["runs"]), 1)
        recovered = self.continue_ticket("resume")
        self.assertEqual(recovered["status"], "completed")
        self.assertFalse(recovered["can_resume_draft"])
        self.assertEqual(recovered["champion_run_id"], first["champion_run_id"])
        self.assertEqual(len(recovered["runs"]), 1)
        attempts = self.runtime.store.state_dir / "tickets" / first["id"] / "attempts"
        for ticket in (first, recovered):
            self.assertEqual((attempts / str(ticket["attempt_no"]) / "draft" / "vector_add.py").read_text(), self.edit)
        self.assertEqual((self.project_dir / "vector_add.py").read_text(), self.original)
        self.assertIn("resumed_from_attempt", self.prompt)

    def test_blocked_author_can_resume_a_draft_or_restart_from_the_champion(self):
        def blocked(messages, *, purpose, **options):
            if purpose == "ticket_coder" and self.turn == 1:
                self.turn += 1
                return {"content": "", "tool_calls": [{"id": "wait", "name": "ask_user",
                        "arguments": {"question": "Which test account should I use?",
                                      "missing": "No account is authorized for the requested service."}}]}
            return self.model(messages, purpose=purpose, **options)

        self.runtime.providers.complete = blocked
        ticket = self.request("POST", "/api/tickets", {
            "project_id": self.project["id"], "goal": "Keep the work done so far."})
        self.route = "/api/tickets/" + ticket["id"]
        first = self.wait_until(lambda: self.request("GET", self.route),
                                lambda row: row["status"] not in {"queued", "running"})
        self.assertEqual(first["status"], "blocked")
        self.assertTrue(first["can_resume_draft"])
        after = self.continue_ticket("resume")
        self.assertEqual(after["status"], "completed")
        self.assertEqual(after["cycles"][-1]["progress"]["resumed_from_attempt"], first["attempt_no"])
        self.assertIn("resumed_from_attempt", self.prompt)

    def test_resume_rejects_protected_changes_without_running_them(self):
        self.pause_during_edit()
        (self.first / "measure.py").write_text("raise Exception('changed')", encoding="utf-8")
        after = self.continue_ticket("resume")
        self.assertEqual(after["status"], "blocked")
        self.assertIn("protected", after["summary"].lower())
        self.assertEqual(self.turn, 2)
        self.assertEqual(len(after["runs"]), 1)
        self.assertEqual(after["deliveries"], [])

    def test_pause_during_requested_replan_can_resume_the_same_question(self):
        question = "Reconsider how to verify compatibility with the original interface."
        planned = []
        coding = []

        def model(messages, *, purpose, **kwargs):
            if purpose == "ticket_planner":
                planned.append(json.loads(messages[-1]["content"]))
                if len(planned) == 1:
                    self.ready.set()
                    self.release.wait(8)
                return {"content": '{"steps":["Verify the interface."]}'}
            self.assertEqual(purpose, "ticket_coder")
            brief = next(row["content"] for row in messages if row.get("content", "").startswith(
                "Recorded inputs for this cycle:"))
            coding.append(json.loads(brief.split("\n", 1)[1])["plan"])
            return {"content": "Checked the baseline."}

        self.runtime.providers.complete = model
        with self.runtime._condition:
            created = self.runtime.create_ticket(self.project["id"], "Review the existing operator.")
            self.runtime.replan_ticket(created["id"], reason=question)
        self.route = "/api/tickets/" + created["id"]
        try:
            self.assertTrue(self.ready.wait(5))
            self.assertEqual(planned[0]["reason"], question)
            self.request("POST", self.route + "/pause", {})
            paused = self.request("GET", self.route)
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["cycles"][-1]["plan"]["status"], "interrupted")
            self.assertEqual(coding, [])
        finally:
            self.release.set()
        after = self.continue_ticket("resume")
        self.assertEqual(after["status"], "completed")
        self.assertEqual([item["plan"]["status"] for item in after["cycles"]], ["interrupted", "succeeded"])
        self.assertEqual([plan["plan_key"] for plan in planned], [planned[0]["plan_key"]] * 2)
        self.assertEqual([plan["reason"] for plan in planned], [question] * 2)
        self.assertEqual([plan["baseline_run_id"] for plan in planned], [paused["baseline_run_id"]] * 2)
        self.assertEqual(len(after["runs"]), 1)
        self.assertEqual(coding, [{"steps": ["Verify the interface."]}])
