import json
import tempfile
import unittest

from ascendfirst.chat_activity import live_target, valid_target
from ascendfirst.chat_trace import details, summaries
from ascendfirst.store import Store


class ChatTraceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.addCleanup(self.store.close)

    def turn(self, scope="router", *, origin=None):
        turn = self.store.add_message(scope, "user", "Question")
        if origin:
            self.store.write("UPDATE turns SET context=json_set(context,'$.origin',?) WHERE id=?",
                             (origin, turn["turn_id"]))
        return turn["turn_id"]

    def assistant(self, turn, *, text="", thought="", calls=False, group=1, meta=None, family="anthropic"):
        return self.store.add_message("router", "assistant", {
            "content": text, "reasoning_content": thought, "wire": {"provider_family": family, "secret": "raw-wire"},
            "tool_calls": [{"id": "private-call-id", "arguments": {"token": "raw-parameter"}}] if calls else [],
        }, meta=meta, group_no=group, turn_id=turn)["id"]

    def tool(self, turn, name="read_file", *, status="succeeded", step=None, result=None, group=0, scope="router", **meta):
        if step is not None:
            meta["chat_step"] = {"name": name, "status": status, **step}
        return self.store.add_message(scope, "tool", {
            "tool_status": status, "content": json.dumps({"secret": "raw-tool-output"} if result is None else result),
        }, meta={"tool_name": name, **meta}, group_no=group, turn_id=turn)["id"]

    def test_groups_split_on_visible_commentary_and_include_its_thought(self):
        turn = self.turn()
        first = self.tool(turn, step={"target": "README.md"})
        comment = self.assistant(turn, text="I will verify the build", thought="Select a check", calls=True)
        second, third = [self.tool(turn, step={"target": "check.py"}) for _ in range(2)]
        failed = self.tool(turn, status="failed", step={"target": "failed.py"})
        comment_only = self.assistant(turn, text="Now answer", calls=True, group=2)
        final = self.assistant(turn, text="Done", thought="Final rationale", group=3)
        self.assertEqual(summaries(self.store, 0, [turn]), [{"turn_id": turn, "groups": [
            {"after": 0, "through": comment, "last_id": comment, "thoughts": 1,
             "steps": [{"name": "read_file", "succeeded": 1, "failed": 0, "target": "README.md"}]},
            {"after": comment, "through": comment_only, "last_id": failed, "thoughts": 0,
             "steps": [{"name": "read_file", "succeeded": 2, "failed": 1, "target": "check.py"}]},
            {"after": comment_only, "last_id": final, "thoughts": 1, "steps": []},
        ]}])
        first_group = details(self.store, 0, turn, 0, comment)
        self.assertEqual(first_group, {"turn_id": turn, "more": False, "items": [
            {"id": first, "kind": "tool", "name": "read_file", "status": "succeeded", "target": "README.md"},
            {"id": comment, "kind": "thought", "text": "Select a check", "truncated": False},
        ]})
        self.assertEqual(details(self.store, 0, turn, 0, None), first_group)
        self.assertEqual([item["id"] for item in details(self.store, 0, turn, comment, comment_only)["items"]],
                         [second, third, failed])
        self.assertIsNone(details(self.store, 0, turn, first, None))
        self.assertIsNone(details(self.store, 0, turn, 0, comment_only))
        self.assertEqual([item["id"] for item in details(self.store, 0, turn, comment, None, since=second)["items"]],
                         [third, failed])
        self.assertEqual(details(self.store, 0, turn, 0, None, since=comment)["items"], [])

    def test_command_labels_distinguish_operations_without_exposing_arguments(self):
        for command, expected in [
            ('"C:\\private\\python.exe" --version', 'Python --version'),
            ('python -c "import os; print(os.environ)"', 'Python -c · import os'),
            (['python', '-I', '-c', 'import time; time.sleep(45)'], 'Python -c · import time'),
            (['python', '-c', 'import private_extension'], 'Python -c'),
            (['python', '-m', 'pytest', 'private-folder/'], 'Python -m pytest'),
            ('git diff -- private-file', 'Git diff'),
            ('node scripts/check.mjs', 'check.mjs'),
        ]:
            with self.subTest(command=command):
                self.assertEqual(live_target('run_command', {'command': command}), expected)
                self.assertTrue(valid_target('run_command', expected))
                self.assertFalse(valid_target('run_command', expected + ' --secret'))
        turn = self.turn()
        self.tool(turn, 'run_command', status='failed', result={'execution_state': 'not_run'})
        self.tool(turn, 'run_command', result={'approval': {'status': 'unknown'}, 'result': {'cancelled': True}})
        item, = details(self.store, 0, turn, 0, None)['items']
        self.assertEqual(item['status'], 'not_started')

    def test_pagination_preserves_every_step_after_store_reopen(self):
        turn = self.turn()
        tool_ids = [self.tool(turn, "list_projects") for _ in range(72)]
        state_dir = self.store.state_dir
        self.store.close()
        self.store = Store(state_dir)
        self.addCleanup(self.store.close)
        self.assertEqual(summaries(self.store, 0, [turn]), [{"turn_id": turn, "groups": [
            {"after": 0, "last_id": tool_ids[-1], "thoughts": 0,
             "steps": [{"name": "list_projects", "succeeded": 72, "failed": 0}]},
        ]}])
        recent = details(self.store, 0, turn, 0, None)
        self.assertTrue(recent["more"])
        self.assertEqual([item["id"] for item in recent["items"]], tool_ids[-48:])
        older = details(self.store, 0, turn, 0, None, before=recent["items"][0]["id"])
        self.assertFalse(older["more"])
        self.assertEqual([item["id"] for item in older["items"]], tool_ids[:-48])

    def test_visibility_allowlists_and_target_projection(self):
        turn = self.turn()
        side = self.turn("side:other")
        external = self.turn(origin="side:other")
        self.tool(side, scope="side:other")
        self.tool(external, step={"target": "outside.py"})
        self.tool(turn, "invoke_private_skill")
        self.tool(turn, "list_projects", result={"code": "invalid_tool_call"})
        self.tool(turn, "list_projects", status="pending", pending_action="arbitrary")
        self.tool(turn, "list_projects", display_only=True)
        self.tool(turn, "list_projects", intake=True)
        self.tool(turn, "list_projects", private_exchange=True)
        before_comment = self.tool(turn, "list_projects")
        comment = self.assistant(turn, calls=True, text="Scrubbed public commentary", thought="untold thought", group=3,
                                 meta={"private_exchange": True})
        self.tool(turn, "list_projects", group=3)
        self.assistant(turn, thought="wrong family", family="private-family")
        self.assistant(turn, thought="notice reason", meta={"kind": "notice"})

        self.tool(turn, step={"target": "README.md"})
        self.tool(turn, step={"target": "credentials.json"})
        self.tool(turn, "read_web_page", step={"target": "https://user:pass@example.test/secret"})
        self.tool(turn, "read_web_page", step={"target": "example.test"})
        self.tool(turn, "run_command", status="failed", step={"target": "Python", "elapsed_ms": 42})
        edit_id = "d" * 32
        saved = self.tool(turn, "save_file", step={"target": "safe.py", "elapsed_ms": True},
                          result={"approval": {"id": edit_id, "status": "succeeded"}})
        self.tool(turn, "save_file", step={"target": "safe.py", "elapsed_ms": -2},
                  result={"approval": {"id": "invalid-id", "status": "succeeded"}})

        projected, = summaries(self.store, 0, [turn, side, external])
        first_group, group = projected["groups"]
        self.assertEqual((first_group["after"], first_group["through"], first_group["last_id"]), (0, comment, before_comment))
        self.assertEqual(group["after"], comment)
        self.assertEqual(group["steps"], [
            {"name": "read_file", "succeeded": 2, "failed": 0},
            {"name": "read_web_page", "succeeded": 2, "failed": 0},
            {"name": "run_command", "succeeded": 0, "failed": 1},
            {"name": "save_file", "succeeded": 2, "failed": 0, "target": "safe.py"},
        ])
        self.assertEqual([item["id"] for item in details(self.store, 0, turn, 0, comment)["items"]], [before_comment])
        items = details(self.store, 0, turn, comment, None)["items"]
        self.assertEqual(len(items), 7)
        self.assertEqual(items[-3]["target"], "Python")
        self.assertEqual(items[-3]["elapsed_ms"], 42)
        self.assertEqual(items[-2], {"id": saved, "kind": "tool", "name": "save_file", "status": "succeeded",
                                     "target": "safe.py", "edit_id": edit_id})
        self.assertNotIn("edit_id", items[-1])
        self.assertNotIn("elapsed_ms", items[-1])
        for secret in ("raw-tool-output", "raw-wire", "raw-parameter", "private-call-id", "untold",
                       "outside.py", "credentials.json", "user:pass"):
            self.assertNotIn(secret, json.dumps([projected, items]))
        self.assertIsNone(details(self.store, 0, side, 0, None))
        self.assertIsNone(details(self.store, 0, external, 0, None))
        self.store.set_setting("history.epoch:router", 1)
        self.assertEqual(summaries(self.store, 0, [turn]), [])
        self.assertIsNone(details(self.store, 0, turn, 0, None))

    def test_polling_refreshes_hidden_cursor_changes_and_stops(self):
        stale = self.turn()
        stopped = self.turn()
        steered = self.turn()
        self.store.write("UPDATE turns SET status='interrupted',context=json_set(context,'$.user_stopped',1) "
                         "WHERE id IN (?,?)", (stopped, steered))
        forwarded = self.turn(origin="forwarded")
        self.store.write("UPDATE turns SET context=json_set(context,'$.steer_from',?) WHERE id=?",
                         (steered, forwarded))
        thought = self.assistant(forwarded, thought="Visible thought from disk")
        later = self.tool(forwarded, "list_files")
        changed = summaries(self.store, 0, [stale, stopped, steered], after=thought - 1, through=thought)
        self.assertEqual(changed, [
            {"turn_id": stale, "groups": []}, {"turn_id": stopped, "stopped": True, "groups": []},
            {"turn_id": steered, "groups": []}, {"turn_id": forwarded, "groups": [
                {"after": 0, "last_id": thought, "steps": [], "thoughts": 1},
            ]},
        ])
        self.assertEqual(summaries(self.store, 0, [], after=thought)[0]["groups"][0]["last_id"], later)

    def test_thoughts_are_bounded_without_skipping_older_items(self):
        turn = self.turn()
        ids = [self.assistant(turn, thought="雪" * 8_000, group=group) for group in range(1, 11)]
        page = details(self.store, 0, turn, 0, None)
        self.assertTrue(page["more"])
        self.assertEqual([item["id"] for item in page["items"]], ids[-8:])
        self.assertTrue(all(item["truncated"] and item["text"] == "雪" * 5_461 for item in page["items"]))
        older = details(self.store, 0, turn, 0, None, before=page["items"][0]["id"])
        self.assertEqual([item["id"] for item in older["items"]], ids[:2])
        self.assertFalse(older["more"])
