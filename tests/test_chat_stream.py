"""HTTP and persistence boundaries for ephemeral main-chat previews."""

import http.client
import json
import threading
from contextlib import closing, contextmanager

from ascendfirst.server import TOKEN_HEADER

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class ChatStreamTests(WorkspaceCase):
    def gate(self):
        event = threading.Event()
        self.addCleanup(event.set)
        return event

    @staticmethod
    def wait_for(event):
        if not event.wait(12):
            raise TimeoutError("The test did not release the model fixture")

    def page(self, query=""):
        return self.request("GET", "/api/chat/messages" + query)

    def stream_id(self, turn_id, previous=None):
        def active_stream():
            active = self.page("?activity=1")["active_turn"] or {}
            return active.get("stream_id") if active.get("id") == turn_id else None

        return self.wait_until(active_stream, lambda stream: stream and stream != previous)

    def stream_body(self, stream_id):
        return self.request("GET", f"/api/chat/stream?id={stream_id}", raw=True,
                            headers={TOKEN_HEADER: self.token})

    @contextmanager
    def open_stream(self, stream_id):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        with closing(connection):
            connection.request("GET", f"/api/chat/stream?id={stream_id}", headers={TOKEN_HEADER: self.token})
            with connection.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Content-Type"), "text/plain; charset=utf-8")
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                yield response

    def stored(self, turn_id):
        return self.runtime.store.query("SELECT role,body FROM messages WHERE turn_id=? ORDER BY seq", (turn_id,))

    def test_first_public_answer_chunk_carries_phase_without_showing_the_cue(self):
        header, start, finish = self.gate(), self.gate(), self.gate()
        written, release = self.gate(), self.gate()
        prefix = "[[AF_FINAL]]\r\n"
        calls = []

        emit = self.runtime.events.emit

        def pause_after_write(event, payload=None, ticket_id=None):
            if event == "agent.message" and payload.get("content") == "已核对工程。":
                written.set()
                self.wait_for(release)
            return emit(event, payload, ticket_id)

        self.runtime.events.emit = pause_after_write

        def complete(messages, *, text_observer, **_options):
            calls.append(messages[-1]["role"])
            if len(calls) == 1:
                return {"content": "先查看可用工程。", "tool_calls": [
                    {"id": "list", "name": "list_projects", "arguments": {}}]}
            text_observer(None)
            for char in prefix:
                text_observer(char)
            header.set()
            self.wait_for(start)
            text_observer("已核对")
            self.wait_for(finish)
            return {"content": prefix + "已核对工程。"}

        self.runtime.providers.complete = complete
        turn = self.submit("List projects", "phase-split")["turn_id"]
        self.wait_for(header)
        page = self.page("?activity=1")
        self.assertNotIn("stream_id", page["active_turn"])
        self.assertEqual(page["messages"][-1]["phase"], "commentary")
        self.assertEqual(page["timeline"][0]["steps"][0]["name"], "list_projects")
        start.set()
        identity = self.stream_id(turn)
        with self.open_stream(identity) as response:
            self.assertEqual(self.page("?activity=1")["active_turn"]["stream_phase"], "final")
            self.assertNotIn("stream_phase", self.page()["active_turn"])
            self.assertEqual(response.read(len("已核对".encode())), "已核对".encode())
            finish.set()
            self.wait_for(written)
            transition = self.page("?activity=1")
            self.assertEqual(transition["messages"][-1]["phase"], "final")
            self.assertNotIn("stream_id", transition["active_turn"])
            release.set()
            self.assertEqual(response.read(), b"")
        page = self.wait_until(lambda: self.page("?activity=1"), lambda value: value["turn"]["status"] == "completed")
        self.assertEqual([(row["phase"], row["content"]) for row in page["messages"] if row["role"] == "assistant"],
                         [("commentary", "先查看可用工程。"), ("final", "已核对工程。")])
        self.assertEqual(calls, ["user", "tool"])
        self.assertNotIn("AF_FINAL", json.dumps([page, self.stored(turn)]))

    def test_retry_drops_answer_phase_and_preserves_an_ordinary_bracketed_first_line(self):
        retry, finish = self.gate(), self.gate()
        literal = "[[AF_FINAL]] should remain literal\n[[AF_FINAL]]\nexample"

        def complete(_messages, *, text_observer, **_options):
            text_observer("[[AF_FINAL]]\nDiscard this text")
            self.wait_for(retry)
            text_observer(None)
            text_observer(literal[:12])
            text_observer(literal[12:])
            self.wait_for(finish)
            return {"content": literal}

        self.runtime.providers.complete = complete
        turn = self.submit("Retain Markdown", "phase-retry")["turn_id"]
        first = self.stream_id(turn)
        self.assertEqual(self.page("?activity=1")["active_turn"]["stream_phase"], "final")
        retry.set()
        with self.open_stream(self.stream_id(turn, first)) as stream:
            self.assertNotIn("stream_phase", self.page("?activity=1")["active_turn"])
            self.assertEqual(stream.read(len(literal.encode())), literal.encode())
            finish.set()
        page = self.wait_until(self.page, lambda value: value["turn"]["status"] == "completed")
        self.assertEqual(page["messages"][-1]["content"], literal)

    def test_opt_in_and_authenticated_reconnect_do_not_persist_split_preview(self):
        self.runtime.providers.save({"id": "fixture", "model": "fixture", "base_url": "http://127.0.0.1:9/v1",
                                     "api_key": "test-only-preview-secret"})
        prefix = "临时草稿：".encode()
        continuation = "[redacted]，仍在草拟。".encode()
        next_chunk, finish = self.gate(), self.gate()

        def complete(_messages, *, text_observer, **_options):
            text_observer(None)
            text_observer("临时草稿：test-only-")
            self.wait_for(next_chunk)
            text_observer("preview-secret，仍在草拟。")
            self.wait_for(finish)
            return {"content": "这是正式答复。"}

        self.runtime.providers.complete = complete
        cursor = self.runtime.events.cursor()
        turn_id = self.submit("Draft privately until the reply is ready", "preview-reconnect")["turn_id"]
        identity = self.stream_id(turn_id)
        for query in ("", "?activity=0", "?activity=1&before=1"):
            with self.subTest(query=query):
                page = self.page(query)
                self.assertEqual(page["active_turn"]["id"], turn_id)
                self.assertNotIn("stream_id", page["active_turn"])
                self.assertNotIn("临时草稿", json.dumps(page, ensure_ascii=False))

        path = f"/api/chat/stream?id={identity}"
        self.request("GET", path, status=403)
        self.request("GET", path, status=403, headers={TOKEN_HEADER: "wrong"})
        with self.open_stream(identity) as response:
            self.assertEqual(response.read(len(prefix)), prefix)

        with self.open_stream(identity) as response:
            self.assertEqual(response.read(len(prefix)), prefix)
            next_chunk.set()
            self.assertEqual(response.read(len(continuation)), continuation)
            self.assertEqual([row["role"] for row in self.stored(turn_id)], ["user"])
            self.assertEqual([row["role"] for row in self.page("?activity=1")["messages"]], ["user"])
            self.assertEqual(self.page("?activity=1")["active_turn"]["stream_id"], identity)
            finish.set()
            self.assertEqual(response.read(), b"")

        self.wait_until(self.page, lambda page: page["turn"]["status"] == "completed")
        self.assertEqual([row["content"] for row in self.page()["messages"] if row["role"] == "assistant"],
                         ["这是正式答复。"])
        self.assertEqual(self.stream_body(identity), b"")
        events = self.runtime.events.read(after=cursor)
        self.assertTrue(any(event["payload"].get("reason") == "preview" for event in events))
        serialized = json.dumps({"events": events, "messages": self.stored(turn_id)}, ensure_ascii=False)
        for transient in (identity, "临时草稿", "仍在草拟", "test-only-", "preview-secret"):
            self.assertNotIn(transient, serialized)

    def test_retry_replaces_the_stream_and_cancel_discards_late_text(self):
        retry, return_after_stop = self.gate(), self.gate()
        first, second = "Discarded draft.", "Retry draft."

        def complete(_messages, *, text_observer, **_options):
            text_observer(first)
            self.wait_for(retry)
            text_observer(None)
            text_observer(second)
            self.wait_for(return_after_stop)
            text_observer("Late cancelled chunk.")
            return {"content": "Late cancelled reply."}

        self.runtime.providers.complete = complete
        turn_id = self.submit("Replace the provisional response", "preview-retry")["turn_id"]
        old_id = self.stream_id(turn_id)
        with self.open_stream(old_id) as obsolete:
            self.assertEqual(obsolete.read(len(first)), first.encode())
            retry.set()
            new_id = self.stream_id(turn_id, previous=old_id)
            self.assertEqual(obsolete.read(), b"")
        self.assertEqual(self.stream_body(old_id), b"")

        with self.open_stream(new_id) as current:
            self.assertEqual(current.read(len(second)), second.encode())
            self.assertTrue(self.request("POST", "/api/chat/stop", {"turn_id": turn_id})["stopping"])
            self.assertEqual(current.read(), b"")
        self.assertNotIn("stream_id", self.page("?activity=1")["active_turn"])
        return_after_stop.set()
        self.wait_until(self.page, lambda page: page["turn"]["status"] == "interrupted")
        self.assertEqual(self.stream_body(new_id), b"")
        self.assertEqual([row["role"] for row in self.stored(turn_id)], ["user"])
