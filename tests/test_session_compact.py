import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from ascendfirst.agent import AgentLoop
from ascendfirst.context import COMPACT_SESSIONS, ContextLimits, Size
from ascendfirst.session_compact import SessionCompact


def measure(messages, tools=()):
    size = len(json.dumps([messages, tools], ensure_ascii=False).encode())
    return Size(size, size)


def messages(scope, *, large_inputs=False):
    data = [{"role": "system", "content": "Live instructions"}]
    for i in range(14):
        group = str(i)
        data.extend([
            {"role": "user", "content": f"Original input {i} " + ("x" * 1350 if large_inputs else ""),
             "required": i == 0},
            {"role": "assistant", "content": f"Observation {i}", "wire": {"private": "RAW BLOCK"},
             "tool_calls": [{"name": "check", "id": group, "arguments": {}}]},
            {"role": "tool", "tool_call_id": group, "content": f"Receipt {i} " + "z" * 350},
        ])
    data.append({"role": "user", "content": "Current question"})
    for i, item in enumerate(data):
        item["locator"] = f"{scope}/{i}"
    return data


class SessionCompactTests(unittest.TestCase):
    def test_roles_keep_originals_and_only_summarize_closed_model_work(self):
        self.assertNotIn("main_chat", COMPACT_SESSIONS)
        for name in sorted(COMPACT_SESSIONS):
            with self.subTest(name=name):
                data = messages(name)
                data[5]["memory_refs"] = [["revoked", 1]]
                data[6]["content"] = "NEVER SUMMARIZE"
                data[9]["content"] = "DERIVED"
                data[9]["derived"] = True
                data[12]["content"] = "private path"
                before = copy.deepcopy(data)
                compact = SessionCompact(name, name)
                summarize = Mock(return_value={"content": "<analysis>hidden</analysis><summary>done safe</summary>"})
                options = dict(tools=(), limits=ContextLimits(8800, output_tokens=500), estimate=measure)
                revised = compact.prepare(data, summarize, scrub=lambda v: json.loads(
                    json.dumps(v).replace("private path", "removed")), redact=lambda s: s.replace("safe", "checked"),
                    **options)
                self.assertEqual(summarize.call_count, 1)
                self.assertEqual(summarize.call_args.kwargs["purpose"], "compact")
                self.assertEqual(compact.state["summary"], "done checked")
                self.assertEqual(data, before)
                self.assertIn(data[1], revised)
                self.assertEqual(revised[-1], data[-1])
                self.assertEqual(revised[0], data[0])
                payload = summarize.call_args.args[0][1]["content"]
                for excluded in ("Original input", "Live instructions", "RAW BLOCK", "Current question",
                                 "NEVER SUMMARIZE", "private path", "DERIVED"):
                    self.assertNotIn(excluded, payload)
                self.assertIn("Receipt 0", payload)
                self.assertIn("removed", payload)
                self.assertEqual(compact.prepare(data, summarize, **options), revised)
                self.assertEqual(summarize.call_count, 1)

    def test_side_session_recall_is_local_and_not_limited_by_cumulative_user_input(self):
        scope = "side:private"
        data = messages(scope, large_inputs=True)
        session = SessionCompact("side_chat", scope)
        mock = Mock(return_value={"content": "summary"})
        options = dict(tools=(), limits=ContextLimits(10000, output_tokens=512), estimate=measure)
        reduced = session.prepare(data, mock, **options)
        self.assertEqual(mock.call_count, 1)
        self.assertLess(measure(reduced).tokens, 9488)
        self.assertEqual(reduced[-1], data[-1])
        self.assertIn(data[1], reduced)
        self.assertNotIn("Original input", mock.call_args.args[0][1]["content"])
        marker = next(item for item in reduced if item.get("session_summary"))
        self.assertIn(data[4]["locator"], marker["content"])
        loop = AgentLoop(SimpleNamespace(), scope, "", [], messages=data, purpose="side_chat")
        loop._closed_count = len(data)
        page = loop.history_read(data[4]["locator"], radius=0)
        self.assertEqual(page["messages"][0]["content"], data[4]["content"])
        self.assertIn("Receipt 0", str(loop.history_read(data[3]["locator"], radius=0)))
        self.assertEqual(session.prepare(data, mock, **options), reduced)
        self.assertEqual(mock.call_count, 1)

    def test_cancel_and_failed_summary_do_not_replay_or_commit_partial_text(self):
        session = SessionCompact("ticket_coder", "work")
        data = messages("work")
        options = dict(tools=(), limits=ContextLimits(8500, output_tokens=500), estimate=measure)
        mock = Mock(return_value={"content": "<analysis>unfinished"})
        self.assertEqual(session.prepare(data, mock, cancelled=lambda: True, **options), data)
        self.assertFalse(session.state)
        reduced = session.prepare(data, mock, **options)
        self.assertNotIn("unfinished", str(reduced))
        self.assertTrue(session.notice)
        self.assertIn("work/", session.state["summary"])
        self.assertEqual(reduced[-1], data[-1])
        self.assertEqual(session.prepare(data, mock, **options), reduced)
        self.assertEqual(mock.call_count, 2)
