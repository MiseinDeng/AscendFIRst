"""Offline main-chat journeys using the real Runtime and a local child process."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from ascendfirst.runtime import Runtime


CHILD = """
import os
from pathlib import Path
import sys

script = Path(__file__)
pid = os.getpid()
script.with_suffix(".cwd").write_text(str(Path.cwd()), encoding="utf-8")
script.with_suffix(".started").write_text(str(pid), encoding="ascii")
print(f"ready:{pid}", flush=True)
for number, raw in enumerate(sys.stdin.buffer, 1):
    with script.with_suffix(".input").open("ab") as record:
        record.write(raw)
    sys.stdout.buffer.write(f"reply:{pid}:{number}:".encode("ascii") + raw)
    sys.stdout.buffer.flush()
"""


class TerminalJourneyTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        source = self.root / "project"
        source.mkdir()
        child = self.root / "terminal_child.py"
        child.write_text(CHILD, encoding="utf-8")
        self.started = child.with_suffix(".started")
        self.input = child.with_suffix(".input")
        self.working_directory = child.with_suffix(".cwd")
        argv = [sys.executable, "-u", "-X", "utf8", str(child)]
        self.command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        self.source = source
        self.sequence = 0

    def open_runtime(self, *, enable_terminal=True):
        self.runtime = Runtime(self.root / "state", enable_terminal=enable_terminal)
        self.addCleanup(self.runtime.close)
        self.runtime.actions.set_policy("project_turbo", expected_version=0)
        self.project = self.runtime.store.save_project({"root": str(self.source)})

    def use_scenario(self, scenario, *, errors=None):
        ident = None

        def complete(messages, *, tools, **_):
            nonlocal ident
            self.assertIn("terminal", [tool["name"] for tool in tools])
            try:
                if ident is None:
                    arguments = next(scenario)
                else:
                    row = next((row for row in reversed(messages)
                                if row.get("role") == "tool" and row.get("tool_call_id") == ident), None)
                    self.assertIsNotNone(row, f"Missing terminal result for {ident}")
                    arguments = scenario.send(json.loads(row["content"]))
            except StopIteration:
                return {"content": "Recorded."}
            except Exception as error:
                if errors is not None:
                    errors.append(error)
                raise
            self.sequence += 1
            ident = f"terminal-fixture-{self.sequence}"
            tool_call = {"id": ident, "name": "terminal", "arguments": arguments}
            return {"content": "", "tool_calls": [tool_call]}

        self.runtime.providers.complete = complete

    def run_scenario(self, scenario, *, project_id=None):
        self.use_scenario(scenario)
        return self.runtime.route("Run the terminal scenario.", project_id=project_id)

    def wait_for_chat_queue(self):
        with self.runtime._chat_condition:
            def drained():
                page = self.runtime.chat_messages(include_activity=True)
                return page["active_turn"] is None and not page["queue"]

            self.assertTrue(self.runtime._chat_condition.wait_for(drained, timeout=5))

    @staticmethod
    def stdout(result):
        output = result.get("stdout", "")
        return output["text"] if isinstance(output, dict) else output

    def await_output(self, session_id, marker, first):
        output = self.stdout(first)
        deadline = time.monotonic() + 6
        while marker not in output and time.monotonic() < deadline:
            reply = yield {"operation": "read", "session_id": session_id, "wait_ms": 100}
            self.assertEqual(reply["session_id"], session_id)
            self.assertIn("stderr", reply)
            self.assertIn("exit_code", reply)
            output += self.stdout(reply)
            if marker not in output:
                self.assertTrue(reply["running"], (output, first.get("stderr"), reply["stderr"]))
        self.assertIn(marker, output)
        return output

    def start(self):
        reply = yield {"operation": "start", "command": self.command}
        self.assertEqual(reply["approval"]["status"], "succeeded")
        result = reply["result"]
        self.assertTrue(result["running"])
        self.assertEqual(result["process_lifetime"], "main_chat_turn")
        if self.runtime.router.material_project:
            self.assertEqual((result["workspace"], result["files"]), ("copy", "private_process_copy"))
        else:
            self.assertEqual((result["workspace"], result["files"]), ("default", "persistent_default_workspace"))
        self.assertIsNone(result["exit_code"])
        yield from self.await_output(result["session_id"], "ready:", result)
        return result["session_id"]

    def assert_unavailable(self, session_id, *, project_id=None):
        def scenario():
            listed = yield {"operation": "list"}
            self.assertEqual(listed["sessions"], [])
            reply = yield {"operation": "read", "session_id": session_id, "wait_ms": 0}
            self.assertEqual(reply.get("code"), "session_unavailable")

        self.run_scenario(scenario(), project_id=project_id)

    def test_only_completed_standalone_launch_is_proof_even_if_completion_arrives_on_read(self):
        self.open_runtime()
        executable = Path(sys.executable)
        methods = self.runtime.environments.methods

        def scenario():
            started = yield {"operation": "start", "wait_ms": 0,
                             "command": f'{executable.name} -I -c "import time; time.sleep(0.25)"'}
            sid = started["result"]["session_id"]
            offer = dict(name="Fixture", note="Use the verified local interpreter.",
                         method="Isolated interpreter on the local workspace host.",
                         command=[executable.name, "-I", "{argv}"], receipt_id=sid, turn_id=self.runtime._chat_active)
            self.assertTrue(started["result"]["running"])
            with self.assertRaises(ValueError):
                methods.propose(self.runtime, **offer)
            result = yield {"operation": "read", "session_id": sid, "wait_ms": 5000}
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(methods.propose(self.runtime, **offer)["status"], "saved")
            self.assertFalse(self.runtime.actions.list("pending"))

        with patch.dict(os.environ, PATH=str(executable.parent) + os.pathsep + os.environ["PATH"]):
            self.assertEqual(self.run_scenario(scenario())["status"], "completed")
        self.assertEqual(len(self.runtime.store.get_setting("environment.methods", {})), 1)
        self.assertFalse(self.runtime.terminals._completed)

    def test_main_chat_reuses_the_same_process_within_one_turn_and_then_closes_it(self):
        self.open_runtime()
        sessions = []

        def scenario():
            session_id = yield from self.start()
            sessions.append((session_id, self.runtime.terminals.sessions[session_id].process))
            pid = self.started.read_text(encoding="ascii")
            listed = yield {"operation": "list"}
            self.assertEqual([row["session_id"] for row in listed["sessions"]], [session_id])
            current = yield {"operation": "read", "session_id": session_id, "wait_ms": 0}
            self.assertEqual(current["session_id"], session_id)
            self.assertTrue(current["running"])
            self.assertIsNone(current["exit_code"])
            self.assertIn("stderr", current)
            payload = "保留两个尾空格  "
            text = payload + "\n"
            reply = yield {"operation": "write", "session_id": session_id, "text": text}
            self.assertEqual(reply["approval"]["status"], "succeeded")
            self.assertEqual(reply["result"]["session_id"], session_id)
            self.assertTrue(reply["result"]["running"])
            yield from self.await_output(session_id, f"reply:{pid}:1:{payload}", reply["result"])
            self.assertEqual(self.input.read_bytes(), text.encode("utf-8"))

        self.assertEqual(self.run_scenario(scenario())["status"], "completed")
        (session_id, process), = sessions
        self.assertTrue(process.expired)
        self.assert_unavailable(session_id)

    def test_selected_project_uses_its_own_copy_and_cannot_share_a_session(self):
        self.open_runtime()
        original = self.source / "fixture.txt"
        original.write_text("Selected project fixture.", encoding="utf-8")
        other = self.root / "other"
        other.mkdir()
        other_id = self.runtime.store.save_project({"root": str(other)})["id"]
        project_id = self.project["id"]
        copies = []

        def scenario():
            session_id = yield from self.start()
            copy = Path(self.working_directory.read_text(encoding="utf-8")).resolve()
            self.assertNotEqual(copy, self.source)
            self.assertEqual((copy / original.name).read_text(encoding="utf-8"), original.read_text(encoding="utf-8"))
            copies.append((session_id, copy))

        self.run_scenario(scenario(), project_id=project_id)
        (session_id, copy), = copies
        self.assert_unavailable(session_id, project_id=other_id)
        self.assertFalse(self.input.exists())
        self.assertFalse(copy.exists())
        self.assertEqual(original.read_text(encoding="utf-8"), "Selected project fixture.")

    def test_failed_turn_closes_the_process_and_discards_its_copy(self):
        self.open_runtime()
        sessions = []

        def scenario():
            session_id = yield from self.start()
            sessions.append((session_id, self.runtime.terminals.sessions[session_id].process))
            raise RuntimeError("Fixture model failure after a terminal starts")

        with self.assertRaisesRegex(RuntimeError, "Fixture model failure"):
            self.run_scenario(scenario(), project_id=self.project["id"])
        (session_id, process), = sessions
        self.assertTrue(process.expired)
        self.assertFalse(Path(self.working_directory.read_text(encoding="utf-8")).exists())
        self.assert_unavailable(session_id, project_id=self.project["id"])

    def test_stop_and_reset_close_a_running_terminal(self):
        self.open_runtime()
        for operation in ("stop", "reset"):
            with self.subTest(operation=operation):
                sessions = []

                def scenario():
                    session_id = yield from self.start()
                    sessions.append((session_id, self.runtime.terminals.sessions[session_id].process))
                    if operation == "stop":
                        self.assertTrue(self.runtime.stop_chat(self.runtime.router.turn_id)["stopping"])
                    else:
                        self.assertTrue(self.runtime.reset_chat()["reset"])

                self.run_scenario(scenario())
                (session_id, process), = sessions
                self.assertTrue(process.expired)
                self.assert_unavailable(session_id)

    def test_runtime_without_terminal_does_not_advertise_the_tool(self):
        self.open_runtime(enable_terminal=False)
        schemas = []

        def complete(_messages, *, tools, **_):
            schemas.extend(tool["name"] for tool in tools)
            return {"content": "Recorded."}

        self.runtime.providers.complete = complete
        self.runtime.route("List available capabilities.", project_id=self.project["id"])
        self.assertIn("run_command", schemas)
        self.assertNotIn("terminal", schemas)

    def test_reordered_foreground_authorizes_terminal_but_new_pending_topic_revokes_input(self):
        patcher = patch("ascendfirst.terminal_sessions.TerminalProcess")
        terminal = patcher.start()
        self.addCleanup(patcher.stop)
        self.open_runtime()
        policy = self.runtime.actions.policy()
        self.runtime.actions.set_policy("confirm", expected_version=policy["revision"])
        process = terminal.return_value
        process.expired = False
        process.exchange.return_value = {"stdout": "mock ready", "stderr": "", "running": True, "exit_code": None}
        observations, topics = [], []

        def complete(messages, **_options):
            prompt = next(row["content"] for row in reversed(messages) if row["role"] == "user")
            topics.append(prompt)
            if prompt != "Terminal topic":
                return {"content": "Recorded."}
            expected = "write" if observations else "start"
            previous = next((row for row in reversed(messages) if row.get("tool_call_id") == expected), None)
            if previous is None:
                ident, args = "start", {"operation": "start", "command": self.command,
                                        "approval_reason": "Start the isolated fixture terminal"}
            else:
                proposed = json.loads(previous["content"])["approval"]
                if previous["tool_call_id"] == "write":
                    self.runtime.submit_chat("New pending topic", project_id=None)
                result = self.runtime.confirm_approval(proposed["id"], expected_digest=proposed["digest"])
                observations.append(result)
                if previous["tool_call_id"] != "start" or result["approval"]["status"] != "succeeded":
                    return {"content": "Recorded."}
                ident, args = "write", {"operation": "write", "session_id": result["result"]["session_id"],
                                        "text": "must not reach the process\n", "approval_reason": "Send test input"}
            return {"content": "", "tool_calls": [{"id": ident, "name": "terminal", "arguments": args}]}

        self.runtime.providers.complete = complete
        with self.runtime._chat_condition:
            first = self.runtime.submit_chat("Terminal topic", project_id=None)["turn_id"]
            second = self.runtime.submit_chat("Move ahead of terminal topic", project_id=None)["turn_id"]
            self.runtime.reorder_chat_queue([second, first])
        self.wait_for_chat_queue()
        statuses = [row["approval"]["status"] for row in observations]
        self.assertEqual(statuses, ["succeeded", "failed"])
        self.assertEqual(topics, ["Move ahead of terminal topic", "Terminal topic", "Terminal topic", "Terminal topic",
                                  "New pending topic"])
        self.assertFalse(observations[1]["result"]["started"])
        self.assertIn("No input was sent", observations[1]["result"]["error"])
        terminal.assert_called_once()
        process.exchange.assert_called_once_with("", 800, page_bytes=2048)

    def test_unbound_approval_receipt_follows_the_last_executed_reordered_topic(self):
        self.open_runtime(enable_terminal=False)
        policy = self.runtime.actions.policy()
        self.runtime.actions.set_policy("confirm", expected_version=policy["revision"])
        topics = []

        def complete(messages, **_options):
            topics.append(messages[-1]["content"])
            return {"content": "Recorded."}

        self.runtime.providers.complete = complete
        with self.runtime._chat_condition:
            earlier = self.runtime.submit_chat("Execute last", project_id=None)["turn_id"]
            later = self.runtime.submit_chat("Execute first", project_id=None)["turn_id"]
            self.runtime.reorder_chat_queue([later, earlier])
        self.wait_for_chat_queue()
        approval = self.runtime.request_command(str(self.source), "do not run this fixture")
        self.assertEqual(approval["status"], "pending")
        self.assertNotIn("turn_id", approval["bindings"]["_authority"]["scope"])
        returned = self.runtime.confirm_approval(approval["id"], approve=False, expected_digest=approval["digest"],
                                                 continue_turn=True)
        self.assertNotIn("continued_turn_id", returned)
        self.wait_for_chat_queue()
        receipt, = [row for row in self.runtime.chat_messages()["messages"] if row["role"] == "approval"]
        self.assertEqual((receipt["turn_id"], receipt["content"]["status"]), (earlier, "rejected"))
        self.assertEqual(topics, ["Execute first", "Execute last"])

    def test_confirmation_precedes_process_start_and_input(self):
        self.open_runtime()
        policy = self.runtime.actions.policy()
        self.runtime.actions.set_policy("confirm", expected_version=policy["revision"])
        text = "approved input\n"
        sessions, errors = [], []

        def scenario():
            proposed = (yield {"operation": "start", "command": self.command})["approval"]
            self.assertEqual(proposed["status"], "pending")
            self.assertFalse(self.started.exists())
            settled = self.runtime.confirm_approval(proposed["id"], expected_digest=proposed["digest"])
            self.assertEqual(settled["approval"]["status"], "succeeded")
            session_id = settled["result"]["session_id"]
            sessions.append(session_id)
            yield from self.await_output(session_id, "ready:", settled["result"])

            proposed = (yield {"operation": "write", "session_id": session_id, "text": text})["approval"]
            self.assertEqual(proposed["status"], "pending")
            self.assertFalse(self.input.exists())
            settled = self.runtime.confirm_approval(proposed["id"], expected_digest=proposed["digest"])
            self.assertEqual(settled["approval"]["status"], "succeeded")
            self.assertEqual(settled["result"]["session_id"], session_id)
            pid = self.started.read_text(encoding="ascii")
            yield from self.await_output(session_id, f"reply:{pid}:1:approved input", settled["result"])
            self.assertEqual(self.input.read_bytes(), text.encode("utf-8"))

        self.use_scenario(scenario(), errors=errors)
        turn = self.runtime.submit_chat("Run a terminal with approval.", project_id=None)["turn_id"]
        with self.runtime._chat_condition:
            def settled():
                row = self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn,))
                return row["status"] not in ("pending", "running")

            self.assertTrue(self.runtime._chat_condition.wait_for(settled, timeout=10))
        if errors:
            raise errors[0]
        self.assert_unavailable(sessions[0])


if __name__ == "__main__":
    unittest.main()
