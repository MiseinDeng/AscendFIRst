"""Verify Coder resumes the actual messages sent on an existing page."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ascendfirst.agent import AgentLoop
from ascendfirst.briefing import research_scope
from ascendfirst.context import ContextLimits, project
from ascendfirst.history import tool_meta, transcript
from ascendfirst.memory import ExperienceMemory
from ascendfirst.providers import _payload
from ascendfirst.store import Store

class PageReplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name))
        self.addCleanup(self.store.close)
        self.memory = ExperienceMemory(self.store)
        self.scope = research_scope("ticket-page-replay", ())
        self.agent = AgentLoop(SimpleNamespace(memory=self.memory), self.scope, None, (),
                               materials=SimpleNamespace(_scopes=lambda: {"workspace"}))
        self.profile = {"protocol": "openai_compatible", "model": "test-model", "streaming": False}
        self.tools = [{"name": name, "parameters": {"type": "object", "properties": {}}}
                      for name in ("history_read", "memory", "run_eval", "continue_cycle")]
        self.limits = ContextLimits(50_000, 1_024, hot_cap=8_500, flexible_output=True)

    def payload(self, messages, schemas):
        return _payload(self.profile, "fixture-model", messages, schemas, self.limits.output_tokens,
                        speculative=True, conversation=self.scope, epoch=0)[0]

    def estimate(self, messages, schemas):
        size = len(json.dumps(self.payload(messages, schemas), ensure_ascii=False).encode())
        return size, size

    def page(self, previous=None):
        window = previous.replay_window if previous is not None else None
        rows = self.store.recent_dialogue(self.scope, replay_window=window)
        messages = [{"role": "system", "content": "Work on the assigned goal."},
                    {"role": "user", "required": True, "content": "Preserve the approved calculation."},
                    *transcript(rows)]
        next(row for row in reversed(messages) if row["role"] == "user")["required"] = True
        authorized, _valid = self.agent.visible(messages)
        projected = project(authorized, self.tools, limits=self.limits, estimate=self.estimate,
                            conversation=self.scope, purpose="ticket_coder", previous=previous)
        return projected, self.payload(projected.messages, self.tools)["messages"]

    def opening(self, focus):
        return self.store.add_message(self.scope, "user", f"Recorded inputs for this cycle: {focus}.")

    def exchange(self, opening, group, name, result):
        turn = opening["turn_id"]
        call = f"cycle-{turn}-call-{group}"
        assistant = {"content": "", "tool_calls": [{"id": call, "name": name, "arguments": {}}]}
        self.store.add_message(self.scope, "assistant", assistant, turn_id=turn, group_no=group)
        self.store.add_message(self.scope, "tool", {"tool_call_id": call, "content": json.dumps(result)},
                               turn_id=turn, group_no=group, meta=tool_meta(name, result))
        return call

    def evaluation(self, opening, group):
        return self.exchange(opening, group, "run_eval", {
            "id": f"run-{opening['turn_id']}-{group}", "status": "failed", "log": "log entry " * 200})

    def test_coder_resume_reloads_retained_groups_before_cut_and_rechecks_memory(self):
        note = "The workspace memory records an independent calibration."
        saved = self.memory.save({"topic": "Calibration", "body": note})
        card = self.memory.get_for_model(saved["id"], scopes={"workspace"})
        opening = self.opening("investigate the draft")
        before_memory = self.evaluation(opening, 1)
        memory_call = self.exchange(opening, 2, "memory", card)
        after_memory = self.evaluation(opening, 3)
        for group in range(4, 15):
            self.evaluation(opening, group)

        before, sent = self.page()
        self.assertTrue(before.manifest["paged"])
        self.assertTrue(any(note in (message.get("content") or "") for message in sent))
        sent_results = {message.get("tool_call_id") for message in sent}
        self.assertNotIn(before_memory, sent_results)
        self.assertIn(memory_call, sent_results)
        self.assertNotIn(after_memory, sent_results)

        self.exchange(opening, 15, "continue_cycle", {"status": "continue"})
        self.opening("continue with the saved evidence")

        after, replayed = self.page(before.state)
        self.assertEqual(after.state.cut, before.state.cut)
        self.assertEqual(replayed[:len(sent)], sent)
        self.assertEqual(replayed[-1]["role"], "user")

        self.memory.enable(saved["id"], False, expected_version=saved["version"])
        _after_revocation, replayed = self.page(before.state)
        self.assertFalse(any(note in (message.get("content") or "") for message in replayed))

    def test_coder_keeps_page_marker_position_after_second_page_break(self):
        first_opening = self.opening("collect the initial evidence")
        for group in range(1, 13):
            self.evaluation(first_opening, group)
        first, _sent = self.page()
        self.assertTrue(first.manifest["paged"])
        self.exchange(first_opening, 13, "continue_cycle", {"status": "continue"})

        second_opening = self.opening("evaluate the revised candidate")
        for group in range(1, 13):
            self.evaluation(second_opening, group)
        second, sent = self.page(first.state)
        self.assertTrue(second.manifest["paged"])
        self.assertNotEqual(second.state.cut, first.state.cut)
        content = [message.get("content") or "" for message in sent]
        marker = next(i for i, text in enumerate(content) if text.startswith("[Older context is outside this page."))
        self.assertLess(marker, content.index(second_opening["content"]))
        self.assertNotIn(first_opening["content"], content)

        self.exchange(second_opening, 13, "continue_cycle", {"status": "continue"})
        third_opening = self.opening("review the retained evidence")
        third, replayed = self.page(second.state)
        self.assertEqual(third.state.cut, second.state.cut)
        self.assertEqual(replayed[:len(sent)], sent)
        self.assertEqual(replayed[-1]["content"], third_opening["content"])


if __name__ == "__main__":
    unittest.main()
