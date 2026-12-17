import json
import time
import unittest
from collections import deque
from http.client import HTTPResponse
from io import BufferedReader, RawIOBase
from unittest.mock import patch

from ascendfirst import providers
from ascendfirst.provider_sse import event_data


_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nConnection: close\r\n"
_REQUEST = b'{"messages":[{"role":"system","content":"stable input"}]}'


def frame(event, *, name=None, ending=b"\n"):
    payload = event if isinstance(event, bytes) else json.dumps(event, ensure_ascii=False).encode("utf-8")
    field = b"event: " + name + ending if name is not None else b""
    return field + b"data: " + payload + ending * 2


class SocketReader(RawIOBase):
    def __init__(self, stream):
        self.stream = stream

    def readable(self):
        return True

    def readinto(self, target):
        return self.stream.recv_into(target)


class FixtureSocket:
    def __init__(self, *chunks):
        self.chunks = deque(chunks)

    def makefile(self, mode):
        return BufferedReader(SocketReader(self))

    def settimeout(self, timeout):
        pass

    def recv_into(self, target):
        if not self.chunks:
            return 0
        data = self.chunks.popleft()
        if isinstance(data, Exception):
            raise data
        size = min(len(target), len(data))
        target[:size] = data[:size]
        if size < len(data):
            self.chunks.appendleft(data[size:])
        return size


class Preview:
    def __init__(self):
        self.visible = []
        self.thought = []

    def __call__(self, text):
        self.visible.append(text)

    def thinking(self, text):
        self.thought.append(text)


