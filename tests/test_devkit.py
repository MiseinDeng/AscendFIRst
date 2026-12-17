"""Release-aware catalog lookup, fallback and evidence boundaries (no live access)."""

import base64
import hashlib
import json
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from ascendfirst import devkit
from ascendfirst.feedback import ToolProblem
from ascendfirst.official_docs import OfficialDocs

if __package__:
    from .test_official_docs import TARGET, public_fixture
else:
    from test_official_docs import TARGET, public_fixture


COMMIT = "1" * 40
HEAD = "2" * 40
ROOT = devkit.RAW + COMMIT + "/"
VERSION = {"cann_version": "12.10.13-beta.2"}


def published(sha=COMMIT):
    records = [HEAD + " HEAD\n", "a" * 40 + " refs/tags/v12.10.13-beta2 peeled:" + sha + "\n",
               COMMIT + " refs/tags/v7.9.1\n"]
    return ("".join(f"{len(line) + 4:04x}" + line for line in records) + "0000").encode()


class DevkitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.calls = []
        self.pages = {
            devkit.REFS: published(),
            ROOT + "docs/README.md": b"[API](./zh/api/README.md)",
            ROOT + "docs/zh/api/README.md": (
                "- [Sink](sink.md)\n  - [Move](a.md)\n- [Source](source.md)\n  - [Move](b.md)\n"
                "- [MoveFast](fast.md)\n- [Move（ToCache）](c.md)\n"
                "- [Move](https://example.org/other.md)\n- [Move](../../../../leak.cpp)\n"
                "- [Move](%2e%2e/%2e%2e/%2e%2e/%2e%2e/pwn.cpp)\n").encode(),
            ROOT + "docs/zh/api/a.md": b"# Move\n\nSink implementation",
            ROOT + "docs/zh/api/b.md": ("# Move\n## 产品支持情况\n<!-- device -->\n"
                "<table><tr><td>New</td><td>支持</td></tr><tr><td>Old</td><td>不支持</td></tr></table>\n"
                "## 说明\n[示例](../../../examples/move/main.asc)\noriginal").encode(),
            ROOT + "docs/zh/api/c.md": b"# Move (ToCache)\n  test variant",
            ROOT + "docs/zh/guide/index.md": "# 公开算子开发指南\n- [指令流水](pipes.md)".encode(),
            ROOT + "docs/zh/guide/pipes.md": "# 指令流水\n正文".encode(),
            ROOT + "examples/move/main.asc": b"// Sample\nvoid Run() {}\n",
        }
        self.docs = OfficialDocs(temp.name, devkit_fetch=self.fetch)

    def fetch(self, url):
        self.calls.append(url)
        if url not in self.pages:
            raise HTTPError(url, 404, "Not found", {}, None)
        return self.pages[url]

    def test_pinned_overload_sample_and_raw_line_numbers(self):
        answer = self.docs.search("Source::Move", VERSION)
        hit, = answer["results"]
        self.assertEqual(hit["version_relation"], "exact")
        self.assertEqual(hit["source_revision"], COMMIT)
        self.assertEqual(hit["source_path"], "docs/zh/api/b.md")
        self.assertEqual(hit["product_scope"], ["New | 支持", "Old | 不支持"])
        self.assertNotIn("Source::Move", "".join(self.calls))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.docs.read(hit["reference"], 7, 1)["content"], "original")
        path = hit["related_paths"][0]["path"]
        page, = self.docs.search("example", VERSION, path=path, revision=COMMIT)["results"]
        self.assertEqual(page["source_path"], "examples/move/main.asc")
        self.assertEqual(page["source_sha256"], hashlib.sha256(self.pages[ROOT + path]).hexdigest())
        self.assertIn("void Run", self.docs.read(page["reference"])["content"])
        self.assertEqual(self.docs.search("Move ToCache", VERSION)["results"][0]["title"], "Move (ToCache)")
        self.assertFalse(any("fast.md" in u or "pwn" in u or "leak" in u or "example.org" in u for u in self.calls))

    def test_api_ranking_prefers_exact_names_and_explicit_movement_qualifiers(self):
        folder = "docs/zh/api/"
        catalog = {
            "DataCopy_L0CToL1.md": "DataCopy（L0C到L1数据搬运）",
            "L1_BiasTable_data_move.md": "L1与BiasTable Buffer数据搬运",
            "copy_l1_to_biastable.md": "copy（L1 Buffer到BiasTable Buffer数据搬运）",
            "DataCopy_L1ToBiasTable.md": "DataCopy（L1ToBiasTable-Buffer数据搬运）",
            "DataCopyPad.md": "DataCopyPad（非对齐数据搬运）",
            "SetAtomicAdd.md": "SetAtomicAdd",
            "SetAtomicNone.md": "SetAtomicNone",
            "LoadDataWithTranspose.md": "LoadDataWithTranspose（转置加载）",
            "Transpose.md": "Transpose",
        }
        self.pages[ROOT + folder + "README.md"] = "".join(
            f"- [{title}]({file})\n" for file, title in catalog.items()).encode("utf-8")
        for file, title in catalog.items():
            self.pages[ROOT + folder + file] = f"# {title}\nFixture source.".encode("utf-8")
        for query, expected in (
            ("DataCopy BiasTable L1 搬运 限制 支持产品", "DataCopy_L1ToBiasTable.md"),
            ("DataCopy L0C L1 搬运", "DataCopy_L0CToL1.md"),
            ("DataCopy_L1ToBiasTable", "DataCopy_L1ToBiasTable.md"),
            ("SetAtomicAdd 原子加 约束", "SetAtomicAdd.md"),
            ("LoadDataWithTranspose 转置", "LoadDataWithTranspose.md"),
        ):
            with self.subTest(query=query):
                result = self.docs.search(query, VERSION, source="devkit")
                self.assertEqual(result["results"][0]["source_path"], folder + expected)
                self.assertEqual(result["results"][0]["source_revision"], COMMIT)
        result = self.docs.search("Transpose", VERSION, source="devkit")
        self.assertEqual([item["source_path"] for item in result["results"]], [folder + "Transpose.md"])

    def test_sample_name_finds_a_directory_through_the_public_tree(self):
        subtree = "3" * 40
        sample = "01_simd_cpp_api/00_introduction/01_add/vector_add"
        self.pages[devkit.API + f"git/trees/{COMMIT}?per_page=100"] = json.dumps({
            "sha": COMMIT, "tree": [{"path": "examples", "type": "tree", "sha": subtree}],
        }).encode()
        self.pages[devkit.API + f"git/trees/{subtree}?recursive=1&per_page=100"] = json.dumps({
            "sha": subtree, "tree": [{"path": sample, "type": "tree"},
                                     {"path": "../vector_add", "type": "tree"}],
        }).encode()
        path = f"examples/{sample}"
        self.pages[ROOT + path + "/README.md"] = b"# Direct invocation sample\n\n[Build](./CMakeLists.txt)"
        result = self.docs.search("vector_add", VERSION, source="devkit")
        self.assertEqual(result["entries"], [{"path": path, "type": "dir"}])
        hit, = result["results"]
        self.assertEqual((hit["source_path"], hit["source_revision"]), (path + "/README.md", COMMIT))
        self.assertEqual(hit["related_paths"], [{"path": path + "/CMakeLists.txt", "label": "Build"}])

    def test_raw_denial_recovers_the_same_git_blob_from_contents(self):
        path = "examples/move/CMakeLists.txt"
        body = b"add_executable(vector_add main.asc)\n"
        contents_url = devkit.API + f"contents/{path}?ref={COMMIT}"
        response = {"path": path, "type": "file", "encoding": "base64", "size": len(body),
                    "content": base64.encodebytes(body).decode(),
                    "sha": hashlib.sha1(f"blob {len(body)}\0".encode() + body, usedforsecurity=False).hexdigest()}

        def fetch(url):
            if url == ROOT + path:
                raise HTTPError(url, 403, "Forbidden", {}, None)
            return self.fetch(url)

        self.docs.devkit_fetch = fetch
        self.pages[contents_url] = json.dumps(response).encode()
        recovered = self.docs.search("CMake", VERSION, path=path)
        self.assertEqual(recovered["status"], "ok")
        self.assertIn(contents_url, self.calls)
        hit, = recovered["results"]
        self.assertEqual(hit["source_revision"], COMMIT)
        self.assertEqual(hit["source_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(self.docs.read(hit["reference"])["content"], body.decode().rstrip("\n"))
        self.pages[contents_url] = json.dumps({**response, "sha": "f" * 40}).encode()
        invalid = self.docs.search("CMake", VERSION, path=path)
        self.assertEqual((invalid["status"], invalid["reason"], invalid["results"]), ("unavailable", "http_403", []))

    def test_topic_no_match_and_partial_failure(self):
        self.assertEqual(self.docs.search("公开算子开发", VERSION)["results"][0]["source_path"], "docs/zh/guide/index.md")
        self.assertEqual(self.docs.search("指令流水", VERSION)["results"][0]["source_path"], "docs/zh/guide/pipes.md")
        self.assertEqual(self.docs.search("UnrelatedMethod", VERSION)["status"], "no_match")
        del self.pages[ROOT + "docs/zh/api/a.md"]
        partial = self.docs.search("Move", VERSION)
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["reason"], "http_404")
        self.assertEqual(len(partial["results"]), 2)

    def test_no_version_or_wrong_release_is_not_an_exact_match(self):
        self.pages[devkit.RAW + HEAD + "/README.md"] = b"# Upstream branch"
        hit, = self.docs.search("topic", path="README.md")["results"]
        self.assertEqual((hit["source_revision"], hit["version_relation"]), (HEAD, "unconfirmed"))
        self.assertIsNone(hit["document_version"])
        other = self.docs.search("Move", {"cann_version": "12.10.13"})
        self.assertEqual(other["status"], "version_unavailable")
        self.assertIn("12.10.13-beta2", other["available_versions"])
        self.assertEqual(self.docs.search("Move", VERSION, revision=HEAD)["status"], "version_mismatch")
        self.assertFalse(any("/api/" in url for url in self.calls))

    def test_directory_and_source_update_keep_prior_reference(self):
        listing = devkit.API + "contents/examples/move?ref=" + COMMIT
        self.pages[listing] = json.dumps([{"path": "examples/move/main.asc", "type": "file"},
                                          {"path": "../private", "type": "file"}]).encode()
        entries = self.docs.search("sample", VERSION, path="examples/move/")["entries"]
        self.assertEqual(entries, [{"path": "examples/move/main.asc", "type": "file"}])
        old, = self.docs.search("Source::Move", VERSION)["results"]
        self.pages[devkit.REFS] = published(HEAD)
        self.pages[devkit.RAW + HEAD + "/docs/zh/api/b.md"] = b"New wording"
        new, = self.docs.search("Move", VERSION, path=old["source_path"])["results"]
        self.assertNotEqual(old["reference"], new["reference"])
        self.assertIn("original", self.docs.read(old["reference"])["content"])

    def test_other_catalog_can_succeed_and_does_not_lose_failures(self):
        def denied(url):
            raise HTTPError(url, 403, "Forbidden", {}, None)

        self.docs.devkit_fetch = denied
        self.docs.fetch = public_fixture().__getitem__
        result = self.docs.search("TQue::AllocTensor", TARGET)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([entry["source"] for entry in result["attempts"]], ["devkit", "manual"])
        self.assertEqual(result["attempts"][0]["reason"], "http_403")
        self.assertEqual(result["results"][0]["source_kind"], "manual")
        self.docs.fetch = denied
        self.assertEqual(self.docs.search("FailedLookup", TARGET)["status"], "unavailable")

    def test_public_scope_and_fast_cancellation(self):
        for path in ("../outside", "C:/private", "/absolute", "docs/%2e%2e", "a?#", "https://example.org", "a\\b"):
            with self.assertRaises(ValueError):
                self.docs.search("API", VERSION, path=path)
        self.assertFalse(self.calls)
        started = threading.Event()
        quit = threading.Event()

        def slow(url):
            started.set()
            quit.wait(3)
            return self.fetch(url)

        self.docs.devkit_fetch = slow
        begin = time.monotonic()
        try:
            with self.assertRaises(ToolProblem) as cm:
                self.docs.search("Move", VERSION, cancel=started.is_set)
            self.assertEqual(cm.exception.code, "web_request_cancelled")
            self.assertLess(time.monotonic() - begin, 1.5)
        finally:
            quit.set()

    def test_manual_with_other_channel_is_not_a_version_match(self):
        item = {"title": "Other channel", "source_kind": "ascend_doc", "document_version": None,
                "source_url": "https://www.hiascend.com/document/detail/zh/CANNCommunityEdition/700/api/Move.html",
                "version_channel": "700", "excerpt_only": True, "content": "partial text"}
        reply = {"status": "partial", "reason": "upstream_excerpt", "items": [item]}
        with patch("ascendfirst.knowledge_mcp.search", return_value=reply):
            result = self.docs.search("Move", VERSION, source="ascend_doc")
        hit, = result["results"]
        self.assertEqual((result["status"], hit["version_relation"]), ("version_mismatch", "different"))
        self.assertTrue(self.docs.read(hit["reference"])["excerpt_only"])

    def test_large_single_line_source_and_retrieval_after_corruption(self):
        body = "x" * 32_007
        path = "examples/move/main.asc"
        self.pages[ROOT + path] = body.encode()
        original, = self.docs.search(target=VERSION, path=path)["results"]
        ref = original["reference"]
        saved = self.docs.directory / (ref + ".json")
        saved.write_bytes(b"!" * saved.stat().st_size)
        with self.assertRaisesRegex(ValueError, "did not match"):
            self.docs.read(ref)
        recovered, = self.docs.search("sample", VERSION, path=path)["results"]
        self.assertEqual(recovered["reference"], ref)
        first = self.docs.read(ref)
        self.assertTrue(first["wrapped_lines"])
        second = self.docs.read(ref, first["next_line"])
        third = self.docs.read(ref, second["next_line"])
        self.assertIsNone(third["next_line"])
        self.assertEqual(first["content"] + second["content"] + third["content"], body)

    def test_mcp_sources_are_explicit_card_is_a_hint(self):
        item = {"source_kind": "knowledge_card", "source_path": "ops/example", "source_revision": COMMIT,
                "source_url": "https://gitcode.com/cann/cannbot-knowledge", "title": "Note",
                "document_version": "12.10.13-beta.2", "content": "One prior experience",
                "related_paths": [{"path": "include/adv_api/activation/gelu.h", "source": "devkit",
                                   "label": "header_hint"}]}
        with patch("ascendfirst.knowledge_mcp.search", return_value={"status": "ok", "items": [item]}) as client:
            self.docs.search("Move", VERSION)
            client.assert_not_called()
            result = self.docs.search("Move", VERSION, source="knowledge_card")
            hit, = result["results"]
            self.assertEqual(hit["version_relation"], "unconfirmed")
            self.assertEqual(hit["evidence_kind"], "knowledge_hint")
            self.assertEqual(self.docs.read(hit["reference"])["source_path"], "ops/example")
            self.assertEqual(self.docs.read(hit["reference"])["related_paths"], item["related_paths"])
            self.assertEqual(self.docs.search("Move", {**VERSION, "offline": True}, source="ascend_doc")["status"], "offline")
            client.assert_called_once()
