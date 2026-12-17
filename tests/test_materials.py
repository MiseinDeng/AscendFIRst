"""Local checks for model transports, experience cards, and mounted material."""

import json
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ascendfirst.knowledge import Knowledge
from ascendfirst.memory import ExperienceMemory
from ascendfirst.providers import ProviderError, ProviderRegistry
from ascendfirst.store import Store, encode, now


TOOL = {"name": "check", "description": "Check a value", "parameters": {"type": "object"}}
USER = {"role": "user", "content": "Check this."}


def sse(events, done=False):
    frames = [f"data: {json.dumps(event)}\r\n\r\n" for event in events]
    return "".join(frames) + ("data: [DONE]\r\n\r\n" if done else "")


class MockEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self):
        payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.command, self.path, dict(self.headers), json.loads(payload) if payload else None))
        status, content_type, body = self.server.replies.pop(0)
        raw = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Retry-After", "0")
        self.end_headers()
        self.wfile.write(raw)

    do_POST = do_GET = respond


class ProvidersTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.registry = ProviderRegistry(self.directory)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockEndpoint)
        self.server.requests, self.server.replies = [], []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"

    def test_openai_stream_retries_usage_and_replay(self):
        self.registry.save({"id": "primary", "base_url": self.base, "model": "mock-one", "api_key": "secret-test-key"})
        self.assertNotIn("secret-test-key", (self.directory / "model-providers.json").read_text())
        self.assertTrue(self.registry.list()[0]["default"])
        self.assertTrue(self.registry.list()[0]["api_key_configured"])
        self.assertEqual(self.registry.redact("authorization: secret-test-key"), "authorization: [redacted]")
        frames = [
            {"choices": [{"delta": {"reasoning_content": "Check ", "tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "check", "arguments": '{"x":'}}]}}]},
            {"choices": [{"delta": {"reasoning_content": "reason", "tool_calls": [
                {"index": 0, "function": {"arguments": "7}"}}]}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 5}},
        ]
        plain = {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}
        self.server.replies.extend([(429, "application/json", {}), (500, "application/json", {}),
                                    (200, "text/event-stream", sse(frames, True)), (200, "application/json", plain),
                                    (200, "application/json", {"data": [{"id": "mock-one"}]}),
                                    (200, "application/json", plain)])
        reply = self.registry.complete([USER], [TOOL])
        self.assertEqual(reply["reasoning_content"], "Check reason")
        self.assertEqual(reply["tool_calls"], [{"id": "c1", "name": "check", "arguments": {"x": 7}}])
        self.assertEqual(reply["usage"]["total_tokens"], 13)
        self.assertEqual(len(self.server.requests), 3)
        self.assertEqual(self.registry.complete([USER, reply, {"role": "tool", "tool_call_id": "c1", "content": "7"}],
                                                [TOOL])["content"], "OK")
        _, path, headers, payload = self.server.requests[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer secret-test-key")
        self.assertEqual(payload["messages"][1]["reasoning_content"], "Check reason")
        self.assertEqual(payload["tools"][0]["function"], TOOL)
        self.assertEqual(self.registry.list_models({"id": "primary"}), ["mock-one"])
        self.assertTrue(self.registry.test_connection({"id": "primary"})["ok"])
        self.assertEqual(self.registry.set_default("primary")["id"], "primary")
        self.assertTrue(self.registry.delete("primary"))
        self.assertEqual(self.registry.list(), [])

    def test_anthropic_thinking_signature_and_nonstream_tool_calls(self):
        self.registry.save({"id": "claude", "base_url": self.base, "protocol": "anthropic",
                            "model": "mock-two", "api_key": "secret-test-key", "thinking_mode": "on",
                            "thinking_budget": 1536})
        frames = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Read."}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "xyz"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "tool_use", "id": "toolu1", "name": "check", "input": {}}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta", "partial_json": '{"value":9}'}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "usage": {"output_tokens": 6}, "delta": {"stop_reason": "tool_use"}},
            {"type": "message_stop"},
        ]
        plain = {"stop_reason": "tool_use",
                 "content": [{"type": "tool_use", "id": "toolu2", "name": "check", "input": {"value": 10}}]}
        self.server.replies.extend([(200, "text/event-stream", sse(frames)), (200, "application/json", plain),
                                    (200, "application/json", plain)])
        reply = self.registry.complete([USER], [TOOL])
        self.assertEqual(reply["usage"]["total_tokens"], 15)
        self.assertEqual(reply["reasoning_content"], "Read.")
        self.assertEqual(reply["tool_calls"][0]["arguments"], {"value": 9})
        history = [USER, reply, {"role": "tool", "tool_call_id": "toolu1", "content": "9"}]
        second = self.registry.complete(history, [TOOL])
        self.assertEqual(second["tool_calls"][0]["arguments"], {"value": 10})
        _, path, _, payload = self.server.requests[-1]
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(payload["thinking"]["budget_tokens"], 1536)
        self.assertEqual(payload["messages"][1]["content"][0]["signature"], "xyz")
        self.assertEqual(payload["messages"][2]["content"][0]["tool_use_id"], "toolu1")
        self.assertEqual(payload["tools"][0]["input_schema"], TOOL["parameters"])
        self.registry.save({"id": "claude", "model": "other-revision", "streaming": False})
        self.registry.complete(history, [TOOL])
        payload = self.server.requests[-1][3]
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["messages"][1]["content"][0]["type"], "tool_use")

    def test_incomplete_stream_never_returns_partial_tools(self):
        self.registry.save({"id": "test", "base_url": self.base, "model": "mock"})
        partial = sse([{"choices": [{"delta": {"content": "cut"}}]}])
        self.server.replies.extend([(200, "text/event-stream", partial)] * 3)
        with self.assertRaisesRegex(ProviderError, "did not complete"):
            self.registry.complete([USER])
        self.assertEqual(self.server.replies, [])


class LocalMaterialsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.store = Store(self.directory / "state")
        self.addCleanup(self.store.close)
        self.memory = ExperienceMemory(self.store)
        self.knowledge = Knowledge(self.store.state_dir, self.store)

    def test_fts_and_markdown_json_round_trip(self):
        body = "保留原文。\r\n\r\n```cpp\nvalue = 1;\n```\n<!-- ascendfirst-experience -->\n "
        card = self.memory.save({"title": "Useful tiling", "body": body, "tags": ["A3"], "pinned": True})
        self.assertEqual(self.memory.list("tiling", ["A3"], True), [card])
        self.assertEqual(self.memory.list("原文"), [card])
        self.assertEqual(self.memory.list('tiling" OR *'), [])
        for format in ("json", "markdown"):
            exported = self.memory.export(format)
            portable = Store(self.directory / ("import-" + format))
            self.addCleanup(portable.close)
            restored, = ExperienceMemory(portable).import_text(exported, format)
            for field in ("title", "body", "tags"):
                self.assertEqual(restored[field], card[field])
            self.assertEqual(restored["source"], "import")
            self.assertFalse(restored["pinned"])
        edited = self.memory.save({"enabled": False, "title": "Revised tile"}, card["id"],
                                  expected_version=card["version"])
        self.assertEqual(self.memory.list("tiling"), [])
        self.assertEqual(self.memory.list("revised", enabled=False), [edited])
        self.assertEqual(edited["body"], body)

    def test_distillation_receives_ticket_evidence_once(self):
        project = self.store.save_project({"root": str(self.directory)})
        ticket = self.store.create_ticket(project["id"], "Improve current kernel")
        data = {"stages": {"build": {"stdout": "compiled", "stderr": "warning"}},
                "paired": [{"baseline": 4.0, "candidate": 3.0}]}
        self.store.write("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         ("run-1", ticket["id"], ticket["attempt_no"], None, None, "a" * 64, "b" * 64,
                          "failed", 1, encode({"source_dir": "source", "diff": "+ changed"}), encode(data), now()))
        calls = []

        def complete(messages):
            calls.append(json.loads(messages[-1]["content"]))
            return {"content": json.dumps({"title": "Change", "body": "Compiled", "tags": ["test"]})}

        card, = self.memory.distill_from_ticket(ticket["id"], complete)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["runs"][0]["evidence"], data)
        self.assertEqual(calls[0]["runs"][0]["diff"], "+ changed")
        self.assertEqual(card["evidence"]["run_ids"], ["run-1"])

    def test_skill_source_and_mount_line_windows(self):
        folder = self.directory / "project" / "skills" / "example"
        folder.mkdir(parents=True)
        source = '---\r\nname: Example\r\ntags: ["NPU", "custom"]\r\n---\r\n# Keep me\r\n\r\ncmake\r\nmsprof\r\n"连续执行 3 轮优化"\r\n   '
        (folder / "SKILL.md").write_bytes(source.encode())
        root = self.directory / "project"
        self.store.save_project({"root": str(root)})
        skill, = self.knowledge.skills(root)
        self.assertEqual(skill["tags"], ["NPU", "custom"])
        self.assertEqual(self.knowledge.read(skill["virtual_path"], root=root)["content"], source)
        files = {path for path, _ in self.knowledge.files(root)}
        self.assertIn(skill["virtual_path"], files)
        self.knowledge.toggle_skill(skill["id"], False, root=root)
        self.assertEqual({path for path, _ in self.knowledge.files(root)}, files - {skill["virtual_path"]})
        self.knowledge.add_skill(folder)
        self.knowledge.toggle_skill(skill["id"], True)
        self.assertEqual(self.knowledge.read(skill["path"])["content"], source)
        self.knowledge.delete_skill(skill["id"])
        self.assertEqual(self.knowledge.skills(root), [])
        self.assertTrue((folder / "SKILL.md").exists())
        docs = self.directory / "notes"
        docs.mkdir()
        (docs / "example.md").write_bytes(b"start\r\nNeedle\r\nend")
        mount = self.knowledge.mount(docs, "cann-knowledge")
        needle, = self.knowledge.search("needle")
        self.assertEqual(needle["line"], 2)
        self.assertEqual(self.knowledge.read(needle["path"], 2, 2)["content"], "Needle\r\n")
        self.assertTrue(self.knowledge.unmount(mount["id"]))
        with self.assertRaises(KeyError):
            self.knowledge.read(needle["path"])

    def test_shallow_git_sync_and_update(self):
        def git(*arguments, cwd=self.directory):
            subprocess.run(["git", *arguments], check=True, cwd=cwd, capture_output=True)

        upstream = self.directory / "upstream"
        bare = self.directory / "bare.git"
        git("init", "-b", "main", str(upstream))
        git("init", "--bare", "-b", "main", str(bare))
        git("config", "user.name", "Test", cwd=upstream)
        git("config", "user.email", "test@example.test", cwd=upstream)
        for text in ("initial content", "updated content"):
            (upstream / "README.md").write_text(text, encoding="utf-8")
            git("add", "README.md", cwd=upstream)
            git("commit", "-m", text, cwd=upstream)
            git("push", str(bare), "main", cwd=upstream)
            mount = self.knowledge.sync_git_repo("asc-devkit", str(bare), "main")
            default = self.knowledge.sync_git_repo("default-ref", str(bare))
            self.assertEqual(self.knowledge.read("docs/asc-devkit/README.md")["content"], text)
            self.assertEqual(self.knowledge.read("docs/default-ref/README.md")["content"], text)
            self.assertEqual(Path(mount["archive"]), self.knowledge.state_dir / "knowledge"
                             / mount["mount_id"] / mount["resolved_revision"])
            self.assertTrue((Path(mount["archive"]) / "README.md").is_file())


if __name__ == "__main__":
    unittest.main()