class ProviderSSETests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.usage = []

    def request(self, *streams, protocol="openai_compatible", observer=None, cancel=None):
        sockets = deque(streams)
        requests = self.requests

        class FixtureConnection:
            response_class = HTTPResponse

            def __init__(self, host, port, timeout):
                self.sock = sockets.popleft()

            def connect(self):
                pass

            def request(self, method, path, body, headers):
                requests.append((path, body))

            def getresponse(self):
                response = self.response_class(self.sock, method="POST")
                response.begin()
                return response

            def close(self):
                pass

        budget = providers._DispatchBudget(time.monotonic() + 5, cancel=cancel, text_observer=observer,
                                           usage_observer=self.usage.append)
        with (patch.object(providers, "HTTPConnection", FixtureConnection),
              patch.object(providers, "_retry_delay", return_value=0)):
            return providers._request({"protocol": protocol, "base_url": "http://fixture.invalid/v1"},
                                      None, _REQUEST, budget)

    def test_eventsource_frame_decoding_at_every_byte_boundary(self):
        wire = (b"\xef\xbb\xbfevent: sample\r\n: comment\rdata: one\r\ndata\r\n"
                b"data: \xe4\xb8\xad\x0b two\n\r\nid: ignored\nretry: 21\n\n"
                b"data: last\r\rdata: incomplete\n")
        expected = [(b"sample", b"one\n\n\xe4\xb8\xad\x0b two"), (b"", b"last")]
        for split in range(len(wire) + 1):
            with self.subTest(split=split):
                self.assertEqual(list(event_data([wire[:split], wire[split:]])), expected)
        self.assertEqual(list(event_data(bytes([byte]) for byte in wire)), expected)

    def test_openai_displays_cr_only_frames_and_stops_before_another_network_read(self):
        preview = Preview()
        content = frame({"choices": [{"index": 0, "delta": {"content": "中文", "reasoning": "hidden"}}]}, ending=b"\r")
        finish = frame({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, ending=b"\r")
        usage = frame({"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}}, ending=b"\r")
        index = content.index("中".encode()) + 1
        stream = FixtureSocket(_HEAD + b"\r\n", b"\xef", b"\xbb\xbfdata:\r\r", content[:index], content[index:],
                               finish, usage, frame(b"[DONE]", ending=b"\r"), AssertionError("unexpected extra read"))
        result = self.request(stream, observer=preview)
        self.assertEqual(preview.visible, [None, "中文"])
        self.assertEqual(preview.thought, ["hidden"])
        self.assertEqual(result["choices"][0]["message"], {
            "content": "中文", "reasoning_content": "hidden", "tool_calls": [],
        })
        self.assertEqual(self.usage, [{"input_tokens": 7, "output_tokens": 2, "total_tokens": 9}])

    def test_anthropic_uses_named_events_and_keeps_the_signed_thinking_block(self):
        preview = Preview()
        wire = b"".join(frame(event, name=name, ending=b"\r\n") for name, event in [
            (b"message_start", {"message": {"usage": {"input_tokens": 3}}}),
            (b"content_block_start", {"index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
            (b"content_block_delta", {"index": 0, "delta": {"type": "thinking_delta", "thinking": "private"}}),
            (b"content_block_delta", {"index": 0, "delta": {"type": "signature_delta", "signature": "signed"}}),
            (b"content_block_stop", {"index": 0}),
            (b"content_block_start", {"index": 1, "content_block": {"type": "text", "text": "answer"}}),
            (b"content_block_stop", {"index": 1}),
            (b"message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}),
            (b"message_stop", {}),
        ])
        chunks = [wire[offset:offset + 17] for offset in range(0, len(wire), 17)]
        wire = b"".join(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n" for chunk in chunks)
        response = FixtureSocket(_HEAD + b"Transfer-Encoding: chunked\r\n\r\n", wire, b"0\r\n\r\n")
        result = self.request(response, protocol="anthropic", observer=preview)
        self.assertEqual(result["content"], [
            {"type": "thinking", "thinking": "private", "signature": "signed"},
            {"type": "text", "text": "answer"},
        ])
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(preview.visible, [None, "answer"])
        self.assertEqual(preview.thought, ["private"])
        self.assertEqual(self.usage, [{"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}])

    def test_unterminated_done_retries_the_exact_request_without_reusing_partial_output(self):
        preview = Preview()
        first = frame({"choices": [{"delta": {"content": "first"}, "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 3, "completion_tokens": 1}})
        second = frame({"choices": [{"delta": {"content": "second"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
        result = self.request(FixtureSocket(_HEAD + b"\r\n", first + b"data: [DONE]\n"),
                              FixtureSocket(_HEAD + b"\r\n", second + frame(b"[DONE]")), observer=preview)
        self.assertEqual(self.requests, [("/v1/chat/completions", _REQUEST)] * 2)
        self.assertEqual(preview.visible, [None, "first", None, "second"])
        self.assertEqual(result["choices"][0]["message"]["content"], "second")
        self.assertEqual(self.usage, [{"input_tokens": 3}, {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}])

    def test_stop_is_checked_between_frames_in_a_single_network_read(self):
        preview = Preview()
        first = frame({"choices": [{"delta": {"content": "first"}}], "usage": {"prompt_tokens": 3}})
        late = frame({"choices": [{"delta": {"content": "discarded"}, "finish_reason": "stop"}]})
        stream = FixtureSocket(_HEAD + b"\r\n", first + late + frame(b"[DONE]"))
        with self.assertRaises(InterruptedError):
            self.request(stream, observer=preview, cancel=lambda: "first" in preview.visible)
        self.assertEqual(preview.visible, [None, "first"])
        self.assertEqual(self.usage, [{"input_tokens": 3}])
        self.assertEqual(len(self.requests), 1)

    def test_stop_interrupts_a_stalled_raw_read_in_the_middle_of_an_event(self):
        class CancelledRead(TimeoutError):
            pass

        preview = Preview()
        reads = 0
        cancel = False

        class StalledSocket(FixtureSocket):
            def recv_into(self, target):
                nonlocal cancel, reads
                reads += 1
                if not self.chunks:
                    cancel = True
                    raise CancelledRead()
                return super().recv_into(target)

        stream = StalledSocket(_HEAD + b"\r\n", b'data: {"choices": [{"delta":')
        with self.assertRaises(InterruptedError):
            self.request(stream, observer=preview, cancel=lambda: cancel)
        self.assertEqual(preview.visible, [None])
        self.assertEqual(reads, 3)
        self.assertEqual(len(self.requests), 1)

    def test_byte_limit_and_terminal_frame_apply_even_when_reading_ahead(self):
        complete = (frame({"choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]})
                    + b"data: \n\ndata:\n\ndata: [DONE]  \n\n")
        for limit in (len(complete), len(complete) - 1):
            with self.subTest(limit=limit), patch.object(providers, "_WIRE_LIMIT", limit):
                stream = FixtureSocket(_HEAD + b"\r\n", complete + b"trailing bytes")
                if limit < len(complete):
                    with self.assertRaisesRegex(providers.ProviderError, "exceeded the size limit"):
                        self.request(stream)
                else:
                    result = self.request(stream)
                    self.assertEqual(result["choices"][0]["message"]["content"], "answer")

    def test_malformed_primary_choice_is_rejected_before_preview(self):
        for choices in ([{"index": False, "delta": {"content": "wrong"}}],
                        [{"index": 0.0, "delta": {"content": "wrong"}}],
                        [{"index": 0, "delta": {"content": "wrong"}}] * 2):
            with self.subTest(choices=choices):
                preview = Preview()
                stream = FixtureSocket(_HEAD + b"\r\n", frame({"choices": choices}) + frame(b"[DONE]"))
                with self.assertRaisesRegex(providers.ProviderError, "Unexpected model stream choice"):
                    self.request(stream, observer=preview)
                self.assertEqual(preview.visible, [None])
