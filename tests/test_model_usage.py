"""Meter local HTTP requests independently of the logical ticket budget."""

import json
import shutil
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def reply(content, usage=None):
    result = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    if usage is not None:
        result["usage"] = usage
    return result


def tool(name, usage=None, **arguments):
    result = reply("", usage)
    choice = result["choices"][0]
    choice["message"]["tool_calls"] = [{"type": "function", "id": name, "function": {
        "name": name, "arguments": json.dumps(arguments)}}]
    choice["message"]["reasoning_content"] = "synthetic reasoning that accounting must never retain"
    choice["finish_reason"] = "tool_calls"
    return result


class UsagePeer(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        wire = self.rfile.read(int(self.headers["Content-Length"]))
        with self.server.guard:
            self.server.requests += 1
            self.server.wires.append(wire)
            step = self.server.steps.popleft() if self.server.steps else (400, {"error": {"code": "unexpected_request"}})
        if step == "hold_headers":
            self.server.entered.set()
            self.server.release.wait(8)
            return
        status, body = step
        raw = (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if isinstance(body, str) else "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Retry-After", "0")
        self.end_headers()
        self.wfile.write(raw)


class ModelUsageTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        self.peer = peer = ThreadingHTTPServer(("127.0.0.1", 0), UsagePeer)
        peer.guard = threading.Lock()
        peer.entered = threading.Event()
        peer.release = threading.Event()
        peer.steps = deque()
        peer.requests = 0
        peer.wires = []
        thread = threading.Thread(target=peer.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(peer.server_close)
        self.addCleanup(peer.shutdown)
        self.addCleanup(peer.release.set)
        example = Path(__file__).resolve().parents[1] / "examples" / "vector_add"
        shutil.copytree(example, self.project_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})["id"]
        self.profile = {"id": "local-usage", "model": "local-usage", "protocol": "openai_compatible",
                        "base_url": f"http://127.0.0.1:{peer.server_port}", "timeout_seconds": 12,
                        "context_window": 32768}
        self.runtime.providers.save(self.profile)

    def start_ticket(self, goal="Inspect the local CPU baseline.", max_cycles=1, *, replan=None):
        options = {"budget_grant": {"max_cycles": max_cycles}}
        if replan is None:
            created = self.request("POST", "/api/tickets", {"project_id": self.project, "goal": goal, "options": options})
        else:
            # Record a real user request before the scheduler claims the draft.
            with self.runtime._condition:
                created = self.runtime.create_ticket(self.project, goal, options)
                self.runtime.replan_ticket(created["id"], reason=replan)
        return "/api/tickets/" + created["id"]

    def settled(self, route):
        return self.wait_until(lambda: self.request("GET", route),
                               lambda ticket: ticket["status"] not in {"running", "queued"})

    def test_retry_missing_usage_partial_fields_and_weighted_cache_rate(self):
        reason = "Review the available CPU evidence before making a change."
        self.peer.steps.extend((
            (429, {"error": {"code": "rate_limit"}}),
            (200, reply('{"steps":["Inspect existing evidence."]}', {
                "prompt_tokens": 100, "completion_tokens": 17, "prompt_tokens_details": {"cached_tokens": 10}})),
            (200, tool("list_files")),
            (200, tool("finish", {"prompt_tokens": 900, "prompt_tokens_details": {"cached_tokens": 450}},
                       summary="Done with the fixture.")),
        ))
        result = self.settled(self.start_ticket(replan=reason))
        self.assertEqual(result["status"], "completed", result.get("summary"))
        self.assertEqual(self.peer.requests, 4)
        retry, planned, began_coding, finished = self.peer.wires
        self.assertEqual(retry, planned)
        self.assertEqual(json.loads(json.loads(planned)["messages"][-1]["content"])["reason"], reason)
        draft = json.loads(began_coding)["messages"][-1]["content"]
        self.assertTrue(draft.startswith("Recorded inputs for this cycle:"))
        self.assertEqual(json.loads(draft.split("\n", 1)[1])["plan"]["steps"], ["Inspect existing evidence."])
        self.assertEqual(json.loads(finished)["messages"][-1]["tool_call_id"], "list_files")
        self.assertEqual(result["consumed"]["model_calls"], 3)
        usage = result["model_usage"]
        self.assertEqual(usage["unmetered_logical_calls"], 0)
        total = usage["total"]
        self.assertEqual((total["logical_calls"], total["http_attempts"]), (3, 4))
        self.assertEqual((total["known_requests"], total["unknown_requests"]), (1, 3))
        self.assertEqual((total["input_tokens"], total["output_tokens"]), (1000, 17))
        self.assertEqual((total["input_tokens_reported_requests"], total["output_tokens_reported_requests"]), (2, 1))
        self.assertEqual(total["cache_creation_input_tokens_reported_requests"], 0)
        self.assertNotIn("cache_creation_input_tokens", total)
        self.assertAlmostEqual(total["cache_hit_rate"], 460 / 1000)
        planner = usage["by_role"]["ticket_planner"]
        coder = usage["by_role"]["ticket_coder"]
        self.assertEqual((planner["logical_calls"], planner["http_attempts"], planner["unknown_requests"]), (1, 2, 1))
        self.assertEqual((coder["logical_calls"], coder["http_attempts"], coder["unknown_requests"]), (2, 2, 2))
        self.assertEqual(result["cycles"][0]["progress"]["model_usage"], usage["by_role"])
        self.assertNotIn("synthetic reasoning", json.dumps(result["cycles"], ensure_ascii=False))

    def test_large_original_is_pageable_and_charges_only_dispatched_calls(self):
        marker = "|AUTHORITATIVE DETAIL INSIDE THE FIRST ORIGINAL PAGE|"
        goal = "Use the complete original instruction. " + "x" * 1000 + marker + "x" * 70_000
        self.peer.steps.extend([(200, tool("read_ticket_input", seq=0)),
                                (200, tool("finish", summary="Done."))])
        result = self.settled(self.start_ticket(goal=goal))
        self.assertEqual(result["status"], "completed", result.get("summary"))
        self.assertEqual(result["goal"], goal)
        self.assertEqual(self.peer.requests, 2)
        first, second = [json.loads(request) for request in self.peer.wires]
        self.assertNotIn(marker, json.dumps(first["messages"]))
        self.assertEqual(second["messages"][:len(first["messages"])], first["messages"])
        receipt = second["messages"][-1]
        self.assertEqual(receipt["tool_call_id"], "read_ticket_input")
        page = json.loads(receipt["content"])
        self.assertEqual(page["seq"], 0)
        self.assertEqual(page["content"], goal[:page["next_offset"]])
        self.assertIn(marker, page["content"])
        usage = result["model_usage"]
        self.assertEqual(set(usage["by_role"]), {"ticket_coder"})
        self.assertEqual((usage["total"]["logical_calls"], usage["total"]["http_attempts"]), (2, 2))

    def test_local_context_refusal_has_a_logical_call_but_no_http_attempt(self):
        # The full original can now be paged. Force even the minimum envelope to overflow.
        registry = self.runtime.providers
        registry.set_token_counters(registry.profile_revision(self.profile["id"]), local=lambda payload: 70_000)
        result = self.settled(self.start_ticket())
        self.assertEqual(result["status"], "blocked", result.get("summary"))
        self.assertEqual(self.peer.requests, 0)
        self.assertEqual(result["consumed"]["model_calls"], 1)
        total = result["model_usage"]["total"]
        self.assertEqual((total["logical_calls"], total["http_attempts"], total["unknown_requests"]), (1, 0, 0))
        self.assertNotIn("input_tokens", total)
        self.assertIsNone(total["cache_hit_rate"])

    def test_interrupted_attempt_is_metered_in_its_own_cycle_after_replan(self):
        self.peer.steps.extend(("hold_headers", (200, reply('{"steps":["Use the retained baseline."]}')),
                                (200, tool("finish", summary="Concluded after resuming."))))
        route = self.start_ticket(max_cycles=2)
        self.assertTrue(self.peer.entered.wait(3))
        self.request("POST", route + "/pause", {})
        self.request("POST", route + "/replan", {"reason": "Resume after the endpoint came back."})
        result = self.settled(route)
        self.assertEqual(result["status"], "completed", result.get("summary"))
        previous, current = result["cycles"]
        self.assertEqual(previous["status"], "paused")
        old = previous["progress"]["model_usage"]
        new = current["progress"]["model_usage"]
        first, second, third = [json.loads(request)["messages"][-1]["content"] for request in self.peer.wires]
        self.assertTrue(first.startswith("Recorded inputs for this cycle:"))
        self.assertEqual(json.loads(second)["reason"], "Resume after the endpoint came back.")
        self.assertTrue(third.startswith("Recorded inputs for this cycle:"))
        self.assertEqual(set(old), {"ticket_coder"})
        self.assertEqual(old["ticket_coder"]["http_attempts"], 1)
        self.assertEqual(old["ticket_coder"]["unknown_requests"], 1)
        self.assertEqual(set(new), {"ticket_planner", "ticket_coder"})
        self.assertEqual(new["ticket_planner"]["http_attempts"], 1)
        self.assertEqual(new["ticket_coder"]["http_attempts"], 1)
        self.assertEqual(result["model_usage"]["total"]["http_attempts"], self.peer.requests)

    def test_partial_stream_keeps_reported_prompt_but_not_provisional_output(self):
        self.runtime.providers.save({**self.profile, "protocol": "anthropic"})
        event = {"type": "message_start", "message": {"usage": {"input_tokens": 70, "output_tokens": 0,
                  "cache_read_input_tokens": 25, "cache_creation_input_tokens": 5}}}
        self.peer.steps.extend(((200, "data: " + json.dumps(event) + "\n\n"),
                                (400, {"error": {"code": "invalid_request"}})))
        result = self.settled(self.start_ticket())
        self.assertEqual(set(result["model_usage"]["by_role"]), {"ticket_coder"})
        self.assertEqual(self.peer.wires[0], self.peer.wires[1])
        total = result["model_usage"]["total"]
        self.assertEqual((total["logical_calls"], total["http_attempts"], total["known_requests"],
                          total["unknown_requests"]), (1, 2, 0, 2))
        self.assertEqual((total["input_tokens"], total["cache_creation_input_tokens"]), (100, 5))
        self.assertNotIn("output_tokens", total)
        self.assertAlmostEqual(total["cache_hit_rate"], 0.25)
