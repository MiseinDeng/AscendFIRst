"""Verify optional operator capabilities against the default chat and work boundaries."""

import json
import sys
import threading
import unittest
from unittest.mock import patch

from ascendfirst import work as scheduler
from ascendfirst.eval import EvaluationBlocked
from ascendfirst.feedback import ToolProblem
from ascendfirst.store import new_id
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard

if __package__:
    from . import test_autonomous_work as work_cases
    from . import test_official_docs as docs
    from . import test_prefix_journeys as prefix
else:
    import test_autonomous_work as work_cases
    import test_official_docs as docs
    import test_prefix_journeys as prefix


def tool_names(payload):
    return {entry["function"]["name"] for entry in payload["tools"]}


def tool_results(payload, *identifiers):
    return {entry["tool_call_id"]: json.loads(entry["content"])
            for entry in payload["messages"]
            if entry["role"] == "tool" and (not identifiers or entry["tool_call_id"] in identifiers)}


class OperatorFreedomTests(prefix.HTTPPrefixCase):
    def setUp(self):
        with patch("ascendfirst.tickets.Tickets.start"):
            super().setUp()

    def test_operator_words_can_receive_a_direct_reply_without_side_effects(self):
        project = self.reduction_project()["id"]
        with patch.object(self.runtime.knowledge.official, "search",
                          side_effect=AssertionError("The user only asked for translation")) as search:
            trace = self.chat("只翻译标题：Ascend C 算子调优与 CANN 编译器。", project_id=project)
        search.assert_not_called()
        self.assertEqual(len(trace), 1)
        self.assertFalse(tool_results(trace[0]))
        self.assertEqual([call[0] for call in self.peer.calls], ["main_chat"])
        self.assertEqual(self.runtime.store.tickets(), [])
        self.assertEqual(self.runtime.actions.list(), [])

    def test_missing_optional_implementation_preserves_the_normal_file_path(self):
        project = self.reduction_project()["id"]
        with patch.dict(sys.modules, {"ascendfirst.profile_evidence": None, "ascendfirst.knowledge_mcp": None}):
            trace = self.chat("从现有工程读取 Ascend 算子分块参数。不运行命令。",
                              prefix.tool_reply("read_file", "read-plan", path="plan.json"), project_id=project)
        self.assertNotIn("analyze_profile", tool_names(trace[0]))
        self.assertTrue({"read_file", "skill_read", "run_command", "search_official_docs"} <= tool_names(trace[0]))
        self.assertEqual(json.loads(tool_results(trace[-1])["read-plan"]["content"]), {"block": 1})
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_foreground_review_can_read_frozen_methods_and_selected_original_offline(self):
        project = self.reduction_project()["id"]
        knowledge = self.runtime.knowledge
        method = next(skill for skill in knowledge.operator_skills() if skill["name"] == "ascendc-design")
        pages = docs.public_fixture()
        query = {"query": "TQue::AllocTensor", "cann_version": docs.TARGET["cann_version"]}
        other_root = self.root / "other"
        other_root.mkdir()
        other_project = self.runtime.register_project({"root": str(other_root)})["id"]
        other_ticket = self.runtime.store.create_ticket(other_project, "Other project", status="paused")["id"]
        with patch.object(knowledge.official, "fetch", side_effect=pages.__getitem__):
            original, = knowledge.search_official(**query)["results"]
            pages[docs.SOURCE] = pages[docs.SOURCE].replace("分配张量。".encode(), b"Different original text.")
            foreign, = knowledge.search_official(**query, ticket_id=other_ticket)["results"]
        self.assertNotEqual(original["reference"], foreign["reference"])
        self.runtime.actions.set_policy("confirm", expected_version=0)
        self.queue("main_chat", prefix.tool_reply("delegate", "formal", outcome="ongoing_research",
                                                 references=[original["reference"]]))
        response = self.runtime.route("持续研究该算子的 AllocTensor 使用边界。", project_id=project)
        self.assertEqual(response["status"], "approval_required", response)
        approval, = response["approvals"]
        action = self.runtime.actions.get(approval["id"])
        ticket = self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])["result"]["id"]
        self.assertEqual(knowledge.previous_official(ticket)["results"][0]["reference"], original["reference"])
        knowledge.toggle_skill(method["id"], False)
        readers = prefix.tool_group(
            ("skill_read", "method-original", {"path": method["virtual_path"], "end_line": 4}),
            ("list_official_docs", "sources", {}),
            ("read_official_doc", "original", {"reference": original["reference"]}),
            ("read_official_doc", "foreign-id", {"reference": foreign["reference"], "ticket_id": other_ticket}),
            ("read_official_doc", "foreign-reference", {"reference": foreign["reference"]}),
        )
        forbidden = prefix.tool_group(
            ("search_official_docs", "online", query),
            ("check_sdk_declaration", "sdk-check", {"symbol": "TQue::AllocTensor"}),
        )
        self.queue("ticket_planner", prefix.tool_reply("skill_read", "methods"))
        self.queue("ticket_planner", readers)
        self.queue("ticket_planner", forbidden)
        self.queue("ticket_planner", prefix.reply("Consultation finished."))
        with patch.object(knowledge.official, "fetch", side_effect=AssertionError("Unexpected live lookup")):
            self.chat("请独立复核工单的原文和方法。",
                      prefix.tool_reply("workspace", "consult", operation="consult",
                                        params={"ticket_id": ticket, "question": "核对 AllocTensor 的出处。"}),
                      project_id=project)
        first, second, third, fourth = self.peer.captures["ticket_planner"]
        self.assertFalse({"run_command", "run_eval", "write_file", "search_official_docs",
                          "check_sdk_declaration"} & tool_names(first))
        self.assertTrue({"skill_read", "read_official_doc", "list_official_docs"} <= tool_names(first), tool_names(first))
        methods = tool_results(second, "methods")["methods"]["operator_skills"]
        self.assertIn(method["virtual_path"], {item["virtual_path"] for item in methods})
        results = tool_results(third, "method-original", "sources", "original", "foreign-id", "foreign-reference")
        self.assertEqual(results["method-original"]["digest"], method["digest"])
        self.assertEqual([row["reference"] for row in results["sources"]["results"]], [original["reference"]])
        self.assertEqual(results["original"]["reference"], original["reference"])
        self.assertIn("分配张量。", results["original"]["content"])
        for denied in ("foreign-id", "foreign-reference"):
            self.assertIn("error", results[denied], results[denied])
            self.assertNotIn("Different original text.", json.dumps(results[denied]))
        for denied in ("online", "sdk-check"):
            self.assertEqual(tool_results(fourth, denied)[denied]["execution_state"], "not_run")

    def test_read_only_assignment_cannot_start_remote_sdk_work(self):
        project = self.reduction_project()["id"]
        ticket = self.runtime.create_ticket(project, "Investigate the operator")
        claimed, cut = self.runtime.tickets_service._claim(ticket["id"])
        board = WorkBoard(self.runtime.tickets_service, claimed, cut, threading.Event(), self.project_dir)
        board.dispatch("planner", "Review the original source", read_only=True)
        actor = WorkAgent(board, board.claim())
        schemas = actor.schemas()
        entries = {entry.schema["name"]: entry.handler for entry in schemas}
        self.assertFalse({"run_eval", "run_probe", "run_command", "write_file", "delete_file", "move_file"} & entries.keys())
        self.assertTrue({"skill_read", "read_file", "read_official_doc"} <= entries.keys())
        probe, = [entry for entry in schemas if entry.schema["name"] == "probe_environment"]
        self.assertEqual(probe.schema["parameters"], {"type": "object", "additionalProperties": False})
        with (patch("ascendfirst.environments._inspection", side_effect=AssertionError("Host inspected")),
              patch("ascendfirst.environments.ssh_route", side_effect=AssertionError("Route resolved"))):
            result = probe.handler()
            self.assertEqual(result["targets"], [{"id": "local", "type": "local"}])
            self.assertEqual(result["scope"], "this_ticket")
            self.assertFalse(result["discovery"]["remote_contacted"])
            with self.assertRaises(PermissionError):
                probe.handler(target_id="local")
        with self.assertRaisesRegex(ToolProblem, "cannot grant write access"):
            actor.assign_work("coder", "Implement changes", read_only=False)
        knowledge = self.runtime.knowledge
        # Exercise the dispatch with a verified route substituted. No network or host is used.
        with (patch.object(knowledge, "_documentation_target", return_value={"type": "ssh"}),
              patch("ascendfirst.knowledge._verified_ssh_target", return_value={"type": "ssh"}),
              patch.object(knowledge, "_check_remote_sdk", return_value={"status": "mocked_remote_dispatch"}) as remote):
            result = entries["check_sdk_declaration"]("TQue::AllocTensor")
            remote.assert_not_called()
            self.assertEqual(result["status"], "remote_sdk_not_authorized")
            self.assertFalse(result["matches"])
            board.dispatch("coder", "Implement changes", read_only=False)
            writable = WorkAgent(board, board.claim())
            self.assertEqual(writable.check_sdk_declaration("TQue::AllocTensor")["status"], "mocked_remote_dispatch")
            remote.assert_called_once()
        with (patch("ascendfirst.knowledge._sdk_locations", return_value=self.root / "fixture-sdk"),
              patch("ascendfirst.knowledge.sdk_headers.metadata", return_value={"version": "9.2.2"}),
              patch("ascendfirst.knowledge.sdk_headers.search", return_value=([{"text": "AllocTensor"}], 1))):
            result = entries["check_sdk_declaration"]("TQue::AllocTensor")
        self.assertEqual(result["status"], "local_header_matches")
        self.assertEqual(result["matches"][0]["text"], "AllocTensor")


class HandoffSliceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = work_cases.AutonomousWork()
        self.addCleanup(self.fixture.doCleanups)
        with patch("ascendfirst.tickets.Tickets.start"):
            self.fixture.setUp()
        self.service = self.fixture.app.tickets_service

    def claim_slice(self):
        ticket, cut = self.service._claim(self.fixture.ticket)
        draft = self.fixture.app.evaluator.prepare(ticket["id"])
        board = WorkBoard(self.service, ticket, cut, threading.Event(), draft)
        board.recover()
        return board

    def continue_slice(self, board):
        detail = self.service.detail(board.ticket_id)
        outcome = scheduler._next_slice(board, detail, "Continue funded work")
        self.service._finish(board.ticket, board.cut, board.cancel, *outcome)

    def test_unfinished_work_has_a_readable_brief_and_older_dependencies_can_be_read(self):
        self.fixture.submit(lambda *_: self.fail("No model call expected"))
        board = self.claim_slice()
        board.dispatch("planner", "Plan the work", kind="initial")
        actor = WorkAgent(board, board.claim())
        report = actor.read_work(actor.work_id)
        self.assertEqual((report["field"], report["content"]), ("brief", "Plan the work"))
        self.assertFalse(report["returned"])
        empty = actor.read_work(actor.work_id, field="summary")
        self.assertFalse(empty["summary_available"])
        self.assertEqual(empty["available_fields"], ["brief"])
        for i in range(15):
            actor.report_dependency(f"Which input {i}?", f"missing {i}")
        recent = actor.read_dependencies()
        older = actor.read_dependencies(offset=recent["next_offset"])
        self.assertEqual(len(recent["dependencies"]), 12)
        self.assertEqual([d["missing"] for d in older["dependencies"]], [f"missing {i}" for i in range(3)])
        self.assertIsNone(older["next_offset"])

    def test_accepted_handoff_reports_why_it_is_suspended_and_where_it_will_return(self):
        self.fixture.submit(lambda *_: self.fail("The current slice has no remaining model call"),
                            max_model_calls_per_cycle=1)
        board = self.claim_slice()
        parent = board.dispatch("planner", "Plan the work", kind="initial")
        actor = WorkAgent(board, board.claim())
        assigned = actor.assign_work("coder", "Implement the change", reply_to="issuer")
        child = board.claim()
        reused = actor.assign_work("coder", "Implement the change", reply_to="issuer")
        for field in ("accepted", "work_id", "event_id", "draft_hash", "reply_to"):
            self.assertEqual(assigned[field], reused[field])
        self.assertTrue(assigned["accepted"])
        self.assertTrue(reused["reused"])
        self.assertEqual(assigned["reply_to"], parent["work_id"])
        self.service._reserve(board.ticket_id, board.attempt_no, board.cut, board.cancel,
                              "model_calls", "max_model_calls_per_cycle")
        scheduler._run_one(board, child)
        status = actor.read_work(assigned["work_id"], field="summary")
        self.assertEqual((status["status"], status["interruption"], status["resumption"], status["reply_to"]),
                         ("suspended", "model_call_limit", "next_funded_slice", parent["work_id"]))
        with self.assertRaises(ToolProblem) as blocked:
            actor.finish("Attempt to close", close_ticket=True)
        self.assertEqual(blocked.exception.code, "unfinished_work")
        self.assertIn("finish(close_ticket=false)", blocked.exception.next_step)
        self.assertFalse(actor.finish("Return my own findings")["terminal"]["close_ticket"])

    def test_return_received_at_claim_is_visible_before_resuming_old_work(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return work_cases.tools(work_cases.write(17), ("run_eval", {}),
                                        work_cases.finish("Implementation returned"))
            if len(self.fixture.calls) == 1:
                return work_cases.tools(work_cases.delegate("Implement the change", reply_to="issuer"))
            self.assertEqual(facts.get("returned_work"), [{"work_id": child["id"], "status": "finished"}])
            if len(self.fixture.calls) == 3:
                return work_cases.tools(("read_run", {"run_id": measured_run}))
            evidence = json.loads(messages[-1]["content"])["evidence"]
            self.assertTrue(evidence["verified"])
            self.assertEqual(evidence["metrics"]["cost"], 17)
            return work_cases.tools(work_cases.finish("Reviewed the return", close_ticket=True))

        self.fixture.submit(respond, max_model_calls_per_cycle=1)
        first = self.claim_slice()
        planner = first.dispatch("planner", "Plan and check the change", kind="initial")
        scheduler._run_one(first, first.claim())
        self.continue_slice(first)

        second = self.claim_slice()
        child = second.claim()
        self.assertEqual(child["role"], "coder")
        scheduler._run_one(second, child)
        measured_run, = second.get(child["id"])["result"]["runs"]
        self.continue_slice(second)

        third = self.claim_slice()
        owner = third.claim()
        self.assertEqual(owner["id"], planner["work_id"])
        scheduler._run_one(third, owner)
        self.continue_slice(third)

        fourth = self.claim_slice()
        scheduler._run_one(fourth, fourth.claim())
        self.assertEqual(fourth.get(owner["id"])["result"]["summary"], "Reviewed the return")
        self.assertEqual(self.service.detail(fourth.ticket_id)["consumed"]["evals"], 2)

    def test_diagnostic_runs_without_a_baseline_and_preserves_delivery_requirements(self):
        ticket_id = self.fixture.submit(lambda *_: self.fail("Probe uses the existing runner directly"))
        ticket, cut = self.service._claim(ticket_id)
        draft = self.fixture.app.evaluator.inspect_baseline(ticket)
        board = WorkBoard(self.service, ticket, cut, threading.Event(), draft)
        board.dispatch("planner", "Diagnose a possible baseline obstacle", kind="initial")
        actor = WorkAgent(board, board.claim())
        with self.assertRaises(EvaluationBlocked) as failure:
            actor.run_eval()
        self.assertEqual(failure.exception.tool_problem.code, "baseline_required")
        self.assertEqual(self.service.detail(ticket_id)["consumed"]["evals"], 0)

        probe = actor.run_probe(through_stage="test", files={"variant": "17"})
        self.assertEqual(probe["status"], "stages_passed")
        self.assertFalse(probe["evidence"]["verified"])
        self.assertEqual(probe["evidence"]["metrics"]["cost"], 17)
        self.assertEqual((actor.root / "variant").read_text(), "100")
        detail = self.service.detail(ticket_id)
        self.assertEqual(detail["consumed"]["evals"], 1)
        self.assertIsNone(detail["champion_run_id"])
        self.assertIsNone(detail["baseline_run_id"])

    def test_move_and_delete_use_the_granted_persistent_draft_only(self):
        root = self.fixture.root
        inputs = root / "trial"
        inputs.mkdir()
        for name in ("original.txt", "unused.txt", "occupied.txt"):
            (inputs / name).write_text(name, encoding="utf-8")
        contract = json.loads((root / "ascendfirst.json").read_text(encoding="utf-8"))
        contract["writable"].append("trial/**")
        self.fixture.app.save_contract(root, contract)
        self.fixture.submit(lambda *_: self.fail("Observe the normal tool results directly"))
        board = self.claim_slice()
        board.dispatch("coder", "Reorganize the granted draft files", kind="initial")
        actor = WorkAgent(board, board.claim())
        handlers = {tool.schema["name"]: tool.handler for tool in actor.schemas()}

        with self.assertRaises(ToolProblem) as occupied:
            handlers["move_file"]("trial/original.txt", "trial/occupied.txt")
        self.assertEqual(occupied.exception.code, "draft_destination_exists")
        with self.assertRaises(ToolProblem) as protected:
            handlers["delete_file"]("verify.py")
        self.assertEqual(protected.exception.code, "protected_file")
        with self.assertRaisesRegex(ValueError, "relative draft path"):
            handlers["move_file"]("trial/original.txt", "../outside.txt")
        self.assertTrue(handlers["move_file"]("trial/original.txt", "trial/renamed.txt")["changed"])
        self.assertTrue(handlers["delete_file"]("trial/unused.txt")["changed"])
        self.assertFalse(handlers["delete_file"]("trial/unused.txt")["changed"])
        probe = actor.run_probe(through_stage="test")
        self.assertIn("1/test/files/result.json", probe["artifact_index"]["keys"])
        self.assertGreaterEqual(probe["artifact_index"]["total"], len(probe["artifact_index"]["keys"]))
        self.assertEqual(actor.read_run(run_id=probe["id"], artifact="result.json")["artifact"],
                         "1/test/files/result.json")
        snapshot = self.fixture.app.store.run(probe["id"])["manifest"]["source"]
        self.assertIn("trial/renamed.txt", snapshot)
        self.assertNotIn("trial/original.txt", snapshot)
        self.assertNotIn("trial/unused.txt", snapshot)
        self.assertEqual(sorted(path.name for path in inputs.iterdir()), ["occupied.txt", "original.txt", "unused.txt"])

    def test_paired_run_receipt_disambiguates_files_for_coder_and_read_only_planner(self):
        root = self.fixture.root
        runner = root / "verify.py"
        append_report = "Path(sys.argv[1]).with_name('cases.json').write_text(json.dumps({'cost': x}))\n"
        runner.write_text(runner.read_text(encoding="utf-8") + append_report, encoding="utf-8")
        contract = json.loads((root / "ascendfirst.json").read_text(encoding="utf-8"))
        contract["stages"]["test"]["artifacts"] = ["cases.json"]
        self.fixture.app.save_contract(root, contract)
        self.fixture.submit(lambda *_: self.fail("Observe the tools directly"))
        board = self.claim_slice()
        board.dispatch("coder", "Measure the candidate", kind="initial")
        coder = WorkAgent(board, board.claim())
        coder.write_file("variant", "17")
        receipt = coder.run_eval(paired_with="baseline")
        expected = ["1/test/files/cases.json", "2/test/files/cases.json"]
        self.assertTrue(set(expected) <= set(receipt["artifact_index"]["keys"]))

        board.dispatch("planner", "Review the pair", read_only=True)
        planner = WorkAgent(board, board.claim())
        for actor in (coder, planner):
            read = next(tool.handler for tool in actor.schemas() if tool.schema["name"] == "read_run")
            for scope in ("author", "knowledge"):
                with self.assertRaises(ToolProblem) as error:
                    actor.read_file(expected[1], scope=scope)
                self.assertEqual(error.exception.details["execution_state"], "not_run")
                self.assertIn("read_run", error.exception.next_step)
            self.assertEqual(read(run_id=receipt["id"])["reader"], receipt["artifact_index"]["reader"])
            response = read(run_id=receipt["id"], artifact="cases.json")
            self.assertEqual(response["code"], "artifact_ambiguous")
            self.assertEqual([entry["key"] for entry in response["candidates"]], expected)
            self.assertEqual([entry["side"] for entry in response["candidates"]], ["reference", "candidate"])
            self.assertEqual(json.loads(read(run_id=receipt["id"], artifact=expected[1])["content"]), {"cost": 17})

    def test_waiting_ticket_reopens_on_changed_measurement_of_the_same_source(self):
        ticket_id = self.fixture.submit(lambda *_: self.fail("The check only claims the next slice"))
        board = self.claim_slice()
        detail = self.service.detail(ticket_id)
        baseline = detail["baseline_run_id"]
        wait = self.service._wait_for_evidence(detail, "Check when there is new measurement evidence")

        def measured_again(value, nonce):
            # Vary only the report values and receipt identity of a completed, matching measurement.
            self.fixture.app.store.write("""INSERT INTO runs(id,ticket_id,attempt_no,parent_run_id,ref_run_id,
                source_hash,eval_key,status,units,manifest,result,created_at)
                SELECT ?,ticket_id,attempt_no,parent_run_id,ref_run_id,source_hash,?,status,units,manifest,
                       json_set(result,'$.metrics.cost',?),created_at FROM runs WHERE id=?""",
                (new_id(), nonce * 64, value, baseline))

        measured_again(100.0, "d")
        self.service._finish(board.ticket, board.cut, board.cancel, *wait)
        self.assertEqual(self.service._queue_head()["wake"], 0)
        deferred, cut = self.service._claim(ticket_id)
        self.assertEqual(deferred["status"], "queued")
        self.assertIsNone(cut)
        self.assertGreater(self.service._queue_head()["wake"], 0)

        measured_again(97, "e")
        self.assertEqual(self.service._queue_head()["wake"], 0)
        resumed, cut = self.service._claim(ticket_id)
        self.assertEqual(resumed["status"], "running")
        self.assertEqual(cut, board.cut)
