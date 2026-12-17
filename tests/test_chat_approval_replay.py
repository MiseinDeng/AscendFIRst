"""Exercise approval summaries and original-message pages through the real model gateway."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from threading import Event
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.runtime import Runtime


def reply(content="Acknowledged."):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}


def tool(name, identifier, **arguments):
    call = {"id": identifier, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}
    return {"choices": [{"message": {"content": "", "tool_calls": [call]}, "finish_reason": "tool_calls"}]}


def result(payload, identifier):
    message = next(row for row in payload["messages"] if row.get("tool_call_id") == identifier)
    return json.loads(message["content"])


class ChatApprovalReplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "project"
        self.root.mkdir()
        self.runtime = Runtime(Path(directory.name) / "state")
        self.addCleanup(self.runtime.close)
        self.runtime.providers.save({"id": "fixture", "model": "fixture", "protocol": "openai_compatible",
                                     "base_url": "http://127.0.0.1:1", "context_window": 32768, "streaming": False})
        self.requests = []
        self.purposes = []
        self.script = deque()
        self.purpose = ContextVar("test_model_purpose")
        complete = self.runtime.providers.complete

        def in_role(*args, **kwargs):
            token = self.purpose.set(kwargs["purpose"])
            try:
                return complete(*args, **kwargs)
            finally:
                self.purpose.reset(token)

        self.runtime.providers.complete = in_role
        outgoing = patch("ascendfirst.providers._request", self.model)
        outgoing.start()
        self.addCleanup(outgoing.stop)

    def model(self, _profile, _key, payload, *_):
        request = json.loads(payload)
        purpose = self.purpose.get()
        self.requests.append(request)
        self.purposes.append(purpose)
        answer = self.script.popleft()
        expected, answer = answer if isinstance(answer, tuple) else ("main_chat", answer)
        self.assertEqual(purpose, expected)
        names = {item["function"]["name"] for item in request.get("tools", [])}
        if purpose == "main_chat":
            self.assertTrue({"delegate", "save_file", "read_file", "read_approval", "run_command"} <= names)
            self.assertEqual([t["function"]["name"] for t in request["tools"][-5:]],
                             ["history_read", "run_command", "workspace", "search_web", "read_web_page"])
            self.assertFalse(names & {"create_ticket", "delegate_coder"})
        elif purpose == "project_intake":
            self.assertTrue({"run_command", "create_ticket", "read_file"} <= names)
            self.assertFalse(names & {"delegate", "delegate_coder", "save_file"})
        return answer(request) if callable(answer) else answer

    def intake(self, *responses):
        self.script.append(tool("delegate", "handoff", outcome="verified_delivery"))
        self.script.extend(("project_intake", response) for response in responses)

    def continue_after(self, action):
        reply = self.runtime.confirm_approval(action["id"], continue_turn=True)
        turn = reply["continued_turn_id"]
        self.wait_turn(turn)
        return reply

    def wait_turn(self, turn):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = self.runtime.store.one("SELECT status FROM turns WHERE id=?", (turn,))["status"]
            if state not in ("pending", "running"):
                self.assertEqual(state, "completed", self.runtime.chat_messages()["messages"][-1])
                return
            time.sleep(.02)
        self.fail("Approved tool did not return to the original conversation")

    def test_chat_keeps_siblings_and_next_group_without_writing_or_repeating_a_request(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "docs"})
        path = self.root / "notes.txt"
        path.write_text("original")
        edit = {"path": path.name, "content": "new", "approval_reason": "Replace the original notes."}
        group = tool("save_file", "write", **edit)
        group["choices"][0]["message"]["tool_calls"].extend(
            tool("read_file", "other", path=path.name)["choices"][0]["message"]["tool_calls"])
        self.script.extend([group, tool("list_projects", "next"), tool("save_file", "duplicate", **edit)])
        turn = self.runtime.submit_chat("检查工程，另更新说明。", project_id=project["id"])["turn_id"]
        self.wait_turn(turn)
        action, = self.runtime.actions.list("pending")
        self.assertEqual(path.read_text(), "original")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(result(self.requests[-1], "write")["approval"]["status"], "pending")
        self.assertEqual(result(self.requests[-1], "other")["content"], "original")
        self.assertEqual(result(self.requests[-1], "next")[0]["id"], project["id"])
        self.assertEqual(action["bindings"]["_authority"]["scope"]["turn_id"], turn)
        self.script.append(reply())
        self.runtime.route("新的主题")
        self.runtime.confirm_approval(action["id"], approve=False)
        receipt, = [row for row in self.runtime.store.messages("router") if row["role"] == "approval"]
        self.assertEqual(receipt["content"]["approval"]["status"], "rejected")
        self.assertTrue(receipt["meta"]["display_only"])
        self.assertEqual(path.read_text(), "original")

    def test_direct_command_shares_copy_with_file_tools_and_keeps_logs_pageable(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        output = "诊断结果。\\\"\n" * 1200
        (self.root / "value.txt").write_text("original")

        def check(command, cwd, timeout, cancel=None, output_limit=None):
            self.assertEqual(command, "check")
            self.assertNotEqual(Path(cwd), self.root)
            (Path(cwd) / "value.txt").write_text("updated")
            return {"exit_code": 0, "stdout": output, "stderr": "warning"}

        def more(request):
            direct = result(request, "check")
            self.assertEqual(direct["approval"]["status"], "succeeded")
            self.assertEqual(direct["output_tool"], "read_approval")
            self.assertEqual(direct["result"]["stderr"]["text"], "warning")
            first = direct["result"]["stdout"]
            self.assertEqual(first["text"], output[:first["next_offset"]])
            self.assertGreater(first["next_offset"], 0)
            self.assertLess(first["next_offset"], len(output))
            return tool("read_approval", "more", approval_id=direct["approval"]["id"],
                        field="stdout", offset=first["next_offset"])

        self.script.extend([tool("run_command", "check", command="check"), more,
                            tool("read_file", "inspect", path="value.txt", workspace="copy"), reply()])
        with patch("ascendfirst.runtime.run_command", side_effect=check) as run:
            self.assertEqual(self.runtime.route("Check the file.", project_id=project["id"])["status"], "completed")
        run.assert_called_once()
        self.assertEqual(self.purposes, ["main_chat"] * 4)
        self.assertEqual((self.root / "value.txt").read_text(), "original")
        self.assertEqual(result(self.requests[-1], "inspect")["content"], "updated")
        page = result(self.requests[-1], "more")
        self.assertEqual(page["text"], output[page["offset"]:page["next_offset"]])
        self.assertEqual(self.runtime.actions.list()[0]["receipt"]["stdout"], output)
        for previous, current in zip(self.requests, self.requests[1:]):
            self.assertEqual(current["tools"], previous["tools"])
            self.assertEqual(current["messages"][:len(previous["messages"])], previous["messages"])

    def test_default_workspace_in_confirm_mode_appends_a_small_receipt_and_retains_output(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        self.runtime.providers.save({"id": "fixture", "max_tokens": 512})
        output = "进度\\\"\n" * 2000
        self.script.extend([tool("run_command", "cmd", command="make"), tool("list_projects", "other"), reply()])
        with patch("ascendfirst.runtime.run_command") as run:
            turn = self.runtime.submit_chat("Create a file without registering a project.", project_id=None)["turn_id"]
            self.wait_turn(turn)
            run.assert_not_called()
        action, = self.runtime.actions.list("pending")
        previous = self.requests[-1]
        self.assertEqual(result(previous, "cmd")["approval"]["status"], "pending")
        self.assertEqual(result(previous, "other")["projects"], [])

        def make(command, cwd, timeout, cancel=None, output_limit=None):
            self.assertEqual(command, "make")
            (Path(cwd) / "new.txt").write_text("ready")
            return {"exit_code": 0, "stdout": output, "stderr": output}

        self.script.extend([tool("read_approval", "log", approval_id=action["id"], field="stderr"),
                            tool("read_file", "inspect", path="new.txt", workspace="copy"), reply()])
        with patch("ascendfirst.runtime.run_command", side_effect=make) as run:
            self.assertEqual(self.continue_after(action)["continued_turn_id"], turn)
        run.assert_called_once()
        current = self.requests[-3]
        self.assertEqual(previous["tools"], current["tools"])
        self.assertEqual(current["messages"][:len(previous["messages"])], previous["messages"])
        receipt = json.loads(current["messages"][-1]["content"])
        self.assertEqual(receipt["approval"]["id"], action["id"])
        self.assertEqual(receipt["result"]["exit_code"], 0)
        self.assertEqual(receipt["result"]["stdout_chars"], len(output))
        self.assertEqual(receipt["output_tool"], "read_approval")
        self.assertNotIn("stdout", receipt["result"])
        self.assertEqual(result(self.requests[-1], "inspect")["content"], "ready")
        page = result(self.requests[-1], "log")
        self.assertEqual(page["text"], output[:page["next_offset"]])
        self.assertEqual(Path(action["params"]["root"]), self.runtime.default_workspace)
        self.assertTrue((self.runtime.default_workspace / "new.txt").is_file())
        self.assertFalse(self.runtime.store.projects())

    def test_async_pending_alone_can_lead_to_independent_work_and_an_append_only_resume(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "active"})
        self.intake(tool("run_command", "original", command="change", workspace="project",
                         approval_reason="更新原件。"),
                    tool("run_command", "independent", command="check"), reply("副本已检查。"))
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": "checked"}) as run:
            turn = self.runtime.submit_chat("检查副本并更新原件。", project_id=project["id"])["turn_id"]
            self.wait_turn(turn)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], "check")
            copy = Path(run.call_args.args[1])
            self.assertNotEqual(copy, self.root)
            self.assertTrue(copy.exists())
        action, = self.runtime.actions.list("pending")
        previous = self.requests[-1]
        self.assertEqual(result(previous, "original")["approval"]["status"], "pending")
        self.assertEqual(result(previous, "independent")["result"]["stdout"]["text"], "checked")
        self.script.append(("project_intake", reply()))
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": "changed"}) as run:
            self.assertEqual(self.continue_after(action)["continued_turn_id"], turn)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[:2], ("change", str(self.root)))
            with self.assertRaises(ActionConflict):
                self.runtime.confirm_approval(action["id"], continue_turn=True)
        current = self.requests[-1]
        self.assertEqual(current["tools"], previous["tools"])
        self.assertEqual(current["messages"][:len(previous["messages"])], previous["messages"])
        self.assertEqual(json.loads(current["messages"][-1]["content"])["result"]["stdout"]["text"], "changed")
        self.assertEqual(len([m for m in current["messages"] if m["role"] == "user"]), 1)
        self.assertFalse(copy.exists())

    def test_fast_decision_during_model_call_does_not_wait_for_chat_or_drop_another_receipt(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "tools"})
        self.runtime.actions.set_policy("confirm", expected_version=0)
        entered, finish = Event(), Event()

        def busy(_):
            entered.set()
            self.assertTrue(finish.wait(4))
            return reply("独立部分已经完成。")

        self.intake(tool("run_command", "first", command="one", workspace="fresh"),
                    tool("run_command", "second", command="two", workspace="fresh"), busy, reply())
        turn = self.runtime.submit_chat("分别检查两项。", project_id=project["id"])["turn_id"]
        try:
            self.assertTrue(entered.wait(4))
            previous = self.requests[-1]
            actions = self.runtime.actions.list("pending")
            self.assertEqual(len(actions), 2)
            with patch("ascendfirst.runtime.run_command", side_effect=lambda cmd, *_, cancel=None, output_limit=None: {
                "exit_code": 0, "stdout": cmd,
            }):
                for action in actions:
                    res = self.runtime.confirm_approval(action["id"], expected_digest=action["digest"], continue_turn=True)
                    self.assertEqual(res["approval"]["status"], "succeeded")
            self.assertEqual(len(self.requests), 4)
        finally:
            finish.set()
        self.wait_turn(turn)
        current = self.requests[-1]["messages"]
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(current[:len(previous["messages"])], previous["messages"])
        self.assertEqual({json.loads(m["content"])["result"]["stdout"]["text"] for m in current
                          if m.get("tool_call_id", "").startswith("approval-")}, {"one", "two"})

    def test_mid_turn_receipt_follows_the_complete_group_and_invalidates_stale_file_reads(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "notes"})
        path = self.root / "value.txt"
        path.write_text("first")
        entered, finish = Event(), Event()

        def busy(_):
            entered.set()
            self.assertTrue(finish.wait(4))
            return tool("list_projects", "separate")

        self.script.extend([tool("read_file", "before", path=path.name),
                            tool("save_file", "write", path=path.name, content="second",
                                 approval_reason="Overwrite the stored value."), busy,
                            tool("read_file", "after", path=path.name), reply()])
        turn = self.runtime.submit_chat("修改文件，顺便看一下工程。", project_id=project["id"])["turn_id"]
        try:
            self.assertTrue(entered.wait(4))
            previous = self.requests[-1]["messages"]
            action, = self.runtime.actions.list("pending")
            self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])
        finally:
            finish.set()
        self.wait_turn(turn)
        seen = self.requests[3]["messages"]
        self.assertEqual(seen[:len(previous)], previous)
        self.assertEqual(seen[-3]["tool_call_id"], "separate")
        self.assertEqual(json.loads(seen[-1]["content"])["approval"]["status"], "succeeded")
        self.assertEqual(result(self.requests[-1], "before")["content"], "first")
        self.assertEqual(result(self.requests[-1], "after")["content"], "second")

    def test_environment_refresh_uses_current_sources_and_keeps_the_previous_observation(self):
        self.script.extend([tool("probe_environment", "before"), reply(),
                            tool("probe_environment", "now"), reply()])
        with patch("ascendfirst.environments.discover_ssh_targets", return_value=[]) as discovered, \
                patch("ascendfirst.environments.ssh_route") as route, \
                patch("ascendfirst.environments._inspect") as inspect:
            self.runtime.route("有哪些执行环境？")
            old = self.requests[-1]
            self.assertEqual([t["type"] for t in result(old, "before")["targets"]], ["local"])
            self.runtime.store.set_setting("targets", [{"type": "ssh", "name": "Lab", "id": "one",
                                                       "host": "private-saved"}])
            discovered.return_value = [{"id": "two", "host": "private-editor", "source": "remote_ssh_resolved",
                                        "observed_at": "2026-12-14T03:00:00Z"}]
            self.runtime.route("再列一次。")
            current = self.requests[-1]
            self.assertEqual(current["tools"], old["tools"])
            self.assertEqual(current["messages"][:len(old["messages"])], old["messages"])
            self.assertEqual({t["source"] for t in result(current, "now")["targets"]},
                             {"local", "saved", "remote_ssh_resolved"})
            self.assertNotIn("private-", json.dumps(current))
            route.assert_not_called()
            inspect.assert_not_called()

    def test_nested_json_and_exception_paths_preserve_the_useful_suffix(self):
        from ascendfirst.feedback import brief
        from ascendfirst.history import model_log

        home = str(Path.home())
        root = self.root / "测试目录"
        path = str(root / "unseen" / "example.txt")
        for source in (path, path.replace("/", "\\"), path.replace("\\", "/"), home + "/diagnostic.txt"):
            raw = repr(FileNotFoundError(source))
            for _ in range(4):
                raw = json.dumps({"detail": raw}, ensure_ascii=False)
                view = model_log(raw, root)
                self.assertNotIn("测试目录", view)
                self.assertIn("example.txt" if "example.txt" in source else "diagnostic.txt", view)
                self.assertNotIn(Path.home().name + ("/" if "/" in source else "\\"), brief(raw))
        self.assertEqual(model_log(str(root) + "-elsewhere", root).split("测试目录")[-1], "-elsewhere")

    def test_command_location_is_project_relative_across_output_pages_but_local_log_is_exact(self):
        from ascendfirst.history import public_approval

        self.script.append(reply())
        self.runtime.route("命令从哪里运行？")
        approval = self.runtime.request_command(self.root, "echo cwd")
        output = ("X" * 8184 + "\n" + str(self.root) + "\n" + self.root.as_posix() + "/sub/a.py:4\n" +
                  json.dumps(str(self.root), ensure_ascii=False) + "\n" + str(Path.home()) + "\n")
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": output}):
            receipt = self.runtime.confirm_approval(approval["id"], expected_digest=approval["digest"])
        first = self.runtime.router.read_approval(approval["id"], "stdout")
        second = self.runtime.router.read_approval(approval["id"], "stdout", first["next_offset"])
        visible = first["text"] + second["text"]
        self.assertEqual(visible, "X" * 8184 + '\n.\n./sub/a.py:4\n"."\n~\n')
        self.assertEqual(public_approval(receipt)["result"]["stdout_chars"], len(visible))
        self.assertIsNone(second["next_offset"])
        self.assertEqual(self.runtime.actions.get(approval["id"])["receipt"]["stdout"], output)

    def test_long_approved_log_keeps_main_chat_usable_and_can_be_paged(self):
        self.runtime.providers.save({"id": "fixture", "max_tokens": 512})
        output = '实际诊断结果应当完整保留。"\\\n' * 1300
        self.script.append(reply())
        self.runtime.route("Check whether diagnostics are ready.")
        approval = self.runtime.request_command(self.root, "echo fixture")
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": output, "stderr": ""}):
            receipt = self.runtime.confirm_approval(approval["id"], expected_digest=approval["digest"])
        self.assertEqual(receipt["result"]["stdout"], output)
        self.assertEqual(self.runtime.actions.get(approval["id"])["receipt"]["stdout"], output)

        def check_summary(payload):
            visible = next(row for row in payload["messages"] if row.get("tool_call_id", "").startswith("approval-"))
            summary = json.loads(visible["content"])
            self.assertEqual(summary["result"], {"exit_code": 0, "stdout_chars": len(output), "stderr_chars": 0,
                                                  "workspace": "copy", "reused_copy": False})
            self.assertNotIn("实际诊断结果应当完整保留", json.dumps(payload, ensure_ascii=False))
            return tool("read_approval", "read-output", approval_id=approval["id"], field="stdout", offset=384)

        self.script.extend([check_summary, reply(), reply()])
        self.runtime.route("Read a short portion of the approved diagnostics.")
        page = result(self.requests[-1], "read-output")
        self.assertEqual((page["field"], page["offset"]), ("stdout", 384))
        self.assertGreater(page["next_offset"], 384)
        self.assertEqual(page["text"], output[384:page["next_offset"]])
        self.runtime.route("Confirm the main chat is still available.")
        self.assertFalse(self.script)

    def test_return_observations_to_one_original_turn_without_fabricating_user_messages(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        project = self.runtime.store.save_project({"root": str(self.root), "name": "intake"})
        goal = "按目录里的说明修复工程，业务接口不变。"
        self.intake(tool("run_command", "first", command="where my-cli"),
                    tool("run_command", "second", command="echo build"),
                    tool("create_ticket", "open", contract={"writable": ["src/op.py"], "stages": {
                        "verify": ["python", "test.py", "{result_path}"]}}))
        proposal, = self.runtime.route(goal, project_id=project["id"])["approvals"]
        turn_ids = set()
        for output in ({"exit_code": 1, "stderr": "command missing"}, {"exit_code": 0, "stdout": "build complete"}):
            with patch("ascendfirst.runtime.run_command", return_value=output):
                reply = self.continue_after(proposal)
            turn_ids.add(reply["continued_turn_id"])
            proposal, = [a for a in self.runtime.actions.list() if a["status"] == "pending"]
        self.assertEqual(len(turn_ids), 1)
        self.assertEqual(proposal["kind"], "create_ticket")
        self.assertEqual(proposal["params"]["goal"], goal)
        self.assertEqual(proposal["params"]["root"], str(self.root))
        self.assertEqual(len(proposal["params"]["originals"]), 1)
        self.assertEqual(self.purposes, ["main_chat", "project_intake", "project_intake", "project_intake"])
        intake_requests = self.requests[1:]
        for earlier, later in zip(intake_requests, intake_requests[1:]):
            self.assertEqual(later["messages"][:len(earlier["messages"])], earlier["messages"])
        self.assertEqual([m["content"] for m in self.requests[-1]["messages"] if m["role"] == "user"], [goal])
        self.assertEqual(result(self.requests[-1], "first")["result"]["stderr"]["text"], "command missing")
        self.assertEqual(result(self.requests[-1], "second")["result"]["stdout"]["text"], "build complete")
        self.assertEqual(len(self.runtime.store.handoff_messages(project["id"])), 1)

    def test_reuse_experiment_files_only_inside_this_turn_and_project(self):
        other = self.root.with_name("other")
        other.mkdir()
        join = subprocess.list2cmdline if os.name == "nt" else shlex.join
        inspect = join([sys.executable, "-c", "from pathlib import Path; print(Path('trial.txt').exists())"])
        write = "from pathlib import Path\nPath('trial.txt').write_text('ok')\n"
        self.intake(tool("run_command", "prepare", root=str(self.root), approval_reason="Prepare a copy.",
                         command=join([sys.executable, "prepare.py"]), runner_path="prepare.py", runner_content=write),
                    tool("run_command", "other", root=str(other), command=inspect, approval_reason="Check other copy."),
                    tool("run_command", "original", root=str(self.root), command=inspect, approval_reason="Recheck."), reply())
        first, = self.runtime.route("本次临时生成一份数据，让另一条命令读取。")["approvals"]
        start = self.continue_after(first)["result"]
        trial = Path(start["working_directory"]) / "trial.txt"
        self.assertTrue(trial.is_file())
        self.assertFalse((self.root / "trial.txt").exists())
        second, = self.runtime.actions.list("pending")
        self.assertEqual(self.continue_after(second)["result"]["stdout"].strip(), "False")
        third, = self.runtime.actions.list("pending")
        finish = self.continue_after(third)["result"]
        self.assertEqual(finish["stdout"].strip(), "True")
        self.assertTrue(finish["reused_copy"])
        self.assertFalse(trial.exists())
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(list(other.iterdir()), [])

    def test_intake_automatically_runs_commands_for_the_active_project_and_includes_the_output(self):
        self.runtime.set_advanced_settings({"max_chat_calls": 5})
        project = self.runtime.store.save_project({"root": str(self.root), "name": "intake"})
        self.intake(*(tool("run_command", name, command="run-check") for name in ("start", "retry", "again")), reply())
        with patch("ascendfirst.runtime.run_command", side_effect=[
                {"exit_code": 1, "stderr": "first"}, {"exit_code": 1, "stderr": "second"},
                {"exit_code": 0, "stdout": "ready"}]) as run:
            response = self.runtime.route("替我把这个项目跑通，能自行处理的你处理。", project_id=project["id"])
            self.assertEqual(response["status"], "completed")
            self.assertEqual(run.call_count, 3)
            self.assertEqual(len({call.args[1] for call in run.call_args_list}), 1)
            retry, again = (result(self.requests[-1], name) for name in ("retry", "again"))
            self.assertEqual(again["chat_calls_remaining"], 1)
            self.assertEqual(retry["result"]["stderr"]["text"], "second")
            self.assertEqual(again["chat_calls_remaining"], retry["chat_calls_remaining"] - 1)
            self.assertEqual(again["result"]["stdout"]["text"], "ready")
            self.assertEqual(len(self.runtime.actions.list()), 3)
            self.assertFalse(self.runtime.actions.list("pending"))

    def test_uncertain_command_immediate_repeat_reuses_the_receipt(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "check"})
        self.intake(tool("run_command", "first", command="run-check"),
                    tool("run_command", "retry", command="run-check"), reply())
        with patch("ascendfirst.runtime.run_command",
                   return_value={"exit_code": None, "timed_out": True, "stdout": "", "stderr": ""}) as run:
            response = self.runtime.route("检查运行结果。", project_id=project["id"])
        self.assertEqual(response["status"], "completed")
        self.assertEqual(run.call_count, 1)
        first, retry = (result(self.requests[-1], name) for name in ("first", "retry"))
        self.assertEqual(retry["approval"]["id"], first["approval"]["id"])
        self.assertEqual(retry["execution_state"], "unknown")
        self.assertIn("receipt", retry["next_step"])

    def test_read_search_and_list_can_follow_an_experiment_without_another_command(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "data"})
        (self.root / "value").write_text("before")
        inspect = tool("read_file", "original", path="value")
        self.intake(
            tool("run_command", "write", command="generate"),
            tool("list_files", "list", workspace="copy", limit=1, offset=1),
            tool("read_file", "changed", path="value", workspace="copy"),
            tool("search_files", "search", query="after", workspace="copy"),
            tool("read_file", "private", path="../secret", workspace="copy"),
            inspect, reply())
        self.script.extend([tool("read_file", "after-intake", path="value"), reply()])

        def generate(command, cwd, timeout, cancel=None, output_limit=None):
            (Path(cwd) / "value").write_text("after")
            (Path(cwd) / "other").write_text("2")
            return {"exit_code": 0, "stdout": "created"}

        with patch("ascendfirst.runtime.run_command", side_effect=generate) as run:
            self.runtime.route("核对刚生成的数据", project_id=project["id"])
            last = self.requests[-1]
            self.assertEqual(result(last, "list")[0]["path"], "value")
            self.assertEqual(result(last, "changed")["content"], "after")
            self.assertEqual(result(last, "search")[0]["path"], "value")
            self.assertIn("error", result(last, "private"))
            self.assertEqual(result(last, "original")["content"], "before")
            self.runtime.route("还有副本吗？", project_id=project["id"])
            self.assertEqual(result(self.requests[-1], "after-intake")["content"], "before")
            self.assertFalse(Path(run.call_args.args[1]).exists())
            self.assertEqual(self.purposes[-2:], ["main_chat", "main_chat"])
            self.assertFalse(any(row.get("tool_call_id") == "changed" for row in self.requests[-1]["messages"]))
            run.assert_called_once()

    def test_a_clean_comparison_does_not_replace_the_in_progress_experiment(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "active"})
        (self.root / "value").write_text("original")
        self.intake(tool("run_command", "candidate", command="edit"),
                    tool("run_command", "baseline", command="check", workspace="fresh"),
                    tool("run_command", "revisit", command="check"), reply())
        roots = []

        def launch(command, root, timeout, cancel=None, output_limit=None):
            roots.append(Path(root))
            data = Path(root) / "value"
            if command == "edit":
                data.write_text("candidate")
            return {"exit_code": 0, "stdout": data.read_text()}

        with patch("ascendfirst.runtime.run_command", side_effect=launch):
            self.runtime.route("保留改好的版本，用原版核对，再回来看修改。", project_id=project["id"])
        self.assertEqual(result(self.requests[-1], "baseline")["result"]["stdout"]["text"], "original")
        self.assertEqual(result(self.requests[-1], "revisit")["result"]["stdout"]["text"], "candidate")
        self.assertEqual(roots[0], roots[2])
        self.assertNotEqual(roots[0], roots[1])
        self.assertTrue(all(not path.exists() for path in roots))
        self.assertEqual((self.root / "value").read_text(), "original")
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_active_project_does_not_grant_other_project_commands_or_in_place_execution(self):
        other = self.root.with_name("other")
        other.mkdir()
        project = self.runtime.store.save_project({"root": str(self.root), "name": "active"})
        self.runtime.store.save_project({"root": str(other), "name": "other"})
        commands = [tool("run_command", "other", command="b", root=str(other),
                         approval_reason="要另查一个已登记的工程。"),
                    tool("run_command", "original", command="c", workspace="project",
                         approval_reason="这个操作需要更新原工程。")]
        with patch("ascendfirst.runtime.run_command") as run:
            for schedule in (self.script.append, self.intake):
                for pending_root, command in zip((other, self.root), commands):
                    schedule(command)
                    pending, = self.runtime.route("确认操作位置", project_id=project["id"])["approvals"]
                    self.assertEqual(pending["status"], "pending")
                    self.assertEqual(pending["params"]["root"], str(pending_root))
            run.assert_not_called()

    def test_application_can_resolve_a_scope_mismatch_without_contacting_the_user(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "active"})

        def adapt(payload):
            denial = result(payload, "attempt")
            self.assertEqual(denial["code"], "outside_grant")
            self.assertEqual(set(denial["available"]), {"copy", "fresh"})
            self.assertFalse(self.runtime.actions.list("pending"))
            return tool("run_command", "safe", command="check", workspace="fresh")

        self.intake(tool("run_command", "attempt", command="check", workspace="project"), adapt, reply())
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0}) as launch:
            response = self.runtime.route("原工程不动，验证之前的版本。", project_id=project["id"])
        self.assertEqual(response["status"], "completed")
        launch.assert_called_once()
        self.assertNotEqual(Path(launch.call_args.args[1]), self.root)
        action, = self.runtime.actions.list("succeeded")
        self.assertEqual(action["params"]["workspace"], "fresh")
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_changing_policy_takes_effect_in_the_same_turn(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "my project"})

        def change_policy(_):
            self.runtime.actions.set_policy("confirm", expected_version=0)
            return tool("run_command", "after", command="b")

        self.intake(tool("run_command", "first", command="a"), change_policy)
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0}) as run:
            self.runtime.route("检查工作区", project_id=project["id"])
            second, = self.runtime.actions.list("pending")
            self.assertEqual(second["policy_rev"], 1)
            run.assert_called_once()

    def test_old_approval_does_not_restart_or_inject_an_observation_into_a_new_subject(self):
        for reset in (False, True):
            self.intake(tool("run_command", "probe", root=str(self.root), command="echo old", approval_reason="Old copy."))
            self.script.append(reply())
            previous, = self.runtime.route("测一下旧工程")["approvals"]
            if reset:
                self.runtime.reset_chat()
            self.runtime.route("下一件事")
            with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": "stale result"}):
                observed = self.runtime.confirm_approval(previous["id"], continue_turn=True)
            self.assertNotIn("continued_turn_id", observed)
            self.assertEqual(observed["result"]["stdout"], "stale result")
            self.assertNotIn("stale result", json.dumps(self.runtime.store.messages("router")))

    def test_policy_expiry_is_visible_when_reading_a_known_approval(self):
        self.intake(tool("run_command", "propose", root=str(self.root), command="echo fixture",
                         approval_reason="Probe the unregistered project."))
        pending, = self.runtime.route("Propose a diagnostic check.")["approvals"]
        self.runtime.actions.set_policy("confirm", expected_version=0)
        with self.assertRaisesRegex(ActionConflict, "Approval policy changed"):
            self.runtime.confirm_approval(pending["id"], expected_digest=pending["digest"])
        self.script.extend([tool("read_approval", "read-status", approval_id=pending["id"]), reply()])
        self.runtime.route("Did my approval go through?")
        self.assertEqual(result(self.requests[-1], "read-status")["approval"]["status"], "expired")

    def test_approval_reports_how_to_get_status_and_which_output_is_available(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        self.intake(tool("run_command", "propose", root=str(self.root), command="echo fixture"), reply())
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": "fixture"}):
            self.runtime.route("Run one diagnostic.")
        action, = self.runtime.actions.list()
        self.script.extend([tool("read_approval", "bad-status", approval_id=action["id"], field="status"),
                            tool("read_approval", "wrong-output", approval_id=action["id"], field="entries"),
                            tool("read_approval", "summary", approval_id=action["id"]), reply()])
        self.runtime.route("Check the outcome.")
        payload = self.requests[-1]
        self.assertIn("approval_id alone", result(payload, "bad-status")["error"])
        missing = result(payload, "wrong-output")
        self.assertEqual(missing["available_fields"], ["stdout"])
        self.assertEqual(missing["status"], result(payload, "summary")["approval"]["status"])
        self.assertNotIn("fixture", str(missing))

    def test_automatic_approval_output_is_available_in_its_chat_epoch(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        self.intake(tool("run_command", "propose", root=str(self.root), command="echo fixture"), reply())
        output = "Approved diagnostic"
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": output}):
            self.runtime.route("先临时运行一次工程诊断。")
        action, = self.runtime.actions.list()
        self.assertEqual(action["status"], "succeeded")
        self.assertEqual(result(self.requests[-1], "propose")["result"]["stdout"]["text"], output)

        def read_output(payload):
            self.assertNotIn(output, json.dumps(payload))
            self.assertFalse(any(row.get("tool_call_id") == "propose" for row in payload["messages"]))
            return tool("read_approval", "automatic-output", approval_id=action["id"], field="stdout")

        self.script.extend([read_output, reply()])
        self.runtime.route("Read the output of the approved diagnostic.")
        self.assertEqual(result(self.requests[-1], "automatic-output")["text"], output)
        self.runtime.reset_chat()
        with self.assertRaisesRegex(ValueError, "no recorded result"):
            self.runtime.router.read_approval(action["id"], "stdout")

    def test_original_pages_keep_middle_message_and_bind_full_selected_text(self):
        self.runtime.providers.save({"id": "fixture", "max_tokens": 512})
        constraints = ["First constraint.", "输入尺寸和基准必须保持。" * 600, "Keep all input metrics.", "不要放宽验证范围。" * 600,
                       "Target is local testing only.", "Record the evaluated variants."]
        for body in constraints:
            self.script.append(reply())
            self.runtime.route(body)
        pages = []

        def next_page(current, previous):
            def request_page(payload):
                page = result(payload, current)
                pages.append(page)
                return tool("list_user_messages", previous, before=page["before"])
            return request_page

        self.script.extend([tool("list_user_messages", "recent"), next_page("recent", "earlier"),
                            next_page("earlier", "oldest"), reply()])
        current = "Collect the agreed requirements and find their original IDs."
        self.runtime.route(current)
        pages.append(result(self.requests[-1], "oldest"))
        self.assertIsNone(pages[-1]["before"])
        originals = self.runtime.store.handoff_messages(None)
        messages = [row for page in reversed(pages) for row in page["messages"]]
        self.assertEqual([row["id"] for row in messages], [row["id"] for row in originals])
        for row, body in zip(messages, [*constraints, current]):
            self.assertTrue(body.startswith(row["preview"]))
            if not row["truncated"]:
                self.assertEqual(row["preview"], body)
        self.assertEqual(messages[2]["preview"], constraints[2])
        self.assertTrue(messages[1]["truncated"])
        self.assertEqual(self.runtime.router._user_originals(None, None, [messages[1]["id"]]),
                         [{"id": messages[1]["id"], "content": constraints[1]}])

    def test_queue_freezes_each_selection_without_moving_the_next_input_into_the_current_turn(self):
        second_root = self.root.parent / "second"
        second_root.mkdir()
        first = self.runtime.store.save_project({"root": str(self.root), "name": "Source"})
        second = self.runtime.store.save_project({"root": str(second_root), "name": "Target"})
        started, release = Event(), Event()

        def hold(_):
            started.set()
            self.assertTrue(release.wait(5))
            return reply()

        self.script.extend([hold, reply(), reply(), reply(), reply()])
        try:
            self.runtime.submit_chat("原版的结果呢？", project_id=first["id"])
            self.assertTrue(started.wait(3))
            self.runtime.submit_chat("读一下这里的结果。", project_id=second["id"])
            followup = self.runtime.submit_chat("它采用什么单位？", client_turn_id="while-offline")
            self.runtime.store.save_project({"root": str(second_root), "name": "Renamed"})
            self.runtime.submit_chat("我已经取消选择。", project_id=None)
            retry = self.runtime.submit_chat("它采用什么单位？", client_turn_id="while-offline")
            self.assertEqual(retry["turn_id"], followup["turn_id"])
        finally:
            release.set()
        self.runtime.route("接着讨论。")
        self.assertEqual(len(self.requests), 5)
        inputs = [request["messages"][-1]["content"] for request in self.requests]
        self.assertNotIn(second["id"], str(self.requests[0]))
        self.assertIn(first["id"], inputs[0])
        for text in inputs[1:3]:
            self.assertIn(second["id"], text)
            self.assertIn("Target", text)
            self.assertNotIn("Renamed", text)
        self.assertIn('"active_project_id":null', inputs[3])
        self.assertEqual(inputs[4], "接着讨论。")
        for before, after in zip(self.requests, self.requests[1:]):
            self.assertEqual(before["messages"], after["messages"][:len(before["messages"])])
            self.assertEqual(before["tools"], after["tools"])

    def test_reset_discards_old_model_tool_reply_and_skips_queued_old_turn(self):
        self.runtime.actions.set_policy("project_turbo", expected_version=0)
        started, release = Event(), Event()
        try:
            def old_reply(_):
                started.set()
                self.assertTrue(release.wait(3))
                return tool("create_memory", "late-action", topic="Old project", body="Old tool result.")

            self.script.extend([old_reply, reply("Reply for the new epoch.")])
            active = self.runtime.submit_chat("Old, active chat request.")
            self.assertTrue(started.wait(3))
            registered = self.runtime.store.save_project({"root": str(self.root)})
            queued = self.runtime.submit_chat("Old, queued project request.", project_id=registered["id"])
            self.assertEqual(self.runtime.reset_chat()["epoch"], 1)
            release.set()
            self.assertEqual(self.runtime.route("New chat request.")["content"], "Reply for the new epoch.")
        finally:
            release.set()

        self.assertFalse(self.runtime.actions.list())
        self.assertIsNone(self.runtime.store.get_setting("chat.project_id"))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual([m["content"] for m in self.requests[-1]["messages"] if m["role"] == "user"],
                         ["New chat request."])
        for old in (active, queued):
            turn = self.runtime.store.one("SELECT status, epoch FROM turns WHERE id=?", (old["turn_id"],))
            self.assertEqual((turn["status"], turn["epoch"]), ("interrupted", 0))


if __name__ == "__main__":
    unittest.main()
