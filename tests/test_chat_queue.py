"""HTTP acceptance checks for managing the main-chat queue."""

import http.client
import threading
from contextlib import closing

from ascendfirst.server import TOKEN_HEADER

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class ChatQueueTests(WorkspaceCase):
    def gate(self):
        event = threading.Event()
        self.addCleanup(event.set)
        return event

    def page(self):
        return self.request("GET", "/api/chat/messages?activity=1")

    def enqueue(self, message, key, project_id=None):
        return self.request("POST", "/api/chat/messages", {
            "message": message, "client_turn_id": key, "project_id": project_id,
        }, status=202)["turn_id"]

    def item(self, turn_id):
        return {item["id"]: item for item in self.page()["queue"]}[turn_id]

    def queue_action(self, turn_id, action, *, status=200, **body):
        return self.request("POST", f"/api/chat/queue/{turn_id}/{action}", body, status=status)

    def reorder(self, turn_ids, *, status=200):
        return self.request("POST", "/api/chat/queue/reorder", {"turn_ids": turn_ids}, status=status)

    def drained(self):
        return self.wait_until(self.page, lambda page: page["active_turn"] is None and not page["queue"])

    @staticmethod
    def user_messages(page):
        return [(row["turn_id"], row["content"]) for row in page["messages"] if row["role"] == "user"]

    def test_withdrawal_is_final_for_the_original_submission_and_the_user_can_send_a_revision(self):
        first_started, finish_first = self.gate(), self.gate()

        def complete(messages, **_options):
            message = messages[-1]["content"]
            if message == "First request":
                first_started.set()
                self.assertTrue(finish_first.wait(12))
            return {"content": "Processed " + message}

        self.runtime.providers.complete = complete
        first = self.enqueue("First request", "queue-first")
        self.assertTrue(first_started.wait(5))
        withdrawn = self.enqueue("Initial draft", "queue-draft")
        following = self.enqueue("Following request", "queue-next")
        self.assertEqual([row["id"] for row in self.page()["queue"]], [withdrawn, following])
        original = self.item(withdrawn)
        self.assertEqual(original["message"], "Initial draft")
        self.assertIsNone(original["project_id"])
        self.assertIs(original["steering"], False)
        self.queue_action(withdrawn, "delete")
        self.assertEqual(self.enqueue("Initial draft", "queue-draft"), withdrawn)
        page = self.page()
        self.assertEqual(self.user_messages(page), [(first, "First request")])
        self.assertEqual([row["id"] for row in page["queue"]], [following])
        revised = self.enqueue("Revised draft", "queue-revised")
        self.assertNotEqual(revised, withdrawn)
        finish_first.set()
        page = self.drained()
        self.assertEqual(self.user_messages(page), [(first, "First request"), (following, "Following request"),
                                                    (revised, "Revised draft")])
        self.assertEqual(page["messages"][-1]["content"], "Processed Revised draft")

    def test_reordering_changes_execution_order_and_the_context_for_each_model_call(self):
        started, release = self.gate(), self.gate()
        contexts = []

        def complete(messages, **_options):
            prompt = messages[-1]["content"]
            contexts.append([(row["role"], row["content"]) for row in messages
                             if row["role"] in {"user", "assistant"}])
            if prompt == "Active request":
                started.set()
                self.assertTrue(release.wait(12))
            return {"content": "Reply to " + prompt}

        self.runtime.providers.complete = complete
        active = self.enqueue("Active request", "reorder-active")
        self.assertTrue(started.wait(5))
        first = self.enqueue("First queued request", "reorder-first")
        second = self.enqueue("Second queued request", "reorder-second")
        third = self.enqueue("Third queued request", "reorder-third")
        self.assertEqual([row["id"] for row in self.page()["queue"]], [first, second, third])
        for invalid, status in (([first, third], 409), ([first, third, third], 409),
                                ([active, first, second, third], 409), ([first, second, True], 400)):
            with self.subTest(invalid=invalid):
                self.reorder(invalid, status=status)

        order = [third, first, second]
        self.reorder(order)
        self.request("POST", "/api/chat/queue/reorder", {
            "turn_ids": [second, third, first], "previous_turn_ids": [first, second, third],
        }, status=409)
        self.assertEqual([row["id"] for row in self.page()["queue"]], order)
        fourth = self.enqueue("Later submitted request", "reorder-fourth")
        self.reorder(order, status=409)
        self.assertEqual([row["id"] for row in self.page()["queue"]], [*order, fourth])
        self.assertEqual(self.user_messages(self.page()), [(active, "Active request")])

        release.set()
        page = self.drained()
        requests = [(active, "Active request"), (third, "Third queued request"), (first, "First queued request"),
                    (second, "Second queued request"), (fourth, "Later submitted request")]
        self.assertEqual(self.user_messages(page), requests)
        transcript, expected_contexts = [], []
        for _turn_id, prompt in requests:
            transcript.append(("user", prompt))
            expected_contexts.append(transcript.copy())
            transcript.append(("assistant", "Reply to " + prompt))
        self.assertEqual(contexts, expected_contexts)

    def test_approval_continues_only_the_latest_executed_topic(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        for topic in ("active", "first", "second"):
            (self.project_dir / f"{topic}.txt").write_text(topic, encoding="utf-8")

        def reject(action):
            return self.request("POST", f"/api/approvals/{action['id']}/reject", {
                "expected_digest": action["digest"], "continue_turn": True,
            })

        for mode in ("fifo", "reorder", "steer"):
            with self.subTest(mode=mode):
                self.request("POST", "/api/chat/reset", {})
                entered, release = self.gate(), self.gate()
                calls, offered = [], set()

                def complete(messages, **_options):
                    topic = next(row["content"] for row in reversed(messages) if row["role"] == "user")
                    calls.append(topic)
                    if topic not in offered and (topic != "active" or mode == "steer"):
                        offered.add(topic)
                        return {"content": "", "tool_calls": [{"id": f"read-{topic}", "name": "read_file",
                            "arguments": {"root": str(self.project_dir), "path": f"{topic}.txt",
                                          "approval_reason": "Read this file outside the workspace"}}]}
                    if topic == "active":
                        entered.set()
                        self.assertTrue(release.wait(12))
                    return {"content": "Reply to " + topic}

                self.runtime.providers.complete = complete
                active = self.enqueue("active", f"approval-{mode}-active")
                self.assertTrue(entered.wait(5))
                first = self.enqueue("first", f"approval-{mode}-first")
                second = self.enqueue("second", f"approval-{mode}-second")
                if mode == "reorder":
                    self.reorder([second, first])
                elif mode == "steer":
                    self.queue_action(second, "steer", active_turn_id=active)
                release.set()
                earlier, latest = (first, second) if mode == "fifo" else (second, first)
                page = self.drained()
                self.assertEqual([turn for turn, _ in self.user_messages(page)], [active, earlier, latest])
                approvals = {action["bindings"]["_authority"]["scope"]["turn_id"]: action
                             for action in self.runtime.actions.list("pending")}
                before = calls.copy()
                stale = reject(approvals[earlier])
                self.assertEqual(stale["approval"]["status"], "rejected")
                self.assertNotIn("continued_turn_id", stale)
                if mode == "steer":
                    self.assertNotIn("continued_turn_id", reject(approvals[active]))
                fresh = reject(approvals[latest])
                self.assertEqual(fresh["continued_turn_id"], latest)
                self.drained()
                self.assertEqual(calls, [*before, "second" if mode == "fifo" else "first"])

    def test_steering_waits_for_started_tool_keeps_its_receipt_and_preserves_other_queue_order(self):
        entered, release = self.gate(), self.gate()
        evidence = "Evidence from the completed read."
        (self.project_dir / "first.txt").write_text(evidence, encoding="utf-8")
        (self.project_dir / "second.txt").write_text("This must never be read.", encoding="utf-8")
        project_id = self.request("POST", "/api/projects", {"root": str(self.project_dir)})["id"]
        reads, calls = [], []
        read_project = self.runtime.read_project

        def hold_read(kind, root, path, **options):
            reads.append(path)
            if path == "first.txt":
                entered.set()
                self.assertTrue(release.wait(12))
            return read_project(kind, root, path, **options)

        def complete(messages, **_options):
            calls.append(messages)
            if len(calls) == 1:
                return {"content": "Reading the project.", "tool_calls": [
                    {"id": "first-read", "name": "read_file", "arguments": {"path": "first.txt"}},
                    {"id": "second-read", "name": "read_file", "arguments": {"path": "second.txt"}},
                ]}
            return {"content": "Processed " + messages[-1]["content"]}

        self.runtime.read_project = hold_read
        self.runtime.providers.complete = complete
        first = self.enqueue("Read the files", "tool-active", project_id)
        self.assertTrue(entered.wait(5))
        earlier = self.enqueue("Older queued request", "tool-earlier", project_id)
        external = self.enqueue("Other workspace request", "tool-external")
        selected = self.enqueue("Work from the first read", "tool-steering", project_id)
        self.assertIs(self.item(external)["can_steer"], False)
        self.queue_action(external, "steer", active_turn_id=first, status=409)
        steering = self.item(selected)
        self.assertEqual(steering["project_id"], project_id)
        self.assertIs(steering["can_steer"], True)
        self.queue_action(selected, "steer", active_turn_id=earlier, status=409)
        self.queue_action(selected, "steer", active_turn_id=first)
        still_reading = self.page()
        self.assertEqual(still_reading["active_turn"]["id"], first)
        self.assertEqual(self.user_messages(still_reading), [(first, "Read the files")])
        self.assertIs(self.item(selected)["steering"], True)
        self.reorder([external, earlier, selected], status=409)
        self.reorder([external, earlier])

        release.set()
        page = self.drained()
        self.assertEqual(self.user_messages(page), [(first, "Read the files"), (selected, "Work from the first read"),
                                                   (external, "Other workspace request"), (earlier, "Older queued request")])
        self.assertEqual(reads, ["first.txt"])
        self.assertEqual([messages[-1]["content"] for messages in calls],
                         ["Read the files", "Work from the first read", "Other workspace request", "Older queued request"])
        steps = next(row["steps"] for row in page["timeline"] if row["turn_id"] == first)
        self.assertEqual([(step["name"], step["status"], step["target"]) for step in steps],
                         [("read_file", "succeeded", "first.txt")])
        self.assertTrue(any(row.get("tool_call_id") == "first-read" and evidence in row["content"] for row in calls[1]))

    def test_steering_during_a_ticket_wait_finishes_the_read_with_a_real_status(self):
        project = self.runtime.store.save_project({"root": str(self.project_dir)})
        ticket = self.runtime.store.create_ticket(project["id"], "Independent work", status="running")
        calls = []

        def complete(messages, **_options):
            calls.append(messages)
            if len(calls) == 1:
                return {"content": "", "tool_calls": [{"id": "watch", "name": "read_ticket",
                    "arguments": {"ticket_id": ticket["id"], "wait_for_result": True}}]}
            return {"content": "Answered " + messages[-1]["content"]}

        self.runtime.providers.complete = complete
        active = self.enqueue("Wait for the ticket", "waiting", project["id"])
        self.wait_until(self.page, lambda data: (data["active_turn"] or {}).get("waiting_ticket_id") == ticket["id"])
        queued = self.enqueue("Later", "wait-queued", project["id"])
        selected = self.enqueue("Report the status now", "wait-steer", project["id"])
        self.assertEqual(self.page()["active_turn"]["waiting_ticket_id"], ticket["id"])
        self.queue_action(selected, "steer", active_turn_id=active)
        page = self.drained()
        self.assertEqual([turn for turn, _ in self.user_messages(page)], [active, selected, queued])
        self.assertEqual(self.runtime.ticket(ticket["id"])["status"], "running")
        self.assertEqual(len(calls), 3)
        receipts = [m["content"] for m in calls[1] if m["role"] == "tool"]
        self.assertEqual(len(receipts), 1)
        self.assertIn("running", receipts[0])
        self.assertNotIn("interrupted", receipts[0])

    def test_steering_wins_if_the_next_tool_has_not_claimed_its_start(self):
        reached_claim, release_claim = self.gate(), self.gate()
        observe = self.runtime.observe_chat_tool
        original = self.runtime.router.list_projects
        executed = []

        def hold_before_claim(turn_id, name, **options):
            reached_claim.set()
            self.assertTrue(release_claim.wait(12))
            return observe(turn_id, name, **options)

        def list_projects():
            executed.append("list_projects")
            return original()

        def complete(messages, **_options):
            if messages[-1]["content"] == "List projects":
                return {"content": "", "tool_calls": [{"id": "obsolete", "name": "list_projects", "arguments": {}}]}
            return {"content": "Follow the new instructions."}

        self.runtime.observe_chat_tool = hold_before_claim
        self.runtime.router.list_projects = list_projects
        self.runtime.providers.complete = complete
        first = self.enqueue("List projects", "claim-before")
        self.assertTrue(reached_claim.wait(5))
        selected = self.enqueue("Skip the project lookup", "claim-steer")
        self.queue_action(selected, "steer", active_turn_id=first)
        release_claim.set()
        page = self.drained()
        self.assertEqual(self.user_messages(page), [(first, "List projects"), (selected, "Skip the project lookup")])
        self.assertEqual(page["messages"][-1]["content"], "Follow the new instructions.")
        self.assertEqual(executed, [])

    def test_steering_closes_the_old_stream_and_discards_its_late_reply(self):
        release = self.gate()
        fragment = "Old draft fragment."
        cancellation = []

        def complete(messages, *, text_observer, cancel, **_options):
            if messages[-1]["content"] == "Original stream request":
                text_observer(fragment)
                self.assertTrue(release.wait(12))
                cancellation.append(cancel())
                text_observer("Discarded late chunk.")
                return {"content": "Discarded late final answer."}
            return {"content": "Updated answer."}

        self.runtime.providers.complete = complete
        first = self.enqueue("Original stream request", "stream-original")
        page = self.wait_until(self.page, lambda value: (value["active_turn"] or {}).get("stream_id"))
        stream_id = page["active_turn"]["stream_id"]
        selected = self.enqueue("Update the request", "stream-steering")
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as connection:
            connection.request("GET", f"/api/chat/stream?id={stream_id}", headers={TOKEN_HEADER: self.token})
            with connection.getresponse() as stream:
                self.assertEqual(stream.status, 200)
                self.assertEqual(stream.read(len(fragment)), fragment.encode())
                self.queue_action(selected, "steer", active_turn_id=first)
                self.assertEqual(stream.read(), b"")
        release.set()
        page = self.drained()
        self.assertEqual(cancellation, [True])
        self.assertEqual(self.user_messages(page), [(first, "Original stream request"), (selected, "Update the request")])
        self.assertEqual([row["content"] for row in page["messages"] if row["role"] == "assistant"],
                         ["Updated answer."])
