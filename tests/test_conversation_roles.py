"""Real chat and filesystem behavior for small requests outside operator research."""

import json
import os
import shlex
import subprocess
import sys
from collections import deque

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def call(name, **arguments):
    return {"role": "assistant", "content": "", "tool_calls": [{
        "id": name, "name": name, "arguments": arguments,
    }]}


class ConversationRolesTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        self.scripts = {"main_chat": deque(), "coder": deque()}
        self.requests = []
        self.runtime.providers.complete = self.complete

    def complete(self, messages, tools=(), *, purpose, **kwargs):
        self.requests.append((purpose, messages))
        step = self.scripts[purpose].popleft()
        return step(messages) if callable(step) else step

    def ask(self, text, key):
        turn = self.request("POST", "/api/chat/messages", {
            "message": text, "client_turn_id": key, "project_id": self.project["id"],
        }, status=202)
        page = self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
            lambda item: item["turn"] and item["turn"]["id"] == turn["turn_id"]
            and item["turn"]["status"] not in {"queued", "pending", "running"})
        self.assertEqual(page["turn"]["status"], "completed", page["messages"][-3:])
        return page

    def check_no_ticket(self):
        self.assertEqual(self.request("GET", "/api/tickets")["tickets"], [])

    @staticmethod
    def answer(text):
        return {"role": "assistant", "content": text}

    @staticmethod
    def tool_reply(messages):
        return json.loads(messages[-1]["content"])

    def test_write_only_request_saves_script_directly_without_starting_it(self):
        source = "from pathlib import Path\nPath('called.txt').write_text('started', encoding='utf-8')\n"
        self.scripts["main_chat"].extend([
            call("save_file", path="example.py", content=source), self.answer("脚本已保存。"),
        ])

        page = self.ask("只把生成标记文件的 Python 脚本写到 example.py，先别运行。", "write-only")

        self.assertEqual((self.project_dir / "example.py").read_bytes(), source.encode())
        self.assertFalse((self.project_dir / "called.txt").exists())
        self.assertEqual([purpose for purpose, _ in self.requests], ["main_chat", "main_chat"])
        actions = self.request("GET", "/api/approvals?status=succeeded")["approvals"]
        self.assertEqual([(row["kind"], row["status"]) for row in actions], [("write_file", "succeeded")])
        self.assertFalse(any(row.get("ticket_id") for row in page["messages"]))
        self.check_no_ticket()

    def test_verify_in_copy_then_publish_only_selected_script_without_carrying_private_evidence(self):
        raw_marker = "LOCAL_INPUT_59f0c5"
        log_marker = "LOCAL_RUN_LOG_c28ad0"
        original = b"def total(values):\n    return values[0]\n"
        fixed = "def total(values):\n    return sum(values)\n"
        (self.project_dir / "report.py").write_bytes(original)
        (self.project_dir / "private_note.txt").write_text(raw_marker, encoding="utf-8")
        (self.project_dir / "smoke.py").write_text(
            "from pathlib import Path\nfrom report import total\n"
            "assert total([2, 4, 9]) == 15\n"
            f"Path('local.log').write_text({log_marker!r}, encoding='utf-8')\n"
            f"print({log_marker!r})\n",
            encoding="utf-8",
        )
        command = (subprocess.list2cmdline if os.name == "nt" else shlex.join)([sys.executable, "-B", "smoke.py"])

        def edit_after_read(messages):
            self.assertIn(raw_marker, self.tool_reply(messages)["content"])
            return call("edit_file", path="report.py", anchor="return values[0]", replacement="return sum(values)")

        def verified_in_worker(messages):
            result = self.tool_reply(messages)["result"]
            self.assertEqual(result["exit_code"], 0)
            self.assertIn(log_marker, result["stdout"]["text"])
            self.assertTrue(result["reused_copy"])
            self.assertEqual((self.project_dir / "report.py").read_bytes(), original)
            self.assertFalse((self.project_dir / "local.log").exists())
            return self.answer("副本里的三项求和样例通过，修复文件是 report.py。")

        def select_output(messages):
            result = self.tool_reply(messages)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["workspace"], "copy")
            self.assertNotIn(raw_marker, json.dumps(messages))
            self.assertNotIn(log_marker, json.dumps(messages))
            return call("save_file", path="report_fixed.py", from_copy="report.py")

        def check_old_copy(messages):
            self.assertNotIn(raw_marker, json.dumps(messages))
            self.assertNotIn(log_marker, json.dumps(messages))
            return call("read_file", workspace="copy", path="local.log")

        def check_published_script(messages):
            self.assertIn("error", self.tool_reply(messages))
            return call("read_file", path="report_fixed.py")

        def read_published(messages):
            self.assertIn("return sum(values)", self.tool_reply(messages)["content"])
            self.assertNotIn(raw_marker, json.dumps(messages))
            self.assertNotIn(log_marker, json.dumps(messages))
            return self.answer("可以查看已交付的脚本。")

        self.scripts["main_chat"].extend([
            call("delegate", outcome="temporary_reply", brief="修复副本中的求和实现并运行本地 smoke.py，返回可交付文件。"),
            select_output, self.answer("修复版本已保存。"),
            check_old_copy, check_published_script, read_published,
        ])
        self.scripts["coder"].extend([
            call("read_file", path="private_note.txt"), edit_after_read,
            call("run_command", command=command), verified_in_worker,
        ])

        self.ask("接手一个求和脚本，先用已有样例验证，只交付修正版，不动原文件。", "repair")
        self.assertEqual((self.project_dir / "report_fixed.py").read_bytes(), fixed.encode())
        self.assertEqual((self.project_dir / "report.py").read_bytes(), original)
        self.assertEqual((self.project_dir / "private_note.txt").read_text(encoding="utf-8"), raw_marker)
        self.assertFalse((self.project_dir / "local.log").exists())
        self.assertFalse((self.project_dir / "ascendfirst.json").exists())

        page = self.ask("下一次只检查交付了哪个文件，别重新运行。", "verify-delivery")
        self.assertNotIn(raw_marker, json.dumps(page))
        self.assertNotIn(log_marker, json.dumps(page))
        self.assertFalse(self.scripts["coder"])
        self.assertFalse(self.scripts["main_chat"])
        self.check_no_ticket()

    def test_delayed_overwrite_approval_does_not_replace_a_newer_local_edit(self):
        draft = self.project_dir / "example.py"
        draft.write_text("answer = 1\n", encoding="utf-8")
        self.scripts["main_chat"].extend([
            call("save_file", path="example.py", content="answer = 2\n", approval_reason="修改已有脚本的默认值"),
            self.answer("改动待确认。"),
            self.answer("可以先保留这次提议。"),
            self.answer("继续回答新的问题。"),
        ])

        self.ask("把已有脚本的默认值改成 2。", "overwrite")
        approval, = self.request("GET", "/api/approvals?status=pending")["approvals"]
        self.assertEqual(json.loads(self.requests[-1][1][-1]["content"])["approval"]["id"], approval["id"])
        self.assertEqual(approval["kind"], "write_file")
        self.assertEqual(draft.read_text(encoding="utf-8"), "answer = 1\n")

        self.ask("刚才先不动，我问个别的问题。", "intervening")
        session = self.request("GET", "/api/session")
        _, events = self.open_events(f'?event_epoch={session["event_epoch"]}&after={session["event_cursor"]}')
        draft.write_text("answer = 9\n", encoding="utf-8")
        path = f'/api/approvals/{approval["id"]}'
        wrong_digest = "0" * 64 if approval["digest"] != "0" * 64 else "1" * 64
        self.request("POST", path + "/approve", {"expected_digest": wrong_digest}, status=409)
        self.assertEqual(self.request("GET", path)["status"], "pending")
        for _ in range(2):
            self.request("POST", path + "/approve", {"expected_digest": approval["digest"]}, status=409)
        self.assertEqual(draft.read_text(encoding="utf-8"), "answer = 9\n")
        self.assertEqual(self.request("GET", path)["status"], "expired")
        self.assertEqual(self.request("GET", "/api/approvals?status=pending")["approvals"], [])
        later = self.ask("继续讨论刚才的问题，先不改任何文件。", "after-expiration")
        observed = []
        for _ in range(20):
            event = self.event(events)
            observed.append(event)
            if (event["type"] == "chat.updated" and event["payload"].get("turn_id") == later["turn"]["id"]
                    and event["payload"].get("status") == "completed"):
                break
        updates = [item["payload"] for item in observed
                   if item["type"] == "approval.updated" and item["payload"].get("id") == approval["id"]]
        self.assertEqual(updates, [{"id": approval["id"], "status": "expired"}])
        self.assertFalse(self.scripts["main_chat"])
        self.check_no_ticket()
