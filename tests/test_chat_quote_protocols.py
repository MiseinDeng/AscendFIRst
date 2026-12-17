"""Exercise verified main-chat quotes through both loopback model protocols."""

import json
import threading
from http.server import ThreadingHTTPServer

if __package__:
    from .test_prefix_journeys import tool_group
    from .test_providers_and_context import Endpoint, JSON_TYPE, anthropic_reply, openai_reply
    from .test_server import WorkspaceCase
else:
    from test_prefix_journeys import tool_group
    from test_providers_and_context import Endpoint, JSON_TYPE, anthropic_reply, openai_reply
    from test_server import WorkspaceCase


class ChatQuoteProtocolTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.peer = peer = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        peer.guard = threading.Lock()
        peer.requests, peer.replies = [], []
        peer.fallback = (400, JSON_TYPE, {"error": {"code": "unexpected_test_request"}})
        worker = threading.Thread(target=peer.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(peer.server_close)
        self.addCleanup(peer.shutdown)

    def respond(self, *bodies):
        with self.peer.guard:
            self.peer.replies.extend((200, JSON_TYPE, body) for body in bodies)

    def turn_page(self, turn_id, final_text):
        page = self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
                               lambda page: any(row["turn_id"] == turn_id and row["content"] == final_text
                                                for row in page["messages"])
                               and page["turn"]["status"] not in {"pending", "running"})
        self.assertEqual(page["turn"]["status"], "completed", page)
        return page

    def assert_prefix(self, first, extended):
        self.assertEqual(extended.get("system"), first.get("system"))
        self.assertEqual(extended["tools"], first["tools"])
        self.assertEqual(extended["messages"][:len(first["messages"])], first["messages"])
        self.assertGreater(len(extended["messages"]), len(first["messages"]))

    def assert_text(self, message, role, text, *, anthropic):
        self.assertEqual(message["role"], role)
        content = [{"type": "text", "text": text}] if anthropic else text
        self.assertEqual(message["content"], content)

    def tool_results(self, messages, *, anthropic):
        if anthropic:
            return {block["tool_use_id"]: json.loads(block["content"])
                    for block in messages[-1]["content"] if block["type"] == "tool_result"}
        return {row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"}

    def check_quote_journey(self, protocol):
        anthropic = protocol == "anthropic"
        reply = anthropic_reply if anthropic else openai_reply
        profile = {"id": "quote-fixture", "model": "quote-fixture", "protocol": protocol,
                   "base_url": f"http://127.0.0.1:{self.peer.server_port}/v1", "api_key": "fixture-key",
                   "context_window": 65_536, "max_tokens": 2_048, "streaming": False}
        if anthropic:
            profile.update(thinking_mode="on", thinking_budget=1_024, capabilities={"anthropic_cache": False})
        self.runtime.providers.save(profile)
        self.runtime.actions.set_policy("confirm", expected_version=0)

        original = "保留这条原始问题。"
        excerpt = "✅已批准。\n旧批注。"
        source_answer = "🌱原文：" + excerpt + "\n保留结尾。"
        plain = "先说明当前记录。"
        self.respond(reply(source_answer), reply("当前记录已说明。"))
        self.assertEqual(self.runtime.route(original)["status"], "completed")
        original_page = self.turn_page(self.submit(plain, "plain")["turn_id"], "当前记录已说明。")
        source, = (row for row in original_page["messages"] if row["content"] == source_answer)
        first, second = [capture["payload"] for capture in self.peer.requests]
        self.assert_prefix(first, second)
        self.assert_text(first["messages"][-1], "user", original, anthropic=anthropic)
        self.assert_text(second["messages"][-2], "assistant", source_answer, anthropic=anthropic)
        self.assert_text(second["messages"][-1], "user", plain, anthropic=anthropic)

        selection = {"message_id": source["id"], "text": excerpt, "start": 5, "end": 15}
        bound = {**selection, "role": "assistant", "locator": f"router/messages/{source['id']}"}
        follow_up = "请确认保存前还缺什么。"
        path = self.runtime.default_workspace / "review.txt"
        calls = (("list_user_messages", "toolu_originals", {}),
                 ("save_file", "toolu_write", {"path": path.name, "content": "reviewed"}))
        if anthropic:
            signed_blocks = [{"type": "thinking", "thinking": "fixture reasoning", "signature": "quote-signature"},
                             {"type": "redacted_thinking", "data": "opaque-fixture"}]
            signed_blocks.extend({"type": "tool_use", "name": name, "id": call_id, "input": arguments}
                                 for name, call_id, arguments in calls)
            group = {**reply(), "stop_reason": "tool_use", "content": signed_blocks}
        else:
            group = tool_group(*calls)
        self.respond(group, reply("等待确认。"))
        job = self.request("POST", "/api/chat/messages",
                           {"message": follow_up, "client_turn_id": "quoted", "quotes": [selection]}, status=202)
        page = self.turn_page(job["turn_id"], "等待确认。")
        quoted_row, = (row for row in page["messages"] if row["role"] == "user" and row["turn_id"] == job["turn_id"])
        self.assertEqual(quoted_row["content"], follow_up)
        self.assertEqual(quoted_row["quotes"], [bound])
        self.assertEqual(next(row for row in page["messages"] if row["id"] == source["id"]), source)
        initial, continued = [capture["payload"] for capture in self.peer.requests[2:]]
        self.assert_prefix(second, initial)
        self.assert_prefix(initial, continued)
        received_user = initial["messages"][-1]
        self.assertEqual(received_user["role"], "user")
        content = received_user["content"]
        if anthropic:
            text_block, = content
            self.assertEqual(text_block["type"], "text")
            content = text_block["text"]
        header, body = content.split("\n", 1)
        self.assertEqual(body, follow_up)
        self.assertTrue(header.startswith("[Workspace ") and header.endswith("]"), header)
        context = json.loads(header.removeprefix("[Workspace ").removesuffix("]"))
        self.assertEqual(context["quotes"], [bound])
        self.assertEqual(context["user_message_id"], quoted_row["id"])

        assistant_group = continued["messages"][len(initial["messages"])]
        self.assertEqual(assistant_group["role"], "assistant")
        if anthropic:
            self.assertEqual(assistant_group["content"], signed_blocks)
        else:
            self.assertEqual([(call["function"]["name"], call["id"], json.loads(call["function"]["arguments"]))
                              for call in assistant_group["tool_calls"]], list(calls))
        results = self.tool_results(continued["messages"], anthropic=anthropic)
        previews = results["toolu_originals"]["messages"]
        self.assertEqual([(item["preview"], item["truncated"]) for item in previews],
                         [(original, False), (plain, False), (follow_up, False)])
        self.assertEqual(previews[-1]["id"], quoted_row["id"])
        action, = self.request("GET", "/api/approvals")["approvals"]
        self.assertEqual(action["kind"], "write_file")
        self.assertEqual(results["toolu_write"]["approval"]["id"], action["id"])
        self.assertEqual(results["toolu_write"]["approval"]["status"], "pending")
        self.assertFalse(path.exists())

        self.respond(reply("确认后已保存。"))
        decision = self.request("POST", f"/api/approvals/{action['id']}/approve",
                                {"expected_digest": action["digest"], "continue_turn": True})
        self.assertEqual(decision["continued_turn_id"], job["turn_id"])
        self.assertEqual(decision["approval"]["status"], "succeeded")
        self.turn_page(job["turn_id"], "确认后已保存。")
        self.assertEqual(path.read_text(encoding="utf-8"), "reviewed")
        resumed = self.peer.requests[4]["payload"]
        self.assert_prefix(initial, resumed)
        self.assertEqual(resumed["messages"][len(initial["messages"])], assistant_group)
        receipts = [item["approval"] for item in self.tool_results(resumed["messages"], anthropic=anthropic).values()
                    if "approval" in item]
        self.assertIn((action["id"], "succeeded"), [(item["id"], item["status"]) for item in receipts])

        self.respond(reply("新问题已收到。"))
        new_input = "然后回答新问题。"
        self.turn_page(self.submit(new_input, "later")["turn_id"], "新问题已收到。")
        later = self.peer.requests[5]["payload"]
        self.assert_prefix(initial, later)
        self.assert_text(later["messages"][-1], "user", new_input, anthropic=anthropic)
        endpoint = "/v1/messages" if anthropic else "/v1/chat/completions"
        self.assertEqual([capture["path"] for capture in self.peer.requests], [endpoint] * 6)
        self.assertEqual(self.peer.replies, [])

    def test_openai_compatible_quote_replays_on_the_user_message(self):
        self.check_quote_journey("openai_compatible")

    def test_anthropic_quote_preserves_signed_tool_continuation(self):
        self.check_quote_journey("anthropic")
