"""Stage 2 acceptance with SQLite history and loopback model transports."""

import hashlib
import json
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ascendfirst.agent import AgentLoop, tool
from ascendfirst.context import ContextLimits, Size, compact_side_chat, project
from ascendfirst.providers import ProviderError, ProviderRegistry, usage_totals
from ascendfirst.runtime import Runtime


TOOL = {"name": "check", "description": "Check a value", "parameters": {
    "type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"],
}}
SYSTEM = {"role": "system", "content": "Check the work and report the result."}
USER = {"role": "user", "content": "Check the value 7."}
HISTORY_TOOLS = tuple({"name": name, "description": "Find the original conversation entry", "parameters": {"type": "object"}}
                      for name in ("history_read", "history_search"))
JSON_TYPE = "application/json"
STREAM_TYPE = "text/event-stream"


def estimate(messages, tools):
    size = len(json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8"))
    return Size(size, size)


def openai_reply(text="OK", usage=None):
    result = {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
    if usage is not None:
        result["usage"] = usage
    return result


def anthropic_reply(text="OK", usage=None):
    result = {"role": "assistant", "type": "message", "stop_reason": "end_turn",
              "content": [{"type": "text", "text": text}]}
    if usage is not None:
        result["usage"] = usage
    return result


def sse(frames, *, openai_done=False):
    body = "".join(f"data: {json.dumps(frame)}\r\n\r\n" for frame in frames)
    return body + ("data: [DONE]\r\n\r\n" if openai_done else "")


def call(call_id="a"):
    return {"id": call_id, "name": "check", "arguments": {"value": 7}}


def result(call_id="a", content="7", *, readonly=False):
    return {"role": "tool", "tool_call_id": call_id, "content": content,
            "tool_status": "succeeded", "readonly": readonly}


def assistant_calls(*calls):
    return {"role": "assistant", "content": "", "tool_calls": list(calls)}


def history(rounds=35, size=470):
    messages = []
    for index in range(rounds):
        messages.extend([{"role": "user", "content": f"History {index} " + "u" * size},
                         {"role": "assistant", "content": f"Answer {index}."}])
    return messages


def anthropic_frames(blocks, *, stop="tool_use", usage=None):
    frames = [{"type": "message_start", "message": {"id": "m-1", "role": "assistant", "content": [],
                                                   "usage": usage or {"input_tokens": 9}}}]
    for index, block, deltas in blocks:
        frames.append({"type": "content_block_start", "index": index, "content_block": block})
        frames.extend({"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas)
        frames.append({"type": "content_block_stop", "index": index})
    return frames + [{"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 4}},
                     {"type": "message_stop"}]


def native_thinking_frames(call_id="a"):
    return anthropic_frames([
        (0, {"type": "thinking", "thinking": "", "signature": ""}, [
            {"type": "signature_delta", "signature": "first."},
            {"type": "signature_delta", "signature": "second"},
        ]),
        (1, {"type": "redacted_thinking", "data": "opaque-sample"}, []),
        (2, {"type": "tool_use", "id": call_id, "name": "check", "input": {}}, [
            {"type": "input_json_delta", "partial_json": '{"value":7}'},
        ]),
    ])


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with self.server.guard:
            self.server.requests.append({"path": self.path, "wire": body, "payload": json.loads(body)})
            code, kind, reply = self.server.replies.pop(0) if self.server.replies else self.server.fallback
        raw = (reply if isinstance(reply, str) else json.dumps(reply)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Retry-After", "0")
        self.end_headers()
        self.wfile.write(raw)


class ProviderAndContextTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.registry = ProviderRegistry(self.root / "provider")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.server.guard = threading.Lock()
        self.server.requests, self.server.replies = [], []
        self.server.fallback = (400, JSON_TYPE, {"error": {"code": "unexpected_test_request"}})
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def save(self, provider="openai", **changes):
        claude = provider.startswith("claude")
        profile = {"id": provider, "model": f"mock-{provider}", "api_key": "fixture-key",
                   "protocol": "anthropic" if claude else "openai_compatible",
                   "base_url": f"http://127.0.0.1:{self.server.server_port}/v1",
                   "context_window": 20_000, "max_tokens": 2_048 if claude else 512, **changes}
        if profile["protocol"] == "anthropic":
            profile.setdefault("thinking_mode", "on")
            profile.setdefault("thinking_budget", 1_024)
        return self.registry.save(profile)

    def respond(self, body, *, code=200, kind=JSON_TYPE):
        self.server.replies.append((code, kind, body))

    def last(self):
        return self.server.requests[-1]["payload"]

    def messages(self, payload=None):
        return (self.last() if payload is None else payload)["messages"]

    def test_b01_three_hundred_rounds_stay_full_in_l0(self):
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        self.save(context_window=24_000, max_tokens=256)
        bodies = [f"round-{index:03} " + chr(ord("a") + index % 26) * 1_533 for index in range(300)]
        self.assertGreater(sum(map(len, bodies)), 459_900)
        for body in bodies:
            runtime.store.add_message("router", "user", body)
            runtime.store.add_message("router", "assistant", {"role": "assistant", "content": "Stored."})
        user = "Compare the evidence from the latest round."
        self.respond(openai_reply())
        self.assertEqual(runtime.route(user)["content"], "OK")
        self.assertEqual(len(self.server.requests), 1)
        request = self.server.requests[0]
        self.assertLess(len(request["wire"]) + 256, 24_000)
        self.assertEqual(self.messages()[-1]["content"], user)
        self.assertLess(len(self.messages()), 601)
        runtime.reset_chat()
        persisted = runtime.store.query("SELECT body FROM messages WHERE role='user' ORDER BY seq")
        self.assertEqual([json.loads(row["body"]) for row in persisted], bodies + [user])

    def test_default_256k_window_retains_the_same_wire_prefix_beyond_64k(self):
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        self.registry.save({"id": "local", "model": "unspecified-window", "protocol": "openai_compatible",
                            "base_url": f"http://127.0.0.1:{self.server.server_port}/v1"})
        settings = runtime.advanced_settings()
        self.assertEqual(ContextLimits.configured({}, settings).window, 262144)
        self.assertEqual(ContextLimits.configured({}, settings).hot_cap, 262144)
        self.assertEqual(ContextLimits.configured({"context_window": 32768}, settings).window, 32768)
        previous = None
        for i in range(6):
            text = f"entry-{i} " + ("abcde" * 6400)
            self.respond(openai_reply())
            runtime.route(text)
            sent = self.last()
            self.assertEqual(self.messages()[-1]["content"], text)
            if previous is not None:
                self.assertEqual(sent["tools"], previous["tools"])
                self.assertEqual(self.messages()[:len(previous["messages"])], previous["messages"])
            previous = sent
        self.assertGreater(len(self.server.requests[-1]["wire"]), 180_000)
        self.assertLess(len(self.server.requests[-1]["wire"]) + 4096, 262144)

    def test_measured_window_and_explicit_smaller_profiles_use_token_not_byte_bounds(self):
        # Deterministic test counter, not an estimate for a particular model.
        def count(payload):
            return (len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) + 2) // 3

        for window, rounds, size in [(262_144, 3, 72_000), (12_000, 1, 24_000)]:
            with self.subTest(window=window):
                runtime = Runtime(self.root / f"measured-{window}")
                self.addCleanup(runtime.close)
                runtime.providers = self.registry
                self.save(context_window=window, max_tokens=512)
                self.registry.set_token_counters(self.registry.profile_revision("openai"), local=count)
                previous = None
                for index in range(rounds):
                    text = f"entry-{index} " + ("字" * size) + " end"
                    self.respond(openai_reply())
                    runtime.route(text)
                    sent = self.last()
                    self.assertLessEqual(count(sent) + 512, window)
                    if previous is not None:
                        self.assertEqual(sent["tools"], previous["tools"])
                        self.assertEqual(sent["messages"][:len(previous["messages"])], previous["messages"])
                    previous = sent
                if window == 262_144:
                    self.assertGreater(count(sent), 210_000)
                    self.assertIn(text, self.messages()[-1]["content"])
                else:
                    visible = self.messages()[-1]["content"]
                    self.assertRegex(visible, r"chars \d+:\d+ omitted")
                    self.assertTrue(visible.endswith(" end"))
                    self.assertEqual(runtime.store.handoff_messages(None)[-1]["content"], text)

    def test_b02_current_oversize_input_is_projected_with_locator_and_exact_l0(self):
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        # The complete native tool catalog by itself exceeds 12 KB. Force
        # projection with input larger than the full production window.
        self.save(context_window=262_144, max_tokens=512)
        body = "LEFT|" + "a" * 500_000 + "z" * 500_000 + "|RIGHT"
        self.respond(openai_reply())
        runtime.route(body)
        visible = self.messages()[-1]["content"]
        beginning = re.search(r"LEFT\|(a+)", visible)
        ending = re.search(r"(z+)\|RIGHT", visible)
        self.assertIsNotNone(beginning)
        self.assertIsNotNone(ending)
        self.assertLessEqual(abs(len(beginning[1]) - len(ending[1])), 4)
        omission = visible[beginning.end():ending.start()]
        bounds = re.search(r"chars (\d+):(\d+) omitted", omission)
        self.assertIsNotNone(bounds)
        self.assertEqual(tuple(map(int, bounds.groups())), (len(beginning[0]), len(body) - len(ending[0])))
        self.assertLess(len(self.server.requests[0]["wire"]) + 512, 262_144)
        row = runtime.store.one("SELECT seq,body FROM messages WHERE role='user'")
        self.assertIn(f"router/messages/{row['seq']}", omission)
        self.assertEqual(json.loads(row["body"]), body)

    def test_oversize_selected_project_input_keeps_original_offsets_and_the_selection(self):
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        self.save(context_window=262_144, max_tokens=512)
        project = runtime.store.save_project({"root": str(self.root), "name": "test\nnot a new instruction"})
        text = "left " + "x" * 500_000 + " right"
        self.respond(openai_reply())
        runtime.route(text, project_id=project["id"])
        tag, visible = self.messages()[-1]["content"].split("\n", 1)
        self.assertIn(project["id"], tag)
        self.assertNotIn("not a new instruction", tag)
        gap = re.search(r"\n\[Source .+?chars (\d+):(\d+) omitted.+?\]\n", visible)
        self.assertIsNotNone(gap)
        self.assertEqual(visible[:gap.start()], text[:int(gap[1])])
        self.assertEqual(visible[gap.end():], text[int(gap[2]):])
        self.assertLessEqual(len(self.server.requests[0]["wire"]) + 512, 262_144)
        self.assertEqual(runtime.store.handoff_messages(project["id"])[0]["content"], text)

    def test_b03_twenty_tool_results_share_one_budget(self):
        limits = ContextLimits(48_000, output_tokens=4_096)
        calls = [call(f"id-{index}") for index in range(20)]
        full = [result(item["id"], "raw-" + "x" * (4900 + index)) for index, item in enumerate(calls)]
        projection = project([SYSTEM, USER, assistant_calls(*calls), *full], tools=[TOOL],
                             limits=limits, estimate=estimate)
        shells = [message for message in projection.messages if message["role"] == "tool"]
        self.assertEqual([message["tool_call_id"] for message in shells], [item["id"] for item in calls])
        self.assertLessEqual(sum(len(message["content"].encode("utf-8")) for message in shells),
                             projection.budget.Q)
        self.assertTrue(all(len(message["content"]) < len(raw["content"]) for message, raw in zip(shells, full)))
        self.assertEqual(len(full[3]["content"]), 4_907)
        self.save(context_window=48_000, max_tokens=4_096)
        self.respond(openai_reply())
        self.registry.complete([SYSTEM, USER, assistant_calls(*calls), *full], [TOOL], limits=limits)
        tools_on_wire = [message for message in self.messages() if message["role"] == "tool"]
        self.assertEqual([message["tool_call_id"] for message in tools_on_wire], [item["id"] for item in calls])
        on_wire = sum(len(message["content"].encode("utf-8")) for message in tools_on_wire)
        self.assertGreater(on_wire, 4_096)
        self.assertLessEqual(on_wire, (48_000 - 3 * 4096) // 4)

    def test_paging_keeps_small_intake_facts_without_rewriting_the_prefix_on_ordinary_turns(self):
        from ascendfirst.history import tool_meta, tool_view

        history = [SYSTEM, USER]
        limits = ContextLimits(window=40_000, output_tokens=2_048, hot_cap=16_000)
        last = None

        def send(name, key, data):
            nonlocal last
            message = {**result(key, json.dumps(data), readonly=True), "locator": "router/messages/" + key}
            history.extend([assistant_calls({"name": name, "id": key, "arguments": {}}),
                            tool_view(message, tool_meta(name, data))])
            current = project(history, HISTORY_TOOLS, limits=limits, estimate=estimate,
                              conversation="main", previous=last and last.state)
            if last and not current.manifest["paged"]:
                self.assertEqual(current.messages[:len(last.messages)], last.messages)
            last = current
            return {row["tool_call_id"] for row in current.messages if row["role"] == "tool"}

        send("list_projects", "project", [{"active": True, "contract": {"metrics": ["latency"]}}])
        send("probe_environment", "first", {"connection": "verified", "target_id": "saved:a"})
        for i in range(10):
            visible = send("read_file", str(i), {"content": "x" * 1700, "turn_fact": "environment"})
        self.assertTrue({"project", "first"} <= visible)
        self.assertNotIn("0", visible)
        send("probe_environment", "other", {"connection": "verified", "target_id": "saved:b"})
        send("probe_environment", "failed", {"error": "offline"})
        for i in range(10, 20):
            visible = send("read_file", str(i), {"content": "x" * 1700})
        self.assertTrue({"project", "other"} <= visible)
        self.assertNotIn("first", visible)
        history.extend([{"role": "assistant", "content": "done"}, {"role": "user", "content": "New project"}])
        for i in range(20, 30):
            visible = send("read_file", str(i), {"content": "x" * 1700})
        self.assertFalse({"project", "other"} & visible)
        send("list_projects", "new", [{"active": True, "has_contract": False, "intake": "new project"}])
        for i in range(30, 40):
            visible = send("read_file", str(i), {"content": "x" * 1700})
        self.assertIn("new", visible)
        self.assertNotIn("project", visible)

    def test_paging_a_large_delivery_preserves_the_exact_receipt_only_at_a_page_break(self):
        from ascendfirst.history import tool_meta, tool_view

        history = [SYSTEM, USER]
        limits = ContextLimits(window=40_000, output_tokens=2_048, hot_cap=16_000)
        previous = None

        def append(name, key, data):
            nonlocal previous
            message = {**result(key, json.dumps(data), readonly=False), "locator": "router/messages/" + key}
            history.extend([assistant_calls({"name": name, "id": key, "arguments": {}}),
                            tool_view(message, tool_meta(name, data))])
            current = project(history, HISTORY_TOOLS, limits=limits, estimate=estimate,
                              conversation="main", previous=previous and previous.state)
            if previous and not current.manifest["paged"]:
                self.assertEqual(current.messages[:len(previous.messages)], previous.messages)
            previous = current

        stage = {"ticket": {"id": "original-ticket", "status": "delivered", "version": 14},
                 "deliveries": [{"id": "package-B", "run_id": "verified-run", "status": "met"}],
                 "runs": ["large report " * 800]}
        append("read_ticket", "delivery", stage)
        for i in range(16):
            append("read_file", str(i), {"content": "x" * 1700, "ticket": {"id": "forged", "status": "done"}})
        receipt = previous.state.notice["ticket_receipt"]
        self.assertEqual(receipt, {"ticket_id": "original-ticket", "status": "delivered", "version": 14,
                                   "delivery_id": "package-B", "run_id": "verified-run", "assessment": "met"})
        self.assertNotIn("large report", str(previous.messages))
        history.extend([{"role": "assistant", "content": "done"}, {"role": "user", "content": "New assignment"}])
        for i in range(16, 32):
            append("read_file", str(i), {"content": "x" * 1700})
        self.assertNotIn("original-ticket", str(previous.messages))

    def _bad_tool_relations(self, model):
        before = len(self.server.requests)
        malformed = [
            [assistant_calls(call("a"), call("a")), result("a"), result("a")],
            [assistant_calls(call("a"), call("b")), result("a")],
            [assistant_calls(call("a")), result("b")],
            [assistant_calls(call("a")), result("a"), result("a")],
            [assistant_calls(call("a")), USER, result("a")],
            [result("a")],
        ]
        for tail in malformed:
            with self.subTest(protocol=model, roles=[m["role"] for m in tail]):
                with self.assertRaises((ProviderError, ValueError)):
                    self.registry.complete([SYSTEM, USER, *tail], [TOOL], model_id=model)
        self.assertEqual(len(self.server.requests), before)

    def test_b04_openai_rejects_invalid_tool_group_before_sending(self):
        self.save()
        self._bad_tool_relations("openai")
        self.respond(openai_reply())
        self.registry.complete([SYSTEM, USER, assistant_calls(call("a"), call("b")),
                                result("a"), result("b"), USER], [TOOL])
        wire = self.messages()
        self.assertEqual([item["role"] for item in wire[-4:]], ["assistant", "tool", "tool", "user"])
        self.assertEqual([item["tool_call_id"] for item in wire[-3:-1]], ["a", "b"])
        self.assertEqual(self.server.requests[-1]["path"], "/v1/chat/completions")

    def test_b05_anthropic_results_are_adjacent_and_precede_user_text(self):
        self.save("claude", max_tokens=2_048)
        self._bad_tool_relations("claude")
        self.respond(anthropic_reply())
        self.registry.complete([SYSTEM, USER, assistant_calls(call("a"), call("b")),
                                result("a"), result("b"), USER], [TOOL])
        response_group = self.messages()[-1]
        self.assertEqual(response_group["role"], "user")
        blocks = response_group["content"]
        self.assertEqual([b["type"] for b in blocks], ["tool_result", "tool_result", "text"])
        self.assertEqual([b["tool_use_id"] for b in blocks[:2]], ["a", "b"])
        self.assertEqual(blocks[-1]["text"], USER["content"])

    def _signed_reply(self, messages, *, limits=None, tools=None):
        self.respond(sse(native_thinking_frames()), kind=STREAM_TYPE)
        return self.registry.complete(messages, [TOOL] if tools is None else tools,
                                      model_id="claude", conversation="signing", epoch=3, limits=limits)

    def test_main_chat_cue_keeps_signed_tool_replay_exact_but_public_history_clean(self):
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        self.save("claude", context_window=64_000)
        # A provider may append a tool call even after signalling an answer.
        # The completed call wins, and native replay must keep the original bytes.
        blocks = [
            {"type": "thinking", "thinking": "private", "signature": "signed"},
            {"type": "text", "text": "[[AF_FINAL]]\r\n再查一遍工程。"},
            {"type": "tool_use", "id": "check", "name": "list_projects", "input": {}},
        ]
        self.respond({**anthropic_reply(), "stop_reason": "tool_use", "content": blocks})
        self.respond(anthropic_reply("[[AF_FINAL]]\n已核对。"))
        self.assertEqual(runtime.route("查看工程", model_id="claude")["content"], "已核对。")
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(self.messages()[1]["content"], blocks)
        page = runtime.chat_messages(include_activity=True)
        self.assertNotIn("AF_FINAL", json.dumps(page))
        self.assertEqual([(m["phase"], m["content"]) for m in page["messages"] if m["role"] == "assistant"],
                         [("commentary", "再查一遍工程。"), ("final", "已核对。")])

    def test_signed_tool_reply_keeps_the_original_workspace_observation(self):
        self.save("claude")
        source = {**USER, "input_context": {"active_project_id": "alpha", "user_message_id": 17}}
        prefix = [SYSTEM, source]
        reply = self._signed_reply(prefix)
        block = self.messages()[-1]["content"][0]
        self.assertIn('"active_project_id":"alpha"', block["text"])
        self.assertTrue(block["text"].endswith("\n" + USER["content"]))
        self.respond(anthropic_reply())
        self.registry.complete([*prefix, reply, result()], [TOOL], model_id="claude",
                               conversation="signing", epoch=3)
        self.assertEqual(self.messages()[0]["content"][0]["text"], block["text"])
        self.assertEqual(self.messages()[1]["content"], reply["wire"]["original_content_blocks"])

    def test_b06_empty_thinking_and_redacted_blocks_replay_byte_for_byte(self):
        self.save("claude", max_tokens=2_048)
        prefix = [SYSTEM, USER]
        reply = self._signed_reply(prefix)
        expected = [
            {"type": "thinking", "thinking": "", "signature": "first.second"},
            {"type": "redacted_thinking", "data": "opaque-sample"},
            {"type": "tool_use", "id": "a", "name": "check", "input": {"value": 7}},
        ]
        self.assertEqual(reply["wire"]["original_content_blocks"], expected)
        self.assertRegex(reply["wire"]["prefix_hash"], r"^[0-9a-f]{64}$")
        self.respond(anthropic_reply())
        self.registry.complete([*prefix, reply, result()], [TOOL], model_id="claude",
                               conversation="signing", epoch=3)
        content = next(message["content"] for message in self.messages() if message["role"] == "assistant")
        self.assertEqual(content, expected)

    def test_b07_replay_is_invalidated_by_prefix_revision_and_paging(self):
        self.save("claude", context_window=46_000, max_tokens=2_048)
        self.save("claude-alt", context_window=46_000, max_tokens=2_048)
        pin = {"role": "system", "content": "Pinned contract v1.", "fixed_kind": "pinned"}
        earlier = [*history(12, 430), USER, assistant_calls(call("prior")),
                   result("prior", "old-tool-raw:" + "o" * 2_500, readonly=True),
                   {"role": "assistant", "content": "Earlier tool use ended."}]
        prefix = [SYSTEM, pin, *earlier, USER]
        wide = ContextLimits(46_000, output_tokens=2_048)
        reply = self._signed_reply(prefix, limits=wide)
        changed_system = [{**SYSTEM, "content": "Changed system rules."}, *prefix[1:]]
        before = len(self.server.requests)
        with self.assertRaises(ProviderError) as active:
            self.registry.complete([*changed_system, reply, result()], [TOOL], model_id="claude",
                                   conversation="signing", epoch=3, limits=wide)
        self.assertEqual(active.exception.category, "signed_context")
        self.assertEqual(len(self.server.requests), before)
        suffix = [reply, result(), {"role": "assistant", "content": "The check completed."},
                  {"role": "user", "content": "Summarize the prior result."}]
        altered_tool = {**TOOL, "description": "Check a value under updated rules."}
        cleared = project([*prefix, *suffix], [TOOL], limits=wide, estimate=estimate, level=1).messages
        prior_result = next(message for message in cleared if message.get("tool_call_id") == "prior")
        self.assertNotIn("old-tool-raw", prior_result["content"])
        self.assertIn("history_read", prior_result["content"])
        modes = [
            ("model", prefix, [TOOL], "claude-alt", 3, wide),
            ("epoch", prefix, [TOOL], "claude", 4, wide),
            ("system", changed_system, [TOOL], "claude", 3, wide),
            ("tools", prefix, [altered_tool], "claude", 3, wide),
            ("pinned", [SYSTEM, {**pin, "content": "Pinned contract v2."}, *earlier, USER],
             [TOOL], "claude", 3, wide),
            ("holistic-page", prefix, [TOOL], "claude", 3, ContextLimits(9_000, output_tokens=2_048)),
            ("tool-clearing", cleared[:-len(suffix)], [TOOL], "claude", 3, wide),
        ]
        for label, messages, tools, model, epoch, limits in modes:
            with self.subTest(change=label):
                self.respond(anthropic_reply())
                self.registry.complete([*messages, *suffix], tools, model_id=model, conversation="signing",
                                       epoch=epoch, limits=limits)
                wire = self.server.requests[-1]["wire"]
                self.assertNotIn(b"first.second", wire)
                self.assertNotIn(b"opaque-sample", wire)
                self.assertIn(b'"tool_use_id":"a"', wire.replace(b" ", b""))
                if label == "holistic-page":
                    self.assertNotIn(b"History 0 ", wire)
        self.registry.save({"id": "claude", "context_window": 21_000})
        self.respond(anthropic_reply())
        self.registry.complete([*prefix, *suffix], [TOOL], model_id="claude", conversation="signing",
                               epoch=3, limits=wide)
        self.assertNotIn(b"first.second", self.server.requests[-1]["wire"])

    def test_long_main_turn_moves_complete_groups_out_and_keeps_next_page_stable(self):
        for window in (10_000, 32_768, 128_000):
            with self.subTest(window=window):
                self.save(context_window=window)
                tools = (TOOL, *HISTORY_TOOLS)
                limits = ContextLimits(window, output_tokens=512, hot_cap=5_000)
                request = {"limits": limits, "tools": tools, "conversation": f"long-{window}", "epoch": 0}
                originals = [SYSTEM, {**USER, "locator": "router/messages/1"}]
                for index in range(14):
                    ids = (f"small-{index}", f"large-{index}")
                    originals.append({**assistant_calls(*(call(item) for item in ids)),
                                      "locator": f"router/messages/{index * 3 + 2}"})
                    originals.extend({**result(item, item + "!" * size, readonly=True),
                                      "locator": f"router/messages/{index * 3 + offset}"}
                                     for (item, size, offset) in zip(ids, (10, 700), (3, 4)))
                    self.respond(openai_reply())
                    self.registry.complete(originals, **request)
                    messages = self.messages()
                    call_ids = [item["id"] for msg in messages for item in msg.get("tool_calls", ())]
                    self.assertEqual(call_ids, [msg["tool_call_id"] for msg in messages if msg["role"] == "tool"])
                    self.assertEqual(call_ids[-2:], list(ids))
                self.assertNotIn("large-0", call_ids)
                self.assertIn(USER["content"], [item.get("content") for item in messages])
                self.assertIn("history_read", json.dumps(messages))
                self.assertIn("large-0!", originals[4]["content"])
                # Ending the partly evicted turn must not resurrect its old groups. The next
                # ordinary append uses the previous messages as an exact wire prefix.
                originals += [{"role": "assistant", "content": "Finished the original request."},
                              {"role": "user", "content": "What is next?"}]
                self.respond(openai_reply())
                self.registry.complete(originals, **request)
                page = self.messages()
                self.assertNotIn('"large-0"', json.dumps(page))
                originals += [{"role": "assistant", "content": "Ready."}, {"role": "user", "content": "Continue."}]
                self.respond(openai_reply())
                self.registry.complete(originals, **request)
                self.assertEqual(self.messages()[:len(page)], page)

    def test_signed_continuation_spends_reserve_then_pages_after_completion(self):
        self.save("claude", context_window=12_000, capabilities={"anthropic_cache": False})
        limits = ContextLimits(12_000, output_tokens=2_048, hot_cap=5_100)
        prefix = [SYSTEM, *history(6, 670), USER]
        reply = self._signed_reply(prefix, limits=limits)
        first = self.messages()
        self.assertIn("History 0", json.dumps(first))
        self.assertLessEqual(len(self.server.requests[-1]["wire"]), 12_000 - 3 * 2_048)
        tail = result(content="next-result:" + "z" * 1_900)
        request = {"tools": [TOOL], "limits": limits, "model_id": "claude", "conversation": "signing", "epoch": 3}
        self.respond(sse(native_thinking_frames("next")), kind=STREAM_TYPE)
        second = self.registry.complete([*prefix, reply, tail], **request)
        continued = self.messages()
        self.assertEqual(continued[:len(first)], first)
        self.assertEqual(continued[len(first)]["content"], reply["wire"]["original_content_blocks"])
        self.assertIn("next-result:", json.dumps(continued))
        self.assertGreater(len(self.server.requests[-1]["wire"]), 12_000 - 3 * 2_048)
        self.assertLessEqual(len(self.server.requests[-1]["wire"]) + 2_048, 12_000)
        second_tail = result("next", "second result")
        self.respond(anthropic_reply("Finished tool chain."))
        final = self.registry.complete([*prefix, reply, tail, second, second_tail], **request)
        self.assertEqual(self.messages()[:len(continued)], continued)
        self.assertEqual(self.messages()[len(continued)]["content"], second["wire"]["original_content_blocks"])
        self.respond(anthropic_reply())
        self.registry.complete([*prefix, reply, tail, second, second_tail, final,
                                {"role": "user", "content": "Next question"}], **request)
        self.assertNotIn("History 0", json.dumps(self.messages()))

    def test_signed_work_turn_compacts_before_committing_its_prefix(self):
        self.save("claude", context_window=27_000, max_tokens=6144, capabilities={"anthropic_cache": False})
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        blocks = native_thinking_frames()
        blocks.insert(2, {"type": "content_block_delta", "index": 0,
                          "delta": {"type": "thinking_delta", "thinking": "x" * 3500}})

        def check(value):
            return {"receipt": "complete"}

        for role in ("ticket_planner", "ticket_coder", "side_chat", "coder", "project_intake"):
            with self.subTest(role=role):
                messages = [dict(USER, content="A previous question"),
                            {"role": "assistant", "content": "a" * 17400}, dict(USER)]
                count = len(self.server.requests)
                self.respond(anthropic_reply("Earlier work is recorded."))
                self.respond(sse(blocks), kind=STREAM_TYPE)
                self.respond(anthropic_reply("Continued"))
                loop = AgentLoop(runtime, role, "Check the work.", [tool(check, "check value", ("value",), value="integer")],
                                 messages=messages, purpose=role)
                result = loop.run(model_id="claude", max_turns=4)
                self.assertEqual(result["content"], "Continued")
                self.assertEqual(len(self.server.requests) - count, 3)
                first = self.server.requests[-2]["payload"]["messages"]
                final = self.messages()
                self.assertIn("Earlier work is recorded.", str(first))
                self.assertEqual(first, final[:len(first)])
                self.assertEqual(final[len(first)]["content"][0]["signature"], "first.second")
                self.assertIn("complete", str(final[-1]))

    def test_signed_continuation_rejects_changed_material_and_required_result_over_hard_limit(self):
        self.save("claude", context_window=12_000)
        limits = ContextLimits(12_000, output_tokens=2_048, hot_cap=3_500, error_tokens=64)
        pin = {"role": "system", "content": "Pinned card revision 1", "fixed_kind": "pinned"}
        prefix = [SYSTEM, pin, USER]
        reply = self._signed_reply(prefix, limits=limits)
        request = {"tools": [TOOL], "limits": limits, "model_id": "claude", "conversation": "signing", "epoch": 3}
        before = len(self.server.requests)
        for messages, overrides, category in (
                ([SYSTEM, USER, reply, result()], {}, "signed_context"),
                ([SYSTEM, pin, {**USER, "content": "Another input"}, reply, result()], {}, "signed_context"),
                ([*prefix, reply, result()], {"tools": [{**TOOL, "description": "Changed definition"}]}, "signed_context"),
                ([*prefix, reply, {**result(content="z" * 15_000), "required": True}], {}, "input_overflow")):
            with self.subTest(category=category), self.assertRaises(ProviderError) as failure:
                self.registry.complete(messages, **(request | overrides))
            self.assertEqual(failure.exception.category, category)
            self.assertEqual(len(self.server.requests), before)

    def test_mixed_group_uses_only_original_sources_for_paging(self):
        self.save()
        request = {"tools": [TOOL, *HISTORY_TOOLS], "limits": ContextLimits(20_000, output_tokens=512, hot_cap=800),
                   "conversation": "mixed-group", "epoch": 0}
        first = [{**assistant_calls(call("ordinary"), call("derived")), "locator": "router/messages/call"},
                 {**result("ordinary", "ordinary-original"), "locator": "router/messages/original"},
                 {**result("derived", "derived-copy"), "locator": "router/messages/private-copy", "derived": True,
                  "source_locators": ["router/messages/underlying"]}]
        tail = [{**assistant_calls(call("tail")), "locator": "router/messages/next"},
                {**result("tail", "latest:" + "x" * 5_000), "locator": "router/messages/latest"}]
        originals = [SYSTEM, {**USER, "locator": "router/messages/goal"}, *first, *tail]
        self.respond(openai_reply())
        self.registry.complete(originals, **request)
        wire = json.dumps(self.messages())
        self.assertIn("router/messages/original", wire)
        self.assertIn("router/messages/underlying", wire)
        self.assertNotIn("router/messages/private-copy", wire)
        self.assertNotIn("derived-copy", wire)
        self.assertEqual([item["tool_call_id"] for item in self.messages() if item["role"] == "tool"], ["tail"])
        self.assertEqual(originals[4]["content"], "derived-copy")

    def test_b08_claude_window_stop_is_incomplete_in_json_and_sse(self):
        self.save("claude", max_tokens=2_048)
        stop = "model_context_window_exceeded"
        native = {"type": "tool_use", "id": "must-not-run", "name": "check", "input": {"value": 7}}
        plain = {"role": "assistant", "type": "message", "content": [native], "stop_reason": stop}
        streamed = anthropic_frames([(0, native, [])], stop=stop)
        for kind, response in [(JSON_TYPE, plain), (STREAM_TYPE, sse(streamed))]:
            with self.subTest(kind=kind):
                self.respond(response, kind=kind)
                before = len(self.server.requests)
                with self.assertRaises(ProviderError) as error:
                    self.registry.complete([SYSTEM, USER], [TOOL], model_id="claude")
                self.assertEqual(error.exception.category, "output_incomplete")
                self.assertEqual(error.exception.code, stop)
                self.assertEqual(len(self.server.requests) - before, 1)

    def test_b09_413_repages_by_bytes_and_strict_400_does_not_retry(self):
        self.save()
        limits = ContextLimits(22_000, output_tokens=256, hot_cap=10_000)
        messages = [SYSTEM, *history(), USER]
        self.respond({"error": {"code": "request_too_large", "message": "Byte limit"}}, code=413)
        self.respond(openai_reply())
        self.assertEqual(self.registry.complete(messages, limits=limits)["content"], "OK")
        self.assertEqual(len(self.server.requests), 2)
        first, second = self.server.requests
        self.assertLess(len(second["wire"]), len(first["wire"]))
        self.assertEqual(self.messages(first["payload"])[-1], self.messages(second["payload"])[-1])
        self.respond({"error": {"message": "Byte limit"}}, code=413)
        with self.assertRaises(ProviderError) as error:
            self.registry.complete([USER], limits=limits)
        self.assertEqual(error.exception.category, "request_too_large")
        for failure in (
            {"type": "invalid_request_error", "message": "Invalid signature in thinking block."},
            {"type": "invalid_request_error", "message": "The assistant tool_use ids have no matching tool_result."},
        ):
            with self.subTest(failure=failure):
                before = len(self.server.requests)
                self.respond({"error": failure}, code=400)
                with self.assertRaises(ProviderError) as strict:
                    self.registry.complete(messages, limits=limits)
                self.assertIn(strict.exception.category, {"protocol", "signed_context"})
                self.assertEqual(len(self.server.requests) - before, 1)

    def test_complete_but_invalid_group_can_be_corrected_without_partial_execution(self):
        self.save(streaming=False)
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        dispatched = []

        def check(value):
            dispatched.append(value)
            return {"value": value}

        def response(*calls):
            return {"choices": [{"finish_reason": "tool_calls", "message": {
                "content": "", "role": "assistant",
                "tool_calls": [{"id": name, "type": "function", "function": {
                    "name": "check", "arguments": json.dumps(args)}} for name, args in calls]}}]}

        first = response(("a", {"value": 1}), ("b", {"value": "not a number"}))
        definition = tool(check, "", required=("value",), value="integer")
        self.respond(first)
        with self.assertRaises(ProviderError) as rejected:
            self.registry.complete([USER], [definition.schema])
        self.assertEqual(rejected.exception.code, "invalid_tool_call")
        self.respond(first)
        self.respond(response(("c", {"value": 5})))
        self.respond(openai_reply())
        loop = AgentLoop(runtime, "retry", SYSTEM["content"], [definition])
        loop.record("user", USER["content"])
        self.assertEqual(loop.run(max_turns=3)["status"], "completed")
        self.assertEqual(dispatched, [5])
        sent = self.messages()
        self.assertEqual(sum(row["role"] == "user" for row in sent), 1)
        results = [row for row in sent if row["role"] == "tool"]
        self.assertEqual([r["tool_call_id"] for r in results], ["a", "b", "c"])
        self.assertIn("No calls", results[0]["content"])
        self.assertIn("value must be integer", results[1]["content"])
        self.assertNotIn("not a number", results[1]["content"])

    def test_complete_bad_json_or_unknown_tool_gets_feedback_before_corrected_retry(self):
        self.save(streaming=False)
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        dispatched = []

        def check(value):
            dispatched.append(value)
            return {"value": value}

        def response(identifier, name, arguments):
            return {"choices": [{"finish_reason": "tool_calls", "message": {
                "content": "", "role": "assistant", "tool_calls": [{"id": identifier, "type": "function",
                  "function": {"name": name, "arguments": arguments}}]}}]}

        definition = tool(check, "", required=("value",), value="integer")
        cases = [("check", '{"value":', "column"), ("check", '[]', "JSON object"),
                 ("check", '{"value":4,"value":5}', "unique keys"), ("chek", '{"value":7}', "Closest available")]
        for index, (name, arguments, hint) in enumerate(cases):
            with self.subTest(name=name, bad=arguments):
                self.respond(response("wrong", name, arguments))
                self.respond(response("corrected", "check", '{"value":8}'))
                self.respond(openai_reply())
                loop = AgentLoop(runtime, f"fix-{index}", SYSTEM["content"], [definition])
                loop.record("user", USER["content"])
                self.assertEqual(loop.run(max_turns=3)["status"], "completed")
                wire = self.messages()
                receipts = [row for row in wire if row["role"] == "tool"]
                self.assertEqual([row["tool_call_id"] for row in receipts], ["wrong", "corrected"])
                failure = json.loads(receipts[0]["content"])
                self.assertEqual(failure["code"], "invalid_tool_call")
                self.assertIn(hint, failure["error"])
                self.assertIn("Correct", failure["next_step"])
                self.assertEqual(sum(row["role"] == "user" for row in wire), 1)
                self.assertEqual(dispatched, [8] * (index + 1))

    def test_valid_signed_tool_turn_can_recover_from_a_schema_mistake(self):
        self.save("claude", streaming=False)
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry

        def check(value):
            self.fail("invalid tool arguments were dispatched")

        blocks = [{"type": "thinking", "thinking": "fixture", "signature": "signed-fixture"},
                  {"type": "tool_use", "id": "bad", "name": "check", "input": {"extra": 2}}]
        self.respond({**anthropic_reply(), "content": blocks, "stop_reason": "tool_use"})
        self.respond(anthropic_reply())
        loop = AgentLoop(runtime, "signed-retry", SYSTEM["content"],
                         [tool(check, "", required=("value",), value="integer")])
        loop.record("user", USER["content"])
        self.assertEqual(loop.run(max_turns=2)["status"], "completed")
        sent = self.messages()
        self.assertEqual(sent[-2]["content"], blocks)
        self.assertEqual(sent[-1]["content"][0]["tool_use_id"], "bad")
        self.assertIn("Missing arguments.value", str(sent[-1]))

    def test_b10_abnormal_sse_and_truncated_arguments_cannot_dispatch(self):
        self.save()
        runtime = Runtime(self.root / "runtime")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        dispatched = []

        def check(value):
            dispatched.append(value)
            return {"value": value}

        def frames(arguments):
            return [{"choices": [{
                "delta": {"tool_calls": [{"index": 0, "id": "a", "type": "function",
                                          "function": {"name": "check", "arguments": arguments}}]},
                "finish_reason": "tool_calls",
            }]}]

        responses = [
            sse(frames('{"value":7}')),
            sse(frames('{"value":'), openai_done=True),
            sse(frames('{"value":"wrong"}'), openai_done=True),
        ]
        for index, wire in enumerate(responses):
            scope = f"bad-stream:{index}"
            loop = AgentLoop(runtime, scope, SYSTEM["content"], [
                tool(check, TOOL["description"], required=("value",), value="integer"),
            ])
            loop.record("user", USER["content"])
            expected_attempts = 3 if index == 0 else 1
            for _ in range(expected_attempts):
                self.respond(wire, kind=STREAM_TYPE)
            before = len(self.server.requests)
            with self.subTest(case=index), self.assertRaises(ProviderError) as error:
                loop.run(max_turns=1)
            self.assertIn(error.exception.category, {"output_incomplete", "protocol"})
            self.assertEqual(len(self.server.requests) - before, expected_attempts)
            self.assertEqual(len({request["wire"] for request in self.server.requests[before:]}), 1)
            self.assertEqual(self.last()["tools"][0]["function"]["name"], "check")
            self.assertEqual([row["role"] for row in runtime.store.messages(scope)], ["user"])
        self.assertEqual(dispatched, [])

    def test_b11_capacity_attempts_are_distinct_and_bounded(self):
        self.save()
        self.server.fallback = (400, JSON_TYPE, {"error": {"code": "context_length_exceeded",
                                                          "message": "Input is too long."}})
        limits = ContextLimits(20_000, output_tokens=512, hot_cap=8_000)
        with self.assertRaises(ProviderError) as full:
            self.registry.complete([SYSTEM, *history(12, 420), USER], limits=limits)
        self.assertEqual(full.exception.category, "input_overflow")
        attempts = self.server.requests.copy()
        self.assertEqual(len(attempts), 3)
        hashes = {hashlib.sha256(request["wire"]).digest() for request in attempts}
        self.assertEqual(len(hashes), 3)
        self.assertEqual({self.messages(request["payload"])[-1]["content"] for request in attempts}, {USER["content"]})
        self.assertEqual([len(request["wire"]) for request in attempts],
                         sorted((len(request["wire"]) for request in attempts), reverse=True))
        with self.assertRaises(ProviderError):
            self.registry.complete([USER], limits=limits)
        self.assertEqual(len(self.server.requests) - len(attempts), 1)

    def test_b12_cache_totals_use_actual_weighted_usage(self):
        self.save("claude", max_tokens=2_048)
        self.save()
        self.respond(anthropic_reply(usage={"input_tokens": 11, "cache_read_input_tokens": 2_000,
                                           "cache_creation_input_tokens": 100, "output_tokens": 4}))
        self.respond(openai_reply(usage={"prompt_tokens": 100, "completion_tokens": 9,
                                        "prompt_tokens_details": {"cached_tokens": 50, "cache_write_tokens": 20}}))
        self.respond(openai_reply())
        a = self.registry.complete([USER], model_id="claude")["usage"]
        b = self.registry.complete([USER], model_id="openai")["usage"]
        unknown = self.registry.complete([USER], model_id="openai").get("usage", {})
        self.assertEqual((a["input_tokens"], a["output_tokens"], a["total_tokens"]), (2_111, 4, 2_115))
        self.assertEqual((a["cache_read_input_tokens"], a["cache_creation_input_tokens"]), (2_000, 100))
        self.assertEqual((b["input_tokens"], b["output_tokens"], b["total_tokens"]), (100, 9, 109))
        self.assertEqual(b["cache_read_input_tokens"], 50)
        self.assertEqual((b["uncached_input_tokens"], b["cache_creation_input_tokens"]), (30, 20))
        self.assertIsNone(unknown)
        totals = usage_totals([a, b, unknown])
        self.assertEqual(totals["total_tokens"], 2_224)
        self.assertEqual(totals["input_tokens"], 2_211)
        self.assertEqual(totals["cache_creation_input_tokens"], 120)
        self.assertAlmostEqual(totals["cache_hit_rate"], 2_050 / 2_211)
        self.assertEqual((totals["known_requests"], totals["unknown_requests"]), (2, 1))

    def test_provider_cache_hit_fields_are_counted_once(self):
        self.save()
        for extra in ({}, {"prompt_tokens_details": {"cached_tokens": 3584}}):
            self.respond(openai_reply(usage={"prompt_tokens": 4498, "completion_tokens": 111,
                                            "prompt_cache_hit_tokens": 3584, "prompt_cache_miss_tokens": 914, **extra}))
            usage = self.registry.complete([USER])["usage"]
            self.assertEqual(usage["cache_read_input_tokens"], 3584)
            self.assertEqual(usage["uncached_input_tokens"], 914)
            self.assertAlmostEqual(usage["cache_hit_rate"], 3584 / 4498)

    def test_output_field_fallback_is_learned_for_the_profile(self):
        self.save()
        self.respond({"error": {"code": "unsupported_parameter", "param": "max_completion_tokens"}}, code=400)
        self.respond(openai_reply())
        self.respond(openai_reply())
        self.assertEqual(self.registry.complete([USER])["content"], "OK")
        self.assertEqual(self.registry.complete([USER])["content"], "OK")
        modern, fallback, learned = [request["payload"] for request in self.server.requests]
        self.assertEqual(modern["max_completion_tokens"], fallback["max_tokens"])
        self.assertNotIn("max_completion_tokens", fallback)
        self.assertEqual(fallback, learned)
        self.assertEqual(modern["messages"], fallback["messages"])

    def test_reported_prefix_cost_can_defer_a_soft_page_break_but_never_a_hard_one(self):
        original = {"role": "user", "content": "测" * 1100}
        followup = {"role": "user", "content": "b" * 1200}
        for label, window, usage, revised, keep in (
                ("known", 16000, {"prompt_tokens": 1250}, False, True),
                ("unknown", 16000, None, False, False),
                ("changed", 16000, {"prompt_tokens": 1250}, True, False),
                ("physical", 4700, {"prompt_tokens": 1250}, False, False)):
            with self.subTest(label=label):
                self.save(context_window=window, max_tokens=256, hot_cap=4000)
                self.respond(openai_reply(usage=usage))
                self.registry.complete([SYSTEM, original], conversation=label)
                first = self.messages()
                self.assertEqual(first, [SYSTEM, original])
                self.respond(openai_reply())
                previous = {"role": "user", "content": "改" * 1100, "required": True} if revised else original
                second = self.registry.complete([SYSTEM, previous, followup], conversation=label)
                self.assertEqual(self.messages()[-1], followup)
                self.assertEqual(self.messages()[:len(first)] == first, keep)
                self.assertEqual(second["context"]["truncation_manifest"]["paged"], not keep)
                if revised:
                    self.assertIn({"role": "user", "content": previous["content"]}, self.messages())
                    self.assertNotIn(original, self.messages())
                self.assertLessEqual(len(self.server.requests[-1]["wire"]) + self.last()["max_completion_tokens"],
                                     window)

    def test_same_generated_tool_call_can_use_reported_output_cost_for_soft_paging_only(self):
        earlier = {"role": "user", "content": "Keep these calibration details. " + "a" * 900}
        prefix = [SYSTEM, earlier, {"role": "assistant", "content": "Understood."}, USER]
        generated = "分" * 2200
        for label, output, edited, extra, keep in (
                ("replay", 2300, False, 0, True),
                ("replaced", 2300, True, 0, False),
                ("no-output-usage", None, False, 0, False),
                ("large-fresh-result", 2300, False, 3200, False)):
            with self.subTest(label=label):
                self.save(context_window=24000, max_tokens=3600, hot_cap=5000)
                usage = {"prompt_tokens": 400}
                if output is not None:
                    usage["completion_tokens"] = output
                response = openai_reply("", usage=usage)
                response["choices"][0].update(finish_reason="tool_calls")
                response["choices"][0]["message"].update(reasoning_content=generated, tool_calls=[
                    {"id": "a", "type": "function",
                     "function": {"name": "check", "arguments": '{"value":7}'}}])
                self.respond(response)
                answer = self.registry.complete(prefix, [TOOL], conversation=label)
                before = self.messages()
                replay = {**assistant_calls(call()), "wire": dict(answer["wire"])}
                if edited:
                    replay["wire"]["original_reasoning_content"] = "改" * len(generated)
                self.respond(openai_reply())
                follow = self.registry.complete([*prefix, replay, result(content="7" + "+" * extra)],
                                                [TOOL], conversation=label)
                self.assertEqual(self.messages()[:len(before)] == before, keep)
                self.assertEqual(follow["context"]["truncation_manifest"]["paged"], not keep)
                self.assertEqual(self.messages()[-1]["tool_call_id"], "a")
                self.assertEqual(self.messages()[-2]["reasoning_content"], replay["wire"]["original_reasoning_content"])
                self.assertLessEqual(len(self.server.requests[-1]["wire"]) + self.last()["max_completion_tokens"], 24000)

    def test_hot_history_allowance_comes_after_the_fixed_instructions_for_measured_requests_too(self):
        self.save(context_window=30_000, max_tokens=512, hot_cap=6000)
        system = {"role": "system", "content": "S" * 5000}
        earlier = {"role": "user", "content": "检查参数。" * 300}
        self.respond(openai_reply(usage={"prompt_tokens": 6300}))
        self.registry.complete([system, earlier], conversation="measured-fixed")
        before = self.messages()
        self.respond(openai_reply())
        self.registry.complete([system, earlier, {"role": "user", "content": "F" * 2200}],
                               conversation="measured-fixed")
        self.assertEqual(self.messages()[:len(before)], before)

    def test_output_ceiling_inherits_model_and_clears_at_both_levels_on_the_wire(self):
        runtime = Runtime(self.root / "output-settings")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry
        self.save(context_window=262_144, max_tokens=131_072)
        self.assertIsNone(runtime.advanced_settings()["max_output_tokens"])

        def assert_outbound_output(expected):
            with self.subTest(expected=expected):
                before = len(self.server.requests)
                self.respond(openai_reply())
                self.assertEqual(runtime.complete([SYSTEM, USER], tools=[TOOL], model_id="openai")["content"], "OK")
                self.assertEqual(len(self.server.requests), before + 1)
                self.assertEqual(self.last()["max_completion_tokens"], expected)
                self.assertNotIn("max_tokens", self.last())
                self.assertEqual(self.messages()[-1], USER)

        assert_outbound_output(131_072)
        runtime.set_advanced_settings({"max_output_tokens": 65_536})
        assert_outbound_output(65_536)
        runtime.set_advanced_settings({"max_output_tokens": 180_000})
        assert_outbound_output(131_072)
        runtime.set_advanced_settings({"max_output_tokens": None})
        assert_outbound_output(131_072)
        runtime.set_advanced_settings({"max_output_tokens": 100_000})
        runtime.save_model({"id": "openai", "max_tokens": None})
        assert_outbound_output(100_000)
        runtime.set_advanced_settings({"max_output_tokens": None})
        self.respond(openai_reply())
        response = runtime.complete([SYSTEM, USER], tools=[TOOL], model_id="openai")
        self.assertTrue(response["context"]["truncation_manifest"]["server_default_output"])
        self.assertNotIn("max_completion_tokens", self.last())
        self.assertNotIn("max_tokens", self.last())

    def test_required_output_field_covers_the_explicit_thinking_budget(self):
        self.save("claude", max_tokens=None, thinking_budget=8192, context_window=64_000)
        self.respond(anthropic_reply())
        self.registry.complete([SYSTEM, USER], model_id="claude")
        self.assertEqual(self.last()["max_tokens"], 8192 + ContextLimits.output_tokens)
        self.assertEqual(self.last()["thinking"]["budget_tokens"], 8192)

    def test_output_yields_to_history_and_current_material_that_fit_the_context(self):
        self.save(context_window=65_536, max_tokens=49_152)
        limits = ContextLimits(65_536, output_tokens=49_152, error_tokens=128)
        user = {"role": "user", "content": "MATERIAL|" + "u" * 16_000 + "|END"}
        inputs = [SYSTEM, *history(rounds=12, size=800), user]
        self.respond(openai_reply())
        answer = self.registry.complete(inputs, [TOOL], limits=limits)
        self.assertEqual(answer["content"], "OK")
        self.assertEqual(self.messages(), inputs)
        self.assertEqual(len(self.server.requests), 1)
        sent = self.last()["max_completion_tokens"]
        self.assertLess(sent, limits.output_tokens)
        self.assertEqual(len(self.server.requests[0]["wire"]) + sent + limits.error_tokens, limits.window)
        manifest = answer["context"]["truncation_manifest"]
        self.assertFalse(manifest["paged"])
        self.assertFalse(manifest["current_input_segmented"])

    def test_a_large_current_user_message_is_kept_when_a_smaller_output_can_fit(self):
        self.save(context_window=65_536, max_tokens=49_152)
        user = {"role": "user", "content": "START|" + "u" * 47_000 + "|END"}
        self.respond(openai_reply())
        reply = self.registry.complete([SYSTEM, user])
        self.assertEqual(reply["content"], "OK")
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.messages(), [SYSTEM, user])
        self.assertFalse(reply["context"]["truncation_manifest"]["current_input_segmented"])
        self.assertEqual(len(self.server.requests[0]["wire"]) + self.last()["max_completion_tokens"], 65_536)

    def test_small_openai_windows_use_available_output_after_the_required_messages(self):
        for window, tools in ((4096, ()), (8192, (TOOL,))):
            with self.subTest(window=window, tool_count=len(tools)):
                self.save(context_window=window, max_tokens=4096)
                before = len(self.server.requests)
                self.respond(openai_reply())
                reply = self.registry.complete([SYSTEM, USER], tools)
                self.assertEqual(reply["content"], "OK")
                self.assertEqual(len(self.server.requests), before + 1)
                self.assertEqual(self.messages(), [SYSTEM, USER])
                wire_bytes = len(self.server.requests[-1]["wire"])
                self.assertEqual(self.last()["max_completion_tokens"], min(4096, window - wire_bytes))
                self.assertGreater(self.last()["max_completion_tokens"], 0)

    def test_large_openai_reasoning_continues_a_tool_call_without_rewriting_its_input(self):
        self.save(context_window=262_144, max_tokens=131_072, thinking_mode="enabled", reasoning_effort="max")
        runtime = Runtime(self.root / "long-thinking")
        self.addCleanup(runtime.close)
        runtime.providers = self.registry

        for count in (40_100, 90_100):
            with self.subTest(reasoning_tokens=count):
                before = len(self.server.requests)
                executed = []

                def check(value):
                    executed.append(value)
                    return {"value": value}

                # The endpoint reports synthetic usage. ASCII also exceeds 32K
                # under the gateway's conservative byte estimator.
                reasoning = ("synthetic " * ((count + 9) // 10))[:count]
                deltas = [{"choices": [{"delta": {"reasoning_content": reasoning[pos:pos + 4096]}}]}
                          for pos in range(0, count, 4096)]
                tool_call = {"index": 0, "id": "calculate", "type": "function",
                             "function": {"name": "check", "arguments": '{"value":7}'}}
                deltas.extend([
                    {"choices": [{"delta": {"tool_calls": [tool_call]}, "finish_reason": "tool_calls"}]},
                    {"choices": [], "usage": {"prompt_tokens": 300, "completion_tokens": count + 12,
                                               "completion_tokens_details": {"reasoning_tokens": count}}},
                ])
                self.respond(sse(deltas, openai_done=True), kind=STREAM_TYPE)
                self.respond(openai_reply("Checked."))
                loop = AgentLoop(runtime, f"reasoning-{count}", SYSTEM["content"],
                                 [tool(check, TOOL["description"], required=("value",), value="integer")],
                                 purpose="ticket_coder")
                loop.record("user", USER["content"])
                self.assertEqual(loop.run(model_id="openai", max_turns=2)["content"], "Checked.")
                first, second = [request["payload"] for request in self.server.requests[before:]]
                self.assertEqual(first["max_completion_tokens"], 131_072)
                self.assertEqual(second["max_completion_tokens"], 131_072)
                self.assertEqual(first["reasoning_effort"], "max")
                self.assertEqual(first["tools"], second["tools"])
                self.assertEqual(first["messages"], second["messages"][:len(first["messages"])])
                assistant, receipt = second["messages"][-2:]
                original = assistant["reasoning_content"].encode("utf-8")
                self.assertEqual(len(original), count)
                self.assertEqual(hashlib.sha256(original).digest(), hashlib.sha256(reasoning.encode()).digest())
                self.assertEqual(receipt["tool_call_id"], "calculate")
                self.assertEqual(json.loads(receipt["content"]), {"value": 7})
                self.assertEqual(executed, [7])

    def test_signed_anthropic_reply_cannot_resume_with_changed_output_or_user_input(self):
        self.save("claude-output", context_window=65_536, max_tokens=8_192)
        limits = ContextLimits(65_536, output_tokens=8_192)
        signed = {"model_id": "claude-output", "conversation": "signed-output", "epoch": 0}
        self.respond(sse(native_thinking_frames()), kind=STREAM_TYPE)
        first = self.registry.complete([SYSTEM, USER], [TOOL], limits=limits, **signed)
        trail = [{"role": "assistant", **first}, result()]
        self.assertEqual(self.last()["max_tokens"], 8_192)
        for user, cap in ((USER, 4096), ({**USER, "content": "Changed source."}, 8192)):
            with self.subTest(cap=cap), self.assertRaises(ProviderError) as caught:
                self.registry.complete([SYSTEM, user, *trail], [TOOL],
                                       limits=ContextLimits(65_536, output_tokens=cap), **signed)
            self.assertEqual(caught.exception.category, "signed_context")
            self.assertEqual(len(self.server.requests), 1)
        self.respond(anthropic_reply())
        self.assertEqual(self.registry.complete([SYSTEM, USER, *trail], [TOOL], limits=limits, **signed)["content"], "OK")
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(self.last()["max_tokens"], 8_192)
        blocks = self.messages()[-2]["content"]
        self.assertEqual(blocks[0], {"type": "thinking", "thinking": "", "signature": "first.second"})
        self.assertEqual(blocks[1], {"type": "redacted_thinking", "data": "opaque-sample"})

    def test_counter_priority_calibrates_and_resets_on_profile_change(self):
        self.save()
        revision = self.registry.profile_revision("openai")
        supplier_payloads = []
        local_payloads = []

        def supplier(payload):
            supplier_payloads.append(payload)
            return 30

        def local(payload):
            local_payloads.append(payload)
            return 25

        self.registry.set_token_counters(revision, provider=supplier, local=local)
        prepared = self.registry.prepare("main_chat", revision, [USER])
        self.assertEqual(prepared.input_upper_bound, 30)
        self.assertEqual(supplier_payloads[0]["messages"], [USER])
        self.assertEqual(local_payloads, [])
        self.respond(openai_reply(usage={"prompt_tokens": 42, "completion_tokens": 4}))
        self.registry.send(self.registry.validate(prepared))
        self.assertEqual(self.registry.prepare("main_chat", revision, [USER]).input_upper_bound, 42)
        self.registry.save({"id": "openai", "model": "revised-model"})
        new_revision = self.registry.profile_revision("openai")
        self.assertNotEqual(new_revision, revision)
        fresh = self.registry.prepare("main_chat", new_revision, [USER])
        self.assertEqual(fresh.input_upper_bound, len(fresh.wire_bytes))
        self.registry.set_token_counters(new_revision, provider=lambda payload: None, local=local)
        self.assertEqual(self.registry.prepare("main_chat", new_revision, [USER]).input_upper_bound, 25)
        self.assertEqual(len(local_payloads), 1)

    def test_measured_prefix_reused_only_for_the_same_short_session_and_wire(self):
        self.save()
        revision = self.registry.profile_revision("openai")
        goal = dict(USER, content="Compare the following arrays. " * 220)
        scope = {"conversation": "work:c", "epoch": 3}
        self.respond(openai_reply(usage={"prompt_tokens": 950, "completion_tokens": 4}))
        self.registry.complete([SYSTEM, goal], tools=[TOOL], purpose="ticket_coder", **scope)
        next_turn = [SYSTEM, goal, {"role": "assistant", "content": "OK"}, USER]

        def measure(*, purpose="ticket_coder", messages=next_turn, tools=(TOOL,), **overrides):
            return self.registry.prepare(purpose, revision, messages, tools=tools, **{**scope, **overrides})

        measured = measure()
        self.assertGreater(measured.input_upper_bound, 950)
        self.assertLess(measured.input_upper_bound, 1200)
        for changed in (measure(epoch=4), measure(conversation="work:d"), measure(purpose="ticket_planner"),
                        measure(purpose="main_chat"), measure(tools=()), measure(messages=next_turn[:1] + next_turn[2:]),
                        measure(messages=[dict(SYSTEM, content="new rule"), *next_turn[1:]])):
            self.assertEqual(changed.input_upper_bound, len(changed.wire_bytes))
        self.registry.save({"id": "openai", "api_key": "rotated-fixture-key"})
        changed = self.registry.prepare("ticket_coder", "openai", next_turn, tools=[TOOL], **scope)
        self.assertEqual(changed.input_upper_bound, len(changed.wire_bytes))

    def test_messages_summary_does_not_spend_the_ordinary_thinking_allowance(self):
        self.save("claude", max_tokens=None, thinking_budget=8192)
        self.respond(anthropic_reply())
        self.registry.complete([SYSTEM, USER], purpose="ticket_planner")
        self.assertEqual(self.last()["max_tokens"], 4096 + 8192)
        self.assertEqual(self.last()["thinking"], {"type": "enabled", "budget_tokens": 8192})
        self.respond(anthropic_reply())
        self.registry.complete([SYSTEM, USER], purpose="compact", limits=ContextLimits(20000, output_tokens=2048))
        self.assertEqual(self.last()["max_tokens"], 2048)
        self.assertNotIn("thinking", self.last())
        self.respond(anthropic_reply())
        self.registry.complete([SYSTEM, USER], purpose="ticket_coder")
        self.assertEqual(self.last()["thinking"]["budget_tokens"], 8192)

    def test_b13_main_chat_has_no_recursive_summary_request(self):
        self.save()
        self.respond({"error": {"code": "context_length_exceeded"}}, code=400)
        self.respond(openai_reply())
        with patch.object(self.registry, "prepare", wraps=self.registry.prepare) as prepare:
            reply = self.registry.complete([SYSTEM, *history(12, 420), USER],
                                           limits=ContextLimits(18_000, output_tokens=512, hot_cap=8_000),
                                           purpose="main_chat", conversation="main")
        self.assertEqual(reply["content"], "OK")
        self.assertEqual(len(self.server.requests), 2)
        self.assertTrue(all(entry.args[0] == "main_chat" for entry in prepare.call_args_list))

    def test_b14_side_compact_and_other_purposes_use_one_gate(self):
        self.save()
        limits = ContextLimits(20_000, output_tokens=256, hot_cap=6_000)
        original = [SYSTEM, *history(20, 100), USER]
        for row in original:
            if row["role"] == "assistant":
                row["content"] += "a" * 710
        inner = []
        recursive_dispatches = []

        def reject_recursion(*args, **kwargs):
            recursive_dispatches.append(True)
            raise RuntimeError("A compact invoked itself")

        def complete(messages, **kwargs):
            inner.append(compact_side_chat(
                original, reject_recursion,
                limits=limits, estimate=estimate,
            ))
            return self.registry.complete(messages, **kwargs)

        self.respond(openai_reply("Side discussion summary."))
        with patch.object(self.registry, "prepare", wraps=self.registry.prepare) as prepare:
            compacted = compact_side_chat(original, complete, limits=limits, estimate=estimate)
        self.assertEqual(compacted["summary"], "Side discussion summary.")
        self.assertEqual(compacted["messages"][-1]["content"], USER["content"])
        self.assertEqual(len(inner), 1)
        self.assertEqual(recursive_dispatches, [])
        self.assertTrue(inner[0]["reduced"])
        self.assertIsNone(inner[0]["summary"])
        self.assertEqual([entry.args[0] for entry in prepare.call_args_list], ["compact"])
        self.assertLess(len(self.server.requests[-1]["wire"]) + 256, 20_000)

        self.respond({"error": {"message": "compact model unavailable", "type": "invalid_request_error"}}, code=400)
        before = len(self.server.requests)
        fallback = compact_side_chat(original, complete, limits=limits, estimate=estimate)
        self.assertTrue(fallback["reduced"])
        self.assertEqual(fallback["messages"][-1]["content"], USER["content"])
        self.assertEqual(len(self.server.requests) - before, 1)

        for purpose in ("distill", "ticket_planner"):
            with self.subTest(purpose=purpose):
                self.respond(openai_reply())
                with patch.object(self.registry, "prepare", wraps=self.registry.prepare) as prepare:
                    self.registry.complete(original, purpose=purpose, limits=limits)
                self.assertEqual([entry.args[0] for entry in prepare.call_args_list], [purpose])
                self.assertLess(len(self.server.requests[-1]["wire"]) + 256, 20_000)
        seen = len(self.server.requests)
        with self.assertRaises((ProviderError, TypeError, ValueError)):
            self.registry.send([SYSTEM, USER])
        self.assertEqual(len(self.server.requests), seen)


if __name__ == "__main__":
    unittest.main()
