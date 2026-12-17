"""Exercise main-chat thinking from real loopback model frames through the public API."""

import json
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from ascendfirst.server import TOKEN_HEADER

if __package__:
    from . import test_chat_stream as stream_cases
    from .test_providers_and_context import anthropic_frames, sse
    from .test_server import WorkspaceCase
else:
    import test_chat_stream as stream_cases
    from test_providers_and_context import anthropic_frames, sse
    from test_server import WorkspaceCase


THINKING_PAGE = "?activity=1&thinking=1"


def delta(*, stop=None, **fields):
    return {"choices": [{"index": 0, "delta": fields, "finish_reason": stop}]}


def tool_delta(name, **arguments):
    return delta(tool_calls=[{"id": "call-fixture", "index": 0, "type": "function",
                             "function": {"name": name, "arguments": json.dumps(arguments)}}])


class StreamingModelPeer(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        wire = self.rfile.read(int(self.headers["Content-Length"]))
        with self.server.guard:
            self.server.captures.append((self.path, wire))
            response = self.server.scripts.popleft() if self.server.scripts else None
        if response is None:
            self.send_error(400, "Unexpected fixture model request")
            return
        segments = [(gate, chunk.encode()) for gate, chunk in response]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(sum(len(chunk) for _, chunk in segments)))
        self.send_header("Retry-After", "0")
        self.end_headers()
        try:
            for gate, chunk in segments:
                if gate is not None and not gate.wait(8):
                    return
                self.wfile.write(chunk)
                self.wfile.flush()
        except ConnectionError:
            # Stopping the work can close the upstream connection before the gated frame arrives.
            return


