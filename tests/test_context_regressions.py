"""Offline coverage for protocol-sized history pages and approval replay."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst.context import ContextLimits, history_read
from ascendfirst.history import transcript
from ascendfirst.providers import ProviderError, ProviderRegistry
from ascendfirst.runtime import Runtime


def claude_reply(blocks, stop="tool_use"):
    return {"role": "assistant", "type": "message", "content": blocks, "stop_reason": stop}


def signed_reply(call_id):
    return claude_reply([{"type": "thinking", "thinking": "fixture", "signature": "fixture-signature"},
                         {"type": "tool_use", "id": call_id, "name": "check", "input": {}}])


def tool_result(call_id, content):
    return {"role": "tool", "tool_call_id": call_id, "content": content}


class ContextRegressions(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_paging_hint_makes_room_for_original_text_and_cursor(self):
        locator = "router/messages/102"
        messages = [{"role": "user", "locator": locator, "content": "x" * 3000}]
        first = history_read(messages, locator, budget=512, revision=0)
        self.assertTrue(first["messages"][0]["content"])
        self.assertNotIn("next_step", first)
        second = history_read(messages, locator, budget=512, revision=0, cursor=first["cursor"])
        self.assertEqual(first["messages"][0]["range"][1], second["messages"][0]["range"][0])

    def test_anthropic_history_pages_are_complete_in_the_sent_tool_result(self):
        runtime = Runtime(self.root / "history")
        self.addCleanup(runtime.close)
        stored = runtime.store.add_message("router", "user", "X" * 10_000)
        locator = f"router/messages/{stored['id']}"
        call_id = "toolu_history_fixture_identifier"
        for output in (2048, 4096):
            with self.subTest(output=output):
                runtime.providers.save({"id": "claude", "protocol": "anthropic", "model": "fixture",
                                        "base_url": "http://127.0.0.1:1/v1", "api_key": "fixture-key",
                                        "streaming": False, "max_tokens": output, "context_window": 65_000})
                requests = []

                def respond(_profile, _key, wire, *_):
                    requests.append(json.loads(wire))
                    if len(requests) == 1:
                        return claude_reply([{"type": "tool_use", "id": call_id, "name": "history_read",
                                              "input": {"locator": locator, "radius": 0}}])
                    return claude_reply([{"type": "text", "text": "Read."}], "end_turn")

                with patch("ascendfirst.providers._request", respond):
                    self.assertEqual(runtime.route("Open the long source.")["content"], "Read.")
                self.assertEqual(len(requests), 2)
                block = requests[1]["messages"][-1]["content"][0]
                self.assertEqual((block["type"], block["tool_use_id"]), ("tool_result", call_id))
                page = json.loads(block["content"])
                end = page["messages"][0]["range"][1]
                self.assertEqual(page["messages"][0]["content"], "X" * end)
                self.assertEqual(page["cursor"]["offset"], end)
                self.assertEqual(page["cursor"]["frontier"], locator)
                self.assertIn("locator and cursor", page["next_step"])

    def test_late_approval_keeps_the_active_anthropic_signed_prefix(self):
        registry = ProviderRegistry(self.root / "provider")
        registry.save({"id": "claude", "protocol": "anthropic", "model": "fixture",
                       "base_url": "http://127.0.0.1:1/v1", "api_key": "fixture-key", "streaming": False,
                       "max_tokens": 2048, "context_window": 16_000, "capabilities": {"anthropic_cache": False}})
        tools = [{"name": name, "parameters": {"type": "object"}}
                 for name in ("check", "read_approval", "history_read")]
        settings = {"conversation": "router", "epoch": 3, "tools": tools,
                    "limits": ContextLimits(16_000, output_tokens=2048, hot_cap=4000)}
        system = {"role": "system", "content": "Work on the current request."}
        pin = {"role": "system", "content": "Pinned reference v1", "fixed_kind": "pinned"}
        prefix = [system, pin]
        for index in range(10):
            prefix.extend([{"role": "user", "content": f"Old question {index}: " + "Y" * 500},
                           {"role": "assistant", "content": "Old answer"}])
        prefix.append({"role": "user", "content": "Current question"})
        receipt = transcript([{"id": 90, "scope": "router", "role": "approval", "meta": {"append_output": True},
                               "content": {"approval": {"id": "granted", "kind": "run_command", "status": "succeeded",
                                                         "receipt": {"exit_code": 0, "stdout": "Approved command output."}}}}])
        requests = []

        def respond(_profile, _key, wire, *_):
            requests.append(json.loads(wire))
            if len(requests) <= 2:
                return signed_reply(f"native-{len(requests)}")
            return claude_reply([{"type": "text", "text": "Both results received."}], "end_turn")

        with patch("ascendfirst.providers._request", respond):
            first = registry.complete(prefix, **settings)
            sent = requests[-1]
            self.assertTrue(first["context"]["truncation_manifest"]["paged"])
            signed_and_approved = [first, tool_result("native-1", "Z" * 1800), *receipt]
            with self.assertRaises(ProviderError) as exc:
                registry.complete([system, {**pin, "content": "Pinned reference changed"}, *prefix[2:],
                                   *signed_and_approved], **settings)
            self.assertEqual(exc.exception.category, "signed_context")
            self.assertEqual(len(requests), 1)

            second = registry.complete([*prefix, *signed_and_approved], **settings)
            after = requests[-1]
            self.assertEqual((after["system"], after["tools"]), (sent["system"], sent["tools"]))
            self.assertEqual(after["messages"][:-4], sent["messages"])
            native, result, approval_call, approval_result = after["messages"][-4:]
            self.assertEqual(native["content"], first["wire"]["original_content_blocks"])
            self.assertEqual(result["content"][0]["tool_use_id"], "native-1")
            self.assertEqual(approval_call["content"][0]["id"], "approval-90")
            self.assertIn("Approved command output.", approval_result["content"][0]["content"])

            registry.complete([*prefix, *signed_and_approved, second, tool_result("native-2", "done")], **settings)
            self.assertEqual(requests[-1]["messages"][:-2], after["messages"])
            self.assertEqual(requests[-1]["messages"][-2]["content"], second["wire"]["original_content_blocks"])
