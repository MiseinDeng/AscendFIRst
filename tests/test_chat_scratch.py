"""Exercise temporary command workspaces through scripted chat and real local children."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from ascendfirst.runtime import Runtime


def tool_reply(name, **arguments):
    return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": arguments}]}


def command_reply(command, *, workspace="scratch", **arguments):
    return tool_reply("run_command", command=command, workspace=workspace, **arguments)


class ChatScratchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.project_id = self.runtime.store.save_project({"name": "Fixture", "root": str(self.project_root)})["id"]
        self.purposes = []

    def script(self, *replies):
        answers = iter(replies)

        def complete(*args, purpose, **kwargs):
            self.purposes.append(purpose)
            return next(answers)

        self.runtime.providers.complete = complete

    def wait_for(self, predicate, description):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(f"Timed out waiting for {description}")

    def wait_turn(self, turn_id, status):
        self.wait_for(lambda: self.runtime.store.one(
            "SELECT status FROM turns WHERE id=?", (turn_id,),
        )["status"] == status, f"turn {turn_id} to reach {status}")

    def assert_scratch_removed(self, receipt):
        self.assertEqual(receipt["workspace"], "scratch")
        cwd = Path(receipt["working_directory"])
        self.assertNotIn(cwd, (self.runtime.default_workspace, self.project_root))
        self.assertFalse(cwd.exists())

    def test_automatic_multiline_argv_runs_a_disposable_runner_in_an_empty_directory(self):
        default = self.runtime.default_workspace
        default.mkdir(parents=True)
        original = default / "runner.py"
        original.write_bytes(b"unchanged original\n")
        (default / "seed.txt").touch()
        program = (
            "from pathlib import Path\n"
            "import runpy, sys\n"
            "assert [p.name for p in Path.cwd().iterdir()] == ['runner.py']\n"
            "runpy.run_path('runner.py')\n"
            "print(sys.argv[1])\n"
        )
        argv = [sys.executable, "-c", program, "two words & symbols"]
        self.script(command_reply(argv, runner_path="runner.py", runner_content=(
            "from pathlib import Path\nPath('artifact.txt').write_text('scratch only')\nprint('runner worked')\n"
        )), {"content": "Done."})
        result = self.runtime.route("Run the temporary program.", project_id=None)
        self.assertEqual(result["status"], "completed")
        action, = self.runtime.actions.list()
        self.assertEqual(action["status"], "succeeded")
        self.assertEqual(action["params"]["command"], argv)
        self.assertEqual(action["receipt"]["stdout"].splitlines(), ["runner worked", "two words & symbols"])
        self.assert_scratch_removed(action["receipt"])
        self.assertEqual(original.read_bytes(), b"unchanged original\n")
        self.assertEqual({path.name for path in default.iterdir()}, {"runner.py", "seed.txt"})

    def test_confirmed_project_scratch_preserves_the_original_runner_and_cleans_up_on_failure(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        original = self.project_root / "runner.py"
        original.write_bytes(b"project runner stays untouched\n")
        started = self.root / "confirm.started"
        runner = (
            "from pathlib import Path\n"
            "import sys\n"
            "assert [p.name for p in Path.cwd().iterdir()] == ['runner.py']\n"
            "Path(sys.argv[1]).touch()\n"
            "Path('artifact.txt').touch()\n"
            "raise SystemExit(17)\n"
        )
        self.script(command_reply([sys.executable, "runner.py", str(started)],
                                  runner_path="runner.py", runner_content=runner))
        turn = self.runtime.route("Ask before trying the project runner.", project_id=self.project_id)
        action, = turn["approvals"]
        self.assertEqual(action["status"], "pending")
        self.assertFalse(started.exists())
        settled = self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])
        self.assertTrue(started.exists())
        self.assertEqual(settled["approval"]["status"], "failed")
        self.assertEqual(settled["result"]["exit_code"], 17)
        self.assert_scratch_removed(settled["result"])
        self.assertEqual(original.read_bytes(), b"project runner stays untouched\n")
        self.assertEqual({path.name for path in self.project_root.iterdir()}, {"runner.py"})

    def test_default_workspace_stays_persistent(self):
        self.script(command_reply([sys.executable, "-c", "from pathlib import Path\nPath('output.txt').write_text('kept')"],
                                  workspace="default"), {"content": "Saved."})
        turn = self.runtime.route("Save the output in the default workspace.", project_id=None)
        self.assertEqual(turn["status"], "completed")
        action, = self.runtime.actions.list()
        receipt = action["receipt"]
        self.assertEqual(action["status"], "succeeded")
        self.assertEqual(Path(receipt["working_directory"]), self.runtime.default_workspace)
        self.assertEqual((self.runtime.default_workspace / "output.txt").read_text(), "kept")

    def test_unbound_main_chat_cannot_automatically_use_a_registered_project(self):
        self.script(command_reply([sys.executable, "-c", "raise AssertionError('ran before approval')"],
                                  project_id=self.project_id, approval_reason="Request explicit project authority."))
        turn = self.runtime.route("No project was selected for this turn.", project_id=None)
        self.assertEqual(turn["status"], "approval_required")
        action, = self.runtime.actions.list()
        self.assertEqual(action["status"], "pending")
        self.assertIsNone(action["receipt"])

    def test_temporary_coder_uses_the_same_argv_and_scratch_support(self):
        self.script(tool_reply("delegate", outcome="temporary_reply", brief="Run a disposable local check."),
                    command_reply([sys.executable, "-c", "from pathlib import Path\nPath('result').touch()\nprint('ok')"]),
                    {"content": "Temporary check passed."}, {"content": "Done."})
        turn = self.runtime.route("Check the task with a temporary assistant.", project_id=self.project_id)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(self.purposes, ["main_chat", "coder", "coder", "main_chat"])
        action, = self.runtime.actions.list()
        self.assertEqual(action["bindings"]["_authority"]["role"], "general_coder")
        self.assertEqual(action["status"], "succeeded")
        self.assertEqual(action["receipt"]["stdout"].strip(), "ok")
        self.assert_scratch_removed(action["receipt"])

    def test_stopping_an_active_scratch_child_reclaims_the_directory(self):
        started, release, finished = (self.root / name for name in ("stop.started", "stop.release", "stop.finished"))
        self.addCleanup(release.touch)
        script = (
            "from pathlib import Path\n"
            "import sys, time\n"
            "started, release, finished = map(Path, sys.argv[1:])\n"
            "Path('scratch-output').touch()\n"
            "marker = started.with_suffix('.tmp')\n"
            "marker.write_text(str(Path.cwd()), encoding='utf-8')\n"
            "marker.replace(started)\n"
            "while not release.exists():\n"
            "    time.sleep(0.02)\n"
            "finished.touch()\n"
        )
        self.script(command_reply([sys.executable, "-c", script, *map(str, (started, release, finished))], timeout=60),
                    {"content": "Next turn worked."})
        turn = self.runtime.submit_chat("Start a waiting process.", project_id=None)["turn_id"]
        self.wait_for(started.exists, "the real scratch child to start")
        cwd = Path(started.read_text(encoding="utf-8"))
        self.assertTrue((cwd / "scratch-output").exists())
        self.assertTrue(self.runtime.stop_chat(turn)["stopping"])
        self.wait_turn(turn, "interrupted")
        next_turn = self.runtime.submit_chat("Continue the conversation.", project_id=None)["turn_id"]
        self.wait_turn(next_turn, "completed")
        action, = self.runtime.actions.list()
        receipt = action["receipt"]
        self.assertEqual(action["status"], "unknown")
        self.assertTrue(receipt["cancelled"])
        self.assertFalse(receipt["timed_out"])
        self.assertNotIn("cleanup_error", receipt)
        self.assertEqual(Path(receipt["working_directory"]), cwd)
        self.assert_scratch_removed(receipt)
        release.touch()
        time.sleep(0.2)
        self.assertFalse(finished.exists())

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe command validation")
    def test_multiline_windows_shell_string_returns_argv_guidance(self):
        self.script(command_reply("echo first\r\necho second"), {"content": "I will use argv."})
        turn = self.runtime.route("Try a multiline command.", project_id=None)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(self.runtime.actions.list(), [])
        row, = [row for row in self.runtime.store.messages("router") if row["role"] == "tool"]
        receipt = json.loads(row["content"]["content"])
        self.assertEqual(receipt["code"], "multiline_shell_command")
        self.assertEqual(receipt["execution_state"], "not_run")
        self.assertIn("argv", receipt["next_step"])
