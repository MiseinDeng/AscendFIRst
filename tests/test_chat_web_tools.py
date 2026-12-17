"""Exercise public web tools through the real foreground chat scheduler."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst import web_page, web_search
from ascendfirst.runtime import Runtime


WEB_TOOLS = {"search_web", "read_web_page"}
QUERY = "950PR 配置 华为"
URL = "https://www.hiascend.com/hardware/processor"
SEARCH = {"status": "ok", "source": "bing_rss", "retrieved_at": "2026-12-16T09:00:00+00:00",
          "results": [{"title": "Ascend 950PR", "url": URL, "snippet": "Public specification summary"}]}
PAGE = {"title": "Ascend 950PR", "url": URL, "text": "Public page evidence for 950PR",
        "content_type": "text/html", "fetched_at": "2026-12-16T09:00:01+00:00", "truncated": False}


def answer(content="", *calls):
    return {"role": "assistant", "content": content, "tool_calls": [
        {"id": identifier, "name": name, "arguments": arguments} for identifier, name, arguments in calls]}


def result_for(messages, identifier):
    message = next(item for item in messages if item.get("tool_call_id") == identifier)
    return json.loads(message["content"])


class ChatWebToolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name).resolve()
        self.root = directory / "isolated-project"
        self.root.mkdir()
        self.note = self.root / "notes.txt"
        self.note.write_text("LOCAL-ONLY-NOTE: current configuration is missing.\n", encoding="utf-8")
        (self.root / "unread.txt").write_text("UNRELATED-FILE-SENTINEL", encoding="utf-8")
        self.runtime = Runtime(directory / "state")
        self.addCleanup(self.runtime.close)
        self.project = self.runtime.store.save_project({"root": str(self.root), "name": "Isolated test project"})["id"]

    def test_main_chat_uses_local_material_then_public_search_and_source(self):
        steps = iter([
            answer("", ("local", "read_file", {"path": "notes.txt"})),
            answer("", ("search", "search_web", {"query": QUERY})),
            answer("", ("source", "read_web_page", {"url": URL})),
            answer(f"已查阅[公开规格]({URL})。"),
        ])
        requests = []

        def complete(messages, tools, *, purpose, **_):
            self.assertEqual(purpose, "main_chat")
            requests.append((tuple(messages), tuple(tools)))
            return next(steps)

        self.runtime.providers.complete = complete
        original = {item.name: item.read_bytes() for item in self.root.iterdir()}
        with (patch.object(web_search, "search_web", return_value=SEARCH) as search,
              patch.object(web_page, "read_web_page", return_value=PAGE) as read,
              patch.object(self.runtime, "request_command", side_effect=AssertionError("Unexpected command")) as command):
            result = self.runtime.route("先看本地记录，再找公开规格并核实原文。", project_id=self.project)

        self.assertEqual(result["status"], "completed")
        self.assertIn(URL, result["content"])
        self.assertEqual(len(requests), 4)
        self.assertEqual([entry["name"] for entry in requests[0][1][-2:]], ["search_web", "read_web_page"])
        self.assertTrue(all(tools == requests[0][1] for _, tools in requests))
        self.assertIn("LOCAL-ONLY-NOTE", result_for(requests[1][0], "local")["content"])
        self.assertEqual(result_for(requests[2][0], "search"), SEARCH)
        self.assertEqual(result_for(requests[3][0], "source"), PAGE)
        self.assertNotIn("UNRELATED-FILE-SENTINEL", json.dumps(requests))

        search.assert_called_once()
        self.assertEqual(search.call_args.args, (QUERY, 5))
        self.assertEqual(set(search.call_args.kwargs), {"cancel"})
        self.assertTrue(callable(search.call_args.kwargs["cancel"]))
        read.assert_called_once()
        self.assertEqual(read.call_args.args, (URL,))
        self.assertEqual(set(read.call_args.kwargs), {"cancel"})
        self.assertTrue(callable(read.call_args.kwargs["cancel"]))
        command.assert_not_called()
        self.assertEqual({item.name: item.read_bytes() for item in self.root.iterdir()}, original)
        self.assertFalse({"run_command", "write_file", "save_contract"} &
                         {action["kind"] for action in self.runtime.actions.list()})
        self.assertFalse(self.runtime.default_workspace.exists())

        page = self.runtime.chat_messages(include_activity=True)
        steps = [step for timeline in page["timeline"] for step in timeline["steps"]]
        self.assertEqual([(step["name"], step["status"]) for step in steps],
                         [("read_file", "succeeded"), ("search_web", "succeeded"), ("read_web_page", "succeeded")])
        self.assertEqual([step.get("target") for step in steps], ["notes.txt", "1", "www.hiascend.com"])
        summaries = json.dumps([page["activity"], page["timeline"]], ensure_ascii=False)
        for private in (QUERY, URL, "LOCAL-ONLY-NOTE", SEARCH["results"][0]["snippet"], PAGE["text"]):
            self.assertNotIn(private, summaries)

    def test_configured_credential_never_reaches_either_web_backend(self):
        fixture_key = "FixtureCredentialOnlyForWebPrivacy9876"
        self.runtime.providers.save({"id": "local-fixture", "model": "fixture", "base_url": "http://localhost:9/v1",
                                     "api_key": fixture_key})
        receipts = []

        def complete(messages, tools, **_):
            if messages[-1]["role"] == "user":
                encoded = "%2546" + fixture_key[1:]
                return answer("", ("q", "search_web", {"query": f"Public information {fixture_key}"}),
                              ("url", "read_web_page", {"url": f"https://docs.example.org/article/{fixture_key}"}),
                              ("q2", "search_web", {"query": f"Public information {encoded}"}),
                              ("url2", "read_web_page", {"url": f"https://docs.example.org/article/{encoded}"}))
            receipts.extend(result_for(messages, key) for key in ("q", "url", "q2", "url2"))
            return answer("未发送包含凭据的查询。")

        self.runtime.providers.complete = complete
        with (patch.object(web_search, "search_web") as search, patch.object(web_page, "read_web_page") as read):
            result = self.runtime.route("找一条公开资料。")

        self.assertEqual(result["status"], "completed")
        self.assertEqual([receipt["code"] for receipt in receipts], ["web_private_input"] * 4)
        self.assertNotIn(fixture_key, json.dumps(receipts))
        search.assert_not_called()
        read.assert_not_called()

    def test_private_side_chat_and_its_coder_lack_public_web_tools(self):
        observed = []

        def complete(messages, tools, *, purpose, **_):
            observed.append((purpose, {entry["name"] for entry in tools}))
            if len(observed) == 1:
                return answer("", ("side-delegate", "delegate_coder", {"goal": "Check local evidence"}))
            return answer("已检查本地上下文。")

        self.runtime.providers.complete = complete
        side = self.runtime.create_side("local-client", project_id=self.project)["id"]
        with (patch.object(web_search, "search_web") as search, patch.object(web_page, "read_web_page") as read):
            self.runtime.post_side(side, "local-client", "只查看这个私密副对话。")
        self.assertEqual([purpose for purpose, _ in observed], ["side_chat", "coder", "side_chat"])
        for _, tools in observed:
            self.assertFalse(WEB_TOOLS & tools)
        search.assert_not_called()
        read.assert_not_called()

    def test_main_chat_temporary_coder_can_use_both_web_tools(self):
        observed = []

        def complete(messages, tools, *, purpose, **_):
            observed.append(purpose)
            self.assertLessEqual(WEB_TOOLS, {entry["name"] for entry in tools})
            if purpose == "main_chat":
                if len(observed) == 1:
                    return answer("", ("consult", "delegate", {"outcome": "temporary_reply", "brief": "Check a public source"}))
                self.assertIn(URL, result_for(messages, "consult")["content"])
                return answer("已采用临时调查找到的公开依据。")
            if len(observed) == 2:
                return answer("", ("search", "search_web", {"query": QUERY, "limit": 1}))
            if len(observed) == 3:
                self.assertEqual(result_for(messages, "search"), SEARCH)
                return answer("", ("source", "read_web_page", {"url": URL}))
            self.assertEqual(result_for(messages, "source"), PAGE)
            return answer(f"Found and read {URL}.")

        self.runtime.providers.complete = complete
        with (patch.object(web_search, "search_web", return_value=SEARCH) as search,
              patch.object(web_page, "read_web_page", return_value=PAGE) as read):
            result = self.runtime.route("委派一次公开资料核查。", project_id=self.project)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(observed, ["main_chat", "coder", "coder", "coder", "main_chat"])
        self.assertEqual(search.call_args.args, (QUERY, 1))
        self.assertEqual(read.call_args.args, (URL,))
