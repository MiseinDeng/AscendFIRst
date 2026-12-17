"""Replay real upstream MCP tool payloads without using a workspace or device."""

import asyncio
import json
import os
import sys
import time
import unittest
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst import knowledge_mcp
from ascendfirst.feedback import ToolProblem


DOC_URL = "https://www.hiascend.com/document/detail/zh/CANNCommunityEdition/900/api/Copy.html"
DOC_PATH = "/doc_center/source/zh/CANNCommunityEdition/900/api/Copy.html"
DOC_TOOL = "ASCENDFIRST_ASCEND_DOC_MCP_URL"
CARD_TOOL = "ASCENDFIRST_KNOWLEDGE_CARD_MCP_URL"
CARD_PATH = "ops/ascendc/apis/Copy"
REVISION = "a" * 40


class Script:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []
        self.connections = []

    @asynccontextmanager
    async def connect(self, config):
        self.connections.append(config)
        yield self

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        value = next(self.replies)
        if callable(value):
            await value()
        if isinstance(value, str):
            return SimpleNamespace(is_error=False, structured_content=None,
                                   content=[SimpleNamespace(type="text", text=value)])
        return SimpleNamespace(is_error=False, structured_content=value, content=[])


def card(original, offset=0, next_offset=None, digest="f" * 64):
    return {"title": "Memory alignment", "path": CARD_PATH, "offset": offset, "content": original,
            "truncated": next_offset is not None, "next_offset": next_offset, "card_sha256": digest,
            "local_only": {"absolute_path": "C:/Users/private/notes"},
            "index": {"built_repository_state": {"commit": REVISION, "dirty": False}}}


class KnowledgeMcpTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, clear=True))

    def query(self, source="ascend_doc", *, query="对齐 Copy", target=None, path=None, offset=None, remaining=lambda: 15):
        return knowledge_mcp.search(source, query, target or {}, 2, path=path, offset=offset, remaining=remaining)

    def script(self, *replies, cards=False):
        name = CARD_TOOL if cards else DOC_TOOL
        os.environ[name] = "http://127.0.0.1:9876/mcp"
        script = Script(replies)
        self.enterContext(patch.object(knowledge_mcp, "_client", script.connect))
        return script

    def test_unconfigured_or_unsafe_configuration_does_not_connect(self):
        with patch.object(knowledge_mcp, "_client") as connect:
            self.assertEqual(self.query(), {"status": "unconfigured", "items": []})
            self.assertEqual(self.query("ascend_repo", query=None, path="cann/toolkit/"),
                             {"status": "unconfigured", "items": []})
            for url in ("http://external.example/mcp", "https://user@host/mcp", "https://host/mcp?api_key=secret"):
                os.environ[DOC_TOOL] = url
                self.assertEqual(self.query()["reason"], "invalid_url_configuration")
            del os.environ[DOC_TOOL]
            os.environ["ASCENDFIRST_ASCEND_DOC_MCP_COMMAND"] = '["npx", "ascend-doc-mcp"]'
            self.assertEqual(self.query()["reason"], "invalid_command_configuration")
            connect.assert_not_called()

    def test_ascend_doc_search_reads_only_an_allowed_publisher_original(self):
        search = json.dumps({"data": {"results": [
            {"title": "Private redirect", "firstDetailLink": "https://www.hiascend.com.evil.example/document/detail/a"},
            {"title": "Copy", "firstDetailLink": DOC_PATH.removeprefix("/doc_center/source/"),
             "version": "CANN 9.0.0"}], "vectorRecall": []},
            "meta": {"degraded": False}})
        body = f"> 文档链接：{DOC_URL}\n> 源文件路径：{DOC_PATH}（get_doc_content 输入用）\n\n# Original\n\n---\n数据来源：link"
        script = self.script(search, body)
        result = self.query(target={"product": "Atlas A3", "cann_version": "9.0.0", "debug": "PRIVATE"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["items"], [{"title": "Original", "source_url": DOC_URL, "source_kind": "ascend_doc",
                         "source_path": DOC_PATH, "document_version": "9.0.0", "version_channel": "900",
                         "content": "# Original"}])
        self.assertEqual(script.calls, [("search_docs", {"keyword": "%E5%AF%B9%E9%BD%90%20Copy", "tab": "DOC",
                          "limit": 4, "output": "json", "product": "Atlas A3", "version": "900"}),
                         ("get_doc_content", {"url": "https://www.hiascend.com" + DOC_PATH, "format": "detail"})])
        self.assertEqual(self.query(path="/doc_center/source/%2E%2E/private.md")["reason"], "invalid_source_path")
        self.assertEqual(len(script.connections), 1)

    def test_repository_discovery_directory_and_branch_file_are_distinct(self):
        url = "https://atomgit.com/cann/toolkit"
        index = {"data": {"results": [{"repoUrl": "https://atomgit.com.evil.test/cann/toolkit"},
                 {"repoUrl": url, "resolvedRef": "master", "commitSha": REVISION, "summary": "Docs"}]}}
        listing = {"data": {"items": [{"path": "examples/test.md"}, {"path": "examples/run", "isDir": True},
                                       {"path": "examples/../private"}, {"path": "other.md"}]}}
        script = self.script(index, index, listing, index, '# Sample', index)
        result = self.query("ascend_repo")
        self.assertFalse(result["items"])
        self.assertEqual([e["path"] for e in result["entries"]], ["cann/toolkit/"])
        directory = self.query("ascend_repo", query=None, path="cann/toolkit/examples/")
        self.assertEqual([e["path"] for e in directory["entries"]],
                         ["cann/toolkit/examples/run/", "cann/toolkit/examples/test.md"])
        file = next(entry["path"] for entry in directory["entries"] if entry["type"] == "file")
        page, = self.query("ascend_repo", query=None, path=file)["items"]
        self.assertEqual(page["content"], "# Sample")
        self.assertNotIn("source_revision", page)
        self.assertEqual(page["source_url"], url + "/blob/master/examples/test.md")
        self.assertEqual(script.calls[-1], ("get_repo_file", {"repoUrl": url, "filePath": "examples/test.md"}))
        self.assertEqual(self.query("ascend_repo", path="other/toolkit/a.md")["reason"], "path_not_indexed")
        for unsafe in ("../p/a.md", "cann/toolkit/../private", "/home/notes", "https://example.org/a"):
            self.assertEqual(self.query("ascend_repo", path=unsafe)["reason"], "invalid_source_path")
        self.assertEqual(len(script.connections), 4)

    def test_large_repository_directory_pages_every_clean_child_without_reading_any_file(self):
        url = "https://atomgit.com/cann/toolkit"
        index = {"data": {"results": [{"repoUrl": url}]}}
        path = "cann/toolkit/examples/"
        requested = [f"examples/shared-prefix-{index:03d}.md" for index in range(84)]
        requested.append("examples/unusual~final.md")
        rows = [{"path": child} for child in requested]
        rows.extend([{"path": "examples/../private"}, {"path": "elsewhere.md"},
                     {"path": "examples/nested/file.md"}, {"path": requested[12]}])
        script = self.script(index, {"data": {"items": rows}}, index, {"data": {"items": list(reversed(rows))}},
                             index, {"data": {"items": rows}})
        paths = []
        offset = 0
        for count, expected_offset in [(40, 40), (40, 80), (5, None)]:
            page = self.query("ascend_repo", query=None, path=path, offset=offset)
            self.assertEqual(page["status"], "ok")
            self.assertEqual(page["items"], [])
            self.assertEqual(page["offset"], offset)
            self.assertEqual(page["available_entries"], len(requested))
            self.assertEqual(page["next_offset"], expected_offset)
            self.assertEqual(len(page["entries"]), count)
            paths.extend(row["path"] for row in page["entries"])
            offset = page["next_offset"]
        self.assertEqual(paths, ["cann/toolkit/" + child for child in requested])
        self.assertEqual(script.calls, [("search_repos", {"keyword": "toolkit", "org": "cann", "output": "json"}),
                                       ("list_repo_files", {"repoUrl": url, "path": "examples/", "output": "json"})] * 3)

    def test_reports_upstream_partial_directory_without_inventing_a_next_page(self):
        index = {"data": {"results": [{"repoUrl": "https://atomgit.com/cann/toolkit"}]}}
        listing = {"data": {"items": [{"path": "examples/found.md"}]}, "meta": {"degraded": True}}
        script = self.script(index, listing)
        page = self.query("ascend_repo", query=None, path="cann/toolkit/examples/")
        self.assertEqual((page["status"], page["reason"]), ("partial", "upstream_directory_partial"))
        self.assertIsNone(page["next_offset"])
        self.assertEqual(page["entries"], [{"type": "file", "path": "cann/toolkit/examples/found.md"}])
        with self.assertRaisesRegex(ValueError, "ascend_repo directory"):
            self.query("ascend_repo", query=None, path="cann/toolkit/examples/found.md", offset=2)
        self.assertEqual(len(script.connections), 1)

    def test_truncated_manual_is_marked_as_an_excerpt(self):
        body = f"> 文档链接：{DOC_URL}\n\n# Copy\n前半段\n\n⚠️ 本文档共 20000 字符，已截断\n"
        self.script(body)
        result = self.query(path=DOC_PATH)
        self.assertEqual((result["status"], result["reason"]), ("partial", "upstream_excerpt"))
        page, = result["items"]
        self.assertTrue(page["excerpt_only"])
        self.assertEqual(page["content"], "# Copy\n前半段")

    def test_oversized_structured_response_stays_out_of_saved_results(self):
        self.script({"data": {"sidecar": "x" * knowledge_mcp._MAX_RESPONSE}})
        result = self.query()
        self.assertEqual(result["reason"], "invalid_response")
        self.assertEqual(result["items"], [])

    def test_card_pages_are_read_by_handle_and_only_publish_upstream_provenance(self):
        digest = sha256(b"line 1\nline 2").hexdigest()
        final = card("line 2", offset=1, digest=digest)
        final["source_headers"] = ["include/adv_api/activation/gelu.h", "C:/secret.h", "include/../private.h",
                                   "https://bad.example/private.h", "/include/private.h"]
        final["links"] = [{"path": "ops/ascendc/apis/Other", "text": "See also"}, {"path": "/ops/absolute"},
                          {"path": "https://bad.example/path"}]
        script = self.script({"results": [{"path": CARD_PATH}, {"path": "ops/../../secret"}]},
                             card("line 1\n", next_offset=1, digest=digest), final, cards=True)
        result = self.query("knowledge_card", target={"product": "fixture_future_platform"})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["items"], [{"title": "Memory alignment", "source_kind": "knowledge_card",
                          "source_url": f"https://gitcode.com/cann/cannbot-knowledge/blob/{REVISION}/knowledge/{CARD_PATH}.md",
                          "source_path": CARD_PATH, "source_revision": REVISION, "source_sha256": digest,
                          "content": "line 1\nline 2", "related_paths": [
                              {"path": "include/adv_api/activation/gelu.h", "source": "devkit", "label": "header_hint"},
                              {"path": "ops/ascendc/apis/Other", "source": "knowledge_card", "label": "See also"}]}])
        self.assertEqual(script.calls, [("search", {"query": "对齐 Copy", "platform": ["fixture_future_platform"], "limit": 2}),
                         ("read_card", {"path": CARD_PATH, "offset": 0, "limit": 200}),
                         ("read_card", {"path": CARD_PATH, "offset": 1, "limit": 200})])

    def test_card_scan_requires_platform_and_drops_a_changing_card(self):
        script = self.script(card("line 1", next_offset=1), card("line 2", offset=1, digest="b" * 64), cards=True)
        for product in (None, "Unknown hardware", "昇腾", "Atlas A3 / Ascend 910C"):
            self.assertEqual(self.query("knowledge_card", target={"product": product})["status"], "target_required")
        self.assertEqual(script.calls, [])
        self.assertEqual(script.connections, [])
        self.assertEqual(self.query("knowledge_card", path=CARD_PATH), {"status": "unavailable", "items": [],
                                                                       "reason": "card_changed"})

    def test_timeout_preserves_completed_original_and_stops_further_reads(self):
        cancelled = []

        async def blocked():
            try:
                await asyncio.sleep(5)
            finally:
                cancelled.append(True)

        second = DOC_URL.replace("Copy.html", "CopyLater.html")
        script = self.script({"results": [{"url": DOC_URL}, {"url": second}]},
                             {"content": "original", "url": DOC_URL}, blocked)
        started = time.monotonic()
        result = self.query(remaining=lambda: 0.1 - (time.monotonic() - started))
        self.assertEqual((result["status"], result["reason"]), ("partial", "timeout"))
        self.assertEqual([item["content"] for item in result["items"]], ["original"])
        self.assertEqual(cancelled, [True])
        self.assertEqual(len(script.calls), 3)

    def test_caller_cancellation_propagates(self):
        self.script(lambda: asyncio.sleep(5))
        started = time.monotonic()

        def remaining():
            if time.monotonic() - started > 0.05:
                raise ToolProblem("cancelled", "Query cancelled", "None")
            return 10

        with self.assertRaisesRegex(ToolProblem, "Query cancelled"):
            self.query(remaining=remaining)


