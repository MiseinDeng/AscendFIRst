import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst.coder import Coder
from ascendfirst.feedback import ToolProblem
from ascendfirst.history import card_ref
from ascendfirst.runtime import Runtime


def locator(row):
    return f"router/messages/{row['id']}"


def call(name, **arguments):
    return {"id": name, "name": name, "arguments": arguments}


def reply(content="", *calls):
    return {"content": content, "tool_calls": list(calls)}


class CoderReferenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)
        self.store = self.runtime.store
        self.enterContext(patch("ascendfirst.environments.discover_ssh_targets", return_value=[]))

    def project(self, name):
        root = self.root / name
        root.mkdir()
        return self.store.save_project({"root": str(root), "name": name})

    def original(self, text, project_id=None):
        row = self.store.add_message("router", "user", text)
        self.store.write("UPDATE turns SET context=json_set(context,'$.effective_project_id',?) WHERE id=?",
                         (project_id, row["turn_id"]))
        return row

    def reader(self, *rows, **kwargs):
        worker = Coder(self.runtime, **{"caller_role": "main_chat", **kwargs})
        worker.references = tuple(locator(row) if isinstance(row, dict) else row for row in rows)
        return worker

    def append(self, turn, role, value, **meta):
        return self.store.add_message("router", role, value, turn_id=turn["turn_id"], group_no=1, meta=meta)

    def collect(self, worker, target):
        result = worker.read_reference(target)
        parts = []
        for _ in range(50):
            self.assertEqual([message["locator"] for message in result["messages"]], [target])
            parts.extend(message["content"] for message in result["messages"])
            if not result["cursor"]:
                return json.loads("".join(parts))
            self.assertIn("reference", result["next_step"])
            result = worker.read_reference(target, cursor=result["cursor"])
        self.fail("The delegated message did not finish paging")

    def test_exact_message_pages_keep_the_source_and_drop_neighbors_and_tool_arguments(self):
        self.original("earlier private text")
        original = self.original("authorized source " * 650)
        assistant = self.append(original, "assistant", reply("authorized reply", call("read_file", path="PRIVATE_ARGUMENT")))
        self.append(original, "tool", {"tool_call_id": "read_file", "content": "private same-turn file"}, tool_name="read_file")
        self.original("later private text")
        worker = self.reader(original, assistant)
        first = worker.read_reference(locator(original))
        self.assertTrue(first["cursor"])
        self.assertEqual(self.collect(worker, locator(original)), {"role": "user", "content": original["content"]})
        self.assertEqual(self.collect(worker, locator(assistant)), {"role": "assistant", "content": "authorized reply"})
        self.assertNotIn("PRIVATE_ARGUMENT", json.dumps(worker.read_reference(locator(assistant))))
        with self.assertRaises(ValueError):
            worker.read_reference(locator(assistant), cursor=first["cursor"])
        ordinary = self.runtime.search.history_read(locator(original), scopes={"router"}, radius=0)
        self.assertTrue(ordinary["cursor"])
        with self.assertRaises(ValueError):
            worker.read_reference(locator(original), cursor=ordinary["cursor"])

    def test_a_selected_tool_receipt_is_the_persisted_call_result_not_a_later_approval(self):
        project = self.project("subject")
        other = self.project("other")
        original = self.original("Open files", project["id"])
        requests = [call("read_file", path="current.txt"),
                    {**call("read_file", project_id=other["id"], path="elsewhere.txt"), "id": "other"}]
        self.append(original, "assistant", reply("", *requests))
        selected = self.append(original, "tool", {"tool_call_id": "read_file", "content": "original pending receipt",
                                                  "tool_status": "pending"}, tool_name="read_file", pending_action="request")
        private = self.append(original, "tool", {"tool_call_id": "other", "content": "other project output"},
                              tool_name="read_file")
        self.append(original, "approval", {"approval": {"id": "request", "kind": "read_file", "status": "succeeded"},
                                           "result": {"content": "later resolved action"}}, resolves_action="request")
        worker = self.reader(selected, private, project_id=project["id"])
        self.assertEqual(self.collect(worker, locator(selected)), {"role": "tool", "content": "original pending receipt",
                                                                   "tool_status": "pending"})
        with self.assertRaises(ToolProblem):
            worker.read_reference(locator(private))

    def test_foreign_history_intake_dependent_memory_and_old_epochs_are_unavailable(self):
        project = self.project("approved")
        other = self.project("foreign")
        source = self.original("local source " * 650, project["id"])
        foreign = self.original("foreign project message", other["id"])
        intake = self.append(source, "assistant", reply("private intake answer"), intake=True)
        old_copy = self.append(source, "tool", {"content": "a copied memory"}, tool_name="read_memory")
        card = self.runtime.memory.save({"topic": "Known reference", "body": "fixed memory revision"})
        dependent = self.append(source, "assistant", {**reply("using a fixed memory revision"), "memory_refs": [card_ref(card)]})
        worker = self.reader(source, foreign, intake, old_copy, dependent, card["id"], project_id=project["id"])
        self.assertEqual(self.collect(worker, locator(dependent))["content"], "using a fixed memory revision")
        first = worker.read_reference(locator(source))
        self.assertTrue(first["cursor"])
        for row in (foreign, intake, old_copy):
            with self.subTest(row=row["id"]), self.assertRaises(ToolProblem):
                worker.read_reference(locator(row))
        self.runtime.memory.enable(card["id"], False, expected_version=card["version"])
        for reference in (locator(dependent), card["id"]):
            with self.subTest(reference=reference), self.assertRaises(ToolProblem):
                worker.read_reference(reference)
        self.store.clear_messages("router")
        with self.assertRaises(ToolProblem):
            worker.read_reference(locator(source), cursor=first["cursor"])

    def test_project_override_cannot_forward_history_from_a_different_origin(self):
        current, other = self.project("current"), self.project("other")
        foreign = self.original("private source from the other project", other["id"])
        original = "Inspect the other project. PRIVATE_CURRENT_PROJECT_EXCEPTION"
        observations = []

        def complete(messages, *, purpose, **kwargs):
            if purpose == "main_chat" and not any(row["role"] == "tool" for row in messages):
                return reply("", call("delegate", outcome="temporary_reply", brief="Read the selected reference.",
                                      references=[locator(foreign)], root=other["root"]))
            if purpose == "coder":
                self.assertNotIn(foreign["content"], json.dumps(messages))
                self.assertNotIn(original, json.dumps(messages))
                if messages[-1]["role"] != "tool":
                    return reply("", call("read_reference", reference=locator(foreign)))
                observations.append(json.loads(messages[-1]["content"]))
            return reply("Done.")

        self.runtime.providers.complete = complete
        outcome = self.runtime.route(original, project_id=current["id"])
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual([receipt["code"] for receipt in observations], ["permission_denied"])

    def test_same_project_delegation_keeps_the_current_user_exception(self):
        project = self.project("report")["id"]
        previous = "Earlier private instructions excluded from this delegation."
        original = "For this report only, do not include a chart. KEEP_CURRENT_EXCEPTION"
        preference = "Include a chart in every project report."
        self.runtime.memory.save({"topic": "Report charts", "body": preference, "scope": project,
                                  "preference": {"phase": "task"}})
        self.runtime.providers.complete = lambda *_, **__: reply("Earlier answer.")
        self.runtime.route(previous, project_id=project)
        received = []

        def complete(messages, *, purpose, **kwargs):
            if purpose == "coder":
                received.append(messages)
            elif messages[-1]["role"] == "user":
                return reply("", call("delegate", outcome="temporary_reply", brief="Prepare a report."))
            return reply("Done.")

        self.runtime.providers.complete = complete
        result = self.runtime.route(original, project_id=project)
        self.assertEqual(result["status"], "completed")
        messages, = received
        task = next(message for message in messages if message["role"] == "user")
        self.assertIn("Prepare a report.", task["content"])
        self.assertIn(original, task["content"])
        self.assertIn(preference, task["content"])
        self.assertTrue(task["required"])
        fixed = [message["content"] for message in messages if message["role"] == "system"]
        self.assertNotIn(original, " ".join(fixed))
        self.assertNotIn(previous, json.dumps(messages))

    def test_long_current_user_request_is_exactly_pageable(self):
        project = self.project("detailed report")["id"]
        original = 'Keep the original units and formatting.\n' + 'Measurements: 12 “原” units.\n' * 240
        original += "For this report only, do not include a chart."
        obtained = []
        field = None

        def complete(messages, *, purpose, tools, **kwargs):
            nonlocal field
            if purpose == "main_chat":
                if messages[-1]["role"] == "user":
                    return reply("", call("delegate", outcome="temporary_reply", brief="Prepare a report."))
                return reply("Done.")
            if field is None:
                opening = messages[-1]["content"]
                self.assertNotIn(original, opening)
                self.assertIn("For this report only, do not include a chart.", opening)
                self.assertIn("read_ticket_input", {tool["name"] for tool in tools})
                field = re.search(r'"field": "(original_user_request@[0-9a-f]+)"', opening)[1]
                offset = 0
            else:
                page = json.loads(messages[-1]["content"])
                obtained.append(page["content"])
                offset = page["next_offset"]
            if offset is None:
                return reply("Read the original user request.")
            return reply("", {**call("read_ticket_input", field=field, offset=offset), "id": f"page-{offset}"})

        self.runtime.providers.complete = complete
        result = self.runtime.route(original, project_id=project)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(len(obtained), 1)
        self.assertEqual(json.loads("".join(obtained)), original)

    def test_non_user_turn_does_not_supply_original_chat(self):
        project = self.project("forwarded task")["id"]
        previous = "Do not forward anything from this earlier user turn."
        forwarded = "INTERNAL_FORWARDED_WORKBENCH_MESSAGE"
        received = []
        self.runtime.providers.complete = lambda *_, **__: reply("Earlier answer.")
        self.runtime.route(previous, project_id=project)

        def complete(messages, *, purpose, **kwargs):
            self.assertEqual(purpose, "coder")
            received.extend(messages)
            return reply("Done.")

        self.runtime.providers.complete = complete
        ready, result = threading.Event(), []
        turn = self.runtime._submit(forwarded, None, project, None, origin="forwarded", waiter=(ready, result))
        self.assertTrue(ready.wait(4))
        self.assertEqual(result[0]["status"], "completed")
        worker = self.reader(project_id=project)
        worker.run("Check local work.", source_turn_id=turn["turn_id"])
        self.assertIn("Check local work.", json.dumps(received))
        self.assertNotIn(previous, json.dumps(received))
        self.assertNotIn(forwarded, json.dumps(received))

    def test_catalog_and_long_reference_list_are_paged_in_their_bound_scope(self):
        references = [f"fixture-{i:02d}/" + "x" * 80 for i in range(30)]
        seen = []

        def complete(messages, *, tools, **kwargs):
            if not seen:
                seen.append(json.loads(messages[-1]["content"].split(": ", 1)[1]))
                self.assertIn("read_ticket_input", {entry["name"] for entry in tools})
            return reply("Done.")

        worker = self.reader()
        self.runtime.providers.complete = complete
        worker.run("Inspect the references.", references=references)
        field = seen[0]["field"]
        offset, parts = 0, []
        while offset is not None:
            page = worker.brief.read_ticket_input(field=field, offset=offset)
            offset = page["next_offset"]
            parts.append(page["content"])
        self.assertEqual(json.loads("".join(parts)), references)

        project = self.project("catalog")
        for index in range(9):
            path = Path(project["root"]) / "skills" / f"fixture-{index}" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"---\nname: fixture-{index}\n---\nProject fixture body", encoding="utf-8")
        worker = self.reader(project_id=project["id"])
        first = worker.skill_read()
        self.assertEqual(first["next_offset"], 8)
        last = worker.skill_read(offset=first["next_offset"])
        self.assertEqual([item["name"] for item in first["skills"] + last["skills"]], [f"fixture-{i}" for i in range(9)])
        self.assertIsNone(last["next_offset"])
        self.assertFalse(self.reader().skill_read()["skills"])
        reference = first["skills"][0]["virtual_path"]
        worker.references = (reference,)
        self.assertIn("Project fixture body", worker.read_reference(reference)["content"])
        self.store.archive_project(project["id"])
        with self.assertRaises(PermissionError):
            worker.read_reference(reference)
        replacement = self.root / "replacement"
        replacement.mkdir()
        self.store.save_project({"root": str(replacement)}, project["id"])
        with self.assertRaisesRegex(PermissionError, "directory changed"):
            worker.skill_read()
        with self.assertRaisesRegex(PermissionError, "directory changed"):
            worker.read_file("fixture.txt")
