"""User acceptance through the workspace HTTP API and a scripted model HTTP peer.

The peer chooses tools. Assertions concern the actual files, chat, approvals and
requests the user would depend on, never the wording of a scripted final answer.
"""

import json
import threading
import time
from http.server import ThreadingHTTPServer

if __package__:
    from .test_providers_and_context import Endpoint, JSON_TYPE, openai_reply
    from .test_server import WorkspaceCase
else:
    from test_providers_and_context import Endpoint, JSON_TYPE, openai_reply
    from test_server import WorkspaceCase


class UserJourneys(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.peer = peer = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        peer.guard = threading.Lock()
        peer.requests, peer.replies = [], []
        peer.fallback = (400, JSON_TYPE, {"error": {"code": "unexpected_request"}})
        threading.Thread(target=peer.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(peer.server_close)
        self.addCleanup(peer.shutdown)
        self.profile = dict(id="local", model="fixture", api_key="fixture-key", protocol="openai_compatible",
                            base_url=f"http://127.0.0.1:{peer.server_port}/v1", max_tokens=4096,
                            context_window=32768)
        self.runtime.providers.save(self.profile)

    def tool(self, name, **arguments):
        call = {"type": "function", "id": f"step-{len(self.peer.requests) + len(self.peer.replies)}",
                "function": {"name": name, "arguments": json.dumps(arguments)}}
        msg = {"role": "assistant", "content": "", "tool_calls": [call]}
        self.peer.replies.append((200, JSON_TYPE, {"choices": [{"message": msg, "finish_reason": "tool_calls"}]}))

    def ask(self, question, key, *, fail=False, project=None):
        if fail:
            self.peer.replies.append((401, JSON_TYPE, {"error": {"message": "expired account"}}))
        else:
            self.peer.replies.append((200, JSON_TYPE, openai_reply("已处理")))
        first = len(self.peer.requests)
        job = self.request("POST", "/api/chat/messages", {"message": question, "client_turn_id": key,
                                                         "project_id": project}, status=202)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            page = self.request("GET", "/api/chat/messages")
            turn = page.get("turn")
            if turn and turn["id"] == job["turn_id"] and turn["status"] not in {"queued", "pending", "running"}:
                self.assertEqual(turn["status"], "failed" if fail else "completed", str(page["messages"][-1])[:400])
                break
            time.sleep(0.02)
        else:
            self.fail(f"Timed out waiting for {key}")
        return [r["payload"]["messages"] for r in self.peer.requests[first:]]

    def test_approved_work_survives_account_outage_and_browser_retry(self):
        """I approved a change. After signing back in I need its receipt, not a second change."""
        contract = {"name": "vector-add", "stages": {"verify": {"command": ["python", "check.py"]}}}
        self.tool("save_contract", root=str(self.project_dir), contract=contract, approval_reason="保存首次评测配置")
        trace = self.ask("请保存评测配置，先给我确认。", "save")
        self.assertEqual(len(trace), 2)
        self.assertEqual(trace[1][:len(trace[0])], trace[0])
        path = self.project_dir / "ascendfirst.json"
        self.assertFalse(path.exists())
        approval, = self.request("GET", "/api/approvals?status=pending")["approvals"]
        self.assertEqual(json.loads(trace[1][-1]["content"])["approval"],
                         {key: approval[key] for key in ("id", "kind", "status", "digest")})
        url = f'/api/approvals/{approval["id"]}/approve'
        self.request("POST", url, {"expected_digest": approval["digest"]})
        before = path.stat().st_mtime_ns
        self.assertEqual(json.loads(path.read_text(encoding="utf8"))["name"], "vector-add")
        self.ask("保存成功了吗？", "lost", fail=True)
        question = "账号已恢复，核对刚才的操作，不要再改文件。"
        trace = self.ask(question, "reconnected")
        count = len(self.peer.requests)
        self.submit(question, "reconnected")
        self.ask("继续，接口不变。", "next")
        self.assertIn(approval["id"], json.dumps(trace))
        self.assertIn("succeeded", json.dumps(trace))
        self.assertEqual(len(self.peer.requests), count + 1)
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertFalse(self.request("GET", "/api/approvals?status=pending")["approvals"])
        self.assertEqual(self.request("GET", "/api/tickets")["tickets"], [])

    def test_temporary_office_workaround_removed_in_main_and_open_side_conversation(self):
        """I deleted the temporary editor rule while both conversations were open."""
        old = "WPS-ONE-OFF-743"
        card = self.request("POST", "/api/memory", {"title": "临时打开方式", "body": old})
        owner = {"owner_client": "report-editor"}
        side = self.request("POST", "/api/side-chats", owner, status=201)
        url = f'/api/side-chats/{side["id"]}/messages'
        self.tool("read_memory", card_id=card["id"])
        self.assertIn(old, json.dumps(self.ask("按临时约定检查附件。", "open")))
        self.tool("memory_search", query="打开方式")
        self.peer.replies.append((200, JSON_TYPE, openai_reply("已检查")))
        self.request("POST", url, {**owner, "message": "私下看一下附件打开方式。"})
        self.assertIn(old, json.dumps(self.peer.requests[-1]["payload"]))
        self.request("DELETE", f'/api/memory/{card["id"]}', {"expected_version": card["version"]})
        self.peer.replies.append((200, JSON_TYPE, openai_reply("已处理")))
        self.request("POST", url, {**owner, "message": "现在看看另一份报告。"})
        self.assertNotIn(old, json.dumps(self.peer.requests[-1]["payload"]))
        self.assertNotIn(old, json.dumps(self.ask("Office 已恢复，整理另一份报告。", "unrelated")))
        page = self.request("GET", "/api/chat/messages")
        self.assertNotIn("私下", json.dumps(page, ensure_ascii=False))

    def test_return_to_an_old_investigation_without_inventing_new_evidence(self):
        """After a fresh chat I need the original diagnosis twice, then withdraw access to history."""
        marker = "LOG-9527-L2"
        original = f"排查记录 {marker}，离线部署，不修改接口。"
        self.ask(original, "old")
        record = self.request("GET", "/api/chat/messages")["messages"][0]
        locator = f'router/messages/{record["id"]}'
        self.request("POST", "/api/chat/reset")
        for attempt in range(2):
            self.tool("history_search", query=marker)
            self.tool("history_read", locator=locator, radius=0)
            trace = self.ask("再查一次昨天的限制，给出原话位置。", f"lookup-{attempt}")
            hits = json.loads(trace[-2][-1]["content"])
            self.assertEqual([hit["locator"]["source"] for hit in hits], [locator])
            self.assertIn(original, json.dumps(trace[-1][-1], ensure_ascii=False))
        self.request("DELETE", "/api/chat/history", {"confirm": True})
        self.tool("history_read", locator=locator, radius=0)
        trace = self.ask("旧链接还有内容吗？", "after-delete")
        self.assertNotIn(marker, json.dumps(trace))

    def test_switch_projects_mid_conversation_and_correct_only_one_projects_target(self):
        """My projects use the same term for different targets. The shared rule still applies to both."""
        other = self.root / "second"
        other.mkdir()
        a, b = [self.request("POST", "/api/projects", {"root": str(path)})["id"]
                for path in (self.project_dir, other)]
        self.request("POST", "/api/memory", {"title": "交付规范", "body": "KEEP-API-341"})
        first = self.request("POST", "/api/memory", {"title": "交付时限", "body": "LIMIT-A-987", "scope": a})
        self.request("POST", "/api/memory", {"title": "交付时限", "body": "LIMIT-B-456", "scope": b})
        for key, project, expected, absent in [
                ("office", a, "LIMIT-A-987", "LIMIT-B-456"),
                ("switch", b, "LIMIT-B-456", "LIMIT-A-987"),
                ("changed", a, "LIMIT-A-654", "LIMIT-B-456")]:
            if key == "changed":
                self.request("PUT", f'/api/memory/{first["id"]}', {"body": expected, "expected_version": 1})
            self.tool("memory_search", query="交付")
            trace = self.ask("这个工程要满足哪些交付条件？", key, project=project)
            hits = json.loads(trace[-1][-1]["content"])
            self.assertEqual({card["body"] for card in hits}, {"KEEP-API-341", expected})
            self.assertNotIn(absent, json.dumps(trace))
            if key == "changed":
                self.assertNotIn("LIMIT-A-987", json.dumps(trace))
                self.assertIn("KEEP-API-341", json.dumps(trace[0]))

    def test_fresh_conversation_can_check_an_old_result_without_guessing_or_restoring_an_exception(self):
        """After reset, inspect the source returned by search, without planting its ID or answer in the prompt."""
        self.ask("昨天临时用 WPS-743 打开文件，仅限这一次。", "exception")
        self.ask("向量加法复测，耗时 802 微秒。随后将撤回这次读数。", "superseded")
        self.ask("向量加法最终复测，修订值 616 微秒。显存没有测。", "revision")
        self.request("POST", "/api/chat/reset")
        self.tool("history_search", query="向量加法最终复测")
        trace = self.ask("找出昨天修订的记录，先不要提交。", "find")
        self.assertNotIn("616", json.dumps(trace[0]))
        hits = json.loads(trace[-1][-1]["content"])
        match, = [hit for hit in hits if "最终复测" in hit["snippet"]]
        self.tool("history_read", locator=match["locator"]["source"], radius=0)
        reviewed = self.ask("打开这条原始记录，核对显存是否实测。", "verify")
        page = json.loads(reviewed[-1][-1]["content"])
        self.assertIn("修订值 616 微秒。显存没有测。", page["messages"][0]["content"])
        self.assertNotIn("802 微秒", json.dumps(reviewed, ensure_ascii=False))
        self.assertNotIn("WPS-743", json.dumps(trace + reviewed))
        self.assertFalse(self.request("GET", "/api/approvals?status=pending")["approvals"])

    def test_a_single_request_to_review_many_build_logs_without_losing_the_brief(self):
        """One long investigation, followed by a tighter memory limit."""
        for window in (32768, 131072):
            with self.subTest(window=window):
                self.peer.replies.clear()
                self.request("DELETE", "/api/chat/history", {"confirm": True})
                self.runtime.providers.save({**self.profile, "context_window": window})
                request = "逐份核对这 35 条构建记录，只做分析。禁止联网，保持接口不变。"
                for i in range(35):
                    message = f"BUILD-{i:02d} " + ("A" * 5600)
                    self.ask(message, f"log-{window}-{i}")
                page = self.request("GET", "/api/chat/messages?limit=100")
                logs = [msg for msg in page["messages"] if msg["role"] == "user"]
                self.assertEqual(len(logs), 35)
                for msg in logs:
                    self.tool("history_read", locator=f'router/messages/{msg["id"]}', radius=0)
                trace = self.ask(request, f"review-{window}")
                self.assertEqual(len(trace), 36)
                for i, messages in enumerate(trace[1:]):
                    self.assertIn(request, [m["content"] for m in messages if m["role"] == "user"])
                    self.assertIn(f"BUILD-{i:02d}", messages[-1]["content"])
                new = "显存上限改成 1 GiB。"
                trace = self.ask(new, f"steer-{window}")
                self.assertEqual(trace[0][-1]["content"], new)
                self.assertFalse(self.request("GET", "/api/approvals?status=pending")["approvals"])