class KnowledgeMcpWireTests(unittest.TestCase):
    def test_sdk_stdio_session_launches_only_with_a_clean_subprocess_environment(self):
        try:
            from mcp import Client
            from mcp import __file__ as sdk
        except ImportError:
            self.skipTest("Optional MCP SDK is not installed")
        self.assertTrue(Client)
        folder = Path(sdk).resolve().parent.parent
        fake_server = dedent(f'''\
            import os
            import site
            from hashlib import sha256
            site.addsitedir({str(folder)!r})
            from mcp.server import MCPServer

            server = MCPServer("fake-knowledge")

            @server.tool()
            def read_card(path: str, offset: int, limit: int) -> dict:
                assert not os.environ.get("ASCENDFIRST_FIXTURE_PRIVATE")
                assert os.environ["CANNBOT_MCP_LOG"] == "off"
                assert os.path.abspath(os.getcwd()) == os.environ["HOME"]
                assert offset == 0
                content = "An isolated card source."
                return {{"path": path, "title": "Test card", "content": content, "offset": offset,
                        "card_sha256": sha256(content.encode()).hexdigest(), "truncated": False}}

            server.run()
        ''')
        directory = Path(self.enterContext(TemporaryDirectory()))
        server_file = directory / "server.py"
        server_file.write_text(fake_server, encoding="utf-8")
        config = json.dumps([sys.executable, str(server_file)])
        started = time.monotonic()
        with patch.dict(os.environ, {"ASCENDFIRST_KNOWLEDGE_CARD_MCP_COMMAND": config,
                                    "ASCENDFIRST_FIXTURE_PRIVATE": "fixture-sensitive-value"}):
            result = knowledge_mcp.search("knowledge_card", "Alignment", {}, 1, path=CARD_PATH,
                                          remaining=lambda: 15 - (time.monotonic() - started))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["items"][0]["content"], "An isolated card source.")