class ChatThinkingTests(WorkspaceCase):
    gate = stream_cases.ChatStreamTests.gate
    open_stream = stream_cases.ChatStreamTests.open_stream
    page = stream_cases.ChatStreamTests.page
    stored = stream_cases.ChatStreamTests.stored
    stream_body = stream_cases.ChatStreamTests.stream_body

    def setUp(self):
        super().setUp()
        self.peer = ThreadingHTTPServer(("127.0.0.1", 0), StreamingModelPeer)
        self.peer.scripts = deque()
        self.peer.captures = []
        self.peer.guard = threading.Lock()
        worker = threading.Thread(target=self.peer.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.peer.server_close)
        self.addCleanup(self.peer.shutdown)

    def model(self, protocol="openai_compatible", **options):
        self.runtime.providers.save({"id": "fixture", "model": "fixture-model", "protocol": protocol,
                                     "base_url": f"http://127.0.0.1:{self.peer.server_port}/v1",
                                     "streaming": True, **options})

    def script(self, first, *continuations):
        with self.peer.guard:
            self.peer.scripts.append([(None, first), *continuations])

    def active(self, turn_id, field, previous=None):
        def snapshot():
            active = self.page(THINKING_PAGE)["active_turn"] or {}
            return active if active.get("id") == turn_id else {}

        return self.wait_until(snapshot, lambda item: item.get(field) and item[field] != previous)

    def finish(self, turn_id, status="completed"):
        return self.wait_until(lambda: self.page(THINKING_PAGE), lambda page:
                               (page["turn"] or {}).get("id") == turn_id and page["turn"]["status"] == status)

    def assert_legacy_hides(self, *fragments):
        for query in ("", "?thinking=1", "?activity=1", "?activity=1&thinking=0"):
            with self.subTest(query=query):
                page = self.page(query)
                self.assertNotIn("thinking", page)
                self.assertNotIn("thinking_stream_id", page["active_turn"] or {})
                self.assert_hidden(page, *fragments)

    def assert_hidden(self, value, *fragments):
        serialized = json.dumps(value, ensure_ascii=False)
        for fragment in fragments:
            self.assertNotIn(fragment, serialized)

    def test_openai_separate_streams_and_tool_only_thinking_replay(self):
        first, thought, text = "先确认有哪些工程。", "现在可以回答。", "已确认工程。"
        invoke, complete = self.gate(), self.gate()
        self.model()
        self.script(sse([delta(reasoning_content=first)]),
                    (invoke, sse([tool_delta("list_projects"), delta(stop="tool_calls")], openai_done=True)))
        self.script(sse([delta(reasoning_content=thought), delta(content="[[AF_FINAL]]\r\n" + text)]),
                    (complete, sse([delta(stop="stop")], openai_done=True)))
        cursor = self.runtime.events.cursor()
        turn_id = self.submit("List my projects", "thinking-rounds")["turn_id"]
        active = self.active(turn_id, "thinking_stream_id")
        first_id = active["thinking_stream_id"]
        self.assertNotIn("stream_id", active)
        self.assertEqual(self.page(THINKING_PAGE)["thinking"], [])
        self.assert_legacy_hides(first, first_id)
        path = f"/api/chat/stream?id={first_id}"
        self.request("GET", path, status=403)
        self.request("GET", path, status=403, headers={TOKEN_HEADER: "wrong-token"})
        with self.open_stream(first_id) as stream:
            self.assertEqual(stream.read(len(first.encode())), first.encode())
            invoke.set()
            self.assertEqual(stream.read(), b"")

        active = self.active(turn_id, "stream_id")
        thought_id = active["thinking_stream_id"]
        answer_id = active["stream_id"]
        self.assertEqual(len({first_id, thought_id, answer_id}), 3)
        self.assertEqual(active["stream_phase"], "final")
        current = self.page(THINKING_PAGE)
        self.assertEqual([row["role"] for row in current["messages"]], ["user"])
        self.assertEqual([[item["text"] for item in turn["items"]] for turn in current["thinking"]], [[first]])
        self.assertEqual(current["timeline"][0]["steps"][0]["name"], "list_projects")
        with self.open_stream(thought_id) as reasoning, self.open_stream(answer_id) as answer:
            self.assertEqual(reasoning.read(len(thought.encode())), thought.encode())
            self.assertEqual(answer.read(len(text.encode())), text.encode())
            complete.set()
            self.assertEqual(reasoning.read(), b"")
            self.assertEqual(answer.read(), b"")

        page = self.finish(turn_id)
        user, answer = page["messages"]
        self.assertEqual(answer["content"], text)
        items = page["thinking"][0]["items"]
        self.assertEqual([item["text"] for item in items], [first, thought])
        self.assertLess(items[0]["id"], current["timeline"][0]["steps"][0]["id"])
        self.assertEqual(items[1]["id"], answer["id"])
        older = self.page(THINKING_PAGE + f"&after={user['id']}")
        self.assertEqual(older["thinking"], page["thinking"])
        self.assert_legacy_hides(first, thought)
        self.assert_hidden(self.runtime.events.read(after=cursor), first, thought, first_id, thought_id)
        self.assertEqual(self.stream_body(first_id), b"")
        continuation = json.loads(self.peer.captures[1][1])["messages"]
        self.assertEqual(next(message for message in continuation if message.get("tool_calls"))["reasoning_content"], first)

        reset = self.request("POST", "/api/chat/reset")
        self.assertNotEqual(reset["epoch"], page["epoch"])
        self.assertEqual(self.page(THINKING_PAGE)["thinking"], [])

    def test_anthropic_only_plain_thinking_leaves_provider_blocks_private(self):
        prefix, tail, text = "Check ", "the sources.", "Answer from sources."
        signature, encrypted = "fixture-native-signature", "fixture-opaque-thinking"
        frames = anthropic_frames([
            (0, {"type": "thinking", "thinking": prefix, "signature": ""}, [
                {"type": "thinking_delta", "thinking": tail}, {"type": "signature_delta", "signature": signature},
            ]),
            (1, {"type": "redacted_thinking", "data": encrypted}, []),
            (2, {"type": "text", "text": text}, []),
        ], stop="end_turn")
        complete = self.gate()
        self.model("anthropic", thinking_mode="on", thinking_budget=1024, max_tokens=2048)
        self.script(sse(frames[:-1]), (complete, sse(frames[-1:])))
        turn_id = self.submit("Review sources", "anthropic-thinking")["turn_id"]
        active = self.active(turn_id, "stream_id")
        with self.open_stream(active["thinking_stream_id"]) as reasoning, self.open_stream(active["stream_id"]) as answer:
            self.assertEqual(reasoning.read(len(prefix + tail)), (prefix + tail).encode())
            self.assertEqual(answer.read(len(text)), text.encode())
            complete.set()
            self.assertEqual(reasoning.read(), b"")
            self.assertEqual(answer.read(), b"")
        page = self.finish(turn_id)
        self.assertEqual(page["thinking"][0]["items"], [{"id": page["messages"][-1]["id"], "text": prefix + tail}])
        self.assertEqual(page["messages"][-1]["content"], text)
        self.assert_hidden(page, signature, encrypted, "original_content_blocks", "reasoning_content")
        self.assert_legacy_hides(prefix + tail, signature, encrypted)
        stored = json.dumps(self.stored(turn_id))
        self.assertIn(signature, stored)
        self.assertIn(encrypted, stored)

    def test_disconnect_retry_and_stop_retire_both_streams(self):
        discarded, current, late = "Thinking before retry.", "Second attempt thought.", "Late thinking after stop."
        retry, finish = self.gate(), self.gate()
        self.model()
        self.script(sse([delta(reasoning_content=discarded, content="First draft.")]),
                    (retry, ": incomplete attempt\r\n\r\n"))
        self.script(sse([delta(reasoning_content=current, content="Retry draft.")]),
                    (finish, sse([delta(reasoning_content=late), delta(stop="stop")], openai_done=True)))
        turn_id = self.submit("Retry then stop", "thinking-retry")["turn_id"]
        first = self.active(turn_id, "stream_id")
        for _ in range(2):
            with self.open_stream(first["thinking_stream_id"]) as stream:
                self.assertEqual(stream.read(len(discarded)), discarded.encode())
        with self.open_stream(first["thinking_stream_id"]) as obsolete:
            self.assertEqual(obsolete.read(len(discarded)), discarded.encode())
            retry.set()
            second = self.active(turn_id, "stream_id", previous=first["stream_id"])
            self.assertEqual(obsolete.read(), b"")
        self.assertNotEqual(first["thinking_stream_id"], second["thinking_stream_id"])
        for stream_id in (first["stream_id"], first["thinking_stream_id"]):
            self.assertEqual(self.stream_body(stream_id), b"")
        self.assertEqual(self.peer.captures[0], self.peer.captures[1])

        with self.open_stream(second["thinking_stream_id"]) as stream:
            self.assertEqual(stream.read(len(current)), current.encode())
            self.assertTrue(self.request("POST", "/api/chat/stop", {"turn_id": turn_id})["stopping"])
            self.assertEqual(stream.read(), b"")
        finish.set()
        page = self.finish(turn_id, "interrupted")
        self.assertEqual(page["thinking"], [])
        self.assertEqual([row["role"] for row in self.stored(turn_id)], ["user"])
        self.assert_hidden(page, discarded, current, late)
        for stream_id in (second["stream_id"], second["thinking_stream_id"]):
            self.assertEqual(self.stream_body(stream_id), b"")

    def test_stopped_tool_only_thought_is_replayed_after_the_user_message(self):
        thought = "Read the message that began this task."
        finish = self.gate()
        self.model()
        self.script(sse([delta(reasoning_content=thought), tool_delta("list_user_messages"), delta(stop="tool_calls")],
                        openai_done=True))
        self.script(sse([delta(content="Late fixture reply.")]), (finish, sse([delta(stop="stop")], openai_done=True)))
        turn_id = self.submit("Check my request", "stopped-thought-replay")["turn_id"]
        self.wait_until(lambda: len(self.peer.captures), lambda size: size == 2)
        active = self.page("?activity=1")
        user, = active["messages"]
        self.assertEqual(user["role"], "user")
        self.assertEqual(active["timeline"], [])
        self.assertTrue(self.request("POST", "/api/chat/stop", {"turn_id": turn_id})["stopping"])
        finish.set()
        completed = self.finish(turn_id, "interrupted")
        result = self.page(THINKING_PAGE + f"&after={user['id']}")
        self.assertIsNone(result["active_turn"])
        self.assertEqual(result["messages"], [])
        self.assertEqual(result["timeline"], [])
        self.assertEqual(result["thinking"], completed["thinking"])
        self.assertEqual([item["text"] for item in result["thinking"][0]["items"]], [thought])
        self.request("POST", "/api/chat/reset")
        self.assertEqual(self.page(THINKING_PAGE + f"&after={user['id']}")["thinking"], [])

    def test_stream_redacts_a_configured_credential_split_across_frames(self):
        fragment_a, fragment_b = "fixture-credential-", "never-public"
        secret = fragment_a + fragment_b
        continue_stream, stop = self.gate(), self.gate()
        self.model(api_key=secret)
        self.script(sse([delta(reasoning_content="Prefix " + fragment_a)]),
                    (continue_stream, sse([delta(reasoning_content=fragment_b + " suffix.")])),
                    (stop, sse([delta(content="Response"), delta(stop="stop")], openai_done=True)))
        turn_id = self.submit("Use a test fixture", "thinking-credential")["turn_id"]
        stream_id = self.active(turn_id, "thinking_stream_id")["thinking_stream_id"]
        with self.open_stream(stream_id) as stream:
            self.assertEqual(stream.read(len("Prefix ")), b"Prefix ")
            continue_stream.set()
            self.assertEqual(stream.read(len("[redacted] suffix.")), b"[redacted] suffix.")
            stop.set()
            self.assertEqual(stream.read(), b"")
        page = self.finish(turn_id, "failed")
        self.assertEqual(page["thinking"], [])
        self.assert_hidden([page, self.stored(turn_id)], fragment_a, fragment_b)

    def test_private_environment_read_does_not_publish_followup_thinking(self):
        private = "fixture secret environment method"
        self.model()
        method = {"target_id": "saved:fixture", "id": "fixture", "version": 1, "digest": "fixture-digest",
                  "method": private}
        reader = patch.object(self.runtime.environments, "read_method", return_value=method)
        reader.start()
        self.addCleanup(reader.stop)
        finish = self.gate()
        self.script(sse([tool_delta("read_environment_method", target_id=method["target_id"]), delta(stop="tool_calls")],
                        openai_done=True))
        self.script(sse([delta(reasoning_content=private, content="The method was checked.")]),
                    (finish, sse([delta(stop="stop")], openai_done=True)))
        turn_id = self.submit("Check the environment method", "thinking-private-method")["turn_id"]
        self.wait_until(lambda: len(self.peer.captures), lambda size: size == 2)
        self.assertIn(private.encode(), self.peer.captures[1][1])
        self.assertNotIn("thinking_stream_id", self.page(THINKING_PAGE)["active_turn"])
        finish.set()
        page = self.finish(turn_id)
        self.assertEqual(page["thinking"], [])
        self.assertEqual(page["messages"][-1]["content"], "The method was checked.")
        self.assert_hidden(page, private)
