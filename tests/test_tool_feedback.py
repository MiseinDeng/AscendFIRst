import json
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from ascendfirst.agent import AgentLoop, tool
from ascendfirst.eval import BaselineUnavailable, EvaluationBlocked, Evaluator
from ascendfirst.feedback import ToolProblem, tool_failure
from ascendfirst.history import transcript
from ascendfirst.providers import RejectedToolGroup, tool_call_problems
from ascendfirst.session_compact import work_dialogue
from ascendfirst.store import Store


def call(identifier, name, **arguments):
    return {"id": identifier, "name": name, "arguments": arguments}


def model_receipts(requests):
    return {row["tool_call_id"]: json.loads(row["content"]) for row in requests[-1][0] if row["role"] == "tool"}


class ToolFeedbackTests(unittest.TestCase):
    def run_calls(self, tools, groups, *, purpose="main_chat", resume_after=None):
        messages, requests = [{"role": "user", "content": "Do the work."}], []
        groups = iter(groups)

        def complete(history, **options):
            requests.append((tuple(history), options["tools"]))
            calls = next(groups, [])
            reply = {"role": "assistant", "content": "" if calls else "Done.", "tool_calls": calls}
            schemas = {entry["name"]: entry["parameters"] for entry in options["tools"]}
            if problems := tool_call_problems(calls, schemas):
                raise RejectedToolGroup(reply, problems)
            return reply

        def loop():
            return AgentLoop(SimpleNamespace(), "test", "Stable instructions.", tools,
                             messages=messages, add_history_tool=False, purpose=purpose)

        if resume_after is not None:
            paused = loop().run(complete=complete, max_turns=resume_after)
            self.assertEqual(paused["stop_reason"], "turn_limit")
        outcome = loop().run(complete=complete, max_turns=12)
        receipts = {row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"}
        return outcome, receipts, requests

    def test_invalid_batch_keeps_every_receipt_and_supports_corrected_arguments(self):
        effects = []

        def configure(limit, mode="safe"):
            effects.append((limit, mode))
            return {"configured": True}

        definition = tool(configure, "Configure a fixture.", required=("limit",),
                          limit={"type": "integer", "minimum": 1, "maximum": 5},
                          mode={"type": "string", "enum": ["safe", "strict"]})
        outcome, receipts, requests = self.run_calls([definition], [
            [call("sibling", "configure", limit=3), call("typo", "configure", limti=2)],
            [call("unknown", "configur", limit=2)],
            [call("type", "configure", limit="do-not-echo"), call("enum", "configure", limit=2, mode="raw-value"),
             call("range", "configure", limit=0), call("extra", "configure", limit=2, mdoe="strict")],
            [call("fixed", "configure", limit=2, mode="strict")],
        ])
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(effects, [(2, "strict")])
        self.assertEqual(receipts["sibling"]["execution_state"], "not_run")
        self.assertIn("other receipts", receipts["sibling"]["next_step"])
        self.assertNotIn("argument_issues", receipts["sibling"])
        self.assertEqual(receipts["fixed"], {"configured": True})
        self.assertEqual(receipts["typo"]["argument_issues"], [{
            "kind": "missing_field", "field": "arguments.limit", "required_fields": ["limit"],
            "key_position": 1, "suggestions": ["limit"],
        }])
        self.assertEqual(receipts["unknown"]["argument_issues"][0]["suggestions"], ["configure"])
        self.assertEqual(receipts["type"]["argument_issues"][0]["expected_types"], ["integer"])
        self.assertEqual(receipts["enum"]["argument_issues"][0]["allowed_values"], ["safe", "strict"])
        self.assertEqual(receipts["range"]["argument_issues"][0]["limits"], {"minimum": 1, "maximum": 5})
        self.assertEqual(receipts["extra"]["argument_issues"][0]["suggestions"], ["mode"])
        rendered = json.dumps(receipts)
        self.assertNotIn("do-not-echo", rendered)
        self.assertNotIn("raw-value", rendered)
        for history, schemas in requests:
            self.assertEqual(history[0], requests[0][0][0])
            self.assertEqual(schemas, requests[0][1])

    def test_tool_problem_keeps_known_repair_and_omits_private_details(self):
        def configure(mode):
            if mode != "safe":
                raise ToolProblem("unknown_mode", "Use a saved mode, not password='fixture-password'.",
                                  "Choose an exact mode from the list.", execution_state="not_run",
                                  argument_issues=[{"kind": "enum", "field": "arguments.mode", "allowed_values": ["safe"]}],
                                  api_key="fixture-api-key", diagnostic={"path": "C:/Private Folder/setup.log"})
            return {"configured": True}

        _, receipts, _ = self.run_calls([tool(configure, "", required=("mode",), mode="string")], [
            [call("bad", "configure", mode="invalid")], [call("good", "configure", mode="safe")],
        ])
        failure = receipts["bad"]
        self.assertEqual((failure["code"], failure["execution_state"]), ("unknown_mode", "not_run"))
        self.assertEqual(failure["argument_issues"][0]["allowed_values"], ["safe"])
        self.assertNotIn("retry", failure)
        for private in ("fixture-password", "fixture-api-key", "Private Folder"):
            self.assertNotIn(private, json.dumps(failure))

    def test_value_error_preserves_correction_and_uncertain_effect_is_not_replayed(self):
        effects = []
        payload = "fixture-secret-input-" * 100

        def configure(limit, options):
            effects.append(limit)
            if limit == 1:
                raise ValueError(f"limit must be at least 2. Data {options['data']}")
            return {"configured": True}

        def inspect():
            return {"limits": list(effects)}

        args = {"limit": 1, "options": {"data": payload}}
        tools = [tool(configure, "", limit="integer", options="object"), tool(inspect, "", cache=True)]
        outcome, receipts, _ = self.run_calls(tools, [
            [call("before", "inspect")], [call("failed", "configure", **args)],
            [call("repeat", "configure", **args)], [call("check", "inspect")],
            [call("fixed", "configure", limit=2, options={})],
        ])
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(effects, [1, 2])
        self.assertEqual(receipts["before"]["limits"], [])
        self.assertEqual(receipts["check"]["limits"], [1])
        self.assertIn("limit must be at least 2", receipts["failed"]["error"])
        self.assertEqual(receipts["failed"]["argument_issues"][0]["field"], "arguments.limit")
        self.assertNotIn("fixture-secret-input", json.dumps(receipts))
        self.assertEqual(receipts["failed"]["execution_state"], "unknown")
        self.assertEqual(receipts["repeat"]["execution_state"], "not_run")
        self.assertEqual(receipts["repeat"]["previous_execution_state"], "unknown")

    def test_repeated_invalid_request_keeps_the_argument_to_fix(self):
        def configure(limit):
            self.fail("An invalid request reached the handler")

        definition = tool(configure, "", required=("limit",), limit="integer")
        outcome, receipts, _ = self.run_calls([definition], [
            [call(str(index), "configure", limit="invalid")] for index in range(3)
        ], purpose="ticket_coder")
        self.assertEqual(outcome["status"], "completed")
        self.assertIn("repeat_notice", receipts["2"])
        self.assertEqual(receipts["2"]["execution_state"], "not_run")
        self.assertEqual(receipts["2"]["argument_issues"][0]["field"], "arguments.limit")

    def test_alternating_failures_add_one_private_model_notice_after_resume(self):
        private_path = "C:/Private Project/fixture-secret.txt"
        attempts = []

        def read_file(path):
            attempts.append("read")
            raise FileNotFoundError(path)

        def search_files(query):
            attempts.append("search")
            raise ToolProblem("search_unavailable", "The search could not run.", "Check the search root.",
                              execution_state="not_run")

        definitions = [tool(read_file, "", cache=True, path="string"), tool(search_files, "", cache=True, query="string")]
        groups = [[call(str(n), "read_file", path=private_path)] if n % 2 == 0
                  else [call(str(n), "search_files", query="fixture-secret-query")] for n in range(8)]
        for purpose in ("ticket_planner", "ticket_coder", "coder", "main_chat"):
            with self.subTest(purpose=purpose):
                attempts.clear()
                outcome, raw, requests = self.run_calls(definitions, groups, purpose=purpose, resume_after=2)
                self.assertEqual(outcome["status"], "completed")
                self.assertEqual(attempts, ["read", "search"] * 4)
                model = model_receipts(requests)
                notices = {key: row.pop("failure_repeat_notice") for key, row in model.items()
                           if "failure_repeat_notice" in row}
                self.assertEqual(list(notices), [] if purpose == "main_chat" else ["2"])
                self.assertEqual(model, raw)
                if notices:
                    self.assertIn("诊断", notices["2"])
                    self.assertNotIn("fixture-secret", notices["2"])
                for history, schemas in requests:
                    self.assertEqual(history[0], requests[0][0][0])
                    self.assertEqual(schemas, requests[0][1])

    def test_tool_notice_survives_worker_replay_without_changing_stored_receipt(self):
        def read_file(path):
            raise FileNotFoundError(path)

        root = self.enterContext(TemporaryDirectory())
        store = Store(root)
        self.addCleanup(store.close)
        scope = "research:test"
        opening = store.add_message(scope, "user", "Read the source.")
        tools = [tool(read_file, "", cache=True, path="string")]
        groups = iter([[call(str(n), "read_file", path=path)] for n, path in enumerate(("a", "b", "a", "b", "a"))])
        requests = []

        def complete(history, **options):
            requests.append((tuple(history), options["tools"]))
            return {"content": "", "tool_calls": next(groups, [])}

        def run_slice(limit=None):
            rows = work_dialogue(store, scope)
            loop = AgentLoop(SimpleNamespace(store=store), scope, "Check the project.", tools, purpose="ticket_coder",
                             messages=transcript(rows), turn_id=opening["turn_id"])
            loop.group_no = rows[-1]["group_no"]
            return loop.run(complete=complete, max_turns=limit)

        self.assertEqual(run_slice(3)["status"], "paused")
        self.assertEqual(run_slice()["status"], "completed")
        projected = model_receipts(requests)
        self.assertEqual([key for key, receipt in projected.items() if "failure_repeat_notice" in receipt], ["2"])
        stored = {row["tool_call_id"]: json.loads(row["content"]) for row in transcript(work_dialogue(store, scope))
                  if row["role"] == "tool"}
        projected["2"].pop("failure_repeat_notice")
        self.assertEqual(projected, stored)

    def test_alternating_search_with_new_paths_or_changed_errors_keeps_running(self):
        def missing(path):
            raise FileNotFoundError(path)

        def recheck():
            raise ToolProblem("missing", next(errors), "Check the current location.", execution_state="not_run")

        tools = [tool(missing, "", cache=True, path="string"), tool(recheck, "")]
        errors = iter(("Location A missing", "Location B missing", "Location C missing", "Location D missing"))
        groups = []
        for n in range(4):
            groups.extend(([call(f"path-{n}", "missing", path=f"source-{n}.txt")], [call(f"other-{n}", "recheck")]))
        outcome, _, requests = self.run_calls(tools, groups, purpose="ticket_coder")
        self.assertEqual(outcome["status"], "completed")
        receipts = model_receipts(requests)
        self.assertEqual(len(receipts), 8)
        self.assertEqual(len({receipts[f"path-{n}"]["error"] for n in range(4)}), 1)
        self.assertFalse(any("failure_repeat_notice" in receipt for receipt in receipts.values()))

    def test_non_failures_and_unsettled_results_break_the_failure_sequence(self):
        def missing():
            raise FileNotFoundError()

        def observe(kind):
            if kind == "approval":
                return {"approval": {"id": "decision", "status": "rejected"}, "error": "Permission was rejected."}
            if kind == "requestable":
                raise ToolProblem("outside_grant", "The action requires further authorization.", "Seek an approval.")
            if kind == "unknown":
                raise RuntimeError("The change may have occurred.")
            if kind == "wait":
                return {"status": "waiting", "error": "Read the outcome when the job is finished.", "execution_state": "not_run"}
            return {"found": True}

        tools = [tool(missing, "", cache=True), tool(observe, "", kind="string")]
        for kind in ("approval", "requestable", "unknown", "wait", "success", "skipped"):
            with self.subTest(kind=kind):
                middle = [call("middle", "observe", kind=kind)]
                if kind == "skipped":
                    middle.insert(0, call("invalid-sibling", "observe", kind=False))
                outcome, _, requests = self.run_calls(tools, [[call("first", "missing")], middle,
                                                              [call("last", "missing")]], purpose="ticket_coder")
                self.assertEqual(outcome["status"], "completed")
                self.assertFalse(any("failure_repeat_notice" in receipt for receipt in model_receipts(requests).values()))

    def test_live_work_receipts_refresh_within_one_loop(self):
        versions = iter(("running", "completed"))

        def read_work():
            return {"status": next(versions)}

        _, receipts, _ = self.run_calls([tool(read_work, "", cache=True)], [
            [call("first", "read_work")], [call("second", "read_work")],
        ])
        self.assertEqual(receipts, {"first": {"status": "running"}, "second": {"status": "completed"}})

    def test_evaluation_without_baseline_preserves_exception_and_retry_instructions(self):
        evaluator = Evaluator.__new__(Evaluator)
        evaluator._ticket = Mock(return_value={"baseline_run_id": None})
        evaluator._work_source = Mock(return_value=(None, None))
        evaluator._grant = Mock(side_effect=AssertionError("Evaluation reached execution preparation"))
        with self.assertRaises(EvaluationBlocked) as failure:
            evaluator.evaluate("ticket", work_claim=("work", 1))
        receipt = tool_failure(failure.exception, check_effect=True)
        self.assertEqual((receipt["code"], receipt["execution_state"]), ("baseline_required", "not_run"))
        self.assertIn("read_run", receipt["next_step"])
        self.assertIn("remeasure_baseline", receipt["next_step"])
        self.assertNotIn("retry", receipt)

        recorded = BaselineUnavailable({"id": "failed-baseline", "status": "environment_unavailable", "evidence": {}})
        receipt = tool_failure(recorded, check_effect=True)
        self.assertEqual((receipt["run_id"], receipt["execution_state"]), ("failed-baseline", "unknown"))
        self.assertIn("read_run", receipt["next_step"])

    def test_evaluation_argument_errors_do_not_start_a_run_or_echo_values(self):
        evaluator = Evaluator.__new__(Evaluator)
        evaluator.prepare = Mock(side_effect=AssertionError("Invalid arguments reached execution preparation"))
        with self.assertRaises(ValueError) as failure:
            evaluator.evaluate("ticket", paired_with=["private fixture"])
        receipt = tool_failure(failure.exception, check_effect=True)
        self.assertEqual(receipt["execution_state"], "not_run")
        self.assertEqual(receipt["argument_issues"][0]["allowed_values"], ["baseline", "champion"])
        self.assertNotIn("private fixture", json.dumps(receipt))
        evaluator.prepare.assert_not_called()

        unstructured = tool_failure(RuntimeError("internal fixture details"), check_effect=True)
        self.assertEqual(unstructured["execution_state"], "unknown")
        self.assertNotIn("internal fixture details", json.dumps(unstructured))
