import hashlib
import json
import os
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from ascendfirst import devkit
from ascendfirst.coder import TicketCoder
from ascendfirst.eval import VERIFIED
from ascendfirst.official_docs import OfficialDocs
from ascendfirst.store import encode, new_id, now
if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


BASE = "https://www.hiascend.com/doc_center/source/zh/CANNCommunityEdition/791"
LANDING = BASE + "/index/index.html"
CATALOG = BASE + "/API/ascendcopapi/index.html"
FAMILY = BASE + "/API/ascendcopapi/TQue.html"
SOURCE = BASE + "/API/ascendcopapi/AllocTensor.html"
TARGET = {"cann_version": "7.9.1", "product": "Atlas A3"}


def public_fixture():
    return {
        LANDING: b'<h1>CANN</h1><a href="../API/ascendcopapi/index.html">Ascend C API</a>',
        CATALOG: b'<h1>API</h1><a href="TQue.html">TQue</a>',
        FAMILY: b'<h1>TQue</h1><a href="AllocTensor.html">AllocTensor</a>',
        SOURCE: ("<h1>AllocTensor</h1><h2>产品支持情况</h2><table>\n<tr>\n"
                 "<td><p>Atlas A3</p></td>\n<td><p>支持</p></td>\n</tr>\n<tr>"
                 "<td>Atlas Other</td><td>不支持</td></tr></table>"
                 "<h2>功能说明</h2><p>分配张量。</p><script>not original documentation</script>").encode(),
    }


class OfficialDocsTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = work.name
        self.pages = public_fixture()
        self.calls = []
        self.docs = OfficialDocs(work.name, fetch=self.fetch)

    def fetch(self, url):
        self.calls.append(url)
        if url not in self.pages:
            raise HTTPError(url, 404, "Not found", {}, None)
        return self.pages[url]

    def test_qualified_api_in_empty_workspace_and_offline_round_trip(self):
        self.pages[CATALOG] += b'<a href="OtherAllocTensor.html">AllocTensor</a>'
        found = self.docs.search("AscendC::TQue::AllocTensor", TARGET)
        self.assertEqual(self.calls, [LANDING, CATALOG, FAMILY, SOURCE])
        self.assertEqual(found["status"], "ok")
        self.assertEqual(found["target_product"], "Atlas A3")
        result, = found["results"]
        self.assertEqual(result["source_url"], SOURCE)
        self.assertEqual(result["source_sha256"], hashlib.sha256(self.pages[SOURCE]).hexdigest())
        self.assertEqual(result["version_channel"], "791")
        self.assertIsNone(result["document_version"])
        self.assertEqual(result["version_relation"], "channel_only")
        self.assertEqual(result["product_scope"], ["Atlas A3 | 支持", "Atlas Other | 不支持"])
        offline = OfficialDocs(self.directory, fetch=lambda url: self.fail(f"Offline read queried {url}"))
        front = offline.read(result["reference"], max_lines=2)
        self.assertEqual(front["next_line"], 3)
        rest = offline.read(result["reference"], start_line=front["next_line"])
        self.assertIn("分配张量。", rest["content"])
        self.assertNotIn("not original documentation", rest["content"])

    def test_retrieval_rejects_opaque_targets_and_links_leaving_release(self):
        with self.assertRaises(ValueError):
            self.docs.search("http://127.0.0.1/", TARGET)
        self.assertEqual(self.docs.search("AllocTensor")["status"], "target_required")
        self.pages[CATALOG] = b"""<h1>API</h1>
          <a href="https://www.hiascend.com.evil.local/doc_center/source/zh/CANNCommunityEdition/791/a.html">AllocTensor</a>
          <a href="https://user@www.hiascend.com/doc_center/source/zh/CANNCommunityEdition/791/a.html">AllocTensor</a>
          <a href="/doc_center/source/zh/CANNCommunityEdition/792/a.html">AllocTensor</a>
          <a href="%2e%2e/%2e%2e/a.html">AllocTensor</a>
          <a href="AllocTensor.html">AllocTensor</a>
        """
        self.assertEqual(self.docs.search("AllocTensor", TARGET)["status"], "ok")
        self.assertEqual(self.calls, [LANDING, CATALOG, SOURCE])
        with self.assertRaises(ValueError):
            self.docs.read("../../some-file")

    def test_publisher_version_and_updated_copy_have_separate_references(self):
        versioned = BASE + "/API/ascendcopapi/AllocTensor.md"
        self.pages[FAMILY] = b'<a href="AllocTensor.md">AllocTensor</a>'
        self.pages[versioned] = ("<!--Metadata\nversion: \"7.9.1\"\n-->\n# AllocTensor\n"
                                 "## 产品支持情况\n- Atlas A3：支持\n## 约束\nold text").encode()
        old, = self.docs.search("TQue::AllocTensor", TARGET)["results"]
        self.assertEqual(old["document_version"], "7.9.1")
        self.assertEqual(old["version_relation"], "exact")
        self.pages[versioned] = self.pages[versioned].replace(b"old text", b"new text").replace(b"7.9.1", b"7.9.2")
        updated = self.docs.search("TQue::AllocTensor", TARGET)
        self.assertEqual(updated["status"], "version_mismatch")
        new, = updated["results"]
        self.assertEqual(new["version_relation"], "different")
        self.assertNotEqual(old["reference"], new["reference"])
        self.assertIn("old text", self.docs.read(old["reference"])["content"])
        self.assertIn("new text", self.docs.read(new["reference"])["content"])
        (self.docs.directory / (new["reference"] + ".json")).write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "did not match"):
            self.docs.read(new["reference"])


class OfficialDocsIntegrationTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.pages, self.urls = public_fixture(), []

        def fetch(url):
            self.urls.append(url)
            return self.pages[url]

        self.runtime.knowledge.official.fetch = fetch
        self.project = self.runtime.store.save_project({"root": str(self.project_dir.resolve())})
        context = self.project_dir / ".cann" / "context.json"
        context.parent.mkdir()
        context.write_text(json.dumps({"target": TARGET}), encoding="utf-8")

    def test_from_bound_context_through_main_tool_and_offline_http_read(self):
        # An explicit comparison version wins only for this search.
        self.pages.update({url.replace("/791/", "/792/"): body for url, body in public_fixture().items()})
        self.assertEqual(self.request("GET", "/api/knowledge/mounts"), {"mounts": []})
        self.request("POST", "/api/knowledge/official/search", {"query": "AllocTensor"}, status=403, token=False)
        self.assertFalse(self.urls)
        normal_toolset = {tool.schema["name"]: tool for tool in self.runtime.router.schemas()}
        self.assertFalse(normal_toolset["search_official_docs"].schema["parameters"]["additionalProperties"])
        model_calls = []

        def local_scripted_reply(messages, tools, **_):
            model_calls.append(messages)
            if len(model_calls) == 1:
                self.assertIn("search_official_docs", [item["name"] for item in tools])
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "official-search", "name": "search_official_docs",
                        "arguments": {"query": "TQue::AllocTensor", "cann_version": "7.9.2"}}]}
            self.assertIn("project_declaration", json.dumps(messages))
            return {"role": "assistant", "content": "Located public documentation."}

        self.runtime.providers.complete = local_scripted_reply
        outcome = self.runtime.route("下面是项目内部源码名称 PRIVATE_KERNEL_X，只核查 AllocTensor。", project_id=self.project["id"])
        self.assertEqual(outcome["content"], "Located public documentation.")
        self.assertEqual(self.urls, [url.replace("/791/", "/792/") for url in (LANDING, CATALOG, FAMILY, SOURCE)])
        self.assertFalse(any("PRIVATE_KERNEL_X" in url for url in self.urls))
        hits = self.request("GET", "/api/knowledge/official/history")["results"]
        hit, = hits
        self.assertEqual(hit["target_evidence"]["version_conflicts"], {"request": "7.9.2"})
        self.assertEqual(hit["query_target"]["cann_version"], "7.9.2")
        self.assertEqual(hit["target_evidence"]["cann_version"], "7.9.1")
        inherited = self.runtime.knowledge.search_official("TQue::AllocTensor", root=self.project_dir)
        self.assertEqual(inherited["target_version"], "7.9.1")
        self.runtime.knowledge.official.fetch = lambda url: self.fail(f"Offline request accessed {url}")
        page = self.request("GET", "/api/knowledge/official/read?reference=" + hit["reference"])
        self.assertIn("分配张量。", page["content"])
        self.assertEqual(page["source_url"], SOURCE.replace("/791/", "/792/"))

    def test_exact_devkit_path_works_without_query_in_model_tools_and_http(self):
        revision = "a" * 40
        path = "examples/move/main.asc"
        expected_url = devkit.RAW + revision + "/" + path
        arguments = {"source": "devkit", "path": path, "revision": revision}
        receipts = {}

        def fetch(url):
            self.assertEqual(url, expected_url)
            self.urls.append(url)
            return b"// Exact public sample.\n"

        def complete(messages, tools, **_):
            search, = [entry for entry in tools if entry["name"] == "search_official_docs"]
            self.assertNotIn("query", search["parameters"].get("required", []))
            if messages[-1]["role"] != "tool":
                return {"content": "", "tool_calls": [
                    {"id": "explicit-path", "name": "search_official_docs", "arguments": arguments},
                    {"id": "missing-query", "name": "search_official_docs", "arguments": {"source": "devkit"}},
                ]}
            receipts.update({entry["tool_call_id"]: json.loads(entry["content"])
                             for entry in messages if entry["role"] == "tool"})
            return {"content": "Read the explicit public path."}

        self.runtime.knowledge.official.devkit_fetch = fetch
        self.runtime.providers.complete = complete
        result = self.runtime.route("Open the stated public path.", project_id=None)
        self.assertEqual(result["status"], "completed")
        hit, = receipts["explicit-path"]["results"]
        self.assertEqual(hit["source_path"], path)
        self.assertEqual(receipts["missing-query"]["code"], "official_query_required")
        self.assertEqual(receipts["missing-query"]["execution_state"], "not_run")
        direct = self.request("POST", "/api/knowledge/official/search", arguments)
        self.assertEqual(direct["results"][0]["reference"], hit["reference"])
        self.assertEqual(self.urls, [expected_url, expected_url])
        self.assertEqual(self.request("GET", "/api/knowledge/official/history?q=no-match")["results"], [])

    def test_repository_pagination_reaches_the_adapter_without_saving_a_document(self):
        directory = "cann/toolkit/examples/"
        provider_result = {"status": "ok", "items": [], "directory": directory, "offset": 40, "next_offset": 80,
                           "available_entries": 99, "entries": [{"path": directory + "entry40.md", "type": "file"}]}
        probe = {"source": "ascend_repo", "path": directory, "offset": 40}
        search, = [entry for entry in self.runtime.router.schemas() if entry.schema["name"] == "search_official_docs"]
        with patch("ascendfirst.knowledge_mcp.search", return_value=provider_result) as backend:
            first = search.handler(**probe)
            self.assertEqual(backend.call_args.kwargs["offset"], 40)
            backend.return_value = {**provider_result, "offset": 80, "next_offset": None}
            second = self.request("POST", "/api/knowledge/official/search", {**probe, "offset": first["next_offset"]})
            self.assertEqual(backend.call_args.kwargs["offset"], 80)
        self.assertEqual((first["offset"], second["offset"], second["next_offset"]), (40, 80, None))
        self.assertEqual(second["results"], [])
        self.assertEqual(self.request("GET", "/api/knowledge/official/history")["results"], [])

    def test_coder_uses_recorded_target_and_ticket_scoped_refs(self):
        ticket = self.runtime.store.create_ticket(self.project["id"], "Investigate a real API mismatch",
             {"contract": {"target": {"type": "ssh", "cann_version": "7.9.2"}}}, status="paused")
        run = new_id()
        comparison = {"environment": {"sdk": {"version": "7.9.1"}, "device": {"name": "Atlas A3"}},
                      "build_target": {"architecture_flag": "actual-architecture"}}
        with self.runtime.store.transaction() as db:
            db.execute("""INSERT INTO runs(id,ticket_id,attempt_no,source_hash,eval_key,status,units,manifest,result,created_at)
                        VALUES(?,?,?,?,?,?,1,'{}',?,?)""",
                       (run, ticket["id"], 1, "a" * 64, "b" * 64, VERIFIED, encode({"comparison_context": comparison}), now()))
            db.execute("UPDATE tickets SET baseline_run_id=? WHERE id=?", (run, ticket["id"]))
        coder = TicketCoder(self.runtime, ticket["id"])
        tools = {entry.schema["name"]: entry.handler for entry in coder.schemas()}
        result = tools["search_official_docs"]("TQue::AllocTensor")
        self.assertEqual(result["target_evidence"]["source"], "recorded_evaluation")
        self.assertEqual(result["target_evidence"]["run_id"], run)
        self.assertEqual(result["target_evidence"]["version_conflicts"], {"contract": "7.9.2"})
        reference = result["results"][0]["reference"]
        self.assertEqual(tools["check_sdk_declaration"]("AllocTensor")["status"], "not_local_target")
        self.assertFalse(self.request("GET", "/api/knowledge/official/history")["results"])
        self.assertEqual(tools["list_official_docs"]()["results"][0]["reference"], reference)
        self.assertIn("分配张量。", tools["read_official_doc"](reference)["content"])

    def test_offline_target_and_local_sdk_scope(self):
        context = self.project_dir / ".cann" / "context.json"
        context.write_text(json.dumps({"target": {**TARGET, "type": "local", "offline": True}}), encoding="utf-8")
        blocked = self.request("POST", "/api/knowledge/official/search", {"query": "TQue::AllocTensor", "project_id": self.project["id"]})
        self.assertEqual(blocked["status"], "offline")
        self.assertFalse(self.urls)
        sdk = self.root / "sdk"
        headers = sdk / "include" / "ascendc"
        headers.mkdir(parents=True)
        (sdk / "version.info").write_text("version=7.9.2\n", encoding="utf-8")
        (headers / "queue.h").write_text("LocalTensor AllocTensor();\n", encoding="utf-8")
        (sdk / "include" / "private.h").write_text("Secret AllocTensor();\n", encoding="utf-8")
        with patch.dict(os.environ, {"ASCEND_HOME_PATH": str(sdk)}):
            evidence = self.runtime.knowledge.check_sdk_declaration("TQue::AllocTensor", root=self.project_dir.resolve())
        self.assertEqual(evidence["status"], "local_header_matches")
        self.assertFalse(evidence["version_matches_target"])
        self.assertFalse(evidence["target_build_verified"])
        self.assertEqual([hit["header"] for hit in evidence["matches"]], ["include/ascendc/queue.h"])
