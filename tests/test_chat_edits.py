"""Exercise direct file changes through a real workbench, independently of a ticket."""

import json
import sys

from ascendfirst.server import TOKEN_HEADER

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class ChatEdits(WorkspaceCase):
    def chat(self, *calls, project=None):
        packets = iter([{"content": "", "tool_calls": [{"name": name, "id": f"call-{i}", "arguments": args}]}
                        for i, (name, args) in enumerate(calls)] + [{"content": "Done."}])

        def complete(*args, purpose, **kwargs):
            if purpose == "main_chat":
                return next(packets)
            if purpose == "ticket_planner":
                return {"content": '{"steps":["Use the recorded source."]}'}
            return {"content": "No further work needed."}

        self.runtime.providers.complete = complete
        return self.runtime.route("Save and report on the files.", project_id=project)

    def save(self, path, *versions, project=None):
        calls = [("save_file", {"path": path, "content": version, "approval_reason": "Apply this edit."})
                 for version in versions]
        return self.chat(*calls, project=project)["approvals"]

    def change(self, approval, *, download=False, status=200):
        field = "saved-file" if download else "file-change"
        return self.request("GET", f"/api/approvals/{approval['id']}/{field}", status=status,
                            headers={TOKEN_HEADER: self.token})

    def edits(self):
        return self.request("GET", "/api/chat/messages?activity=1")["file_edits"]

    def ticket_edits(self, ticket):
        return self.request("GET", f"/api/tickets/{ticket['id']}/chat-changes",
                            headers={TOKEN_HEADER: self.token})["file_edits"]

    def test_default_new_and_repeated_write_keep_only_net_change_in_summary(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        first, last = self.save("demo.py", "a = 0\n", "a = 1\nb = 2\n")
        self.assertFalse(self.runtime.store.tickets())
        self.assertNotIn("file_edits", self.runtime.chat_messages())
        item, = self.edits()
        self.assertEqual((item["id"], item["path"], item["kind"], item["added"], item["removed"]),
                         (last["id"], "demo.py", "created", 2, 0))
        self.assertEqual(item["action_ids"], [first["id"], last["id"]])
        self.assertNotIn("a = ", json.dumps(item))
        (self.runtime.default_workspace / "demo.py").write_text("third version")
        self.assertEqual(self.change(first, download=True)["content"], "a = 0\n")
        self.assertEqual(self.change(last, download=True)["content"], "a = 1\nb = 2\n")
        self.assertIn("+b = 2", self.change(last)["diff"])
        self.request("GET", f"/api/approvals/{last['id']}/saved-file", status=403)
        self.runtime.reset_chat()
        self.assertEqual(self.edits(), [])
        self.change(last, status=404)
        self.change(last, download=True, status=404)
        self.runtime.delete_chat_history()
        self.assertFalse(self.runtime.store.query("SELECT * FROM chat_file_edits"))

    def test_pending_is_only_a_proposal_and_commit_preserves_diff(self):
        project = self.runtime.store.save_project({"root": str(self.project_dir)})
        source = self.project_dir / "demo.py"
        source.write_bytes(b"line\r\nold\r\n")
        pending, = self.save("demo.py", "line\nnew\n", project=project["id"])
        self.assertEqual(pending["status"], "pending")
        self.assertFalse(self.edits())
        self.change(pending, download=True, status=404)
        preview = self.change(pending)
        self.assertTrue(preview["pending"])
        self.assertIn("-old\n+new", preview["diff"])
        source.write_bytes(b"unexpected change")
        self.change(pending, status=409)
        source.write_bytes(b"line\r\nold\r\n")
        self.runtime.confirm_approval(pending["id"], expected_digest=pending["digest"])
        entry, = self.edits()
        self.assertEqual((entry["added"], entry["removed"]), (1, 1))
        self.assertFalse(self.change(pending)["pending"])
        self.assertEqual(self.change(pending)["diff"], preview["diff"])
        self.assertFalse(self.runtime.store.tickets())
        later, = self.save("demo.py", "next\n", project=project["id"])
        self.assertTrue(self.change(later)["pending"])
        self.runtime.reset_chat()
        self.change(later, status=404)

    def test_rejected_and_private_writes_do_not_expose_content(self):
        self.save("demo.py", "old")
        pending, = self.save("demo.py", "new")
        self.runtime.confirm_approval(pending["id"], approve=False)
        self.change(pending, status=404)
        private, = self.save("credentials.json", "sensitive")
        self.change(private, download=True, status=404)
        script, = self.save("example.py", "password = 'sensitive'")
        self.change(script, status=404)
        self.change(script, download=True, status=404)
        self.assertNotIn("sensitive", json.dumps(self.edits()))
        self.assertNotIn("credentials", json.dumps(self.edits()))
        self.assertNotIn("sensitive", str(self.runtime.store.query("SELECT * FROM chat_file_edits")))

    def test_no_change_is_not_counted_as_a_modified_file(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        self.save("demo.py", "unchanged\n")
        unchanged, = self.save("demo.py", "unchanged\n")
        self.assertFalse(unchanged["receipt"]["changed"])
        self.assertEqual(len(self.edits()), 1)
        self.change(unchanged, status=404)

    def test_ticket_only_receives_the_same_turn_before_baseline(self):
        judge = self.project_dir / "judge.py"
        judge.write_text("print('verify')\n", encoding="utf-8")
        project = self.runtime.save_contract(self.project_dir, {"writable": ["自定义 数据/结果 表.csv", "other.txt"],
            "stages": {"verify": [sys.executable, "judge.py"]}})["project"]
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        self.save("other.txt", "An edit from another turn", project=project["id"])
        path = "自定义 数据/结果 表.csv"
        (self.project_dir / "自定义 数据").mkdir()
        initial = ("save_file", {"path": path, "content": "列,值\n温度,24\n"})
        before = ("save_file", {"path": path, "content": "列,值\n温度,25\n"})
        delegate = ("delegate", {"outcome": "verified_delivery"})
        after = ("save_file", {"path": path, "content": "列,值\n温度,38\n"})
        result = self.chat(initial, before, delegate, after, project=project["id"])
        ticket, = self.runtime.store.tickets()
        self.assertEqual(ticket["id"], result["ticket_id"])
        start, first, last = [a for a in result["approvals"] if a["kind"] == "write_file"]
        item, = self.ticket_edits(ticket)
        self.assertEqual((item["id"], item["path"], item["added"]), (first["id"], "结果 表.csv", 2))
        self.assertEqual(item["action_ids"], [start["id"], first["id"]])
        self.assertEqual(self.change(item, download=True)["content"], before[1]["content"])
        self.assertEqual(self.change(last, download=True)["content"], after[1]["content"])
        self.assertIn(last["id"], {edit["id"] for edit in self.edits()})
        self.assertNotIn(first["id"], {edit["id"] for edit in self.edits()})

        unrelated = self.runtime.create_ticket(project["id"], "Independent verification")
        self.assertEqual(self.ticket_edits(unrelated), [])
        self.runtime.reset_chat()
        self.assertEqual(self.ticket_edits(ticket), [])
        self.change(item, download=True, status=404)

    def test_repeated_edits_can_restore_original_content(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        source = self.runtime.default_workspace / "原始 文本.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes("起点\n".encode("utf-8"))
        first, last = self.save(source.name, "修改\n", "起点\n")
        item, = self.edits()
        self.assertEqual((item["id"], item["kind"], item["added"], item["removed"]), (last["id"], "unchanged", 0, 0))
        self.assertEqual(self.change(last)["diff"], "")
        self.assertIn("+修改", self.change(first)["diff"])

    def test_private_csv_and_other_project_content_are_outside_receipts(self):
        base = self.runtime.default_workspace
        base.mkdir(parents=True, exist_ok=True)
        path = "measurements.csv"
        private = "name,token\nAlice,value-never-cached\n"
        (base / path).write_text(private, encoding="utf-8")
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        first, last = self.save(path, "name,value\nAlice,3\n", "name,value\nAlice,4\n")
        self.change(first, status=404)
        self.assertEqual(self.change(last, download=True)["content"], "name,value\nAlice,4\n")
        self.assertNotIn("value-never-cached", str(self.runtime.store.query("SELECT * FROM chat_file_edits")))
        password, = self.save("Account Passwords.csv", "login,value\nAlice,hidden\n")
        self.change(password, download=True, status=404)

        registered = self.runtime.store.save_project({"root": str(self.project_dir)})
        write = ("save_file", {"path": "foreign.txt", "project_id": registered["id"], "content": "Exclusive"})
        foreign, = self.chat(write)["approvals"]
        self.assertEqual(foreign["status"], "succeeded")
        self.assertEqual((self.project_dir / "foreign.txt").read_text(encoding="utf-8"), "Exclusive")
        self.change(foreign, status=404)
        self.change(foreign, download=True, status=404)
