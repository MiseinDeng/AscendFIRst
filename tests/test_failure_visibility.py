import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ascendfirst.context import ContextLimits, Size, project
from ascendfirst.history import transcript
from ascendfirst.providers import _encoded, _payload
from ascendfirst.store import Store


TOOLS = [
    {"name": "read_file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}},
]
PREFIX = [
    {"role": "system", "content": "Read the requested test files."},
    {"role": "user", "content": "Read the protected source and a log file."},
]
DIAGNOSTIC = {
    "error": "The requested file is outside the approved workspace.",
    "next_step": "Use a relative path under the approved project root.",
    "code": "path_not_allowed",
}


def _group():
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "bad", "name": "read_file", "arguments": {"path": "../source"}},
            {"id": "log", "name": "read_file", "arguments": {"path": "bench.log"}},
        ]},
        {"role": "tool", "tool_call_id": "bad", "tool_status": "failed", "content": json.dumps({
            **DIAGNOSTIC, "debug": "REDACT_FROM_PROJECTION " * 400,
        }, sort_keys=True)},
        {"role": "tool", "tool_call_id": "log", "tool_status": "succeeded", "content": "long bench output " * 800},
    ]


def _wire(protocol):
    profile = {"model": "fixture", "protocol": protocol, "streaming": False, "capabilities": {"anthropic_cache": False}}

    def render(messages, tools):
        return _payload(profile, "revision", messages, tools, 460, conversation="fixture", epoch=0)

    def estimate(messages, tools):
        size = len(_encoded(render(messages, tools)[0]))
        return Size(size, size)

    return render, estimate


class FailureVisibilityTest(unittest.TestCase):
    def test_openai_tool_wire_keeps_actionable_failure_with_a_large_sibling_read(self):
        render, estimate = _wire("openai_compatible")
        group = _group()
        limits = ContextLimits(20000, output_tokens=460)
        projection = project([*PREFIX, *group], TOOLS, limits=limits, estimate=estimate)
        wire, _ = render(projection.messages, TOOLS)
        assistant, failure, success = wire["messages"][-3:]
        self.assertEqual([call["id"] for call in assistant["tool_calls"]], ["bad", "log"])
        self.assertEqual([row["tool_call_id"] for row in (failure, success)], ["bad", "log"])
        self.assertNotIn("tool_status", failure)
        self.assertEqual(json.loads(failure["content"]), DIAGNOSTIC)
        self.assertLess(len(success["content"]), len(group[-1]["content"]))
        self.assertNotIn("REDACT_FROM_PROJECTION", failure["content"])
        self.assertTrue(projection.manifest["omissions"])

    def test_signed_anthropic_continuation_preserves_assistant_blocks_and_failure(self):
        render, estimate = _wire("anthropic")
        limits = ContextLimits(20000, output_tokens=460)
        identity = {"conversation": "fixture", "epoch": 0, "profile_revision": "revision"}
        previous = project(PREFIX, TOOLS, limits=limits, estimate=estimate, **identity)
        prior_wire, prior_hash = render(previous.messages, TOOLS)
        assistant, failure, success = _group()
        signed = [{"type": "thinking", "thinking": "fixture thought", "signature": "fixture-signature"}]
        signed.extend({"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["arguments"]}
                      for call in assistant["tool_calls"])
        assistant["wire"] = {
            "provider_family": "anthropic", "model_revision": "revision",
            "conversation": "fixture", "epoch": 0, "prefix_hash": prior_hash, "original_content_blocks": signed,
        }
        projection = project([*PREFIX, assistant, failure, success], TOOLS, limits=limits, estimate=estimate,
                             previous=previous.state, continuation=True, **identity)
        wire, _ = render(projection.messages, TOOLS)
        self.assertEqual(wire["messages"][:-2], prior_wire["messages"])
        self.assertEqual(wire["messages"][-2]["content"], signed)
        results = wire["messages"][-1]["content"]
        self.assertEqual([result["tool_use_id"] for result in results], ["bad", "log"])
        self.assertIs(results[0]["is_error"], True)
        self.assertEqual(json.loads(results[0]["content"]), DIAGNOSTIC)
        self.assertNotIn("REDACT_FROM_PROJECTION", results[0]["content"])

    def test_authorized_history_can_recover_only_the_failed_history_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory))) as store:
            store.add_message("router", "user", "Find an original constraint.")
            store.add_message("router", "assistant", {
                "content": "", "wire": {"signature": "private-wire"},
                "tool_calls": [
                    {"id": "bad", "name": "history_read", "arguments": {"locator": "private-target"}},
                    {"id": "reply", "name": "history_search", "arguments": {"query": "private-query"}},
                    {"id": "memory", "name": "read_memory", "arguments": {"card_id": "private-card"}},
                ],
            })
            bad = store.add_message("router", "tool", {
                "content": json.dumps({**DIAGNOSTIC, "debug": "private-debug"}),
                "tool_call_id": "bad", "tool_status": "failed",
            }, meta={"tool_name": "history_read"})
            store.add_message("router", "tool", {
                "content": '"private-looked-up-result"', "tool_call_id": "reply", "tool_status": "succeeded",
            }, meta={"tool_name": "history_search"})
            store.add_message("router", "tool", {
                "content": '{"error":"private-retired-memory"}', "tool_call_id": "memory", "tool_status": "failed",
            }, meta={"tool_name": "read_memory"})
            latest = transcript(store.messages("router"))
            self.assertEqual(len(latest), 5)
            locator = f"router/messages/{bad['id']}"
            with self.assertRaises(KeyError):
                store.search_index.history_read(locator, scopes={"unrelated"}, radius=0)
            result = store.search_index.history_read(locator, scopes={"router"}, radius=0)
            self.assertEqual(
                [row["tool_call_id"] for row in result["messages"] if row["role"] == "tool"], ["bad"],
            )
            diagnostic = next(row for row in result["messages"] if row["role"] == "tool")
            self.assertEqual(json.loads(diagnostic["content"]), DIAGNOSTIC)
            self.assertEqual(diagnostic["tool_status"], "failed")
            self.assertNotIn("private-", json.dumps(result))
            calls = next(row for row in result["messages"] if row.get("source_field") == "tool_calls")
            self.assertEqual(json.loads(calls["content"]), [{"id": "bad", "name": "history_read", "arguments": {}}])


if __name__ == "__main__":
    unittest.main()
