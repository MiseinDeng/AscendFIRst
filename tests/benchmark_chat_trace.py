"""Run with python -m unittest discover -s tests -p benchmark_chat_trace.py -v."""

import json
from math import ceil
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest

from ascendfirst.chat_trace import details, summaries
from ascendfirst.store import Store


_TURNS = 50
_TOOLS_PER_TURN = 76
_SAMPLES = 20
_TOOL_TEXT = "large-result-fixture " * 375
_THOUGHT_TEXT = "large-thought-fixture " * 2_560
_WIRE_TEXT = "large-provider-fixture " * 2_048


def _wire_size(result):
    return len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _fixture(store):
    tool_output = json.dumps({"path": "notes.md", "output": _TOOL_TEXT})
    turn_ids = []
    comments = []
    with store.transaction() as db:
        for turn_index in range(_TURNS):
            turn_id = store.add_message("router", "user", f"Verify sample {turn_index}", db=db)["turn_id"]
            turn_ids.append(turn_id)
            call = {"id": "fixture", "name": "read_file", "arguments": {"path": "notes.md"}}
            reply = {"reasoning_content": _THOUGHT_TEXT,
                     "wire": {"provider_family": "openai_compatible", "original_reasoning_content": _WIRE_TEXT}}
            store.add_message("router", "assistant", {**reply, "content": "", "tool_calls": [call]},
                              turn_id=turn_id, group_no=1, db=db)
            for tool_index in range(_TOOLS_PER_TURN):
                if tool_index == 72:
                    comment = store.add_message("router", "assistant", {**reply, "content": "Review complete", "tool_calls": [call]},
                                                turn_id=turn_id, group_no=2, db=db)
                    comments.append(comment["id"])
                _tool(store, turn_id, tool_output, 1 if tool_index < 72 else 2, db=db)
            store.add_message("router", "assistant", {**reply, "content": "All checks complete", "tool_calls": []},
                              turn_id=turn_id, group_no=3, db=db)
    return turn_ids, comments


def _tool(store, turn_id, output, group, *, db=None):
    return store.add_message("router", "tool", {"tool_status": "succeeded", "content": output}, turn_id=turn_id,
                             meta={"tool_name": "read_file", "chat_step": {"name": "read_file", "status": "succeeded",
                                                                            "target": "notes.md", "elapsed_ms": 22}},
                             group_no=group, db=db)


def _measure(label, query, *, samples=_SAMPLES):
    result = query()
    times = []
    for _ in range(samples):
        start = perf_counter()
        result = query()
        times.append((perf_counter() - start) * 1_000)
    p95 = sorted(times)[ceil(len(times) * .95) - 1]
    print(f"{label:32} p50={median(times):7.2f} ms p95={p95:7.2f} ms bytes={_wire_size(result):8,d}")
    return result


class ChatTraceBenchmark(unittest.TestCase):
    def test_persisted_timeline_page_and_polling(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            try:
                turn_ids, comments = _fixture(store)
                initial = _measure("compact summary, 50 turns", lambda: summaries(store, 0, turn_ids))
                legacy = _measure("legacy timeline + thinking", lambda: {
                    "timeline": store.chat_timeline(0, turn_ids), "thinking": store.chat_thinking(0, set(turn_ids)),
                })
                first_page = _measure("expand completed 74-item group", lambda: details(store, 0, turn_ids[0], 0, comments[0]))
                older_page = _measure("page further back in group", lambda: details(
                    store, 0, turn_ids[0], 0, comments[0], before=first_page["items"][0]["id"]))
                self.assertEqual(len(initial), _TURNS)
                self.assertEqual(initial[0]["groups"][0]["steps"][0]["succeeded"], 72)
                self.assertEqual(initial[0]["groups"][0]["thoughts"], 2)
                self.assertEqual(legacy["timeline"][0]["omitted"], 44)
                self.assertLess(_wire_size(initial), _wire_size(legacy))
                self.assertNotIn("large-", json.dumps(initial))
                self.assertTrue(first_page["more"])
                self.assertFalse(older_page["more"])
                items = older_page["items"] + first_page["items"]
                self.assertEqual(len(items), 74)
                self.assertEqual(items[-1]["id"], comments[0])
                self.assertEqual(len({item["id"] for item in items}), 74)
                self.assertNotIn("large-provider-fixture", json.dumps(items))
                self.assertNotIn("large-result-fixture", json.dumps(items))

                live = store.add_message("router", "user", "Live update")
                updated = _tool(store, live["turn_id"], json.dumps({"output": _TOOL_TEXT}), 1)
                changed = _measure("compact after latest update", lambda: summaries(store, 0, (), after=live["id"]))
                self.assertEqual([turn["turn_id"] for turn in changed], [live["turn_id"]])
                self.assertEqual(changed[0]["groups"][0]["last_id"], updated["id"])
                print(f"Fixture: {_TURNS} turns, {_TURNS * _TOOLS_PER_TURN:,} tools, {_TURNS * 3} thought/wire pairs")
                path = store.path
            finally:
                store.close()
            print(f"SQLite on disk: {path.stat().st_size:,} bytes")

            def reopen_and_project():
                reopened = Store(directory)
                try:
                    return summaries(reopened, 0, turn_ids)
                finally:
                    reopened.close()

            recovered = _measure("SQLite reopen + compact summary", reopen_and_project, samples=10)
            self.assertEqual(recovered, initial)
