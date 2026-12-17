"""Local CPU tickets under a slow loopback model server."""

import json
import shutil
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class SlowModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, *, status=200, **headers):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.guard:
            mode = self.server.steps.popleft() if self.server.steps else "unexpected"
            self.server.requests.append(mode)
            self.server.payloads.append(payload)
        try:
            if mode == "hold_headers":
                self.server.entered.set()
                self.server.release.wait(12)
            elif mode in {"retry", "short_retry"}:
                delay = "4" if mode == "retry" else "0.05"
                self.reply({"error": {"code": "rate_limit"}}, status=429, **{"Retry-After": delay})
                self.server.entered.set()
            elif mode == "dribble_stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.server.entered.set()
                self.wfile.write(b": slowly arriving comment without a line ending")
                self.wfile.flush()
                while not self.server.release.wait(0.05):
                    self.wfile.write(b"x")
                    self.wfile.flush()
            elif mode == "fragmented_planner":
                event = {"choices": [{"index": 0, "delta": {"content": '{"steps":["Inspect the evidence."]}'},
                                      "finish_reason": "stop"}]}
                data = b"data: " + json.dumps(event).encode("utf-8") + b"\r\n\r\ndata: [DONE]\r\n\r\n"
                headers = b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                for fragment in (headers[:7], headers[7:], data[:13], data[13:]):
                    self.wfile.write(fragment)
                    self.wfile.flush()
                    time.sleep(0.12)
            elif mode == "planner":
                self.reply({"choices": [{"message": {"content": '{"steps":["Inspect the evidence."]}'},
                                         "finish_reason": "stop"}]})
            elif mode == "finish":
                call = {"type": "function", "id": "finish", "function": {
                    "name": "finish", "arguments": '{"summary":"Done with the recorded evidence."}'}}
                self.reply({"choices": [{"message": {"content": "", "tool_calls": [call]},
                                         "finish_reason": "tool_calls"}]})
            else:
                self.reply({"error": {"code": "unexpected_request"}}, status=400)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class TicketDeadlineTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        example = Path(__file__).resolve().parents[1] / "examples" / "vector_add"
        shutil.copytree(example, self.project_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        self.peer = peer = ThreadingHTTPServer(("127.0.0.1", 0), SlowModel)
        peer.guard = threading.Lock()
        peer.entered = threading.Event()
        peer.release = threading.Event()
        peer.requests = []
        peer.payloads = []
        peer.steps = deque()
        thread = threading.Thread(target=peer.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(peer.server_close)
        self.addCleanup(peer.shutdown)
        self.addCleanup(peer.release.set)
        self.runtime.providers.save({"id": "local", "model": "local", "protocol": "openai_compatible",
                                     "base_url": f"http://127.0.0.1:{peer.server_port}", "timeout_seconds": 10})

    def start_ticket(self, goal, *, replan=None, **budget):
        if replan is not None:
            # Ensure the explicit user intent exists before the scheduler can claim the new ticket.
            with self.runtime._condition:
                reply = self.runtime.create_ticket(self.project["id"], goal, {"budget_grant": budget})
                self.runtime.replan_ticket(reply["id"], reason=replan)
        else:
            reply = self.request("POST", "/api/tickets", {"project_id": self.project["id"], "goal": goal,
                                                         "options": {"budget_grant": budget}})
        return "/api/tickets/" + reply["id"]

    def settled(self, route, *, seconds=3.5):
        deadline = time.monotonic() + seconds
        while True:
            current = self.request("GET", route)
            if current["status"] not in {"queued", "running"}:
                return current
            if time.monotonic() >= deadline:
                self.fail(f"Ticket did not settle while the model was silent: {current['status']}")
            time.sleep(0.025)

    def assert_budget_block(self, ticket):
        self.assertEqual(ticket["status"], "blocked", ticket.get("summary"))
        self.assertIn("time budget", ticket["blocked_reason"])
        self.assertEqual(ticket["consumed"]["evals"], 1)

    def test_deadline_settles_while_planner_response_headers_are_silent(self):
        self.peer.steps.append("hold_headers")
        reason = "Reconsider the comparison strategy before coding."
        route = self.start_ticket("Plan against the CPU baseline.", replan=reason, max_seconds=2)
        self.assertTrue(self.peer.entered.wait(3))
        self.assert_budget_block(self.settled(route))
        self.assertEqual(self.peer.requests, ["hold_headers"])
        self.assertIn(reason, self.peer.payloads[0]["messages"][-1]["content"])

    def test_deadline_bounds_a_coder_stream_even_when_bytes_keep_arriving(self):
        self.peer.steps.append("dribble_stream")
        route = self.start_ticket("Investigate a verified CPU result.", max_seconds=2)
        self.assertTrue(self.peer.entered.wait(3))
        self.assert_budget_block(self.settled(route))
        self.assertEqual(self.peer.requests, ["dribble_stream"])
        self.assertTrue(any("Recorded inputs for this cycle" in message["content"]
                            for message in self.peer.payloads[0]["messages"]))

    def test_retry_after_cannot_start_a_model_request_outside_the_grant(self):
        self.peer.steps.append("retry")
        route = self.start_ticket("Start coding with a short budget despite endpoint throttling.", max_seconds=2)
        self.assertTrue(self.peer.entered.wait(3))
        self.assert_budget_block(self.settled(route))
        self.assertEqual(self.peer.requests, ["retry"])

    def test_a_permitted_retry_keeps_the_original_deadline(self):
        self.peer.steps.extend(("short_retry", "hold_headers"))
        route = self.start_ticket("Keep the original budget after a short Retry-After.", max_seconds=2)
        self.assertTrue(self.peer.entered.wait(3))
        self.assert_budget_block(self.settled(route))
        self.assertEqual(self.peer.requests, ["short_retry", "hold_headers"])

    def test_partial_headers_and_sse_can_finish_after_multiple_poll_timeouts(self):
        self.peer.steps.extend(("fragmented_planner", "finish"))
        reason = "Choose a comparison strategy for this result."
        route = self.start_ticket("Read a valid response split between TCP reads.", replan=reason)
        self.assertEqual(self.settled(route)["status"], "completed")
        self.assertEqual(self.peer.requests, ["fragmented_planner", "finish"])
        self.assertIn(reason, self.peer.payloads[0]["messages"][-1]["content"])

    def test_scheduler_recovers_after_http_retries_without_repeating_a_successful_call(self):
        self.peer.steps.extend(["short_retry"] * 3 + ["planner", "finish"])
        route = self.start_ticket("Run on the registered CPU project for up to a minute.",
                                  replan="Review the next experiment with the measured baseline.",
                                  max_seconds=60, max_cycles=1, max_model_calls=3)
        waiting = self.wait_until(lambda: self.request("GET", route), lambda d: d.get("retry_at"))
        self.assertEqual(waiting["wait_reason"], "model_unavailable")
        self.assertEqual(waiting["consumed"]["model_calls"], 1)
        done = self.settled(route, seconds=12)
        self.assertEqual(done["status"], "completed", done["summary"])
        self.assertEqual(done["timing"]["deadline_at"], waiting["timing"]["deadline_at"])
        self.assertEqual(self.peer.requests, ["short_retry"] * 3 + ["planner", "finish"])
        self.assertEqual(done["consumed"]["cycles"], 1)
        self.assertEqual(done["consumed"]["evals"], 1)
        self.assertEqual(done["model_usage"]["total"]["http_attempts"], 5)
        self.assertEqual(done["consumed"]["model_calls"], 3)
        self.assertEqual(done["model_usage"]["by_role"]["ticket_planner"]["http_attempts"], 4)
        self.assertEqual(done["model_usage"]["by_role"]["ticket_coder"]["http_attempts"], 1)

    def test_pause_releases_scheduler_while_first_model_call_is_outstanding(self):
        self.peer.steps.extend(("hold_headers", "finish"))
        first = self.start_ticket("Explore the first independent goal.")
        self.assertTrue(self.peer.entered.wait(3))
        self.request("POST", first + "/pause", {})
        second = self.start_ticket("Explore a second independent goal.")
        self.assertEqual(self.settled(second)["status"], "completed")
        self.assertEqual(self.settled(first)["status"], "paused")
        self.assertEqual(self.peer.requests, ["hold_headers", "finish"])

    def test_pause_interrupts_retry_wait_without_a_second_attempt(self):
        self.peer.steps.append("retry")
        first = self.start_ticket("Explore a throttled model call.")
        self.assertTrue(self.peer.entered.wait(3))
        self.request("POST", first + "/pause", {})
        self.peer.steps.append("finish")
        second = self.start_ticket("Proceed with the newly available model.")
        self.assertEqual(self.settled(second)["status"], "completed")
        self.assertEqual(self.settled(first)["status"], "paused")
        self.assertEqual(self.peer.requests, ["retry", "finish"])
