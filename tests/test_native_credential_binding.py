"""Native tool replies stay with the saved credential that produced them."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ascendfirst.agent import _context_meter
from ascendfirst.providers import ProviderError, ProviderRegistry


FIRST_KEY = "fixture-native-account-one"
SECOND_KEY = "fixture-native-account-two"
PRIVATE = "fixture-native-private-reasoning"
SIGNATURE = "fixture-native-signature"
RECEIPT = '{"value":7,"source":"exact tool output"}'
TOOLS = [{"name": "read_result", "parameters": {"type": "object"}}]
PREFIX = [{"role": "system", "content": "Read recorded tool evidence."},
          {"role": "user", "content": "Read the saved result."}]
REQUEST = {"model_id": "fixture", "purpose": "ticket_coder", "conversation": "example", "epoch": 0}


class NativeCredentialBindingTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.registry = ProviderRegistry(self.root)

    def account(self, protocol, key, previous=None):
        body = {"name": "Fixture account", "protocol": protocol, "base_url": "http://127.0.0.1:1/v1",
                "models": [{"id": "fixture", "model": "mock", "streaming": False}], "api_key": key}
        if previous:
            body.update(id=previous["id"], expected_revision=previous["revision"])
        return self.registry.save_provider(body)

    def first_reply(self, protocol):
        if protocol == "anthropic":
            response = {"stop_reason": "tool_use", "content": [
                {"type": "thinking", "thinking": PRIVATE, "signature": SIGNATURE},
                {"type": "tool_use", "id": "r", "name": "read_result", "input": {}},
            ]}
        else:
            response = {"choices": [{"finish_reason": "tool_calls", "message": {
                "content": "", "reasoning_content": PRIVATE, "tool_calls": [
                    {"id": "r", "type": "function", "function": {"name": "read_result", "arguments": "{}"}},
                ],
            }}]}
        with patch("ascendfirst.providers._request", return_value=response) as dispatch:
            reply = self.registry.complete(PREFIX, TOOLS, **REQUEST)
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[1], FIRST_KEY)
        self.assertTrue(reply["wire"]["credential_ref"])
        self.assertNotIn(FIRST_KEY, json.dumps(reply))
        return reply

    def continuation(self, reply, protocol, *, fresh_user=False):
        if protocol == "anthropic":
            response = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Read."}]}
        else:
            response = {"choices": [{"finish_reason": "stop", "message": {"content": "Read."}}]}
        tail = [{"role": "tool", "tool_call_id": "r", "content": RECEIPT}]
        if fresh_user:
            tail.append({"role": "user", "content": "Read the existing tool evidence first."})
        with patch("ascendfirst.providers._request", return_value=response) as dispatch:
            self.registry.complete([*PREFIX, reply, *tail], TOOLS, **REQUEST)
        dispatch.assert_called_once()
        _, key, wire, *_ = dispatch.call_args.args
        self.assertNotIn(b"credential_ref", wire)
        self.assertNotIn(reply["wire"].get("credential_ref", "missing").encode(), wire)
        return key, json.loads(wire)["messages"]

    def test_short_session_estimate_counts_the_native_blocks_that_will_be_sent(self):
        for protocol in ("anthropic", "openai_compatible"):
            with self.subTest(protocol=protocol), TemporaryDirectory() as state:
                self.registry = ProviderRegistry(Path(state))
                self.account(protocol, FIRST_KEY)
                reply = self.first_reply(protocol)
                messages = [*PREFIX, reply, {"role": "tool", "tool_call_id": "r", "content": RECEIPT}]
                _, measure = _context_meter(SimpleNamespace(providers=self.registry), **REQUEST)
                measured = measure(messages, TOOLS)
                request = self.registry.prepare("ticket_coder", "fixture", messages, TOOLS, conversation="example", epoch=0)
                self.assertIn(PRIVATE.encode(), request.wire_bytes)
                self.assertEqual(measured.bytes, len(request.wire_bytes))
                self.assertEqual(measured.tokens, request.input_upper_bound)

    def test_anthropic_native_replays_with_same_saved_key_after_reopening(self):
        account = self.account("anthropic", FIRST_KEY)
        reply = self.first_reply("anthropic")
        self.account("anthropic", FIRST_KEY, previous=account)
        self.registry = ProviderRegistry(self.root)

        key, turns = self.continuation(reply, "anthropic")

        self.assertEqual(key, FIRST_KEY)
        self.assertEqual(turns[-2]["content"], reply["wire"]["original_content_blocks"])
        self.assertEqual(turns[-1]["content"][0]["content"], RECEIPT)

    def test_anthropic_rejects_changed_saved_account_without_dispatch_after_reopening(self):
        account = self.account("anthropic", FIRST_KEY)
        reply = self.first_reply("anthropic")
        revision = self.registry.profile_revision("fixture")
        self.account("anthropic", SECOND_KEY, previous=account)
        self.registry = ProviderRegistry(self.root)
        self.assertEqual(self.registry.profile_revision("fixture"), revision)
        messages = [*PREFIX, reply, {"role": "tool", "tool_call_id": "r", "content": RECEIPT}]

        with patch("ascendfirst.providers._request") as dispatch:
            with self.assertRaises(ProviderError) as caught:
                self.registry.complete(messages, TOOLS, **REQUEST)
            dispatch.assert_not_called()
        self.assertEqual(caught.exception.category, "signed_context")

        key, turns = self.continuation(reply, "anthropic", fresh_user=True)
        self.assertEqual(key, SECOND_KEY)
        self.assertEqual(turns[-2]["content"], [{"type": "tool_use", "id": "r", "name": "read_result", "input": {}}])
        self.assertEqual(turns[-1]["content"][0]["content"], RECEIPT)
        self.assertNotIn(SIGNATURE, json.dumps(turns))

    def test_openai_reasoning_is_omitted_on_credential_change_with_tool_receipt_intact(self):
        account = self.account("openai_compatible", FIRST_KEY)
        reply = self.first_reply("openai_compatible")
        self.registry = ProviderRegistry(self.root)
        _, before = self.continuation(reply, "openai_compatible")
        self.assertEqual(before[-2]["reasoning_content"], PRIVATE)

        self.account("openai_compatible", SECOND_KEY, previous=account)
        self.registry = ProviderRegistry(self.root)
        key, after = self.continuation(reply, "openai_compatible")

        self.assertEqual(key, SECOND_KEY)
        self.assertNotIn("reasoning_content", after[-2])
        self.assertEqual(after[-2]["tool_calls"], before[-2]["tool_calls"])
        self.assertEqual(after[-1], before[-1])

    def test_legacy_saved_key_retains_identity_on_migration_and_rejects_rotation(self):
        self.registry.save({"id": "fixture", "model": "mock", "base_url": "http://127.0.0.1:1/v1",
                            "protocol": "anthropic", "api_key_env": None, "streaming": False, "api_key": FIRST_KEY})
        reply = self.first_reply("anthropic")
        self.registry.save({"id": "fixture", "api_key": FIRST_KEY})
        self.registry = ProviderRegistry(self.root)
        _, turns = self.continuation(reply, "anthropic")
        self.assertEqual(turns[-2]["content"][0]["signature"], SIGNATURE)

        legacy, = self.registry.list_providers()
        migrated = self.account("anthropic", FIRST_KEY, previous=legacy)
        self.registry = ProviderRegistry(self.root)
        _, turns = self.continuation(reply, "anthropic")
        self.assertEqual(turns[-2]["content"][0]["signature"], SIGNATURE)

        self.account("anthropic", SECOND_KEY, previous=migrated)
        self.registry = ProviderRegistry(self.root)
        with self.assertRaises(ProviderError) as caught:
            self.continuation(reply, "anthropic")
        self.assertEqual(caught.exception.category, "signed_context")

    def test_older_native_wire_without_credential_reference_can_still_replay(self):
        self.account("anthropic", FIRST_KEY)
        reply = deepcopy(self.first_reply("anthropic"))
        del reply["wire"]["credential_ref"]
        self.registry = ProviderRegistry(self.root)

        _, turns = self.continuation(reply, "anthropic")

        self.assertEqual(turns[-2]["content"][0]["signature"], SIGNATURE)
