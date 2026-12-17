import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from ascendfirst.agent import ChatCalls, MainChatAgent
from ascendfirst.consult import consult_ticket
from ascendfirst.feedback import ToolProblem
from ascendfirst.precision_evidence import MAX_TENSOR_BYTES
from ascendfirst.runtime import Runtime
from ascendfirst.store import encode, now
from ascendfirst.tickets import Tickets
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard


ARTIFACT = "1/verify/actual.bin"


class PrecisionToolTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.source = self.home / "project"
        self.source.mkdir()
        (self.source / "expected.json").write_text("[[1, 2, 3]]", encoding="utf-8")
        (self.source / "actual.bin").write_bytes(struct.pack("<3h", 1, 2, 0))
        with patch.object(Tickets, "start"):
            self.runtime = Runtime(self.home / "runtime", work_protocol=2)
        self.addCleanup(self.runtime.close)
        self.project_id = self.save_project(self.source)

    def save_project(self, path):
        return self.runtime.save_contract(path, {
            "writable": ["actual.bin"], "stages": {"verify": ["{python}", "-c", "pass"]},
        })["project"]["id"]

    def record(self, ticket_id, run_id, payload):
        obj = self.runtime.store.put_object(payload)
        manifest = {"artifacts": [{"sample": 1, "stage": "verify", "name": "actual.bin", **obj}]}
        self.runtime.store.write(
            """INSERT INTO runs(id,ticket_id,attempt_no,source_hash,eval_key,status,units,manifest,result,created_at)
               VALUES(?,?,1,?,?,'stages_passed',0,?,?,?)""",
            (run_id, ticket_id, "a" * 64, "b" * 64, encode(manifest), encode({}), now()),
        )
        return obj["hash"]

    def tool(self, actor=None):
        entry, = [entry for entry in (actor or self.runtime.router).schemas()
                  if entry.schema["name"] == "compare_outputs"]
        return entry

    def test_main_chat_compares_json_and_binary_in_place_without_execution(self):
        receipts = []

        def complete(messages, *, tools, **_):
            self.assertEqual(sum(tool["name"] == "compare_outputs" for tool in tools), 1)
            if messages[-1]["role"] != "tool":
                return {"content": "", "tool_calls": [
                    {"id": "output-tool", "name": "compare_outputs",
                     "arguments": {"expected": "expected.json", "actual": "actual.bin", "dtype": "int16",
                                   "shape": [1, 3], "atol": 0}}]}
            receipts.append(json.loads(messages[-1]["content"]))
            return {"content": "Compared the two existing outputs."}

        self.runtime.providers.complete = complete
        with (patch.object(self.runtime, "_new_copy", side_effect=AssertionError("copy created")),
              patch.object(self.runtime, "request_approval", side_effect=AssertionError("approval requested"))):
            result = self.runtime.route("Where do these already saved outputs differ?", project_id=self.project_id)
        self.assertEqual(result["status"], "completed")
        receipt, = receipts
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(receipt["coverage"]["outside_tolerance"], 1)
        self.assertEqual(receipt["differences"]["first"]["coordinate"], [0, 2])
        self.assertEqual(receipt["sources"]["actual"]["workspace"], "project")
        self.assertFalse(self.runtime.store.tickets())
        events = self.runtime.chat_messages(include_activity=True)["timeline"]
        steps = [step for event in events for step in event["steps"]]
        self.assertEqual([{key: value for key, value in step.items() if key != "id"} for step in steps],
                         [{"name": "compare_outputs", "status": "succeeded"}])

    def test_default_workspace_is_available_without_a_registered_project(self):
        default = self.runtime.default_workspace
        default.mkdir(parents=True, exist_ok=True)
        (default / "observed.json").write_text("[42]", encoding="utf-8")
        receipts = []

        def complete(messages, **_):
            if messages[-1]["role"] != "tool":
                return {"content": "", "tool_calls": [
                    {"id": "default-path", "name": "compare_outputs",
                     "arguments": {"expected": [42], "actual": "observed.json"}}]}
            receipts.append(json.loads(messages[-1]["content"]))
            return {"content": "Compared the saved output."}

        self.runtime.providers.complete = complete
        self.assertEqual(self.runtime.route("Check observed.json")["status"], "completed")
        receipt, = receipts
        self.assertEqual(receipt["sources"]["actual"]["workspace"], "default")
        self.assertEqual(receipt["coverage"]["differing_elements"], 0)
        self.assertFalse(self.runtime.store.tickets())

    def test_draft_path_and_binary_artifact_are_shared_by_planner_and_coder(self):
        ticket = self.runtime.create_ticket(self.project_id, "Compare old and current output")["id"]
        digest = self.record(ticket, "recorded", struct.pack("<3h", 1, 2, 1))
        service = self.runtime.tickets_service
        claimed, cut = service._claim(ticket)
        board = WorkBoard(service, claimed, cut, threading.Event(), self.source)
        for role in ("planner", "coder"):
            with self.subTest(role=role):
                board.dispatch(role, "Read existing outputs", read_only=role == "planner")
                actor = WorkAgent(board, board.claim())
                tool = self.tool(actor)
                self.assertNotIn("ticket_id", tool.schema["parameters"]["properties"]["actual"]["properties"])
                (actor.root / "actual.bin").write_bytes(struct.pack("<3h", 1, 2, 3))
                result = tool.handler(expected={"run_id": "recorded", "artifact": ARTIFACT},
                                      actual="actual.bin", dtype="int16", shape=[1, 3])
                self.assertEqual(result["sources"]["expected"]["sha256"], digest)
                self.assertEqual(result["sources"]["actual"]["workspace"], "draft")
                self.assertEqual(result["coverage"]["differing_elements"], 1)
                self.assertEqual(result["differences"]["first"]["actual"], 3)
                with self.assertRaisesRegex(ToolProblem, "outside"):
                    tool.handler(expected={"ticket_id": "other", "run_id": "recorded", "artifact": ARTIFACT},
                                 actual=[0])
        self.assertEqual((self.source / "actual.bin").read_bytes(), struct.pack("<3h", 1, 2, 0))

    def test_readers_deny_other_projects_and_skip_oversized_archived_blobs(self):
        actor = self.runtime.router
        actor.material_project = self.project_id
        actor.material_root = self.source
        compare = self.tool().handler
        with self.assertRaisesRegex(ToolProblem, "workspace-relative"):
            compare(expected=[0], actual="../other.bin")
        with self.assertRaisesRegex(ToolProblem, "existing .npy"):
            compare(expected=[0], actual="credentials.txt", dtype="uint8", shape=[1])

        other = self.home / "other"
        other.mkdir()
        other_ticket = self.runtime.create_ticket(self.save_project(other), "Another project's output")["id"]
        with self.assertRaisesRegex(ToolProblem, "outside"):
            compare(expected=[0], actual={"ticket_id": other_ticket, "run_id": "foreign", "artifact": ARTIFACT})

        ticket = self.runtime.create_ticket(self.project_id, "Review saved output")["id"]
        digest = self.record(ticket, "local-output", struct.pack("<h", 1))
        result = compare(expected=[0], actual={"ticket_id": ticket, "run_id": "local-output", "artifact": ARTIFACT},
                         dtype="int16", shape=[1])
        self.assertEqual(result["actual"]["sha256"], digest)
        self.assertEqual(result["coverage"]["differing_elements"], 1)
        self.record(ticket, "huge", b"x" * (MAX_TENSOR_BYTES + 1))
        with (patch.object(self.runtime.store, "read_object", side_effect=AssertionError("oversize object read")),
              self.assertRaisesRegex(ToolProblem, "size limit")):
            compare(expected=[0], actual={"ticket_id": ticket, "run_id": "huge", "artifact": ARTIFACT})

    def test_foreground_review_uses_both_read_only_tools_and_respects_ticket_scope(self):
        (self.source / "profile.csv").write_text("Op Name,Task Duration(us)\nAddOne,8\n", encoding="utf-8")
        ticket = self.runtime.create_ticket(self.project_id, "Review existing outputs")["id"]
        self.record(ticket, "saved-output", struct.pack("<3h", 1, 2, 0))
        chat = MainChatAgent(self.runtime)
        chat.material_project = self.project_id
        message = self.runtime.store.add_message(
            "router", "user", {"role": "user", "content": "Can you compare the existing outputs?"})
        chat.chat_calls = ChatCalls(self.runtime, message["turn_id"])
        results = {}

        def complete(messages, *, purpose, tools, **_):
            self.assertEqual(purpose, "ticket_planner")
            names = {entry["name"] for entry in tools}
            self.assertTrue({"compare_outputs", "analyze_profile"} <= names)
            self.assertFalse({"run_command", "run_eval", "search_official_docs", "read_web_page"} & names)
            if messages[-1]["role"] != "tool":
                calls = [
                    {"id": "precision", "name": "compare_outputs",
                     "arguments": {"expected": "expected.json",
                                   "actual": {"run_id": "saved-output", "artifact": ARTIFACT},
                                   "dtype": "int16", "shape": [1, 3]}},
                    {"id": "profile", "name": "analyze_profile", "arguments": {"path": "profile.csv"}},
                    {"id": "outside", "name": "compare_outputs",
                     "arguments": {"expected": "expected.json", "actual": "../outside.bin"}},
                ]
                return {"content": "", "tool_calls": calls}
            results.update({row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"})
            return {"content": "The saved values differ at the end."}

        self.runtime.providers.complete = complete
        with (patch.object(self.runtime, "request_approval", side_effect=AssertionError("approval requested")),
              patch.object(self.runtime.evaluator, "evaluate", side_effect=AssertionError("evaluation started"))):
            result = consult_ticket(chat, ticket, "Which values in these saved outputs differ?")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(results["precision"]["differences"]["first"]["coordinate"], [0, 2])
        self.assertEqual(results["precision"]["sources"]["expected"]["workspace"], "original_project")
        self.assertEqual(results["profile"]["groups"][0]["median"], 8)
        self.assertEqual(results["outside"]["execution_state"], "not_run")


if __name__ == "__main__":
    unittest.main()
