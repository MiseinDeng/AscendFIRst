"""Acceptance checks for main-chat ordering and temporary side-chat isolation."""

import json
import tempfile
import sys
import threading
import time
import unittest
from pathlib import Path

from ascendfirst.actions import ActionConflict
from ascendfirst.runtime import EventHub, Runtime
from ascendfirst.store import TurnConflict


def answer(text="", *calls, **extra):
    return {"role": "assistant", "content": text, "tool_calls": [
        {"id": key, "name": name, "arguments": args} for key, name, args in calls
    ], **extra}


class TaskOverSessionAndSideChatTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.now = 10.0
        self.runtime = Runtime(self.root / "state", clock=lambda: self.now)
        self.addCleanup(self.runtime.close)

    def wait_turn(self, turn_id, status="completed"):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn_id,))
            if row and row["status"] in {"completed", "failed", "interrupted"}:
                self.assertEqual(row["status"], status)
                return
            time.sleep(.01)
        self.fail(f"Turn {turn_id} did not reach {status}")

    def test_queued_main_is_idempotent_and_forward_waits_for_tool_group(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def complete(messages, **options):
            calls.append(options["purpose"])
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(4))
                return answer("", ("probe", "list_projects", {}))
            self.assertNotIn("Forward only this", str(messages))
            return answer("Visible answer", reasoning_content="private thinking")

        self.runtime.providers.complete = complete
        received = self.runtime.submit_chat("Check process", client_turn_id="ui-42")
        self.assertEqual(received["status"], "queued")
        self.assertTrue(entered.wait(4))
        self.assertEqual(self.runtime.submit_chat("Check process", client_turn_id="ui-42")["turn_id"],
                         received["turn_id"])
        with self.assertRaises(TurnConflict):
            self.runtime.submit_chat("Changed", client_turn_id="ui-42")
        side = self.runtime.create_side("owner")["id"]
        transfer = self.runtime.forward_side(side, "owner", "Forward only this")
        self.assertEqual(transfer["status"], "queued")
        self.assertNotIn("Forward only this", str(self.runtime.store.messages("router")))
        release.set()
        self.wait_turn(transfer["turn_id"])
        rows = self.runtime.store.messages("router")
        self.assertLess(next(row["id"] for row in rows if row["role"] == "tool"), rows[-1]["id"])
        public = self.runtime.chat_messages()
        self.assertEqual([row["content"] for row in public["messages"]],
                         ["Check process", "Visible answer", "Forward only this"])
        self.assertEqual(public["messages"][-1]["meta"], {"origin": "forwarded"})
        self.assertNotIn("private thinking", str(public))
        self.assertEqual(calls, ["main_chat", "main_chat"])
        page = self.runtime.chat_messages(after=public["messages"][0]["id"], limit=1)
        self.assertEqual(page["messages"][0]["content"], "Visible answer")
        self.assertTrue(page["has_more"])

    def test_stop_running_turn_preserves_history_and_leaves_queued_turn_alone(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def complete(messages, *, cancel, **_):
            calls.append(messages[-1]["content"])
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(4))
                self.assertTrue(cancel())
                return answer("Late answer", ("old", "create_memory", {"topic": "stopped", "body": "stopped"}))
            self.assertFalse(cancel())
            return answer("Next turn completed")

        self.runtime.providers.complete = complete
        first = self.runtime.submit_chat("Stop this turn", client_turn_id="stop-current")["turn_id"]
        self.assertTrue(entered.wait(4))
        second = self.runtime.submit_chat("Keep this turn", client_turn_id="keep-next")["turn_id"]
        page = self.runtime.chat_messages()
        self.assertEqual(page["turn"]["id"], second)
        self.assertEqual(page["active_turn"]["id"], first)
        self.assertFalse(self.runtime.stop_chat(second)["stopping"])
        self.assertTrue(self.runtime.stop_chat(first)["stopping"])
        self.assertTrue(self.runtime.stop_chat(first)["stopping"])
        self.assertTrue(self.runtime.chat_messages()["active_turn"]["stopping"])
        release.set()
        self.wait_turn(first, "interrupted")
        self.wait_turn(second)

        self.assertFalse(self.runtime.stop_chat(first)["stopping"])
        self.assertIsNone(self.runtime.chat_messages()["active_turn"])
        self.assertEqual(self.runtime.submit_chat("Stop this turn", client_turn_id="stop-current")["status"],
                         "interrupted")
        self.assertEqual(self.runtime.actions.list(), [])
        self.assertEqual([row["content"] for row in self.runtime.chat_messages()["messages"]],
                         ["Stop this turn", "Keep this turn", "Next turn completed"])

    def test_stop_wakes_chat_waiting_for_background_ticket(self):
        waiting = threading.Event()

        def running_ticket(ticket_id):
            waiting.set()
            return {"id": ticket_id, "status": "running"}

        def wait_for_result(*, turn_id, **_):
            return {"status": self.runtime.wait_for_ticket("independent-ticket",
                                                          lambda: self.runtime.chat_cancelled(turn_id))}

        self.runtime.ticket = running_ticket
        self.runtime.router.run = wait_for_result
        turn = self.runtime.submit_chat("Wait for ticket", client_turn_id="stop-wait")["turn_id"]
        self.assertTrue(waiting.wait(4))
        self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
        self.wait_turn(turn, "interrupted")
        self.assertEqual(self.runtime.ticket("independent-ticket")["status"], "running")

    def test_approval_can_settle_without_restarting_a_stopped_turn(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        (self.root / "reference.txt").write_text("approved reference", encoding="utf-8")
        calls = 0

        def complete(*_, **__):
            nonlocal calls
            calls += 1
            if calls == 1:
                return answer("", ("read", "read_file", {"root": str(self.root), "path": "reference.txt",
                                                          "approval_reason": "Read the external reference."}))
            entered.set()
            self.assertTrue(release.wait(4))
            return answer("Late answer")

        self.runtime.providers.complete = complete
        turn = self.runtime.submit_chat("Read one approved file")["turn_id"]
        self.assertTrue(entered.wait(4))
        action, = self.runtime.actions.list("pending")
        self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
        release.set()
        self.wait_turn(turn, "interrupted")
        settled = self.runtime.confirm_approval(action["id"], expected_digest=action["digest"], continue_turn=True)
        self.assertEqual(settled["approval"]["status"], "succeeded")
        self.assertNotIn("continued_turn_id", settled)
        self.assertEqual(self.runtime.chat_messages()["turn"]["status"], "interrupted")

    def test_reset_preserves_original_and_scoped_skill_is_visible(self):
        project = self.root / "project"
        skill = project / "skills" / "compiler" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: scoped compiler reference\n---\nCompilers.", encoding="utf-8")
        registered = self.runtime.store.save_project({"root": str(project)})
        messages_seen = []

        def complete(messages, **_):
            messages_seen.extend(messages)
            return answer("OK")

        self.runtime.providers.complete = complete
        turn = self.runtime.submit_chat("Original epoch text", project_id=registered["id"])
        self.wait_turn(turn["turn_id"])
        self.assertTrue(any(message.get("fixed_kind") == "skill"
                            and "scoped compiler reference" in message["content"] for message in messages_seen))
        visible = self.runtime.chat_messages()["messages"][0]
        self.assertEqual(self.runtime.reset_chat()["epoch"], 1)
        self.assertEqual(self.runtime.chat_messages()["messages"], [])
        old_page = self.runtime.search.history_read(f'router/messages/{visible["id"]}', scopes={"router"})
        self.assertIn("Original epoch text", str(old_page))

    def test_side_tabs_do_not_persist_and_owner_eviction_cancels_pending(self):
        self.runtime.providers.complete = lambda messages, **_: answer("Side reply")
        one = self.runtime.create_side("client-1")["id"]
        two = self.runtime.create_side("client-2")["id"]
        start = self.runtime.events.cursor()
        self.runtime.post_side(one, "client-1", "Private side original")
        self.assertEqual([row["content"] for row in self.runtime.side_messages(one, "client-1")["messages"]],
                         ["Private side original", "Side reply"])
        self.assertEqual(self.runtime.side_messages(two, "client-2")["messages"], [])
        with self.assertRaises(KeyError):
            self.runtime.side_messages(one, "client-2")
        self.assertFalse(self.runtime.store.query("SELECT * FROM messages"))
        self.assertFalse(self.runtime.store.query("SELECT * FROM fragments"))
        self.assertEqual(self.runtime.events.read(start), [])
        self.runtime.store.write("""INSERT INTO actions VALUES(
            'orphan', 'orphan-key', ?, ?, 'run_command', '', '{}', '{}', 0, 'pending', NULL, 'now', 'now')""",
                                 ("a" * 64, f"side:{one}"))
        self.now += 89
        self.runtime.heartbeat_side(two, "client-2")
        self.now += 1
        self.runtime.reap_side_chats()
        with self.assertRaises(KeyError):
            self.runtime.forward_side(one, "client-1", "too late")
        self.assertEqual(self.runtime.actions.get("orphan")["status"], "expired")
        self.assertTrue(self.runtime.close_side(two, "client-2")["closed"])
        with self.assertRaises(KeyError):
            self.runtime.side_messages(two, "client-2")

    def test_event_ring_reports_overflow_and_new_epoch_without_raw_payloads(self):
        events = EventHub(capacity=2)
        events.emit("agent.tool", {"output": "private"})
        event = events.emit("run.recorded", {"id": "run", "stderr": "secret"})
        self.assertEqual(event["payload"], {"id": "run"})
        events.emit("chat.updated", {"turn_id": 2})
        events.emit("ticket.updated", {"id": "ticket"})
        self.assertEqual(events.read(0, epoch=events.epoch)[0]["type"], "resync.required")
        self.assertEqual(events.read(3, epoch="prior")[0]["type"], "resync.required")
        self.assertEqual([event["type"] for event in events.read(1, epoch=events.epoch)],
                         ["chat.updated", "ticket.updated"])

    def test_short_coder_finishes_independent_files_at_pending_action_and_side_coder_cannot_mutate(self):
        root = self.root / "project"
        root.mkdir()
        target = root / "source.txt"
        target.write_text("original")
        project = self.runtime.store.save_project({"root": str(root)})
        self.runtime.actions.set_policy("confirm", expected_version=0)
        calls = []

        def complete(messages, tools, **kwargs):
            purpose = kwargs["purpose"]
            names = {entry["name"] for entry in tools}
            calls.append(purpose)
            if purpose == "main_chat":
                self.assertTrue({"delegate", "run_command"} <= names)
                self.assertFalse({"create_ticket", "delegate_coder"} & names)
                return answer("", ("delegate", "delegate", {
                    "outcome": "temporary_reply", "brief": "Check it", "references": ["manual.md"],
                }))
            self.assertEqual(purpose, "coder")
            self.assertTrue({"run_command", "write_file", "read_reference"} <= names)
            task = next(message["content"] for message in messages if message["role"] == "user")
            self.assertTrue(task.startswith("Check it\n"))
            self.assertIn("请先检查这个工程。", task)
            return answer("", ("cmd", "run_command", {"command": "echo harmless"}),
                          ("later", "run_command", {"command": "echo dependent"}),
                          ("write", "write_file", {"path": "source.txt", "content": "replaced"}))

        self.runtime.providers.complete = complete
        result = self.runtime.route("请先检查这个工程。", project_id=project["id"])
        self.assertEqual(result["status"], "approval_required")
        pending, = self.runtime.actions.list()
        self.assertEqual(pending["kind"], "run_command")
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(calls, ["main_chat", "coder"])
        self.assertEqual(target.read_text(), "original")
        delegated = json.loads(self.runtime.store.messages("router")[-1]["content"]["content"])
        self.assertEqual(delegated["copy_files"], ["source.txt"])
        self.assertEqual(delegated["deferred_commands"], 1)
        persisted = self.runtime.store.query("SELECT * FROM messages")

        side = self.runtime.create_side("side-client", project_id=project["id"])["id"]
        claimed = []

        def side_complete(messages, tools, **kwargs):
            claimed.append((kwargs["purpose"], {entry["name"] for entry in tools}))
            if len(claimed) == 1:
                return answer("", ("bad-write", "write_file", {"path": "source.txt", "content": "bad"}),
                              ("bad-ticket", "create_ticket", {"project_id": project["id"]}),
                              ("bad-delegate", "delegate", {"outcome": "ongoing_research", "project_id": project["id"]}),
                              ("bad-memory", "create_memory", {"topic": "overwrite", "body": "bad"}),
                              ("delegate", "delegate_coder", {"goal": "Inspect the source"}))
            if kwargs["purpose"] == "coder" and len(claimed) == 2:
                return answer("", ("bad-cmd", "run_command", {"command": "echo bad"}))
            return answer("read only")

        self.runtime.providers.complete = side_complete
        self.runtime.post_side(side, "side-client", "Only inspect evidence")
        self.assertIn("coder", [purpose for purpose, _ in claimed])
        for _, names in claimed:
            self.assertFalse(names & {"write_file", "run_command", "create_ticket", "delegate", "create_memory", "workspace"})
        self.assertEqual(target.read_text(), "original")
        self.assertEqual(len(self.runtime.actions.list()), 1)
        self.assertEqual(self.runtime.store.query("SELECT * FROM messages"), persisted)

    def test_side_uses_own_context_budget_then_close_removes_summary(self):
        self.runtime.set_advanced_settings({"model_context_window": 40000, "max_output_tokens": 512,
                                            "history_hot_cap": 2400})
        seen = []

        def complete(messages, **kwargs):
            seen.append(kwargs["purpose"])
            return answer("Temporary synopsis" if kwargs["purpose"] == "compact" else "Confirmation" + " A" * 2600)

        self.runtime.providers.complete = complete
        side_id = self.runtime.create_side("compact-client")["id"]
        for i in range(10):
            self.runtime.post_side(side_id, "compact-client", f"Message {i}: " + "text " * 63)
            if i == 1:
                self.assertNotIn("compact", seen, "The main chat hot cap must not compact a side chat")
        side = self.runtime._sides[side_id]
        self.assertIn("compact", seen)
        self.assertEqual(len([m for m in side.messages if m["role"] == "user"]), 10)
        self.assertEqual(len(self.runtime.side_messages(side_id, "compact-client")["messages"]), 20)
        self.assertIn("Temporary synopsis", str(side.compact_summary))
        self.assertFalse(self.runtime.store.query("SELECT * FROM messages"))
        self.assertFalse(self.runtime.store.query("SELECT * FROM fragments"))
        self.runtime.close_side(side_id, "compact-client")
        self.assertIsNone(side.compact_summary)
        self.assertEqual(side.messages, [])

    def test_authorized_budget_extension_keeps_baseline_and_is_versioned(self):
        # Keep a legacy blocked ticket here to exercise the versioned budget extension.
        self.runtime.work_protocol = 1
        project_root = self.root / "budget-project"
        project_root.mkdir()
        (project_root / "verify.py").write_text(
            "import pathlib, sys\npathlib.Path(sys.argv[1]).write_text("
            "'{\"verified\":true,\"metrics\":{\"elapsed\":1}}')", encoding="utf-8")
        contract = {"writable": ["source.txt"], "stages": {
            "verify": [sys.executable, "verify.py", "{result_path}"]},
            "metrics": [{"name": "elapsed", "direction": "min"}]}
        project = self.runtime.save_contract(project_root, contract)["project"]

        def complete(messages, **kwargs):
            if kwargs["purpose"] == "ticket_planner":
                return answer('{"approach":"Read the baseline"}')
            return answer("", ("ask", "ask_user", {"question": "May I use a second evaluation environment?",
                                                    "missing": "The contract covers only the current environment."}))

        self.runtime.providers.complete = complete
        created = self.runtime.create_ticket(project["id"], "Review baseline with bounded budget",
                                             {"budget_grant": {"max_cycles": 2, "max_evals": 5}})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            ticket = self.runtime.ticket(created["id"])
            if ticket["status"] in {"blocked", "failed"}:
                break
            time.sleep(.01)
        self.assertEqual(ticket["status"], "blocked")
        updated = self.runtime.extend_ticket_budget(ticket["id"], {"max_evals": 7, "max_cycles": 3},
                                                    expected_version=ticket["version"])
        self.assertEqual((updated["budget"]["max_evals"], updated["budget"]["max_cycles"]), (7, 3))
        self.assertEqual(updated["physical_eval_ceiling"], 7)
        self.assertEqual(updated["baseline_run_id"], ticket["baseline_run_id"])
        self.assertEqual(updated["champion_run_id"], ticket["champion_run_id"])
        self.assertEqual(updated["status"], "blocked")
        self.assertEqual(updated["inputs"][-1]["kind"], "budget_extension")
        with self.assertRaises(ActionConflict):
            self.runtime.extend_ticket_budget(ticket["id"], {"max_evals": 8}, expected_version=ticket["version"])

    def test_model_overwrite_waits_for_matching_user_approval(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        saved = self.runtime.memory.save({"topic": "user-owned", "body": "original"})
        proposal = self.runtime.request_approval("update_memory", {"card_id": saved["id"],
                                                 "expected_version": saved["version"], "body": "revised"})
        self.assertEqual(proposal["status"], "pending")
        self.assertEqual(self.runtime.memory.get(saved["id"])["body"], "original")
        with self.assertRaises(ActionConflict):
            self.runtime.confirm_approval(proposal["id"], expected_digest="a" * 64)
        self.assertEqual(self.runtime.memory.get(saved["id"])["body"], "original")
        result = self.runtime.confirm_approval(proposal["id"], expected_digest=proposal["digest"])
        self.assertEqual(result["approval"]["status"], "succeeded")
        self.assertEqual(result["result"]["body"], "revised")


if __name__ == "__main__":
    unittest.main()
