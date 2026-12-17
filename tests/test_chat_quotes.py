"""Main-chat quote acceptance through a temporary HTTP workspace, without a live model."""

import json
import threading
from contextlib import closing
from unittest.mock import patch

from ascendfirst.chat_quotes import MAX_QUOTES, MAX_QUOTE_UNITS
from ascendfirst.context import ContextLimits, project
from ascendfirst.history import transcript
from ascendfirst.providers import _message_text
from ascendfirst.store import Store, new_id

if __package__:
    from .test_providers_and_context import HISTORY_TOOLS, SYSTEM, estimate
    from .test_server import WorkspaceCase
else:
    from test_providers_and_context import HISTORY_TOOLS, SYSTEM, estimate
    from test_server import WorkspaceCase


class ChatQuotes(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.store = self.runtime.store
        self.calls = []

        def complete(messages, **kwargs):
            self.calls.append(messages)
            return {"content": "🍨 方法可跨工程复用。两个版本。\r\n**两个版本**。"}

        self.runtime.providers.complete = complete

    def send(self, quotes, text="这不是全局吗", *, key=None, status=202, **extra):
        return self.request("POST", "/api/chat/messages", {
            "message": text, "client_turn_id": key or new_id(), "quotes": quotes, **extra,
        }, status=status)

    def page(self):
        return self.request("GET", "/api/chat/messages?activity=1")

    def settled(self):
        return self.wait_until(self.page, lambda page: not page["active_turn"] and not page["queue"]
                               and page["turn"]["status"] == "completed")

    def test_multi_selection_is_bound_to_the_original_not_to_the_active_project(self):
        first = self.store.save_project({"root": str(self.project_dir)})["id"]
        self.runtime.route("怎么使用这个方法？", project_id=first)
        user, assistant = self.page()["messages"]
        selections = [
            {"message_id": assistant["id"], "text": "方法可跨工程复用"},
            {"message_id": user["id"], "text": "使用"},
            {"message_id": assistant["id"], "text": "两个版本"},
        ]
        # Use the browser's offsets in the public Markdown source, including CRLF.
        last = assistant["content"].rindex("两个版本")
        start = len(assistant["content"][:last].encode("utf-16-le")) // 2
        selections[2].update(start=start, end=start + 4)
        result = self.send(selections, project_id=None)
        row = self.settled()["messages"][-2]
        self.assertEqual(row["content"], "这不是全局吗")
        self.assertEqual(row["turn_id"], result["turn_id"])
        self.assertNotIn("quotes", row["meta"]["workspace"])
        self.assertTrue(row["meta"]["workspace"]["default_workspace"])
        quotes = row["quotes"]
        self.assertEqual([q["role"] for q in quotes], ["assistant", "user", "assistant"])
        self.assertEqual([q["text"] for q in quotes], [selection["text"] for selection in selections])
        self.assertEqual([q["start"] for q in quotes], [3, 2, start])
        self.assertEqual(quotes[-1]["end"], start + 4)
        self.assertEqual(quotes[0]["locator"], f'router/messages/{assistant["id"]}')
        self.assertEqual(self.calls[-1][-1]["input_context"]["quotes"], quotes)
        self.assertEqual(self.store.handoff_messages(None, ids=[row["id"]])[0]["content"], row["content"])
        self.assertNotIn("quotes", self.page()["messages"][1])
        # Quoting the new message does not recursively include its own references.
        self.send([{"message_id": row["id"], "text": "全局"}])
        self.assertEqual(self.settled()["messages"][-2]["quotes"][0]["text"], "全局")
        self.assertNotIn("跨工程", _message_text(self.calls[-1][-1]))

    def test_exact_retries_do_not_repeat_or_rebind_a_submission(self):
        self.runtime.route("初始提问")
        seq = self.page()["messages"][-1]["id"]
        selection = {"message_id": seq, "text": "方法", "start": 3}
        initial = self.send([selection], key="one")
        self.settled()
        again = self.send([{"end": 5, **selection}], key="one")
        self.assertEqual(again["turn_id"], initial["turn_id"])
        self.send([{"message_id": seq, "text": "复用"}], key="one", status=409)
        self.send([], key="one", status=409)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.page()["messages"]), 4)
        self.runtime.reset_chat()
        self.assertEqual(self.send([selection], key="one")["turn_id"], initial["turn_id"])
        self.assertEqual(self.send([selection], status=409)["code"], "quote_unavailable")
        self.assertFalse(self.page()["messages"])
        self.runtime.delete_chat_history()
        self.runtime.route("新的提问")
        self.assertGreater(self.page()["messages"][0]["id"], seq)
        self.assertEqual(self.send([selection], status=409)["code"], "quote_unavailable")

    def test_invalid_selection_is_rejected_atomically_and_repeated_words_need_an_offset(self):
        self.runtime.route("aaaa")
        user, assistant = self.page()["messages"]
        good = {"message_id": assistant["id"], "text": "🍨"}
        for code, details in [
                ("invalid_quote", {"role": "user"}), ("invalid_quote", {"text": ""}),
                ("invalid_quote", {"message_id": True}), ("invalid_quote", {"message_id": 2**80}),
                ("invalid_quote_range", {"start": True}), ("invalid_quote_range", {"end": 3}),
                ("invalid_quote_range", {"start": -1}), ("invalid_quote_range", {"start": 0, "end": 1}),
                ("quote_ambiguous", {"text": "两个版本"}), ("quote_ambiguous", {"message_id": user["id"], "text": "aaa"}),
                ("quote_mismatch", {"text": "made up"}), ("quote_mismatch", {"start": 1}),
                ("quote_mismatch", {"start": 999}), ("quote_unavailable", {"message_id": 50000}),
                ("quotes_too_long", {"text": "x" * MAX_QUOTE_UNITS})]:
            with self.subTest(code=code, details=list(details)):
                status = 409 if code in {"quote_mismatch", "quote_unavailable"} else 400
                result = self.send([good, {**good, **details}], status=status, key="fix-and-resend")
                self.assertEqual((result["code"], result["quote_index"]), (code, 1))
        for bad in ("no", {}, [good] * (MAX_QUOTES + 1)):
            self.assertEqual(self.send(bad, status=400)["code"], "invalid_quotes")
        self.assertEqual(len(self.page()["messages"]), 2)
        self.assertEqual(len(self.calls), 1)
        self.send([good], key="fix-and-resend")
        self.assertEqual(self.settled()["messages"][-2]["quotes"][0]["end"], 2)

    def test_quote_source_is_visible_text_only_private_records_and_hidden_fields_are_rejected(self):
        marker = "INTERNAL_73db"
        hidden = [
            self.store.add_message("ticket:other", "assistant", marker),
            self.store.add_message("side:other", "user", marker),
            self.store.add_message("router", "assistant", marker, meta={"intake": True}),
            self.store.add_message("router", "tool", {"content": marker}, meta={"tool_name": "read_file"}),
            self.store.add_message("router", "assistant", marker, meta={"kind": "error"}),
            self.store.add_message("router", "assistant", marker, meta={"display_only": True}),
            self.store.add_message("router", "assistant", {"content": [{"type": "thinking", "text": marker}]}),
        ]
        for row in hidden:
            result = self.send([{"message_id": row["id"], "text": marker}], status=409)
            self.assertEqual(result["code"], "quote_unavailable")
            self.assertNotIn(marker, str(result))
        source = self.store.add_message("router", "assistant", {
            "content": "public", "wire": {"original_content_blocks": [{"thinking": marker}]},
            "reply_prefix": "[[AF_FINAL]]\n",
        })
        for hidden_text in (marker, "[[AF_FINAL]]"):
            result = self.send([{"message_id": source["id"], "text": hidden_text}], status=409)
            self.assertEqual(result["code"], "quote_mismatch")
        self.assertFalse(self.calls)

    def test_only_display_text_can_be_selected_even_by_offset(self):
        secret = "private-identifier"
        with patch.object(self.runtime, "_redact", side_effect=lambda text: text.replace(secret, "[hidden]")):
            self.runtime.route("one " + secret + " two")
            source = self.page()["messages"][0]
            self.assertEqual(source["content"], "one [hidden] two")
            seq = source["id"]
            for text in (secret, "private"):
                failure = self.send([{"message_id": seq, "start": 4, "text": text}], status=409)
                self.assertNotIn(text, str(failure))
            self.send([{"message_id": seq, "start": 4, "text": "[hidden] two"}])
            row = self.settled()["messages"][-2]
            self.assertEqual(row["quotes"][0]["text"], "[hidden] two")
            self.assertNotIn(secret, str(self.calls[-1][-1]))
        with patch.object(self.runtime, "_redact", side_effect=lambda text: text.replace("two", "[new]")):
            self.assertNotIn("two", json.dumps(self.page()["messages"][-2]))

    def test_pending_queue_and_reordering_preserve_selections_but_withdrawal_forgets_them(self):
        self.runtime.route("原来那条")
        user, assistant = self.page()["messages"]
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        captured = []

        def complete(messages, **kwargs):
            captured.append(messages[-1])
            if messages[-1]["content"] == "hold":
                entered.set()
                self.assertTrue(release.wait(12))
            return {"content": "done"}

        self.runtime.providers.complete = complete
        self.submit("hold", new_id())
        self.assertTrue(entered.wait(5))
        quote = [{"message_id": assistant["id"], "text": "可跨工程复用"}]
        drop = self.send(quote, key="discard", text="不要了")["turn_id"]
        first = self.send([{"message_id": user["id"], "text": "原来"}], text="先发")["turn_id"]
        last = self.send(quote, text="后发")["turn_id"]
        queue = self.page()["queue"]
        self.assertEqual([item["quotes"][0]["text"] for item in queue], ["可跨工程复用", "原来", "可跨工程复用"])
        self.request("POST", f"/api/chat/queue/{drop}/delete", {})
        self.assertEqual(self.send(quote, key="discard", text="不要了")["turn_id"], drop)
        self.assertNotIn("quotes", self.store.one("SELECT context FROM turns WHERE id=?", (drop,))["context"])
        self.request("POST", "/api/chat/queue/reorder", {"turn_ids": [last, first]})
        self.assertEqual([item["id"] for item in self.page()["queue"]], [last, first])
        release.set()
        self.settled()
        self.assertEqual([row["content"] for row in captured], ["hold", "后发", "先发"])
        self.assertEqual([row["input_context"]["quotes"][0]["text"] for row in captured[1:]], ["可跨工程复用", "原来"])

    def test_invalid_quote_does_not_consume_question_and_valid_answer_contains_both(self):
        original = self.runtime.providers.complete

        def ask(messages, **kwargs):
            self.runtime.providers.complete = original
            return {"content": "", "tool_calls": [{"id": "q", "name": "ask_user",
                                                   "arguments": {"question": "保留哪个版本？"}}]}

        self.runtime.providers.complete = ask
        self.runtime.route("列出版本")
        question, = self.runtime.questions.pending()
        seq = self.page()["messages"][0]["id"]
        args = {"question_id": question["id"], "key": "answer", "text": "这个"}
        self.send([{"message_id": seq, "text": "不存在"}], status=409, **args)
        self.assertEqual(self.runtime.questions.pending(), [question])
        self.send([{"message_id": seq, "text": "版本"}], **args)
        self.settled()
        context = self.calls[-1][-1]["input_context"]
        self.assertEqual(context["answer_to"]["id"], question["id"])
        self.assertEqual(context["quotes"][0]["text"], "版本")
        self.assertFalse(self.runtime.questions.pending())

    def test_selection_across_context_and_page_boundaries_needs_no_history_expansion(self):
        self.runtime.route("怎样复用？")
        source = self.page()["messages"][-1]
        seq, marker = source["id"], "可跨工程复用"
        with self.store.transaction() as db:
            for index in range(32):
                user = self.store.add_message("router", "user", f"request-{index}", db=db)
                self.store.add_message("router", "assistant", f"old-{index} " + "x" * 12_000,
                                       turn_id=user["turn_id"], db=db)
        self.assertNotIn(seq, [m["id"] for m in self.page()["messages"]])
        original = self.request("GET", f"/api/chat/messages?before={seq+1}&limit=1")["messages"][0]
        self.assertEqual(original["content"], source["content"])
        self.send([{"message_id": seq, "text": marker}])
        row = self.settled()["messages"][-2]
        inputs = self.calls[-1]
        self.assertEqual(len(self.calls), 2)
        view = project(inputs, HISTORY_TOOLS, limits=ContextLimits(262_144), estimate=estimate)
        self.assertIn(f"router/messages/{seq}", view.manifest["omitted_locators"])
        self.assertNotIn(marker, "".join(_message_text(m) for m in view.messages[:-1]))
        self.assertIn(marker, _message_text(view.messages[-1]))
        self.assertNotIn("两个版本", _message_text(view.messages[-1]))
        raw = self.store.chat_context(row["turn_id"])
        self.assertEqual(transcript(raw)[-2]["input_context"]["quotes"], row["quotes"])
        source_page = self.runtime.search.history_read(row["quotes"][0]["locator"], scopes={"router"}, radius=0)
        self.assertIn(marker, json.dumps(source_page, ensure_ascii=False))
        # A clipped new request keeps its verified excerpt intact as well.
        long_request = {**inputs[-1], "content": "y" * 80_000}
        clipped = project([SYSTEM, long_request], HISTORY_TOOLS, limits=ContextLimits(40_000), estimate=estimate)
        self.assertTrue(clipped.manifest["current_input_segmented"])
        self.assertEqual(clipped.messages[-1]["input_context"]["quotes"], row["quotes"])

    def test_queued_snapshot_survives_a_restart_without_reconstructing_the_selection(self):
        state = self.root / "restart"
        with closing(Store(state)) as store:
            origin = store.add_message("router", "assistant", {"content": "原始片段"})
            selections = [{"message_id": origin["id"], "text": "片段"}]
            turn, created = store.submit_turn("retry", "说明一下", None, None, quotes=selections, continue_on_approval=True)
            self.assertTrue(created)
            queued = store.chat_queue(0)[0]["quotes"]
        with closing(Store(state)) as store:
            with patch("ascendfirst.store.bind_quotes", side_effect=AssertionError("unexpected rebinding")):
                duplicate, created = store.submit_turn("retry", "说明一下", None, None, quotes=selections,
                                                       continue_on_approval=True)
                self.assertFalse(created)
                self.assertEqual(duplicate["id"], turn["id"])
                self.assertEqual(store.claim_turn()["id"], turn["id"])
                inputs = transcript(store.chat_context(turn["id"]))
                self.assertEqual(inputs[-1]["input_context"]["quotes"], queued)
                self.assertEqual(inputs[-1]["content"], "说明一下")

    def test_steering_a_queued_quote_keeps_the_chosen_excerpt(self):
        self.runtime.route("先看原文")
        source = self.page()["messages"][-1]
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        captured = []

        def complete(messages, **kwargs):
            captured.append(messages[-1])
            if messages[-1]["content"] == "hold":
                started.set()
                self.assertTrue(release.wait(12))
            return {"content": "done"}

        self.runtime.providers.complete = complete
        active = self.submit("hold", new_id())["turn_id"]
        self.assertTrue(started.wait(5))
        selected = self.send([{"message_id": source["id"], "text": "方法"}])["turn_id"]
        before = self.page()["queue"][0]["quotes"]
        self.request("POST", f"/api/chat/queue/{selected}/steer", {"active_turn_id": active})
        release.set()
        message = self.settled()["messages"][-2]
        self.assertEqual(message["turn_id"], selected)
        self.assertEqual(message["quotes"], before)
        self.assertEqual(captured[-1]["input_context"]["quotes"], before)
