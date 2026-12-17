"""Regression tests for original history, transient tool copies, and revoked memory."""

import hashlib
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ascendfirst.agent import AgentLoop
from ascendfirst.context import history_read as read_context_history
from ascendfirst.history import handoff
from ascendfirst.providers import ProviderError
from ascendfirst.runtime import Runtime

from tests.test_agents import answer
from tests.test_materials import MockEndpoint


WPS_OLD = "WPS_TEMPORARY_EXCEPTION_V1_5726"
WPS_NEW = "OFFICE_CURRENT_PREFERENCE_V2_1385"
ORIGINAL = "WPS_ORIGINAL_HISTORY_1942"
OBSERVATION = "BUSINESS_TOOL_OBSERVATION_8250"


def plain_reply(content):
    return 200, "application/json", {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}


def call_reply(call_id, name, arguments):
    return 200, "application/json", {"choices": [{"message": {"content": "", "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
    ]}, "finish_reason": "tool_calls"}]}


class HistoryVisibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.open_runtime()

    def open_runtime(self):
        self.runtime = Runtime(self.state)
        self.addCleanup(self.runtime.close)

    def endpoint(self, *replies):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockEndpoint)
        server.requests, server.replies = [], list(replies)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)
        self.runtime.providers.save({"id": "local-test", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                                     "model": "local-test", "api_key": "test-credentials-9235"})
        return server

    def script(self, *replies):
        requests = []
        pending = iter(replies)

        def complete(messages, **_):
            requests.append(messages)
            reply = next(pending, None)
            self.assertIsNotNone(reply, "Unexpected model request")
            return reply(messages) if callable(reply) else reply

        self.runtime.providers.complete = complete
        return requests

    def memory(self, pinned=False):
        return self.runtime.memory.save({"topic": "Office suite preference", "body": WPS_OLD, "pinned": pinned})

    def hits(self, term):
        return self.runtime.search.search(term, scopes={"router"}, kinds=("history", "tool"))

    def tool_row(self, call_id):
        return next(row for row in self.runtime.store.messages("router") if row["role"] == "tool"
                    and row["content"].get("tool_call_id") == call_id)

    @staticmethod
    def locator(row):
        return f"router/messages/{row['id']}"

    def page(self, locator, radius=1):
        return self.runtime.search.history_read(locator, scopes={"router"}, radius=radius)

    def assert_not_readable(self, locator, marker):
        try:
            page = self.page(locator, radius=0)
        except KeyError:
            return
        self.assertNotIn(marker, json.dumps(page))

    def test_history_tools_explain_invalid_arguments_and_accept_the_returned_locator(self):
        def observation(messages):
            return json.loads(messages[-1]["content"])

        def read_quoted(messages):
            self.locator_value = observation(messages)["messages"][0]["locator"]
            return answer("", ("quoted", "history_read", {"locator": json.dumps(self.locator_value)}))

        def read_bad_cursor(messages):
            failure = observation(messages)
            self.assertEqual(failure["code"], "invalid_locator")
            self.assertIn("extra quotes", failure["next_step"])
            return answer("", ("bad-cursor", "history_read", {"locator": self.locator_value,
                          "cursor": {"source": self.locator_value, "start": 0, "end": 2}}))

        def retry(messages):
            failure = observation(messages)
            self.assertEqual(failure["code"], "invalid_cursor")
            self.assertIn("locator alone", failure["next_step"])
            return answer("", ("retry", "history_read", {"locator": self.locator_value, "radius": 0}))

        def done(messages):
            self.assertIn(ORIGINAL, json.dumps(observation(messages)))
            return answer("Done.")

        self.script(answer("", ("list", "list_user_messages", {})), read_quoted, read_bad_cursor, retry, done)
        self.runtime.route(ORIGINAL)
        loop = AgentLoop(self.runtime, "router", "", [])
        with self.assertRaises(KeyError):
            loop.history_read({"source": self.locator_value.replace("router/", "other/")})

    def test_history_cursor_keeps_original_page_scope_after_a_message_is_appended(self):
        store = self.runtime.store
        earlier = store.add_message("router", "user", "Older original: " + "x" * 800)
        target = store.add_message("router", "user", "Current original.")
        locator = self.locator(target)
        read = self.runtime.search.history_read
        first = read(locator, scopes={"router"}, budget=600, radius=2)
        self.assertEqual([item["locator"] for item in first["messages"]], [locator])
        cursor = first["cursor"]
        expected = read(locator, scopes={"router"}, budget=600, radius=2, cursor=cursor)
        self.assertEqual(expected["messages"][0]["locator"], self.locator(earlier))
        legacy_cursor = {key: value for key, value in cursor.items() if key != "frontier"}
        self.assertEqual(read(locator, scopes={"router"}, budget=600, cursor=legacy_cursor), expected)

        store.add_message("router", "assistant", "New observation: " + "y" * 800, turn_id=target["turn_id"])
        self.assertEqual(read(locator, scopes={"router"}, budget=600, radius=2, cursor=cursor), expected)
        self.assertEqual(read(locator, scopes={"router"}, budget=600, cursor=cursor), expected)
        with self.assertRaisesRegex(ValueError, "page scope"):
            read(locator, scopes={"router"}, budget=600, radius=1, cursor=cursor)
        with self.assertRaisesRegex(ValueError, "between 0 and 16"):
            read(locator, scopes={"router"}, budget=600, cursor={**cursor, "radius": 17})
        with self.assertRaises(KeyError):
            read(locator, scopes={"unrelated"}, budget=600, cursor=cursor)

    def test_local_history_read_inherits_cursor_radius_without_a_search_index(self):
        locator = "consultation/messages/1"
        messages = [{"role": "user", "locator": locator, "content": "Local original: " + "x" * 1200}]

        def estimate(rows, _tools):
            size = len(json.dumps(rows).encode("utf-8"))
            return size, size

        options = {"budget": 600, "estimate": estimate, "revision": "consultation"}
        cursor = read_context_history(messages, locator, radius=0, **options)["cursor"]
        continued = read_context_history(messages, locator, cursor=cursor, **options)
        self.assertEqual(continued["messages"][0]["range"][0], cursor["offset"])
        self.assertEqual(continued, read_context_history(messages, locator, cursor=cursor, radius=0, **options))

    def record_intake(self):
        self.script(answer("The project needs preparation."))
        self.runtime.route("Prepare this project for research.")
        store = self.runtime.store
        original, = [row for row in store.messages("router") if row["role"] == "user"]
        turn = store.one("SELECT turn_id FROM messages WHERE seq=?", (original["id"],))["turn_id"]
        private = "INTAKE_PRIVATE_SOURCE_9573"
        add = store.add_message
        add("router", "assistant", answer("", ("inspect", "read_file", {"path": "private_fixture.py"})),
            turn_id=turn, group_no=2, meta={"intake": True})
        evidence = add("router", "tool", {"tool_call_id": "inspect", "content": private},
                       turn_id=turn, group_no=2, meta={"intake": True, "tool_name": "read_file"})
        add("router", "assistant", answer("", ("handoff", "create_ticket", {"draft": private})),
            turn_id=turn, group_no=3, meta={"intake": True})
        ticket_id = "ticket-from-intake"
        accepted = handoff({"kind": "create_ticket", "status": "succeeded", "receipt": {"id": ticket_id}})
        receipt = add("router", "tool", {"tool_call_id": "handoff", "content": private}, turn_id=turn, group_no=3,
                      meta={"intake": True, "tool_name": "create_ticket", "handoff": accepted})
        return original, evidence, receipt, private, ticket_id

    def test_main_history_can_recall_intake_handoff_without_its_private_trace(self):
        original, evidence, receipt, private, ticket_id = self.record_intake()
        anchor = self.locator(original)
        requests = self.script(answer("", ("recall", "history_read", {"locator": anchor, "radius": 0})),
                               answer("Recalled the handoff."))
        self.runtime.route("Recall what happened when I asked you to prepare the project.")
        recalled = next(row["content"] for row in requests[-1] if row.get("tool_call_id") == "recall")
        self.assertIn(original["content"], recalled)
        self.assertIn(ticket_id, recalled)
        self.assertNotIn(private, recalled)
        self.assertNotIn("private_fixture.py", recalled)
        with self.assertRaises(KeyError):
            self.page(self.locator(evidence), radius=0)
        self.assertIn(ticket_id, json.dumps(self.page(self.locator(receipt), radius=0)))

        intake = AgentLoop(self.runtime, "router", "", [], turn_id=evidence["turn_id"], purpose="project_intake")
        another_turn = AgentLoop(self.runtime, "router", "", [], turn_id=evidence["turn_id"] + 1,
                                 purpose="project_intake")
        self.assertIn(private, json.dumps(intake.history_read(self.locator(evidence), radius=0)))
        with self.assertRaises(KeyError):
            another_turn.history_read(self.locator(evidence), radius=0)

    def test_search_rejects_private_intake_even_with_preexisting_postings(self):
        _original, evidence, _receipt, private, _ticket_id = self.record_intake()
        owner = str(evidence["id"])
        store = self.runtime.store
        search = self.runtime.search
        self.assertIsNone(store.one("SELECT 1 FROM fragments WHERE kind='tool' AND scope='router' AND owner=?", (owner,)))
        self.assertTrue(search.replace("tool", "router", owner, 0, private, locator=self.locator(evidence)))
        self.assertEqual(self.hits(private), [])
        ref = {"kind": "tool", "scope": "router", "owner": owner}
        self.assertEqual(search.search("", scopes={"router"}, explicit=ref), [])
        with self.assertRaises(KeyError):
            search.read(ref, scopes={"router"})

    def test_401_remains_in_ui_and_next_two_turns_reach_the_endpoint(self):
        server = self.endpoint((401, "application/json", {"error": {"message": "Mock access denied"}}),
                               plain_reply("The endpoint recovered."), plain_reply("A second successful turn."))
        with self.assertRaises(ProviderError):
            self.runtime.route("First request while authorization is broken.")
        failed = self.runtime.chat_messages()
        self.assertEqual(failed["turn"]["status"], "failed")
        failure = next(row["content"] for row in failed["messages"] if row["role"] == "assistant")
        self.assertEqual(self.runtime.route("Try again without clearing the conversation.")["content"],
                         "The endpoint recovered.")
        self.assertEqual(self.runtime.route("Confirm the conversation is still usable.")["content"],
                         "A second successful turn.")
        self.assertEqual(len(server.requests), 3)
        for request in server.requests[1:]:
            self.assertNotIn(failure, json.dumps(request[3]["messages"]))
        self.assertIn(failure, [row["content"] for row in self.runtime.chat_messages()["messages"]])
        self.assertFalse(self.hits(failure))

    def test_lookup_does_not_create_hits_or_hide_the_ordinary_result_in_a_mixed_batch(self):
        self.script(answer("Recorded."))
        self.runtime.route(f"Here is the original note, {ORIGINAL}.")
        original = self.runtime.chat_messages()["messages"][0]
        locator = self.locator(original)
        self.assertEqual([(hit["kind"], hit["owner"]) for hit in self.hits(ORIGINAL)],
                         [("history", str(original["id"]))])

        requests = self.script(answer("", ("recall", "history_read", {"locator": locator, "radius": 0}),
                                      ("ordinary", "probe_environment", {})), answer("Reviewed the evidence."))

        def probe_environment():
            return {"tool_observation": OBSERVATION}

        with patch.object(self.runtime.router, "probe_environment", probe_environment):
            self.runtime.route("Retrieve the earlier note and check the environment.")
        self.assertIn(ORIGINAL, json.dumps(requests[-1]))
        self.assertIn(OBSERVATION, json.dumps(requests[-1]))
        recall = self.tool_row("recall")
        ordinary = self.tool_row("ordinary")
        self.assertIn(ORIGINAL, recall["content"]["content"])

        searched = self.script(answer("", ("search", "history_search", {"query": ORIGINAL})), answer("Found it."))
        self.runtime.route("Find the source record in the earlier history again.")
        result = next(row for row in searched[-1] if row.get("tool_call_id") == "search")
        self.assertEqual([(hit["kind"], hit["owner"]) for hit in json.loads(result["content"])],
                         [("history", str(original["id"]))])
        self.assertEqual([hit["owner"] for hit in self.hits(OBSERVATION)], [str(ordinary["id"])])
        self.assert_not_readable(self.locator(recall), ORIGINAL)
        page = self.page(self.locator(ordinary))
        self.assertIn(OBSERVATION, json.dumps(page))
        self.assertFalse(any(row.get("locator") == self.locator(recall) and ORIGINAL in row["content"]
                             for row in page["messages"]))

    def test_restart_removes_an_already_indexed_legacy_copy_but_retains_its_audit_row(self):
        original = self.runtime.store.add_message("router", "user", ORIGINAL)
        self.runtime.store.add_message("router", "assistant", answer("", ("legacy", "history_read", {
            "locator": self.locator(original), "radius": 0})), turn_id=original["turn_id"], group_no=1)
        copied = self.runtime.store.add_message("router", "tool", {"role": "tool", "tool_call_id": "legacy",
            "content": json.dumps({"messages": [{"content": ORIGINAL}], "locator": self.locator(original)})},
            turn_id=original["turn_id"], group_no=1)
        self.runtime.search.replace("tool", "router", str(copied["id"]), 0, copied["content"]["content"],
                                    locator=self.locator(copied))
        self.runtime.store.set_setting("search.l0_indexed_through", copied["id"])
        old_ref = {"kind": "tool", "scope": "router", "owner": str(copied["id"]), "revision": 0,
                   "digest": hashlib.sha256(copied["content"]["content"].encode("utf-8")).hexdigest(),
                   "locator": self.locator(copied)}

        for restart in (1, 2):
            with self.subTest(restart=restart):
                self.runtime.close()
                self.open_runtime()
                self.assertEqual([(hit["kind"], hit["owner"]) for hit in self.hits(ORIGINAL)],
                                 [("history", str(original["id"]))])
                self.assert_not_readable(self.locator(copied), ORIGINAL)
                try:
                    old_hit = self.runtime.search.read(old_ref, scopes={"router"})
                except KeyError:
                    pass
                else:
                    self.assertNotIn(ORIGINAL, old_hit["content"])
                self.assertIn(ORIGINAL, self.tool_row("legacy")["content"]["content"])

    def test_disabled_memory_cannot_return_in_the_next_http_request_or_as_history(self):
        card = self.memory()
        server = self.endpoint(call_reply("memory", "read_memory", {"card_id": card["id"]}), plain_reply("Read."),
                               plain_reply("Answered the new question."))
        self.runtime.route("Open the saved office note.")
        self.assertIn(WPS_OLD, json.dumps(server.requests[1][3]))
        original_tool = self.tool_row("memory")
        self.runtime.memory.enable(card["id"], False, expected_version=card["version"])
        self.runtime.route("Now answer an unrelated question.")
        self.assertFalse(WPS_OLD in json.dumps(server.requests[2][3]), "The HTTP request replayed a disabled card")
        self.assertFalse(self.hits(WPS_OLD))
        self.assert_not_readable(self.locator(original_tool), WPS_OLD)
        self.assertIn(WPS_OLD, self.tool_row("memory")["content"]["content"])

    def test_replacing_pinned_memory_refreshes_the_next_http_request(self):
        card = self.memory(pinned=True)
        server = self.endpoint(plain_reply("Before the revision."), plain_reply("After the revision."))
        self.runtime.route("Review the current instructions.")
        self.runtime.memory.save({"body": WPS_NEW}, card["id"], expected_version=card["version"])
        self.runtime.route("Review the current instructions again.")
        before, after = (json.dumps(request[3]) for request in server.requests)
        self.assertIn(WPS_OLD, before)
        self.assertNotIn(WPS_OLD, after)
        self.assertIn(WPS_NEW, after)

    def test_memory_search_and_mixed_search_do_not_replay_superseded_bodies(self):
        card = self.memory()
        query = "Office suite preference"
        live = self.script(answer("", ("lookup", "memory_search", {"query": query}),
                                  ("mixed", "search_materials", {"queries": [query]})), answer("Reviewed."))
        self.runtime.route("Check the stored office preference in the material collection.")
        results = {row["tool_call_id"]: row["content"] for row in live[-1] if row.get("role") == "tool"}
        for tool_id in ("lookup", "mixed"):
            self.assertIn(WPS_OLD, results[tool_id])
        self.runtime.memory.save({"body": WPS_NEW}, card["id"], expected_version=card["version"])
        refreshed = self.script(answer("", ("lookup-new", "memory_search", {"query": query}),
                                       ("mixed-new", "search_materials", {"queries": [query]})), answer("Reviewed."))
        self.runtime.route("Check the office preference after the revision.")
        results = {row["tool_call_id"]: row["content"] for row in refreshed[-1] if row.get("role") == "tool"}
        for tool_id in ("lookup-new", "mixed-new"):
            self.assertIn(WPS_NEW, results[tool_id])
        for request in refreshed:
            self.assertFalse(WPS_OLD in json.dumps(request), "A search copy replayed the prior revision")

    def test_same_turn_reread_does_not_reuse_the_superseded_cache_or_pin(self):
        card = self.memory(pinned=True)

        def probe_environment():
            self.runtime.memory.save({"body": WPS_NEW}, card["id"], expected_version=card["version"])
            return {"observation": "Ordinary tool finished."}

        read = {"card_id": card["id"]}
        requests = self.script(answer("", ("first-read", "read_memory", read)),
                               answer("", ("change", "probe_environment", {})),
                               answer("", ("second-read", "read_memory", read)), answer("Done."))
        with patch.object(self.runtime.router, "probe_environment", probe_environment):
            self.runtime.route("Read the saved note and verify the environment.")
        self.assertIn(WPS_OLD, json.dumps(requests[1]))
        for request in requests[2:]:
            self.assertFalse(WPS_OLD in json.dumps(request), "An in-turn request replayed a superseded card")
            self.assertIn(WPS_NEW, json.dumps(request))
        reread = next(row for row in requests[-1] if row.get("tool_call_id") == "second-read")
        self.assertIn(WPS_NEW, reread["content"])

    def test_revoked_memory_receipt_is_removed_from_approval_replay_and_direct_read(self):
        card = self.runtime.memory.save({"topic": "Office suite preference", "body": "Initial note."})
        approval = self.runtime.request_approval("update_memory", {"card_id": card["id"],
            "expected_version": card["version"], "body": WPS_OLD})
        receipt = self.runtime.confirm_approval(approval["id"], expected_digest=approval["digest"])
        updated = receipt["result"]
        self.runtime.memory.enable(card["id"], False, expected_version=updated["version"])
        requests = self.script(answer("", ("check", "read_approval", {"approval_id": approval["id"]})), answer("Checked."))
        self.runtime.route("Check the recorded approval outcome.")
        self.assertIn(WPS_OLD, json.dumps(self.runtime.actions.get(approval["id"])))
        for stage, request in zip(("replay", "direct read"), requests):
            with self.subTest(stage=stage):
                self.assertFalse(WPS_OLD in json.dumps(request), "The approval exposed the revoked card")
        direct_receipt = next(row for row in requests[-1] if row.get("tool_call_id") == "check")
        self.assertIn("succeeded", direct_receipt["content"])

    def test_revoked_memory_does_not_return_via_historical_write_arguments(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        self.script(answer("", ("suggest", "create_memory", {"topic": "Office suite preference", "body": WPS_OLD})),
                    answer("The proposed update is ready for approval."))
        action, = self.runtime.route("Propose an office suite reminder.")["approvals"]
        confirmed = self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])
        card = confirmed["result"]
        self.runtime.memory.enable(card["id"], False, expected_version=card["version"])

        requests = self.script(answer("Unrelated answer."))
        self.runtime.route("Continue with an unrelated topic.")
        self.assertFalse(WPS_OLD in json.dumps(requests[-1]), "A historical write invocation retained the old body")
        self.assertIn(WPS_OLD, json.dumps(self.runtime.actions.get(action["id"])))

    def test_revoked_automatic_memory_does_not_leak_into_later_turns(self):
        self.script(answer("", ("suggest", "create_memory", {"topic": "Temporary workaround", "body": WPS_OLD})),
                    answer("Saved."))
        action, = self.runtime.route("Record this temporary workaround.")["approvals"]
        self.assertEqual(action["status"], "succeeded")
        card = action["receipt"]
        self.runtime.memory.enable(card["id"], False, expected_version=card["version"])
        requests = self.script(answer("Unrelated answer."))
        self.runtime.route("Another topic.")
        self.assertNotIn(WPS_OLD, json.dumps(requests[-1]))
        self.assertIn(WPS_OLD, json.dumps(self.runtime.actions.get(action["id"])))

    def test_revoked_memory_does_not_return_via_historical_search_arguments(self):
        card = self.memory()
        live = self.script(answer("", ("memory", "read_memory", {"card_id": card["id"]})),
                           answer("", ("find", "history_search", {"query": WPS_OLD})), answer("Looked it up."))
        self.runtime.route("Look for the saved office preference in previous messages.")
        self.assertIn(WPS_OLD, json.dumps(live[1]))
        self.runtime.memory.enable(card["id"], False, expected_version=card["version"])

        requests = self.script(answer("An unrelated answer."))
        self.runtime.route("Switch to an unrelated topic.")
        self.assertFalse(WPS_OLD in json.dumps(requests[-1]), "A historical search invocation retained the old body")

    def test_side_compact_cannot_turn_a_lookup_copy_into_an_untracked_summary(self):
        card = self.memory()
        self.runtime.set_advanced_settings({"model_context_window": 40_000, "max_output_tokens": 512,
                                            "history_hot_cap": 2_400})
        requests = []

        def complete(messages, **options):
            purpose = options["purpose"]
            wire = json.dumps(messages)
            requests.append((purpose, wire))
            if len(requests) == 1:
                return answer("", ("read-side-memory", "read_memory", {"card_id": card["id"]}))
            if purpose == "compact":
                return answer(f"Copied lookup output: {WPS_OLD}" if WPS_OLD in wire else "Independent synopsis.")
            return answer("Independent side reply." + " A" * 2600)

        self.runtime.providers.complete = complete
        side_id = self.runtime.create_side("side-owner")["id"]
        self.runtime.post_side(side_id, "side-owner", "Read the saved office note.")
        self.assertIn(WPS_OLD, requests[-1][1])
        for i in range(10):
            self.runtime.post_side(side_id, "side-owner", f"Message {i}: " + "text " * 63)
            if any(purpose == "compact" for purpose, _ in requests):
                break
        compact_inputs = [wire for purpose, wire in requests if purpose == "compact"]
        self.assertTrue(compact_inputs, "The side chat never crossed its compaction threshold")

        self.runtime.memory.enable(card["id"], False, expected_version=card["version"])
        before = len(requests)
        self.runtime.post_side(side_id, "side-owner", "Answer a separate question.")
        self.assertGreater(len(requests), before)
        for stage, inputs in (("compaction of active memory", compact_inputs),
                              ("outgoing requests after revocation", [wire for _, wire in requests[before:]])):
            with self.subTest(stage=stage):
                self.assertFalse(any(WPS_OLD in wire for wire in inputs), "The side chat carried forward a lookup copy")

    def test_model_reply_cannot_dispatch_actions_from_a_revoked_memory_snapshot(self):
        card = self.memory()
        requests = []

        def complete(messages, **_):
            requests.append(messages)
            if len(requests) == 1:
                return answer("", ("memory", "read_memory", {"card_id": card["id"]}))
            if len(requests) == 2:
                self.assertIn(WPS_OLD, json.dumps(messages))
                self.runtime.memory.enable(card["id"], False, expected_version=card["version"])
                return answer("", ("stale", "control_ticket", {"ticket_id": "ticket-from-stale-memory", "action": "pause"}))
            return answer("Refreshed context.")

        self.runtime.providers.complete = complete
        invoked = []

        def control_ticket(ticket_id, action):
            invoked.append(ticket_id)
            return {"paused": True}

        with patch.object(self.runtime.router, "control_ticket", control_ticket):
            try:
                self.runtime.route("Read the office note and act only if it is still active.")
            except ProviderError:
                pass
        self.assertEqual(invoked, [])
        self.assertGreaterEqual(len(requests), 2)
