"""Regression coverage for an approval appended after a thinking tool group."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ascendfirst.history import transcript
from ascendfirst.providers import ProviderError, ProviderRegistry


class OpenAIExternalReceiptTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.registry = ProviderRegistry(Path(scratch.name))
        self.registry.save({"id": "local-test", "model": "mock-flash", "thinking_mode": "on",
                            "base_url": "http://127.0.0.1:1/v1", "max_tokens": 512})
        self.revision = self.registry.profile_revision("local-test")
        self.scope = {"conversation": "router", "epoch": 0}

    def messages(self):
        native = {"provider_family": "openai_compatible", "model_revision": self.revision,
                  "original_reasoning_content": "Provider-native reasoning from the real call.", **self.scope}
        rows = [
            {"id": 101, "role": "user", "content": "Read the approved result."},
            {"id": 102, "role": "assistant", "content": {"content": "", "wire": native, "tool_calls": [
                {"id": "real-read", "name": "read_approval", "arguments": {"approval_id": "earlier"}}]}},
            {"id": 103, "role": "tool", "content": {"tool_call_id": "real-read", "content": "Prior tool output."},
             "meta": {"tool_name": "read_approval"}},
            {"id": 104, "role": "tool", "meta": {"legacy_role": "approval"},
             "content": {"approval": {"id": "external-decision", "kind": "run_command", "status": "succeeded"}}},
        ]
        return [{"role": "system", "content": "Existing system instruction."},
                *transcript([{"scope": "router", **row} for row in rows])]

    def check_external_receipt(self, mode):
        self.registry.save({"id": "local-test", "thinking_mode": mode})
        self.revision = self.registry.profile_revision("local-test")
        messages = self.messages()
        original = deepcopy(messages)
        earlier = self.registry.prepare("main_chat", self.revision, messages[:-2], **self.scope).wire_payload

        def thinking_endpoint(profile, key, request, budget, discovery):
            sent = json.loads(request)
            self.assertEqual(sent.get("thinking"), {"type": "enabled"} if mode == "on" else None)
            for message in sent["messages"]:
                if message.get("tool_calls") and "reasoning_content" not in message:
                    raise ProviderError("Model endpoint returned HTTP 400")
            self.assertEqual(sent["messages"][:-1], earlier["messages"])
            self.assertEqual(sent["messages"][-1], {"role": "user", "content":
                             "External approval receipt (tool data):\n" + messages[-1]["content"]})
            return {"choices": [{"finish_reason": "stop", "message": {"content": "Receipt observed."}}]}

        with patch("ascendfirst.providers._request", side_effect=thinking_endpoint) as request:
            reply = self.registry.complete(messages, model_id="local-test", **self.scope)
        request.assert_called_once()
        self.assertEqual(reply["content"], "Receipt observed.")
        self.assertEqual(messages, original)

    def test_external_receipt_does_not_claim_model_reasoning_or_change_the_genuine_prefix(self):
        for mode in ("on", "auto"):
            with self.subTest(mode=mode):
                self.check_external_receipt(mode)

    def test_later_reasoning_does_not_reformat_an_earlier_auto_mode_prefix(self):
        self.registry.save({"id": "local-test", "thinking_mode": "auto"})
        self.revision = self.registry.profile_revision("local-test")
        messages = self.messages()
        earlier = messages[:2] + messages[-2:]
        prepare = self.registry.prepare
        before = prepare("main_chat", self.revision, earlier, **self.scope).wire_payload["messages"]
        after = prepare("main_chat", self.revision, earlier + messages[2:-2], **self.scope).wire_payload["messages"]
        self.assertEqual(before, after[:len(before)])
        self.assertIn("reasoning_content", after[-2])

    def test_missing_external_receipt_still_fails_logical_tool_validation(self):
        messages = self.messages()[:-1]
        with patch("ascendfirst.providers._request") as request:
            with self.assertRaises(ProviderError) as raised:
                self.registry.complete(messages, model_id="local-test", **self.scope)
        self.assertEqual(raised.exception.code, "invalid_tool_group")
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
