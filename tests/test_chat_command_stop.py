"""Exercise foreground cancellation in local tools and subprocesses."""

import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst import agent, eval as evaluation
from ascendfirst.runtime import Runtime


class ChatCommandStopTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.project = self.runtime.store.save_project({"root": str(self.project_root), "name": "Fixture"})["id"]
        self.script = self.root / "wait_for_release.py"
        self.script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            "started, release, finished = map(Path, sys.argv[1:])\n"
            "started.touch()\n"
            "while not release.exists():\n"
            "    time.sleep(0.02)\n"
            "finished.touch()\n",
            encoding="utf-8",
        )

    def wait_for(self, predicate, description, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f"Timed out waiting for {description}")

    def turn(self, message, project=None):
        return self.runtime.submit_chat(message, project_id=project)["turn_id"]

    def wait_turn(self, turn_id, status):
        self.wait_for(
            lambda: self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn_id,))["status"] == status,
            f"turn {turn_id} to reach {status}",
        )

    def command_reply(self, name, workspace):
        started = self.root / f"{name}.started"
        release = self.root / f"{name}.release"
        finished = self.root / f"{name}.finished"
        self.addCleanup(release.touch)
        argv = [sys.executable, str(self.script), str(started), str(release), str(finished)]
        command = (subprocess.list2cmdline if os.name == "nt" else shlex.join)(argv)
        return {"content": "", "tool_calls": [{"id": name, "name": "run_command", "arguments": {
            "workspace": workspace, "command": command, "timeout": 60,
        }}]}, started, release, finished

    def assert_cancelled(self, action, release, finished):
        self.assertEqual(action["status"], "unknown")
        receipt = action["receipt"]
        self.assertTrue(receipt["cancelled"])
        self.assertFalse(receipt["timed_out"])
        self.assertIsNotNone(receipt["exit_code"])
        self.assertNotIn("cleanup_error", receipt)
        release.touch()
        # A surviving child would observe the released gate and write its marker.
        time.sleep(0.2)
        self.assertFalse(finished.exists())

    def test_stop_reaps_automatic_commands_in_all_copy_locations_and_runs_the_next_turn(self):
        for name, workspace, project in (
            ("default", "copy", None), ("copy", "copy", self.project), ("fresh", "fresh", self.project),
        ):
            with self.subTest(name=name):
                reply, started, release, finished = self.command_reply(name, workspace)
                answers = iter([reply, {"content": "Next turn completed."}])
                self.runtime.providers.complete = lambda *args, **kwargs: next(answers)
                turn = self.turn(f"Run in {name}", project)
                self.wait_for(started.exists, f"the {name} command to start")
                next_turn = self.turn(f"Follow {name}", project)
                self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
                self.wait_turn(turn, "interrupted")
                self.wait_turn(next_turn, "completed")
                action = next(action for action in self.runtime.actions.list()
                              if action["bindings"]["_authority"]["scope"].get("turn_id") == turn)
                self.assert_cancelled(action, release, finished)
                page = self.runtime.chat_trace_page(0, turn)
                stopped, = [item for item in page["items"] if item["kind"] == "tool"]
                self.assertEqual((stopped["name"], stopped["status"]), ("run_command", "cancelled"))
                self.assertNotIn(str(self.root), str(stopped))
                working_directory = Path(action["receipt"]["working_directory"])
                if project is None:
                    self.assertEqual(working_directory, self.runtime.default_workspace)
                else:
                    self.assertFalse(working_directory.exists())

    def prepare_manual_command(self, name, *, workspace="project"):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        reply, started, release, finished = self.command_reply(name, workspace)
        waiting = threading.Event()
        answers = iter([reply, None])

        def complete(*args, cancel, **kwargs):
            answer = next(answers)
            if answer is not None:
                return answer
            waiting.set()
            self.wait_for(cancel, "the main model to observe stop")
            return {"content": "Discarded reply."}

        self.runtime.providers.complete = complete
        turn = self.turn(name, self.project if workspace == "project" else None)
        self.assertTrue(waiting.wait(5))
        action, = self.runtime.actions.list("pending")
        return turn, action, started, release, finished

    def test_stop_reaps_manually_approved_command_started_in_the_active_turn(self):
        turn, action, started, release, finished = self.prepare_manual_command("active-approval")
        result = []
        approval = threading.Thread(target=lambda: result.append(self.runtime.confirm_approval(
            action["id"], expected_digest=action["digest"], continue_turn=True,
        )))
        approval.start()
        try:
            self.wait_for(started.exists, "the approved project command to start")
            self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
            self.wait_turn(turn, "interrupted")
            approval.join(5)
            self.assertFalse(approval.is_alive())
            settled, = result
            self.assertNotIn("continued_turn_id", settled)
            self.assert_cancelled(settled["approval"], release, finished)
        finally:
            release.touch()
            approval.join(5)

    def test_approval_after_the_originating_turn_stops_can_still_execute(self):
        turn, action, started, release, finished = self.prepare_manual_command("late-approval")
        self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
        self.wait_turn(turn, "interrupted")
        release.touch()
        settled = self.runtime.confirm_approval(action["id"], expected_digest=action["digest"], continue_turn=True)
        self.assertTrue(started.exists())
        self.assertTrue(finished.exists())
        self.assertEqual(settled["approval"]["status"], "succeeded")
        self.assertNotIn("continued_turn_id", settled)

    def test_stop_while_waiting_for_the_default_workspace_lock(self):
        turn, action, started, _, _ = self.prepare_manual_command("workspace-wait", workspace="copy")
        approval = threading.Thread(target=lambda: self.runtime.confirm_approval(
            action["id"], expected_digest=action["digest"], continue_turn=True,
        ))
        with patch("ascendfirst.runtime.run_command") as run:
            try:
                with self.runtime._default_lock:
                    approval.start()
                    self.wait_for(lambda: self.runtime.actions.get(action["id"])["status"] == "running",
                                  "the approved command to wait for the working directory")
                    self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
                    approval.join(3)
                    self.assertFalse(approval.is_alive(), "Approval still waits for the held workspace lock")
                    self.wait_turn(turn, "interrupted")
            finally:
                approval.join(5)
            run.assert_not_called()
        settled = self.runtime.actions.get(action["id"])
        self.assertEqual(settled["status"], "failed")
        self.assertEqual(settled["receipt"], {"started": False, "cancelled": True})
        self.assertFalse(started.exists())

    def test_stop_during_recursive_search_does_not_read_the_next_file(self):
        folder = self.project_root / "outer"
        (folder / "inner").mkdir(parents=True)
        first = folder / "first.txt"
        first.write_text("needle", encoding="utf-8")
        (folder / "inner" / "unread.txt").write_text("needle", encoding="utf-8")
        entered, release = threading.Event(), threading.Event()
        original = agent.project_text

        def read(path):
            if path == first:
                entered.set()
                self.assertTrue(release.wait(5))
            return original(path)

        self.runtime.providers.complete = lambda *args, **kwargs: {"content": "", "tool_calls": [{
            "id": "search", "name": "search_files", "arguments": {"query": "needle"},
        }]}
        with patch.object(agent, "project_text", side_effect=read) as search:
            turn = self.turn("Search the project", self.project)
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
            finally:
                release.set()
            self.wait_turn(turn, "interrupted")
            search.assert_called_once_with(first)

    def test_stop_during_recursive_copy_cleans_up_without_running_the_command(self):
        folder = self.project_root / "outer" / "inner"
        folder.mkdir(parents=True)
        for name in ("one.txt", "two.txt"):
            (folder / name).write_text(name, encoding="utf-8")
        entered, release = threading.Event(), threading.Event()
        original = evaluation.shutil.copy2

        def copy(source, target):
            entered.set()
            self.assertTrue(release.wait(5))
            return original(source, target)

        reply, started, _, _ = self.command_reply("copy-wait", "fresh")
        self.runtime.providers.complete = lambda *args, **kwargs: reply
        with (patch.object(evaluation.shutil, "copy2", side_effect=copy) as copy_file,
              patch("ascendfirst.runtime.run_command") as run):
            turn = self.turn("Run in a fresh copy", self.project)
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
            finally:
                release.set()
            self.wait_turn(turn, "interrupted")
            copy_file.assert_called_once()
            run.assert_not_called()
        action, = self.runtime.actions.list()
        self.assertEqual(action["status"], "failed")
        self.assertEqual(action["receipt"], {"started": False, "cancelled": True})
        self.assertFalse(list(self.runtime.state_dir.glob("cmd-*")))
        self.assertFalse(started.exists())

    def test_execution_error_after_stop_is_not_reported_as_unstarted(self):
        entered, release = threading.Event(), threading.Event()

        def execution(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            raise InterruptedError("Failure after execution started")

        reply, _, _, _ = self.command_reply("execution-interrupted", "copy")
        self.runtime.providers.complete = lambda *args, **kwargs: reply
        with patch("ascendfirst.runtime.run_command", side_effect=execution) as run:
            turn = self.turn("Run a command", self.project)
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
            finally:
                release.set()
            self.wait_turn(turn, "interrupted")
            run.assert_called_once()
        action, = self.runtime.actions.list()
        self.assertEqual(action["status"], "unknown")
        self.assertNotIn("started", action["receipt"])

    def test_steering_leaves_the_running_command_to_finish(self):
        reply, started, release, finished = self.command_reply("steer", "copy")
        answers = iter([reply, {"content": "Redirected turn completed."}])
        self.runtime.providers.complete = lambda *args, **kwargs: next(answers)
        turn = self.turn("Start the command", self.project)
        self.wait_for(started.exists, "the current command to start")
        next_turn = self.turn("Change direction", self.project)
        self.runtime.change_chat_queue(next_turn, "steer", active_turn_id=turn)
        time.sleep(0.15)
        action, = self.runtime.actions.list()
        self.assertEqual(action["status"], "running")
        release.touch()
        self.wait_turn(turn, "interrupted")
        self.wait_turn(next_turn, "completed")
        self.assertTrue(finished.exists())
        self.assertEqual(self.runtime.actions.get(action["id"])["status"], "succeeded")
