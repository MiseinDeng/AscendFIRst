"""Exercise profiling in foreground and isolated version 2 work contexts."""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from ascendfirst.feedback import ToolProblem
from ascendfirst.profile_evidence import MAX_REPORT_BYTES
from ascendfirst.runtime import Runtime
from ascendfirst.store import encode, now
from ascendfirst.tickets import Tickets
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard


TABLE = "Op Name,Task Duration(us)\nprivate-sample,4\nprivate-sample,8\n"
ARTIFACT = "1/profile/op_summary.csv"


def reply(content="", *, name=None, arguments=None):
    calls = [] if name is None else [{"id": name, "name": name, "arguments": arguments}]
    return {"role": "assistant", "content": content, "tool_calls": calls}


def tool_result(messages, name):
    return json.loads(next(message["content"] for message in messages if message.get("tool_call_id") == name))


class ProfileToolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        (self.root / "profile.csv").write_text(TABLE, encoding="utf-8")
        (self.home / "outside.csv").write_text(TABLE, encoding="utf-8")
        with patch.object(Tickets, "start"):
            self.runtime = Runtime(self.home / "state", work_protocol=2)
        self.addCleanup(self.runtime.close)
        self.project = self.runtime.save_contract(
            self.root, {"writable": ["profile.csv"], "stages": {"check": ["{python}", "-c", "pass"]}},
        )["project"]["id"]

    def record(self, ticket_id, run_id, table):
        obj = self.runtime.store.put_object(table.encode("utf-8"))
        manifest = {"artifacts": [{"sample": 1, "stage": "profile", "name": "op_summary.csv", **obj}]}
        self.runtime.store.write(
            """INSERT INTO runs(id,ticket_id,attempt_no,source_hash,eval_key,status,units,manifest,result,created_at)
               VALUES(?,?,1,?,?,'stages_passed',0,?,?,?)""",
            (run_id, ticket_id, "a" * 64, "b" * 64, encode(manifest), encode({}), now()),
        )
        return obj["hash"]

    def test_main_chat_reads_path_and_saves_only_safe_activity_details(self):
        requests = []

        def complete(messages, tools, **_):
            requests.append(messages)
            self.assertEqual(sum(item["name"] == "analyze_profile" for item in tools), 1)
            if len(requests) == 1:
                return reply(name="analyze_profile", arguments={"path": "profile.csv"})
            receipt = tool_result(messages, "analyze_profile")
            self.assertEqual(receipt["groups"][0]["median"], 6)
            self.assertEqual(receipt["source"]["workspace"], "project")
            self.assertNotIn(TABLE, json.dumps(receipt))
            return reply("Read two samples.")

        self.runtime.providers.complete = complete
        with patch.object(self.runtime, "request_approval", side_effect=AssertionError("unexpected approval")):
            result = self.runtime.route("Use the already available profiling report.", project_id=self.project)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(requests), 2)
        self.assertEqual((self.root / "profile.csv").read_text(encoding="utf-8"), TABLE)
        page = self.runtime.chat_messages(include_activity=True)
        timeline = [step for event in page["timeline"] for step in event["steps"]]
        self.assertEqual([{key: value for key, value in step.items() if key != "id"} for step in timeline],
                         [{"name": "analyze_profile", "status": "succeeded"}])

    def test_main_temporary_coder_can_analyze_text_without_creating_copy(self):
        phases = []

        def complete(messages, tools, *, purpose, **_):
            phases.append(purpose)
            self.assertIn("analyze_profile", {item["name"] for item in tools})
            if len(phases) == 1:
                return reply(name="delegate", arguments={"outcome": "temporary_reply", "brief": "Summarize report"})
            if len(phases) == 2:
                return reply(name="analyze_profile", arguments={"text": TABLE})
            if len(phases) == 3:
                receipt = tool_result(messages, "analyze_profile")
                self.assertEqual(receipt["groups"][0]["sum"], 12)
                self.assertEqual(receipt["source"], {"kind": "inline_text"})
                return reply("Temporary profiling summary.")
            self.assertIn("Temporary profiling", tool_result(messages, "delegate")["content"])
            return reply("Done.")

        self.runtime.providers.complete = complete
        with patch.object(self.runtime, "_new_copy", side_effect=AssertionError("unexpected copy")):
            result = self.runtime.route("Review two timing samples.", project_id=self.project)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(phases, ["main_chat", "coder", "coder", "main_chat"])

    def test_default_workspace_reads_existing_report_without_a_ticket(self):
        self.runtime.default_workspace.mkdir(parents=True, exist_ok=True)
        (self.runtime.default_workspace / "timings.csv").write_text(TABLE, encoding="utf-8")

        def answer(messages, tools, **kwargs):
            if messages[-1]["role"] != "tool":
                return reply(name="analyze_profile", arguments={"path": "timings.csv"})
            result = tool_result(messages, "analyze_profile")
            self.assertEqual(result["source"]["workspace"], "default")
            self.assertEqual(result["groups"][0]["median"], 6)
            return reply("Used the existing report.")

        self.runtime.providers.complete = answer
        with patch.object(self.runtime, "_new_copy", side_effect=AssertionError("unexpected copy")):
            self.assertEqual(self.runtime.route("Check timings.csv")["status"], "completed")
        self.assertFalse(self.runtime.store.tickets())

    def test_scope_and_size_reject_outside_paths_and_incomplete_artifacts(self):
        actor = self.runtime.router
        actor.material_project = self.project
        actor.material_root = self.root
        with self.assertRaisesRegex(ToolProblem, "workspace-relative"):
            actor.analyze_profile(path="../outside.csv")
        with self.assertRaisesRegex(ToolProblem, "exactly one"):
            actor.analyze_profile(text=TABLE, path="profile.csv")
        other = self.home / "other"
        other.mkdir()
        outside_project = self.runtime.save_contract(
            other, {"writable": ["profile.csv"], "stages": {"check": ["{python}", "-c", "pass"]}},
        )["project"]["id"]
        outside_ticket = self.runtime.create_ticket(outside_project, "Do not inspect this ticket")["id"]
        with self.assertRaisesRegex(ToolProblem, "outside"):
            actor.analyze_profile(ticket_id=outside_ticket, run_id="other", artifact=ARTIFACT)
        ticket = self.runtime.create_ticket(self.project, "Inspect an existing artifact")["id"]
        digest = self.record(ticket, "ready-report", TABLE)
        ready = actor.analyze_profile(ticket_id=ticket, run_id="ready-report", artifact=ARTIFACT)
        self.assertEqual((ready["source"]["sha256"], ready["coverage"]["rows"]), (digest, 2))
        self.record(ticket, "too-large", TABLE + "x" * MAX_REPORT_BYTES)
        with (patch.object(self.runtime.store, "read_object", side_effect=AssertionError("oversized object read")),
              self.assertRaisesRegex(ToolProblem, "size limit")):
            actor.analyze_profile(ticket_id=ticket, run_id="too-large", artifact=ARTIFACT)

    def test_v2_planner_and_coder_use_only_their_draft_and_complete_run_artifact(self):
        ticket = self.runtime.create_ticket(self.project, "Inspect one existing profiling report", {
            "budget_grant": {"max_cycles": 2, "max_evals": 2, "max_model_calls": 8}
        })["id"]
        digest = self.record(ticket, "recorded", TABLE + ("private-sample,8\n" * 300))
        service = self.runtime.tickets_service
        claimed, cut = service._claim(ticket)
        board = WorkBoard(service, claimed, cut, threading.Event(), self.root)
        for role in ("planner", "coder"):
            with self.subTest(role=role):
                board.dispatch(role, "Inspect existing report", read_only=role == "planner")
                item = board.claim()
                actor = WorkAgent(board, item)
                profiling, = [entry for entry in actor.schemas() if entry.schema["name"] == "analyze_profile"]
                self.assertNotIn("ticket_id", profiling.schema["parameters"]["properties"])
                (actor.root / "profile.csv").write_text(TABLE.replace(",8", ",10"), encoding="utf-8")
                path_result = profiling.handler(path="profile.csv")
                self.assertEqual(path_result["source"]["workspace"], "draft")
                self.assertEqual(path_result["groups"][0]["median"], 7)
                self.assertIsNotNone(actor.read_run(run_id="recorded", artifact=ARTIFACT)["next_offset"])
                receipt = profiling.handler(run_id="recorded", artifact=ARTIFACT)
                self.assertEqual(receipt["coverage"]["grouped_samples"], 302)
                self.assertEqual(receipt["groups"][0]["sum"], 2412)
                self.assertEqual(receipt["source"]["sha256"], digest)
                with self.assertRaisesRegex(ToolProblem, "outside"):
                    profiling.handler(ticket_id="another", run_id="recorded", artifact=ARTIFACT)
        self.assertEqual((self.root / "profile.csv").read_text(encoding="utf-8"), TABLE)


if __name__ == "__main__":
    unittest.main()
