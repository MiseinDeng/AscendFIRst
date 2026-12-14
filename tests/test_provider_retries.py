import json
import unittest
from collections import deque
from email.utils import formatdate
from http.client import RemoteDisconnected
from io import BytesIO
from ssl import SSLCertVerificationError
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst import providers


WIRE = b'{"messages":[{"role":"system","content":"stable prompt"}]}'
PROFILE = {"base_url": "http://provider.invalid/v1", "protocol": "openai_compatible"}


class Response(BytesIO):
    def __init__(self, body, *, status=200, content_type="application/json", retry_after=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        super().__init__(raw)
        self.status = status
        self.length = None
        self.headers = {"Content-Type": content_type, "Retry-After": retry_after}

    def isclosed(self):
        return self.closed

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


def sse(*events, done=False, retry_after=None):
    body = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    if done:
        body += b"data: [DONE]\n\n"
    return Response(body, content_type="text/event-stream", retry_after=retry_after)


class ProviderRetryTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.usage = []
        self.sleeps = []
        self.now = 1_800_000_000
        self.monotonic = 10.0

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay
        self.monotonic += delay

    def send(self, *steps, timeout=10, ticket_deadline=None, cancel=None, profile=PROFILE):
        responses = deque(steps)

        def connect(*_, **__):
            step = responses.popleft()

            def open_socket():
                if isinstance(step, OSError) and not isinstance(step, RemoteDisconnected):
                    raise step

            def read_headers():
                if isinstance(step, RemoteDisconnected):
                    raise step
                return step

            return SimpleNamespace(sock=SimpleNamespace(settimeout=lambda _: None), connect=open_socket,
                                   request=lambda *request: self.requests.append(request), getresponse=read_headers,
                                   close=lambda: None)

        with (patch.object(providers, "HTTPConnection", connect),
              patch.object(providers.time, "monotonic", lambda: self.monotonic),
              patch.object(providers.time, "time", lambda: self.now),
              patch.object(providers.time, "sleep", self.sleep)):
            deadline = self.monotonic + timeout
            if ticket_deadline is not None:
                ticket_deadline += self.monotonic
            budget = providers._DispatchBudget(deadline, ticket_deadline, cancel, usage_observer=self.usage.append)
            return providers._request(profile, None, WIRE, budget)

    def test_connect_reset_and_missing_headers_retry_but_only_sent_requests_count(self):
        answer = {"result": "received", "usage": {"prompt_tokens": 9, "completion_tokens": 1}}
        self.assertEqual(self.send(ConnectionResetError(), RemoteDisconnected(), Response(answer)), answer)
        self.assertEqual([request[2] for request in self.requests], [WIRE, WIRE])
        self.assertEqual(self.sleeps, [1, 2])
        self.assertEqual(self.usage, [{}, {"input_tokens": 9, "output_tokens": 1, "total_tokens": 10}])

    def test_incomplete_tool_stream_retries_exact_request_and_keeps_partial_usage(self):
        partial = {"id": "discarded", "index": 0, "function": {"name": "edit", "arguments": "{"}}
        interrupted = sse({"choices": [{"delta": {"tool_calls": [partial]}}],
                           "usage": {"prompt_tokens": 8, "completion_tokens": 2,
                                     "prompt_tokens_details": {"cached_tokens": 6}}})
        accepted = {"id": "accepted", "index": 0, "function": {"name": "edit", "arguments": "{}"}}
        complete = sse({"choices": [{"finish_reason": "tool_calls", "delta": {"tool_calls": [accepted]}}]},
                       {"usage": {"prompt_tokens": 8, "completion_tokens": 3}}, done=True)
        result = self.send(interrupted, complete)
        self.assertEqual([call["id"] for call in result["choices"][0]["message"]["tool_calls"]], ["accepted"])
        self.assertEqual([request[2] for request in self.requests], [WIRE, WIRE])
        self.assertEqual(self.usage, [{"input_tokens": 8, "cache_read_input_tokens": 6},
                                     {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11}])

    def test_anthropic_overload_control_frame_is_retryable(self):
        profile = {**PROFILE, "protocol": "anthropic"}
        overload = sse({"type": "error", "error": {"type": "overloaded_error"}}, retry_after="2")
        recovered = sse({"type": "message_start", "message": {"usage": {"input_tokens": 8}}},
                        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                        {"type": "message_stop"})
        self.assertEqual(self.send(overload, recovered, profile=profile)["stop_reason"], "end_turn")
        self.assertEqual(self.sleeps, [2])
        self.assertEqual(len(self.requests), 2)

    def test_long_retry_after_outside_request_window_is_preserved_with_reported_usage(self):
        retry_at = self.now + 120
        response = Response({"error": {"code": "rate_limit"}, "usage": {"prompt_tokens": 7}},
                            status=429, retry_after=formatdate(retry_at, usegmt=True))
        with self.assertRaises(providers.ProviderError) as caught:
            self.send(response, ticket_deadline=180)
        self.assertEqual(caught.exception.category, "transient")
        self.assertEqual(caught.exception.code, "rate_limit")
        self.assertEqual(caught.exception.retry_at, retry_at)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.usage, [{"input_tokens": 7}])
        self.assertEqual(self.sleeps, [])

    def test_numeric_retry_after_within_request_window_is_not_capped(self):
        response = Response({"error": {"code": "rate_limit"}}, status=429, retry_after="21")
        self.send(response, Response({}), timeout=25)
        self.assertEqual(self.sleeps, [21])
        self.assertEqual(len(self.requests), 2)

    def test_declared_http_body_ending_early_can_retry(self):
        partial = Response(b'{"choices":')
        partial.length = 100
        answer = {"choices": []}
        self.assertEqual(self.send(partial, Response(answer)), answer)
        self.assertEqual(self.usage, [{}, {}])
        self.assertEqual([request[2] for request in self.requests], [WIRE, WIRE])

    def test_timeout_during_stream_keeps_the_category_and_defers(self):
        response = sse()

        def timeout(*_):
            self.monotonic += 10
            self.now += 10
            raise TimeoutError()

        response.readline = timeout
        with self.assertRaises(providers.ProviderError) as caught:
            self.send(response)
        self.assertEqual(caught.exception.category, "output_incomplete")
        self.assertEqual(caught.exception.retry_at, self.now + 1)
        self.assertEqual(len(self.requests), 1)

    def test_exhausted_temporary_stream_failure_has_a_resume_time(self):
        now = self.now
        with self.assertRaises(providers.ProviderError) as caught:
            self.send(sse(), sse(), sse())
        self.assertEqual(caught.exception.category, "output_incomplete")
        self.assertEqual(caught.exception.retry_at, now + 1 + 2 + 4)
        self.assertEqual(self.usage, [{}, {}, {}])

    def test_hard_deadline_and_revocation_stop_retry(self):
        throttled = Response({}, status=429, retry_after="120")
        with self.assertRaises(providers.ProviderError) as caught:
            self.send(throttled, timeout=2, ticket_deadline=2)
        self.assertEqual(caught.exception.category, "ticket_deadline")
        self.assertIsNone(caught.exception.retry_at)
        self.assertEqual(len(self.requests), 1)
        start = self.monotonic
        with self.assertRaises(InterruptedError):
            self.send(Response({}, status=429, retry_after="3"), cancel=lambda: self.monotonic - start >= 0.15)
        self.assertLess(self.monotonic - start, 0.25)
        self.assertEqual(len(self.requests), 2)

    def test_transport_errors_identify_the_phase_without_exposing_connection_details(self):
        for dispatched, streaming, phase in ((False, False, "connect"), (True, False, "response"), (True, True, "stream")):
            error = providers._connection_failure(OSError(22, "private-content"), dispatched=dispatched, streaming=streaming)
            self.assertIn(phase, error.code)
            self.assertIn("22", str(error))
            self.assertNotIn("private-content", str(error))
            self.assertIsNone(error.retry_at)

    def test_permanent_failures_do_not_gain_a_resume_time(self):
        malformed = Response(b"data: invalid json\n\n", content_type="text/event-stream")
        length_stop = sse({"choices": [{"finish_reason": "length"}]}, done=True)
        quota = Response({"error": {"code": "insufficient_quota"}}, status=429)
        unsupported_server = Response({}, status=501)
        certificate = SSLCertVerificationError("certificate verification failed")
        for response, category in [(malformed, "output_incomplete"), (length_stop, "output_incomplete"),
                                   (quota, "transient"), (unsupported_server, "transient"), (certificate, "transient")]:
            with self.subTest(category=category), self.assertRaises(providers.ProviderError) as caught:
                self.send(response)
            self.assertEqual(caught.exception.category, category)
            self.assertIsNone(caught.exception.retry_at)
