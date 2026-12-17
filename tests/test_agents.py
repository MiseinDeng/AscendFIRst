import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ascendfirst.agent import _transcript, ticket_scope
from ascendfirst.eval import ProjectContract
from ascendfirst.feedback import ToolProblem
from ascendfirst.providers import ProviderError
from ascendfirst.runtime import Runtime
from ascendfirst.store import Store


def answer(content="", *calls):
    return {"role": "assistant", "content": content, "tool_calls": [
        {"id": call_id, "name": name, "arguments": arguments} for call_id, name, arguments in calls]}


class AgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "project"
        self.root.mkdir()
        self.state = Path(directory.name) / "state"
        self.runtime = Runtime(self.state)
        self.addCleanup(self.runtime.close)
        (self.root / "source.txt").write_bytes(b"3\r\n")
        (self.root / "verify.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "elapsed = float(Path('source.txt').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps(dict(verified=True, metrics=dict(elapsed=elapsed))))\n",
            encoding="utf-8",
        )
        self.contract = {"writable": ["source.txt"], "stages": {
            "verify": [sys.executable, "verify.py", "{result_path}"]},
            "metrics": [{"name": "elapsed", "direction": "min"}],
            "acceptance": {"require_verify": True}}

    def _script(self, *responses):
        self.requests = []
        self.purposes = []
        scripted = iter(responses)

        def complete(messages, tools=(), model_id=None, **options):
            if options.get("purpose") == "ticket_planner":
                self.assertLessEqual({item["name"] for item in tools}, {
                    "list_files", "read_file", "search_files", "read_run", "history_read", "read_ticket_input",
                    "read_memory", "analyze_profile", "compare_outputs", "read_official_doc", "list_official_docs",
                    "skill_read"})
                return answer('{"approach":"Use the explicitly authorized evaluation contract."}')
            self.requests.append(messages)
            self.purposes.append(options.get("purpose"))
            reply = next(scripted)
            return reply(messages) if callable(reply) else reply

        self.runtime.providers.complete = complete

    def _wait(self, ticket_id, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            ticket = self.runtime.ticket(ticket_id)
            if ticket["status"] in {status, "failed"}:
                break
            time.sleep(0.025)
        self.assertEqual(ticket["status"], status, ticket)
        return ticket

    def test_active_project_can_handoff_an_experiment_and_deliver_without_stopping(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "local"})
        goal = "程序应该输出 2，帮我修好交付，原目录留着。"
        check = ("def check(source_dir, work_dir):\n"
                 "    from pathlib import Path\n"
                 "    return (Path(source_dir) / 'source.txt').read_bytes() == b'2'\n")
        contract = {"writable": ["source.txt"], "python_check": {"from_copy": "judge.py"}}
        executable = subprocess.list2cmdline([sys.executable]) if os.name == "nt" else shlex.quote(sys.executable)
        generator = ("from pathlib import Path\n"
                     "Path('source.txt').write_bytes(b'2')\n"
                     "Path('verify.py').write_bytes(b'discard this instrumentation')\n"
                     f"Path('judge.py').write_bytes({check.encode()!r})\n")
        replies = iter([
            answer("", ("experiment", "run_command", {"command": executable + " -B generate.py",
                                                       "runner_path": "generate.py", "runner_content": generator})),
            answer("", ("handoff", "create_ticket", {"contract": contract, "draft_from_copy": ["source.txt"],
                          "options": {"criteria": {"result": {"op": "verified"}}}})),
            answer("已接手。")])
        seen = []

        def complete(messages, *, purpose, **kwargs):
            if purpose == "main_chat":
                return answer("", ("delegate", "delegate", {"outcome": "verified_delivery"}))
            if purpose == "project_intake":
                return next(replies)
            if purpose == "ticket_planner":
                return answer('{"steps":["Compare to the initial project."]}')
            self.assertEqual(purpose, "ticket_coder")
            seen.append(messages)
            return answer("", ("measure", "run_eval", {}))

        self.runtime.providers.complete = complete
        result = self.runtime.route(goal, project_id=project["id"], model_id="selected")
        self.assertEqual(result["status"], "completed")
        self.assertFalse(self.runtime.actions.list("pending"))
        created, = self.runtime.store.tickets()
        self._wait(created["id"], "delivered")
        detail = self.runtime.tickets_service.detail(created["id"])
        self.assertEqual(detail["goal"], goal)
        self.assertEqual([r["verified"] for r in detail["runs"]], [False, True])
        self.assertEqual(len(seen), 1)
        self.assertIn("unverified_draft_files", str(seen[0]))
        self.assertEqual(detail["spec"]["initial_draft"], {"source.txt": "2"})
        self.assertEqual(detail["spec"]["contract"]["stages"]["python_check"]["script"], check)
        self.assertEqual(detail["spec"]["model_id"], "selected")
        ticket_id = created["id"]
        run_id = detail["champion_run_id"]
        with patch.object(self.runtime.store, "read_object", side_effect=AssertionError("Index read a raw object")):
            page = self.runtime.router.read_ticket(ticket_id, run_index={})
            self.assertEqual([r["run_id"] for r in page["runs"]], [run_id, detail["runs"][0]["id"]])
            self.assertEqual(self.runtime.router.read_ticket(ticket_id, run_index={"status": "failed"})["runs"],
                             [page["runs"][-1]])
        with self.assertRaises(PermissionError):
            self.runtime.router.read_ticket("some-other-ticket", run_index={})
        initial = self.runtime.router.read_ticket(ticket_id, page["runs"][-1]["run_id"])
        self.assertIn("read_ticket", initial["diagnostic"]["next_step"])
        self.assertNotIn("read_run", initial["diagnostic"]["next_step"])
        index = self.runtime.router.read_ticket(ticket_id, run_id)
        self.assertTrue(index["evidence"]["verified"])
        self.assertEqual(index["reader"]["tool"], "read_ticket")
        self.assertEqual(index["source_files"], ["source/source.txt"])
        self.assertIn("1/python_check/files/result.json", index["artifacts"])
        delivered = self.runtime.router.read_ticket(ticket_id)["deliveries"][0]
        self.assertEqual(delivered["evidence"], index)
        self.assertEqual(delivered["digest"], detail["last_delivery"]["digest"])
        filtered = self.runtime.router.read_ticket(ticket_id, run_id, query="result.json")
        self.assertEqual(filtered["artifacts"], ["1/python_check/files/result.json"])
        self.assertEqual(filtered["source_files"], [])
        report = self.runtime.router.read_ticket(ticket_id, run_id, "1/python_check/files/result.json")
        self.assertTrue(json.loads(report["content"])["verified"])
        self.assertEqual(self.runtime.router.read_ticket(ticket_id, run_id, "source/source.txt")["content"], "2")
        with self.assertRaisesRegex(ValueError, "unavailable") as failure:
            self.runtime.router.read_ticket(ticket_id, run_id, "source/verify.py")
        self.assertEqual(failure.exception.details["source_files"], ["source/source.txt"])
        with self.assertRaises(PermissionError):
            self.runtime.router.read_ticket("some-other-ticket", run_id)
        self.assertFalse((self.root / "judge.py").exists())
        self.assertEqual((self.root / "source.txt").read_bytes(), b"3\r\n")
        self.assertFalse((self.root / "ascendfirst.json").exists())
        self.assertEqual(len(self.runtime.store.handoff_messages(project["id"])), 1)

    def test_main_chat_runs_a_local_program_and_delivers_without_a_ticket(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        join = subprocess.list2cmdline if os.name == "nt" else shlex.join
        program = ("from pathlib import Path\n"
                   "text = Path('source.txt').read_text().strip()\n"
                   "Path('report.txt').write_text(text * 2)\n"
                   "print('generated')\n")
        self._script(answer("", ("run", "run_command", {"command": join([sys.executable, "-B", "generate.py"]),
                                                       "runner_path": "generate.py", "runner_content": program})),
                     answer("", ("publish", "save_file", {"path": "report.txt", "from_copy": "report.txt"})),
                     answer("Ready."))
        result = self.runtime.route("Create a report.", project_id=project["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.purposes, ["main_chat"] * 3)
        receipt = json.loads(self.requests[1][-1]["content"])
        self.assertEqual(receipt["result"]["stdout"]["text"].strip(), "generated")
        self.assertEqual((self.root / "report.txt").read_text(), "33")
        self.assertFalse((self.root / "generate.py").exists())
        self.assertFalse(self.runtime.store.tickets())

    def test_delegation_and_chat_share_the_experiment_but_evaluate_the_real_baseline(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        executable = subprocess.list2cmdline([sys.executable]) if os.name == "nt" else shlex.quote(sys.executable)
        cmd = executable + ' -B -c "print(open(\'source.txt\').read())"'
        seen = []

        def see_delegate(messages):
            view = json.loads(messages[-1]["content"])
            self.assertEqual(view["workspace"], "copy")
            self.assertEqual((self.root / "source.txt").read_bytes(), b"3\r\n")
            return answer("", ("view", "read_file", {"workspace": "copy", "path": "source.txt"}))

        def handoff(messages):
            self.assertIn("2", messages[-1]["content"])
            return answer("", ("handoff", "delegate", {"outcome": "verified_delivery", "draft_from_copy": ["source.txt"],
                          "options": {"criteria": {"time": {"metric": "elapsed", "op": "at_most", "value": 2,
                                                           "quote": "elapsed 不超过 2"}}}}))

        replies = {
            "main_chat": iter([answer("", ("delegate", "delegate", {"outcome": "temporary_reply", "brief": "准备修复"})),
                               see_delegate, handoff, answer("交给后台了。")]),
            "coder": iter([answer("", ("base", "read_file", {"path": "source.txt"})),
                           answer("", ("bad", "write_file", {"path": "../sibling", "content": "x"})),
                           answer("", ("edit", "edit_file", {"path": "source.txt", "anchor": "3", "replacement": "1"})),
                           answer("", ("write", "write_file", {"path": "source.txt", "content": "2"})),
                           answer("", ("check", "run_command", {"command": cmd})), answer("副本完成。")]),
            "ticket_planner": iter([answer('{"steps":["Run the test."]}')]),
            "ticket_coder": iter([answer("", ("measure", "run_eval", {}))])}

        def complete(messages, *, purpose, **kwargs):
            if purpose == "coder":
                seen.append(messages)
            item = next(replies[purpose])
            return item(messages) if callable(item) else item

        self.runtime.providers.complete = complete
        result = self.runtime.route("请助手先试一下，再按原工程的指标验收，elapsed 不超过 2。", project_id=project["id"])
        self.assertEqual(result["status"], "completed")
        ticket, = self.runtime.store.tickets()
        self._wait(ticket["id"], "delivered")
        evaluated = self.runtime.tickets_service.detail(ticket["id"])["runs"]
        self.assertEqual([r["metrics"]["elapsed"] for r in evaluated], [3, 2])
        self.assertEqual((self.root / "source.txt").read_bytes(), b"3\r\n")
        self.assertFalse(self.runtime.actions.list("pending"))
        self.assertFalse(self.runtime._copies)
        views = {msg["tool_call_id"]: json.loads(msg["content"]) for messages in seen
                 for msg in messages if msg.get("role") == "tool"}
        self.assertIn("error", views["bad"])
        self.assertTrue(views["edit"]["changed"])
        self.assertEqual(views["write"]["path"], "source.txt")
        self.assertTrue(views["check"]["result"]["reused_copy"])
        self.assertNotIn(str(self.state), str(views))

    def test_intake_returns_contract_field_errors_together_before_creating_any_work(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "sample"})
        goal = "Confirm the value and measure the operator."
        check = ("def check(source_dir, work_dir):\n"
                 "    return {'verified': (source_dir/'source.txt').read_text().strip() == '3', "
                 "'metrics': {'elapsed': 42}}")
        contract = {"writable": ["source.txt"], "python_check": check,
                    "metrics": [{"name": "elapsed", "direction": "min", "unit": "us"}]}
        wrong = {**contract, "acceptance": "Compare against the reference.",
                 "requirements": "Keep the result", "environment_notes": "No external dependencies"}

        def retry(messages):
            error = json.loads(messages[-1]["content"])
            self.assertEqual(error["execution_state"], "not_run")
            fields = {item["field"] for item in error["argument_issues"]}
            self.assertEqual(fields, {"arguments.contract.acceptance", "arguments.contract.requirements",
                                      "arguments.contract.environment_notes"})
            self.assertIn("primary_metric", error["acceptance_fields"])
            self.assertNotIn("dictionary update", str(error))
            self.assertFalse(self.runtime.actions.list("pending"))
            self.assertFalse(self.runtime.store.tickets())
            return answer("", ("v2", "create_ticket", {
                "contract": {**contract, "acceptance": {"primary_metric": "elapsed"}},
                "options": {"criteria": {"checked": {"op": "verified"}}}}))

        self._script(answer("", ("handoff", "delegate", {"outcome": "verified_delivery"})),
                     answer("", ("v1", "create_ticket", {"contract": wrong})), retry, answer("已接手。"))
        result = self.runtime.route(goal, project_id=project["id"])
        self.assertEqual(result["status"], "completed")
        created, = self.runtime.store.tickets()
        self._wait(created["id"], "delivered")
        self.assertEqual(len(self.runtime.store.runs(created["id"])), 1)

    def test_an_invalid_reporting_contract_can_be_repaired_before_any_evaluation(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "local"})
        missing = {"writable": ["source.txt"], "stages": [
            {"name": "existing", "command": ["{python}", "-c", "pass"], "verify": True}]}
        corrected = {"writable": [], "python_check":
                     "def check(source_dir, work_dir): return (source_dir/'source.txt').read_text().strip() == '3'"}
        self._script(answer("", ("handoff", "delegate", {"outcome": "verified_delivery"})),
                     answer("", ("v1", "create_ticket", {"contract": {**missing, "verification": {}}})),
                     answer("", ("v2", "create_ticket", {"contract": missing})),
                     answer("", ("v3", "create_ticket", {"contract": corrected,
                                                          "options": {"criteria": {"initial": {"op": "verified"}}}})),
                     answer("已接手。"))
        result = self.runtime.route("确认这份示例的读数是 3，给我验收结果。", project_id=project["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.purposes[:4], ["main_chat"] + ["project_intake"] * 3)
        self.assertIn("unknown_contract_fields", str(self.requests[2]))
        self.assertIn("missing_report_channel", str(self.requests[3]))
        created, = self.runtime.store.tickets()
        self._wait(created["id"], "delivered")
        self.assertEqual(len(self.runtime.store.runs(created["id"])), 1)
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_inline_ticket_preserves_mode_and_corrects_bad_pair_count_without_a_command_copy(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "local"})
        contract = {"writable": ["source.txt"], "metrics": [{"name": "cost", "direction": "min"}],
                    "python_check": ("def check(source_dir, work_dir):\n"
                                     "    return {'verified': (source_dir/'source.txt').is_file(), "
                                     "'metrics': {'cost': 3}}")}
        wrong = {**contract, "acceptance": {"primary_metric": "cost", "paired_pairs": True}}
        self._script(answer("", ("start", "delegate", {"outcome": "verified_delivery"})),
                     answer("", ("change", "create_ticket", {"options": {"continue_research": True},
                                                             "contract": contract})),
                     answer("", ("copy", "create_ticket", {"draft_from_copy": ["source.txt"], "contract": contract})),
                     answer("", ("pairs", "create_ticket", {"contract": wrong})),
                     answer("", ("ok", "create_ticket", {"contract": contract, "options": {
                         "continue_research": False, "criteria": {"test": {"op": "verified"}}}})),
                     answer("已接手。"))
        self.runtime.route("核对并交付", project_id=project["id"])
        receipts = {m["tool_call_id"]: json.loads(m["content"]) for messages in self.requests for m in messages
                    if m["role"] == "tool" and m["tool_call_id"] in ("change", "copy", "pairs")}
        self.assertEqual({key: detail["code"] for key, detail in receipts.items()}, {
            "change": "delegation_fields", "copy": "missing_command_copy", "pairs": "invalid_pair_count"})
        self.assertTrue(all(detail["execution_state"] == "not_run" for detail in receipts.values()))
        self.assertEqual(receipts["pairs"]["argument_issues"][0]["field"], "arguments.contract.acceptance.paired_pairs")
        ticket, = self.runtime.store.tickets()
        self._wait(ticket["id"], "delivered")
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_committed_handoff_allows_independent_work_and_cannot_launch_a_second_job(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        args = {"outcome": "verified_delivery", "options": {"criteria": {"checked": {"op": "verified"}}}}
        self._script(answer("", ("first", "delegate", args), ("poll", "list_tickets", {}),
                            ("same", "delegate", args),
                            ("changed", "delegate", {**args, "outcome": "ongoing_research"})),
                     answer("", ("read", "read_file", {"path": "source.txt"})), answer("已派工并检查文件。"))
        result = self.runtime.route("检查这个工程。", project_id=project["id"])
        self.assertEqual(result["status"], "completed")
        ticket, = self.runtime.store.tickets()
        self._wait(ticket["id"], "delivered")
        self.assertEqual(len(self.runtime.actions.list("succeeded")), 1)
        self.assertEqual(len(self.runtime.store.runs(ticket["id"])), 1)
        self.assertEqual(result["ticket_id"], ticket["id"])
        self.assertEqual(self.purposes, ["main_chat"] * 3)
        replies = [row["content"] for row in self.runtime.store.messages("router") if row["role"] == "tool"]
        self.assertEqual([item["tool_status"] for item in replies],
                         ["succeeded", "succeeded", "succeeded", "failed", "succeeded"])
        self.assertEqual(json.loads(replies[3]["content"])["code"], "outside_grant")
        action = self.runtime.actions.get(ticket["grant_id"])
        self.assertEqual(action["kind"], "create_ticket")
        self.assertEqual(action["params"]["goal"], "检查这个工程。")
        self.assertFalse(action["params"]["options"].get("continue_research"))
        previous = self.runtime.actions.propose("create_ticket", action["params"], **action["bindings"]["_authority"])
        self.assertEqual(previous["id"], action["id"])
        for override in ({"distill": True}, {"continue_research": True}):
            with self.subTest(override=override):
                updated = {**action["params"], "options": {**action["params"]["options"], **override}}
                with self.assertRaises(ToolProblem) as denied:
                    self.runtime.actions.propose("create_ticket", updated, **action["bindings"]["_authority"])
                self.assertEqual(denied.exception.code, "outside_grant")
                self.assertIn(ticket["id"], denied.exception.details["available"]["tickets"])
                self.assertNotIn("max_evals", denied.exception.details["available"]["budget"])
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_protected_files_and_over_budget_proposals_are_not_automatically_accepted(self):
        project = self.runtime.store.save_project({"root": str(self.root), "name": "local"})
        self.runtime.actions.set_policy("project_turbo", budget_grant={"max_evals": 12, "max_physical_runs": 24},
                                        expected_version=0)
        with self.assertRaisesRegex(ValueError, "Cannot override"):
            self.runtime._ticket_binding(root=str(self.root), contract=self.contract, goal="check",
                                         options={"initial_draft": {"verify.py": "pass"}})
        for scope in ({"budget_grant": {"max_evals": 99}}, {"budget_grant": {"max_physical_runs": 999}}):
            args = {"contract": self.contract, "options": scope}
            self._script(answer("", ("open", "delegate", {"outcome": "verified_delivery"})),
                         answer("", ("try", "create_ticket", args)),
                         answer("", ("ticket", "create_ticket", {**args, "approval_reason": "需要额外的评测次数。"})))
            pending, = self.runtime.route("优化。", project_id=project["id"])["approvals"]
            self.assertIn("outside_grant", str(self.requests[2]))
            self.assertEqual(pending["subject"], "需要额外的评测次数。")
            self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_router_command_approval_is_consumed_once(self):
        self._script(answer("", ("delegate", "delegate", {
            "outcome": "temporary_reply", "root": str(self.root), "brief": "Probe it."})),
                     answer("", ("command", "run_command", {"command": "echo test", "approval_reason": "Allow probe."})))
        request = " Probe it.\nBut preserve this punctuation!  "
        self.runtime.providers.redact = lambda value: value.replace("test-model-key", "[redacted]")
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": "test-model-key"}) as command:
            result = self.runtime.route(request)
            self.assertEqual(result["status"], "approval_required")
            self.assertEqual(self.purposes, ["main_chat", "coder"])
            approval = result["approvals"][0]
            self.assertEqual(self.requests[0][-1]["content"], request)
            command.assert_not_called()
            with ThreadPoolExecutor(2) as pool:
                attempts = [pool.submit(self.runtime.confirm_approval, approval["id"]) for _ in range(2)]
            self.assertEqual(sum(isinstance(attempt.exception(), ValueError) for attempt in attempts), 1)
            approved = next(attempt.result() for attempt in attempts if attempt.exception() is None)
            self.assertEqual(approved["result"]["stdout"], "[redacted]")
            command.assert_called_once()
            _, cwd, _ = command.call_args.args
            self.assertEqual(approval["params"]["workspace"], "copy")
            self.assertNotEqual(cwd, str(self.root))
            self.assertFalse(Path(cwd).exists())
        self._script(answer("The approved probe ran."))
        self.runtime.route("What happened?")
        self.assertTrue(any(message["role"] == "tool" and '"exit_code": 0' in message["content"]
                            for message in self.requests[0]))

    def test_router_mutations_require_approval_and_keep_original_text(self):
        self.runtime.work_protocol = 1  # This script expects the legacy inline research note.
        self.runtime.actions.set_policy("confirm", expected_version=0)
        self._script(answer("", ("save", "save_contract", {"root": str(self.root), "contract": self.contract})))
        save = self.runtime.route("Save my contract.")["approvals"][0]
        self.assertFalse((self.root / "ascendfirst.json").exists())
        project = self.runtime.confirm_approval(save["id"])["result"]["project"]
        self.assertTrue((self.root / "ascendfirst.json").is_file())
        self._script(answer("", ("create", "delegate", {
            "outcome": "verified_delivery", "project_id": project["id"], "brief": "先核对现有数据集的契约。"})),
                     answer("", ("ask", "ask_user", {"question": "Which private data set is authorized?",
                                                     "missing": "Permission to access a second data set."})))
        goal = "  延迟减半，峰值显存封顶 2 GiB\n保持接口不变。\n"
        create = self.runtime.route(goal)["approvals"][0]
        self.assertEqual(self.runtime.store.tickets(), [])
        self.assertEqual(create["params"]["goal"], goal)
        ticket_id = self.runtime.confirm_approval(create["id"])["result"]["id"]
        self._wait(ticket_id, "blocked")
        blocked = self.runtime.tickets_service.detail(ticket_id)
        self.assertEqual(blocked["cycles"][-1]["progress"]["missing"], "Permission to access a second data set.")
        self.assertEqual([message["content"] for message in self.requests[1]
                          if message.get("locator", "").endswith("/goal")], [goal])
        self.assertTrue(any("先核对现有数据集的契约。" in message["content"] for message in self.requests[1]))
        self._script(answer("", ("steer", "steer_ticket", {"ticket_id": ticket_id})))
        steer = "  用原输入。\nKeep the cache protocol too. "
        pending = self.runtime.route(steer)["approvals"][0]
        self.assertEqual(pending["params"]["message"], steer)
        self.assertTrue(all(row["content"] != steer for row in self.runtime.store.messages(ticket_scope(ticket_id))))
        self._script(answer("", ("done", "finish", {"summary": "Done"})))
        self.runtime.confirm_approval(pending["id"])
        self._wait(ticket_id, "completed")
        self.assertEqual([message["content"] for message in self.requests[0]
                          if message.get("locator", "").endswith("/goal") or "/inputs/" in message.get("locator", "")],
                         [goal, steer])

    def test_approved_ticket_identity_is_frozen_before_user_confirmation(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        args = {"project_id": project["id"], "goal": "Improve measured runtime.",
                "options": {"budget_grant": {"max_evals": 9}}}
        approval = self.runtime.request_approval("create_ticket", args, request_key="first-ticket")
        self.assertEqual(approval["status"], "pending")
        grant = approval["bindings"]["execution_grant"]
        self.assertIn("verify.py", grant["trusted_execution_manifest"])
        self.assertEqual(grant["budget_grant"]["max_evals"], 9)
        with (self.root / "verify.py").open("a", encoding="utf-8") as file:
            file.write("\n# changed after approval was proposed\n")
        with self.assertRaisesRegex(ValueError, "bindings changed"):
            self.runtime.confirm_approval(approval["id"])
        self.assertEqual(self.runtime.actions.get(approval["id"])["status"], "expired")
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_restart_completes_registration_for_exact_approved_contract_write(self):
        args = {"root": str(self.root), "contract": self.contract, "name": "Recovered project"}
        approval = self.runtime.request_approval("save_contract", args)
        self.runtime.actions.claim_action(approval["id"], approval["digest"], approval["policy_rev"])
        path = ProjectContract.from_dict(self.contract, root=self.root).save()
        written = path.read_bytes()
        self.assertEqual(self.runtime.store.projects(), [])
        self.runtime.close()
        recovered = Runtime(self.state)
        self.addCleanup(recovered.close)
        action = recovered.actions.get(approval["id"])
        self.assertEqual(action["status"], "succeeded")
        self.assertEqual(action["receipt"]["project"]["name"], "Recovered project")
        self.assertEqual(path.read_bytes(), written)

    def test_worker_baseline_protects_files_and_duplicate_eval_reuses_run(self):
        kernel = self.root / "ref_my_kernel.py"
        kernel.write_bytes(b"THROUGHPUT = 3\r\n")
        (self.root / "verify.py").write_text(
            "import json, sys\nfrom pathlib import Path\nfrom ref_my_kernel import THROUGHPUT\n"
            "verified = isinstance(THROUGHPUT, int) and THROUGHPUT > 0\n"
            "metrics = dict(throughput_gflops=THROUGHPUT, peak_mem_mb=1536)\n"
            "Path(sys.argv[1]).write_text(json.dumps(dict(verified=verified, metrics=metrics)))\n", encoding="utf-8")
        self.contract["writable"] = [kernel.name]
        self.contract["metrics"] = [{"name": "throughput_gflops", "direction": "max"},
                                    {"name": "peak_mem_mb", "direction": "min"}]
        self.contract["acceptance"]["paired_pairs"] = 3
        project = self.runtime.save_contract(self.root, self.contract)["project"]

        def edit(messages):
            ticket = self.runtime.store.tickets()[0]
            self.assertIsNotNone(ticket["baseline_run_id"])
            return answer("", ("blocked", "write_file", {"path": "verify.py", "content": "bad"}),
                          ("edit", "edit_file", {"path": kernel.name, "anchor": "3", "replacement": "5"}),
                          ("eval", "run_eval", {"paired_with": "baseline"}))

        self._script(edit, answer("", ("duplicate", "run_eval", {"paired_with": "baseline"})),
                     answer("", ("finish", "finish", {"summary": "Recorded candidate."})))
        ticket_id = self.runtime.create_ticket(project["id"], "保持接口不变")["id"]
        ticket = self._wait(ticket_id, "completed")
        runs = self.runtime.store.runs(ticket_id)
        self.assertEqual(len(runs), 2)
        first = json.loads(next(m for m in self.requests[1] if m.get("tool_call_id") == "eval")["content"])
        reused = json.loads(next(m for m in self.requests[2] if m.get("tool_call_id") == "duplicate")["content"])
        self.assertEqual((first["reused"], first["physical_runs_added"]), (False, 6))
        self.assertEqual((reused["id"], reused["reused"], reused["physical_runs_added"]), (first["id"], True, 0))
        self.assertEqual(first["consumed"]["physical_runs"], reused["consumed"]["physical_runs"])
        self.assertNotIn("reused", runs[1])
        self.assertEqual(runs[1]["evidence"]["paired"]["reference_run_id"], ticket["baseline_run_id"])
        self.assertEqual(ticket["champion_run_id"], runs[1]["id"])
        self.assertEqual(kernel.read_bytes(), b"THROUGHPUT = 3\r\n")
        self.runtime.tickets_service.freeze_result(ticket_id, ticket["version"])
        with zipfile.ZipFile(io.BytesIO(self.runtime.evaluator.export_delivery_zip(ticket_id))) as archive:
            self.assertEqual(archive.read(f"source/{kernel.name}"), b"THROUGHPUT = 5\r\n")
        readback = next(message for message in self.requests[1] if message.get("tool_call_id") == "blocked")
        self.assertIn("does not allow", json.loads(readback["content"])["error"])
        self._script(answer('{"kind":"strategy","title":"Measured change","body":"Improved throughput."}'))
        card, = self.runtime.distill_ticket(ticket_id)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.purposes, ["distill"])
        supplied = json.loads(self.requests[0][-1]["content"])
        self.assertIn("+THROUGHPUT = 5", supplied["runs"][1]["diff"])
        self.assertEqual(supplied["runs"][1]["evidence"]["paired"]["valid_pairs"], 3)
        self.assertEqual(card["ticket_id"], ticket_id)
        measured = {item["run_id"]: item["metrics"]["throughput_gflops"]
                    for item in card["evidence"]["observations"]}
        self.assertEqual(measured[ticket["baseline_run_id"]], 3)
        self.assertEqual(measured[ticket["champion_run_id"]], 5)

    def test_agent_can_trace_a_counterexample_and_test_a_conjecture_without_editing_the_draft(self):
        code = ("# supporting data\n" * 200 + """def check(source_dir, work_dir):
    scale = int((source_dir / 'source.txt').read_text())
    inputs = [2, 5]
    expected = [8, 20]
    actual = [x * scale for x in inputs]
    return dict(verified=actual == expected, inputs=inputs, measured=actual, reference=expected)
""")
        project = self.runtime.save_contract(self.root, {"writable": ["source.txt"], "python_check": code})["project"]

        def output(messages, call):
            return json.loads(next(m["content"] for m in messages if m.get("tool_call_id") == call))

        def investigate(messages):
            initial = json.loads(messages[-1]["content"].split("\n", 1)[1])["baseline"]
            diagnostic = initial["evidence"]["diagnostic"]
            self.assertEqual(json.loads(diagnostic["report_excerpt"])["measured"], [6, 15])
            self.assertIn("1/python_check/script", diagnostic["artifacts"])
            return answer("", ("recipe", "read_run", {"run_id": initial["id"], "artifact": "1/python_check/script",
                                                       "query": "expected = "}),
                          ("trial", "run_probe", {"through_stage": "python_check", "files": {"source.txt": "4"}}))

        def examine(messages):
            match, trial = output(messages, "recipe"), output(messages, "trial")
            self.assertEqual(match["match"], code.index("expected = "))
            self.assertIn("expected = [8, 20]", match["content"])
            self.assertFalse(trial["evidence"]["verified"])
            self.assertEqual(trial["evidence"]["probe"]["temporary_files"], ["source.txt"])
            self.assertEqual(trial["consumed"]["evals"], 2)
            return answer("", ("file", "read_file", {"path": "source.txt"}),
                          ("snapshot", "read_run", {"run_id": trial["id"], "artifact": "source/source.txt"}),
                          ("protected", "read_run", {"run_id": trial["id"], "artifact": "source/ascendfirst.json"}),
                          ("report", "read_run", {"run_id": trial["id"], "artifact": "1/python_check/files/result.json"}))

        def fix(messages):
            self.assertEqual(output(messages, "file")["content"].strip(), "3")
            self.assertEqual(output(messages, "snapshot")["content"], "4")
            self.assertEqual(output(messages, "protected")["code"], "artifact_unavailable")
            self.assertEqual(json.loads(output(messages, "report")["content"])["measured"], [8, 20])
            return answer("", ("edit", "write_file", {"path": "source.txt", "content": "4"}),
                          ("verify", "run_eval", {}))

        self._script(investigate, examine, fix)
        ticket_id = self.runtime.create_ticket(project["id"], "两档输入都应与说明一致。",
                                               {"criteria": {"correct": {"op": "verified"}}})["id"]
        ticket = self._wait(ticket_id, "delivered")
        baseline, trial, measured = self.runtime.store.runs(ticket_id)
        self.assertEqual(ticket["champion_run_id"], measured["id"])
        self.assertEqual(trial["source_hash"], measured["source_hash"])
        self.assertIn("probe", self.runtime.store._run_text(trial))
        self.assertEqual([row["id"] for row in self.runtime.memory._evidence_rows(ticket_id)],
                         [baseline["id"], measured["id"]])
        self.assertEqual((self.root / "source.txt").read_bytes(), b"3\r\n")

    def test_trying_a_new_script_does_not_make_it_part_of_the_project(self):
        (self.root / ".git").mkdir()
        runner = ("from pathlib import Path\n"
                  "assert not Path('.git').exists()\n"
                  "print('original:', Path('source.txt').read_text().strip())\n"
                  "print(Path.cwd())\n"
                  "Path('source.txt').write_text('changed')\n")
        join = subprocess.list2cmdline if os.name == "nt" else shlex.join
        self._script(answer("", ("delegate", "delegate", {
            "outcome": "temporary_reply", "root": str(self.root), "brief": "试跑检查"})),
                     answer("", ("probe", "run_command", {"runner_path": "experiment.py", "approval_reason": "Trial.",
                     "runner_content": runner, "command": join([sys.executable, "experiment.py"])})))
        action, = self.runtime.route("试试这个检查，不要改动我的工程。")["approvals"]
        self.assertEqual(action["bindings"]["workspace"], "copy")
        result = self.runtime.confirm_approval(action["id"])["result"]
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(self.runtime.router.read_approval(action["id"], "stdout")["text"].splitlines(),
                         ["original: 3", "."])
        self.assertFalse(Path(result["working_directory"]).exists())
        self.assertFalse((self.root / "experiment.py").exists())
        self.assertEqual((self.root / "source.txt").read_bytes(), b"3\r\n")

    def test_frozen_launcher_can_recover_via_a_writable_diagnostic_copy(self):
        (self.root / "profile.txt").write_text("unset", encoding="utf-8")
        (self.root / "enter.py").write_text(
            "import subprocess, sys\nfrom pathlib import Path\n"
            "if Path('profile.txt').read_text() != 'ready':\n"
            "    print('profile missing', file=sys.stderr)\n    raise SystemExit(3)\n"
            "raise SystemExit(subprocess.call(sys.argv[1:]))\n", encoding="utf-8")
        contract = ProjectContract({**self.contract, "writable": ["source.txt", "profile.txt"],
                                    "trusted_execution": ["enter.py", "verify.py"],
                                    "target": {"type": "local", "stage_launcher": ["{python}", "enter.py", "{argv}"]}},
                                   self.root)
        contract.save()
        project = self.runtime.store.save_project({"root": str(self.root)})
        self._script(answer("", ("probe", "run_probe", {"files": {"profile.txt": "ready"}})),
                     answer("", ("fix", "write_file", {"path": "profile.txt", "content": "ready"}),
                            ("eval", "run_eval", {})), answer("完成。"))
        ticket_id = self.runtime.create_ticket(project["id"], "修复启动参数并验证。")["id"]
        ticket = self._wait(ticket_id, "completed")
        baseline, probe, candidate = self.runtime.store.runs(ticket_id)
        self.assertEqual(ticket["baseline_run_id"], candidate["id"])
        self.assertEqual(candidate["evidence"]["performance_baseline"]["initial_run_id"], baseline["id"])
        failure = baseline["evidence"]["execution"]
        self.assertEqual((failure["phase"], failure["stage"], failure["exit_code"]), ("run_stage", "verify", 3))
        self.assertTrue(probe["evidence"]["probe"])
        self.assertEqual(probe["status"], "stages_passed")
        self.assertFalse(probe["evidence"]["verified"])
        self.assertFalse(probe["evidence"]["promoted"])
        self.assertTrue(candidate["evidence"]["verified"])
        self.assertEqual(ticket["champion_run_id"], candidate["id"])
        self.assertEqual((self.root / "profile.txt").read_text(), "unset")

    def test_router_approves_and_tests_a_custom_runner(self):
        trace = self.root.parent / "runner-trace.txt"
        runner = ("import subprocess, sys\nfrom pathlib import Path\n"
                  "if sys.argv[1] == '--probe':\n    print('runner accepted')\n"
                  "else:\n"
                  f"    with Path({str(trace)!r}).open('a') as log:\n"
                  "        print(Path('source.txt').read_text().strip(), file=log)\n"
                  "    raise SystemExit(subprocess.call(sys.argv[1], shell=True))\n")
        join = subprocess.list2cmdline if os.name == "nt" else shlex.join
        self._script(answer("", ("delegate", "delegate", {
            "outcome": "temporary_reply", "root": str(self.root), "brief": "确认本地入口"})),
                     answer("", ("probe", "run_command", {
                     "command": join([sys.executable, "runner.py", "--probe"]), "runner_path": "runner.py",
                     "runner_content": runner, "workspace": "project", "approval_reason": "Test a custom runner."})),
                     answer("Confirm runner creation and probe."))
        result = self.runtime.route("探测本地自定义环境并试跑脚本。")
        self.assertFalse((self.root / "runner.py").exists())
        probe = self.runtime.confirm_approval(result["approvals"][0]["id"])["result"]
        self.assertIn("runner accepted", probe["stdout"])
        contract = {**self.contract, "target": {"type": "custom", "command": ["{python}", "runner.py", "{command}"]}}
        self._script(answer("", ("save", "save_contract", {"root": str(self.root), "contract": contract,
                                                            "approval_reason": "Persist runner."})), answer("Confirm."))
        pending = self.runtime.route("保存这个自定义 runner。")
        project = self.runtime.confirm_approval(pending["approvals"][0]["id"])["result"]["project"]
        self._script(answer("", ("edit", "write_file", {"path": "source.txt", "content": "2"}),
                            ("test", "run_eval", {})), answer("完成。"))
        ticket_id = self.runtime.create_ticket(project["id"], "调用自定义 runner。")["id"]
        ticket = self._wait(ticket_id, "completed")
        baseline, candidate = self.runtime.store.runs(ticket_id)
        self.assertEqual(baseline["id"], ticket["baseline_run_id"])
        self.assertTrue(baseline["evidence"]["verified"], baseline)
        self.assertTrue(candidate["evidence"]["verified"], candidate)
        self.assertEqual(trace.read_text().splitlines(), ["3", "2"])
        self.assertEqual((self.root / "source.txt").read_bytes(), b"3\r\n")

    def test_repeated_reads_observe_external_changes_and_allow_a_change_of_approach(self):
        self.runtime.store.save_project({"root": str(self.root)})
        args = {"root": str(self.root), "path": "source.txt"}
        self._script(*(answer("", (str(index), "read_file", args)) for index in range(12)),
                     answer("", ("different", "list_projects", {})), answer("Done."))
        with patch("ascendfirst.runtime.file_read",
                   side_effect=[{"content": "3"}] * 11 + [{"content": "changed elsewhere"}]) as read:
            result = self.runtime.route("Read source.txt.")
        self.assertEqual(result["status"], "completed")
        notices = [row for row in self.requests[-1] if row["role"] == "tool" and "repeat_notice" in row["content"]]
        self.assertEqual(len(notices), 1)
        self.assertEqual(read.call_count, 12)
        self.assertIn("changed elsewhere", self.requests[-2][-1]["content"])

    def test_same_error_on_different_paths_does_not_stop_the_search(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        paths = [f"missing-{i}.txt" for i in range(9)] + ["source.txt"]
        self._script(*(answer("", (str(i), "read_file", {"path": path})) for i, path in enumerate(paths)),
                     answer("Found it."))
        result = self.runtime.route("Find the first available file.", project_id=project["id"])
        self.assertEqual(result["status"], "completed")
        receipts = [json.loads(row["content"]) for row in self.requests[-1] if row["role"] == "tool"]
        self.assertEqual(len(receipts), 10)
        self.assertEqual(len({row["error"] for row in receipts[:-1]}), 1)
        self.assertEqual(receipts[-1]["content"].strip(), "3")
        self.assertFalse(any("repeat_notice" in row for row in receipts))

    def test_unchanged_reads_across_tools_can_continue(self):
        self._script(*(answer("", (str(i), "list_projects", {})) if i % 2 == 0 else
                       answer("", (str(i), "history_read", {"locator": "router/messages/1", "radius": i % 16}))
                       for i in range(30)), answer("Done."))
        result = self.runtime.route("Check the available project and earlier instruction.")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.requests), 31)
        self.assertNotIn("repeat_notice", str(self.requests[-1]))
        empty = json.loads(self.requests[1][-1]["content"])
        self.assertEqual(empty["projects"], [])
        self.assertIn("save_file", empty["available"])
        self.assertNotIn("额度", result["content"])
        self.assertFalse(self.runtime.actions.list())

    def test_repeated_observations_are_not_a_hidden_chat_budget(self):
        cycle = ("list_projects", "list_knowledge")
        self._script(*(answer("", (str(i), cycle[i % 2], {})) for i in range(40)), answer("Ready."))
        reply = self.runtime.route("Inspect available resources.")
        self.assertEqual((reply["status"], reply["content"]), ("completed", "Ready."))
        self.assertEqual(len(self.requests), 41)

    def test_many_duplicate_queries_interspersed_with_progress_keep_running(self):
        self.runtime.store.save_project({"root": str(self.root)})
        requests = []
        for i in range(4):
            requests.extend(answer("", (f"{i}-{j}", "list_projects", {})) for j in range(24))
            requests.append(answer("", (f"next-{i}", "list_files", {"root": str(self.root), "offset": i})))
        self._script(*requests, answer("Done."))
        self.assertEqual(self.runtime.route("Keep working.")["status"], "completed")
        self.assertEqual(len(self.requests), 101)

    def test_default_long_turn_and_private_investigation_are_not_count_limited(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        (self.root / "source.txt").write_text("".join(f"line {i}\n" for i in range(150)), encoding="utf-8")
        def reads(n):
            return [answer("", (str(i), "read_file", {"path": "source.txt", "start_line": i, "end_line": i}))
                    for i in range(1, n+1)]
        self._script(*reads(82), answer("Read complete."))
        self.assertEqual(self.runtime.route("Read through the file.", project_id=project["id"])["status"], "completed")
        self.assertEqual(len(self.requests), 83)
        self.runtime.reset_chat()
        self._script(answer("", ("delegate", "delegate", {"outcome": "temporary_reply", "brief": "Investigate."})),
                     *reads(45), answer("", ("write", "write_file", {"path": "answer.txt", "content": "42"})),
                     answer("Result in answer.txt."), answer("Done."))
        self.assertEqual(self.runtime.route("Check it privately.", project_id=project["id"])["status"], "completed")
        self.assertEqual(self.purposes, ["main_chat", *(["coder"] * 47), "main_chat"])
        receipt = json.loads(self.requests[-1][-1]["content"])
        self.assertEqual(receipt["copy_files"], ["answer.txt"])
        self.assertNotIn("completed", receipt)
        self.assertNotIn("chat_calls_remaining", receipt)
        self.assertNotIn("line 22", str(self.requests[-1]))
        self.assertNotIn("line 22", str(self.runtime.store.messages("router")))

    def test_explicit_budget_counts_intake_private_calls_and_fresh_turns(self):
        self.runtime.set_advanced_settings({"max_chat_calls": 1})
        self._script(answer("", ("delegate", "delegate", {"outcome": "verified_delivery"})))
        result = self.runtime.route("Set up a project.")
        self.assertEqual(self.purposes, ["main_chat"])
        self.assertEqual(result["stop_reason"], "turn_limit")
        self.assertIn("1 次", self.runtime.chat_messages()["messages"][-1]["content"])
        self.runtime.set_advanced_settings({"max_chat_calls": 2})
        self._script(answer("", ("delegate", "delegate", {"outcome": "temporary_reply", "brief": "Check."})),
                     answer("Investigated."))
        self.assertEqual(self.runtime.route("Investigate.")["stop_reason"], "turn_limit")
        self.assertEqual(self.purposes, ["main_chat", "coder"])
        self._script(answer("New."))
        self.assertEqual(self.runtime.route("New request.")["content"], "New.")

    def test_delegated_approval_keeps_artifacts_and_hides_raw_output_until_requested(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        self.runtime.actions.set_policy("confirm", expected_version=0)
        self.runtime.set_advanced_settings({"max_chat_calls": 4})
        self._script(answer("", ("delegate", "delegate", {"outcome": "temporary_reply", "brief": "Check."})),
                     answer("", ("write", "write_file", {"path": "prepared.txt", "content": "draft"})),
                     answer("", ("run", "run_command", {"command": "mock"})),
                     answer("", ("check", "list_projects", {})))
        approval, = self.runtime.route("Run the check.", project_id=project["id"])["approvals"]
        marker = "long-private-command-output"
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": marker}):
            self.runtime.confirm_approval(approval["id"], continue_turn=True)
        with self.runtime._chat_condition:
            self.assertTrue(self.runtime._chat_condition.wait_for(
                lambda: self.runtime.chat_messages()["turn"]["status"] == "interrupted", timeout=4))
        self.assertEqual(self.purposes, ["main_chat", "coder", "coder", "main_chat"])
        view = json.loads(self.requests[-1][-1]["content"])
        self.assertEqual(view["copy_files"], ["prepared.txt"])
        self.assertEqual(view["result"]["exit_code"], 0)
        self.assertNotIn(marker, str(self.requests[-1]))
        self.assertEqual(self.runtime.router.read_approval(approval["id"], "stdout")["text"], marker)

    def test_coder_can_work_in_default_workspace_and_publish_without_registration(self):
        import runpy
        self.runtime.actions.set_policy("project_turbo", roots=[str(self.root)], expected_version=0)
        code = "def word_count(text):\n    return len(text.split())\n"
        goal = {"outcome": "temporary_reply", "brief": "Write and check a word counter."}
        destination = {"root": str(self.root), "path": "word_counter/main.py", "from_copy": "src/main.py"}
        self._script(answer("", ("start", "delegate", goal)),
                     answer("", ("write", "write_file", {"path": "src/main.py", "content": code})),
                     answer("", ("read", "read_file", {"path": "src/main.py"})),
                     answer("", ("check", "run_command", {"command": "test-word-counter"})),
                     answer("Checked src/main.py."),
                     answer("", ("publish", "save_file", destination)), answer("Delivered."))

        def check(command, cwd, timeout, cancel=None, output_limit=None):
            self.assertEqual(command, "test-word-counter")
            counter = runpy.run_path(str(Path(cwd) / "src/main.py"))["word_count"]
            self.assertEqual(counter("one two\nthree"), 3)
            return {"exit_code": 0, "stdout": "private test detail"}

        with patch("ascendfirst.runtime.run_command", side_effect=check) as command:
            result = self.runtime.route("Create a word counter and test it.", project_id=None)
            self.assertFalse(self.runtime.actions.list("pending"))
            command.assert_called_once()
        self.assertEqual((self.root / destination["path"]).read_text(encoding="utf-8"), code)
        self.assertEqual(self.purposes, ["main_chat", "coder", "coder", "coder", "coder", "main_chat", "main_chat"])
        self.assertNotIn("private test detail", str(self.requests[-1]))
        self.assertNotIn("def word_count", str(self.requests[-1]))
        self.assertEqual((self.runtime.default_workspace / "src/main.py").read_text(encoding="utf-8"), code)
        self.assertFalse(self.runtime.store.projects())
        self.assertFalse(self.runtime.store.tickets())
        self.assertFalse(self.runtime._copies)

    def test_experiment_command_stays_an_unverified_receipt_across_restart(self):
        report = {"verified": True, "metrics": {"runtime": 4.25}, "metric_units": {"runtime": "ms"},
                  "comparison_context": {"inputs": [12, 23], "protocol": "trial"}}
        script = {"path": "trial.py", "content": "print(" + repr(json.dumps(report)) + ")"}
        argv = [sys.executable, script["path"]]
        cmd = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        self._script(answer("", ("save", "save_file", script)),
                     answer("", ("run", "run_command", {"command": cmd})), answer("Done."))
        self.runtime.route("Measure in the default workspace", project_id=None)
        action, = [a for a in self.runtime.actions.list() if a["kind"] == "run_command"]
        self.assertEqual(action["status"], "succeeded", action["receipt"])
        saved = action["receipt"]["measurement"]
        self.assertEqual(saved["conditions"]["reported"], report["comparison_context"])
        self.assertTrue(saved["reported_verified"])
        self.assertNotIn("verified", saved)
        self.assertEqual(saved["kind"], "command")
        self.runtime.close()
        self.runtime = Runtime(self.state)
        self.addCleanup(self.runtime.close)
        with patch("ascendfirst.runtime.run_command", side_effect=AssertionError("No replay")):
            summary = self.runtime.router.read_approval(action["id"])["result"]["measurement"]
            self.assertEqual((summary["metrics"], summary["metric_units"]), (report["metrics"], report["metric_units"]))
            self.assertEqual(summary["conditions"]["reported"], report["comparison_context"])
            self.assertEqual(self.runtime.store.tickets(), [])
            self.assertIsNone(self.runtime.store.one("SELECT 1 FROM runs"))

    def test_default_files_and_commands_survive_restart_without_project_or_approval(self):
        command = "dir /b" if os.name == "nt" else "ls -1"
        self._script(answer("", ("save", "save_file", {"path": "first.txt", "content": "saved"})),
                     answer("", ("run", "run_command", {"command": command})), answer("Done."))
        self.runtime.route("Save a file and check the directory", project_id=None)
        folder = self.runtime.default_workspace
        self.assertEqual((folder / "first.txt").read_text(), "saved")
        self.assertFalse(self.runtime.actions.list("pending"))
        action, = [a for a in self.runtime.actions.list() if a["kind"] == "run_command"]
        self.assertEqual(action["status"], "succeeded")
        self.assertIn("first.txt", action["receipt"]["stdout"])
        self.assertEqual(Path(action["receipt"]["working_directory"]), folder)
        self.assertTrue(self.runtime.chat_messages()["messages"][0]["meta"]["workspace"]["default_workspace"])
        self.runtime.close()
        self.runtime = Runtime(self.state)
        self.addCleanup(self.runtime.close)
        self._script(answer("", ("read", "read_file", {"path": "first.txt"}),
                                ("escape", "read_file", {"path": "../../workspace-v2.sqlite3"})),
                     answer("Done."))
        self.runtime.route("Check the file", project_id=None)
        files = [m for m in self.requests[-1] if m["role"] == "tool"][-2:]
        self.assertEqual(json.loads(files[0]["content"])["content"], "saved")
        self.assertEqual(files[1]["tool_status"], "failed")
        self.assertFalse(self.runtime.store.projects())
        self.assertFalse(self.runtime.store.tickets())
        other = Runtime(self.state.parent / "other")
        self.addCleanup(other.close)
        self.assertFalse((other.default_workspace / "first.txt").exists())

    def test_default_write_requires_confirmation_before_overwriting_or_switching_projects(self):
        self._script(answer("", ("save", "save_file", {"path": "file.txt", "content": "original"})),
                     answer("Done."))
        self.runtime.route("Write a file", project_id=None)
        directory = self.runtime.default_workspace
        project = self.runtime.store.save_project({"root": str(self.root)})
        self._script(answer("", ("list", "list_files", {})), answer("Done."))
        self.runtime.route("List the project", project_id=project["id"])
        listing = self.requests[-1][-1]["content"]
        self.assertIn("source.txt", listing)
        self.assertNotIn("file.txt", listing)
        self._script(answer("", ("save", "save_file", {"path": "file.txt", "content": "new",
                                                       "approval_reason": "Replace the file."})))
        proposal, = self.runtime.route("Replace the default file", project_id=None)["approvals"]
        self.assertEqual(proposal["status"], "pending")
        self.assertEqual((directory / "file.txt").read_text(), "original")
        self.assertFalse((self.root / "file.txt").exists())
        self.runtime.confirm_approval(proposal["id"], approve=False)
        self._script(answer("", ("runner", "run_command", {"runner_path": "file.txt",
                          "runner_content": "changed", "command": "probe"})), answer("Not run."))
        with patch("ascendfirst.runtime.run_command") as run:
            self.runtime.route("Check the script", project_id=None)
            run.assert_not_called()
        self.assertEqual((directory / "file.txt").read_text(), "original")

    def test_default_directory_cannot_be_redirected_into_another_root(self):
        default = self.runtime.default_workspace
        default.parent.mkdir(parents=True, exist_ok=True)
        try:
            default.symlink_to(self.root, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self._script(answer("", ("cmd", "run_command", {"command": "probe"})), answer("Done."))
        with patch("ascendfirst.runtime.run_command") as run:
            self.runtime.route("Check the directory", project_id=None)
            run.assert_not_called()
        self.assertFalse(self.runtime.actions.list())

    def test_missing_command_copy_reports_not_started_and_does_not_call_shell(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        self.runtime.actions.set_policy("confirm", expected_version=0)
        self._script(answer("", ("cmd", "run_command", {"command": "probe"})))
        action, = self.runtime.route("Run a check", project_id=project["id"])["approvals"]
        original = self.runtime._new_copy
        def unavailable(root, cancel=None):
            session = original(root, cancel=cancel)
            (Path(session.name) / "source").rename(Path(session.name) / "unavailable")
            return session
        with patch.object(self.runtime, "_new_copy", side_effect=unavailable), patch("ascendfirst.runtime.run_command") as run:
            resolved = self.runtime.confirm_approval(action["id"])
            run.assert_not_called()
        self.assertEqual(resolved["approval"]["status"], "failed")
        self.assertIs(resolved["result"]["started"], False)

    def test_default_workspace_does_not_become_a_project_or_allow_in_place_commands(self):
        self._script(answer("", ("start", "delegate", {"outcome": "temporary_reply", "brief": "Try it."})),
                     answer("", ("bad", "run_command", {"command": "mock", "workspace": "project"}),
                            ("escape", "write_file", {"path": "../escaped", "content": "outside"})),
                     answer("No changes."), answer("Done."))
        self.runtime.route("Try it.", project_id=None)
        self.assertEqual([m["tool_status"] for m in self.requests[2] if m["role"] == "tool"], ["failed", "failed"])
        self.assertFalse(self.runtime.actions.list())
        self.assertFalse(self.runtime._copies)

    def test_file_creation_never_replaces_a_competing_writer(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        destination = self.root / "new.txt"
        original = self.runtime.actions.propose

        def competing_write(*args, **kw):
            destination.write_text("other")
            return original(*args, **kw)

        self._script(answer("", ("new", "save_file", {"path": "new.txt", "content": "proposal",
                                                      "approval_reason": "Review if the destination exists."})))
        with patch.object(self.runtime.actions, "propose", side_effect=competing_write):
            proposal, = self.runtime.route("Create a file", project_id=project["id"])["approvals"]
        self.assertEqual(proposal["status"], "pending")
        from ascendfirst.agent import atomic_text
        with self.assertRaises(FileExistsError):
            atomic_text(destination, "replacement", create_only=True)
        self.assertEqual(destination.read_text(), "other")

    def test_project_turbo_revises_a_new_file_until_the_main_turn_ends(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        for project_id, directory in ((project["id"], self.root), (None, self.runtime.default_workspace)):
            with self.subTest(project_id=project_id):
                self._script(
                    answer("", ("create", "save_file", {"path": "new.txt", "content": "first"})),
                    answer("", ("revise", "save_file", {"path": "new.txt", "content": "second"})),
                    answer("", ("finish", "save_file", {"path": "new.txt", "content": "third"})),
                    answer("Saved."),
                )
                result = self.runtime.route("Create and finish a text file.", project_id=project_id)
                self.assertEqual([row["status"] for row in result["approvals"]], ["succeeded"] * 3)
                self.assertEqual((directory / "new.txt").read_text(), "third")
                self._script(answer("", ("later", "save_file", {"path": "new.txt", "content": "later",
                                                                 "approval_reason": "Review the replacement."})))
                later, = self.runtime.route("Revise the saved file again.", project_id=project_id)["approvals"]
                self.assertEqual(later["status"], "pending")
                self.assertEqual((directory / "new.txt").read_text(), "third")

    def test_same_turn_revision_detects_a_replaced_file_with_identical_bytes(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        destination = self.root / "new.txt"

        def compete(_):
            replacement = self.root / "other.txt"
            replacement.write_bytes(destination.read_bytes())
            replacement.replace(destination)
            return answer("", ("revise", "save_file", {"path": "new.txt", "content": "second",
                                                        "approval_reason": "Review the replacement."}))

        self._script(answer("", ("create", "save_file", {"path": "new.txt", "content": "first"})), compete)
        created, revision = self.runtime.route("Create and revise a text file.", project_id=project["id"])["approvals"]
        self.assertEqual((created["status"], revision["status"]), ("succeeded", "pending"))
        self.assertEqual(created["bindings"]["file_change"]["after"], revision["bindings"]["file_change"]["before"])
        self.assertEqual(destination.read_text(), "first")

    def test_same_turn_revision_rechecks_file_ownership_when_claimed(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        destination = self.root / "new.txt"
        claim = self.runtime.actions._claim

        def compete(action_id, *args, **kwargs):
            if self.runtime.actions.get(action_id)["params"]["content"] == "second":
                replacement = self.root / "other.txt"
                replacement.write_bytes(destination.read_bytes())
                replacement.replace(destination)
            return claim(action_id, *args, **kwargs)

        self._script(answer("", ("create", "save_file", {"path": "new.txt", "content": "first"})),
                     answer("", ("revise", "save_file", {"path": "new.txt", "content": "second"})),
                     answer("The file was replaced before the revision."))
        with patch.object(self.runtime.actions, "_claim", side_effect=compete):
            self.runtime.route("Create and revise a text file.", project_id=project["id"])
        expired, = self.runtime.actions.list("expired")
        self.assertEqual(expired["params"]["content"], "second")
        self.assertEqual(expired["receipt"]["error"], "Action is no longer authorized")
        self.assertEqual(destination.read_text(), "first")

    def test_same_turn_revision_does_not_carry_an_old_policy_revision(self):
        project = self.runtime.store.save_project({"root": str(self.root)})

        def change_policy(_):
            self.runtime.actions.set_policy("project_turbo", expected_version=0)
            return answer("", ("revise", "save_file", {"path": "new.txt", "content": "second",
                                                        "approval_reason": "Review the replacement."}))

        self._script(answer("", ("create", "save_file", {"path": "new.txt", "content": "first"})), change_policy)
        created, revision = self.runtime.route("Create and revise a text file.", project_id=project["id"])["approvals"]
        self.assertEqual((created["status"], revision["status"]), ("succeeded", "pending"))
        self.assertEqual((created["policy_rev"], revision["policy_rev"]), (0, 1))
        self.assertEqual((self.root / "new.txt").read_text(), "first")

    def test_find_a_late_catalog_folder_and_reopen_a_skill_after_paging(self):
        from ascendfirst.coder import TicketCoder
        docs = self.root.parent / "manual"
        docs.mkdir()
        for i in range(106):
            (docs / f"part{i:03d}.md").write_text(str(i))
        (docs / "z").mkdir()
        (docs / "z" / "appendix.md").write_text("appendix")
        self.runtime.knowledge.mount(docs, "manual")
        skill_dir = self.root.parent / "catalog"
        skill_dir.mkdir()
        content = "---\nname: sample\ndescription: sample\n---\nOriginal entry."
        (skill_dir / "SKILL.md").write_bytes(content.encode())
        skill = self.runtime.knowledge.add_skill(skill_dir)
        self.runtime.store.save_project({"root": str(self.root), "name": "catalog"})
        coder = TicketCoder(self.runtime, "offline", lambda: False)
        coder.material_snapshot = self.runtime.knowledge.capture(self.root)
        page = coder.list_files("docs/manual", scope="knowledge")
        self.assertEqual(page["next_offset"], 100)
        self.assertNotIn(str(skill_dir), json.dumps(page["skills"]))
        tail = coder.list_files("docs/manual", scope="knowledge", offset=page["next_offset"])
        self.assertEqual(len(set(page["files"] + tail["files"])), 107)
        self.assertIsNone(tail["next_offset"])
        self.assertEqual(coder.list_files("docs/manual/z", scope="knowledge")["files"],
                         ["docs/manual/z/appendix.md"])
        for _ in range(2):
            self.assertEqual(coder.read_file(skill["virtual_path"], scope="knowledge")["content"], content)
        with self.assertRaises(ValueError) as exc:
            self.runtime.router.skill_read("skills/missing/SKILL.md")
        self.assertIn(skill["virtual_path"], str(exc.exception.details))

    def test_unified_worker_tools_read_raw_knowledge_and_keep_memory_read_only(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        docs = self.root.parent / "references"
        docs.mkdir()
        raw = "# Reference\n\n  Preserve symbols ⚡ and spaces.  \n"
        (docs / "reference.md").write_bytes(raw.encode("utf-8"))
        self.runtime.knowledge.mount(docs, "references")
        skill_dir = docs / "skill"
        skill_dir.mkdir()
        skill_content = "---\nname: example\ndescription: Example skill\n---\n\nOriginal text.\n"
        (skill_dir / "SKILL.md").write_bytes(skill_content.encode("utf-8"))
        skill = self.runtime.knowledge.add_skill(skill_dir)
        card = self.runtime.memory.save({"title": "Confirmed note", "body": "Keep this", "pinned": True})

        def read_tools(messages):
            values = {item["tool_call_id"]: json.loads(item["content"]) for item in messages if item["role"] == "tool"}
            self.assertEqual(values["doc"]["content"], raw)
            self.assertEqual(values["skill"]["content"], skill_content)
            self.assertEqual(values["search"][0]["path"], "docs/references/reference.md")
            self.assertIn(skill["virtual_path"], values["list"]["files"])
            self.assertIn("error", values["save"])
            return answer("", ("recall", "memory", {"action": "read", "card_id": card["id"]}))

        self._script(answer("", ("list", "list_files", {"scope": "knowledge"}),
                            ("doc", "read_file", {"scope": "knowledge", "path": "docs/references/reference.md"}),
                            ("skill", "read_file", {"scope": "knowledge", "path": skill["virtual_path"]}),
                            ("search", "search_files", {"scope": "knowledge", "query": "preserve symbols"}),
                            ("save", "memory", {"action": "save", "card": {"id": card["id"], "title": "Overwrite"}})),
                     read_tools, answer("Done"))
        ticket_id = self.runtime.create_ticket(project["id"], "Review the references.")["id"]
        self._wait(ticket_id, "completed")
        saved = next(item for item in self.requests[-1] if item.get("tool_call_id") == "recall")
        self.assertEqual(json.loads(saved["content"]), card)
        self.assertEqual(self.runtime.memory.get(card["id"]), card)

    def test_optional_distillation_errors_leave_ticket_completed(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        self._script(answer("Done."), answer("Cannot produce the expected JSON."), answer("Done again."), answer("[]"))
        cursor = self.runtime.events.cursor()
        ticket_id = self.runtime.create_ticket(project["id"], "Optimize with distillation.", {"distill": True})["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            events = self.runtime.events.read(cursor, timeout=0.25)
            if any(event["type"] == "memory.updated" and event["ticket_id"] == ticket_id
                   and event["payload"].get("status") == "distill_failed" for event in events):
                break
            if events:
                cursor = events[-1]["id"]
        else:
            self.fail("No distillation result was recorded")
        self.assertEqual(self.runtime.ticket(ticket_id)["status"], "completed")
        self.runtime.restart_ticket(ticket_id)
        completed = self._wait(ticket_id, "completed")
        self.assertEqual(completed["summary"], "Done again.")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            published = self.runtime.store.one(
                "SELECT 1 FROM actions WHERE kind='distill_memory' AND subject=? AND status='succeeded'", (ticket_id,))
            if published:
                break
            time.sleep(.02)
        self.assertTrue(published)
        self.assertEqual(self.purposes, ["ticket_coder", "distill", "ticket_coder", "distill"])

    def test_delivered_cycle_stays_dormant_while_running_another_ticket(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        self._script(answer("", ("done", "deliver", {"summary": "First task done."})), answer("Second task done."))
        first = self.runtime.create_ticket(project["id"], "First task")["id"]
        self._wait(first, "delivered")
        delivery = self.runtime.tickets_service.detail(first)["last_delivery"]
        second = self.runtime.create_ticket(project["id"], "Second task")["id"]
        self._wait(second, "completed")
        self.assertEqual(self.runtime.ticket(first)["status"], "delivered")
        self.assertEqual(len(self.runtime.store.runs(first)), 1)
        self.assertEqual(self.runtime.store.one("SELECT digest FROM deliveries WHERE id=?", (delivery["id"],))["digest"],
                         delivery["digest"])
        self.assertEqual(len(self.requests), 2)

    def test_transcript_keeps_verbatim_steering_and_only_replays_closed_tool_groups(self):
        values = [("user", "  目标\n  "), ("assistant", answer("", ("closed", "read_file", {"path": "source"}))),
                  ("user", "  继续。\n"), ("tool", {"role": "tool", "tool_call_id": "closed", "content": "kept"}),
                  ("assistant", answer("", ("open", "read_file", {"path": "source"})))]
        rows = [{"id": index, "scope": "router", "role": role, "content": content}
                for index, (role, content) in enumerate(values, 1)]
        transcript = _transcript(rows)
        self.assertEqual([message["role"] for message in transcript], ["user", "assistant", "tool", "user"])
        self.assertEqual([entry["content"] for entry in transcript if entry["role"] == "user"],
                         [values[0][1], values[2][1]])
        self.assertEqual(transcript[-1]["locator"], "router/messages/3")
        self.assertEqual(rows[-1]["content"]["tool_calls"][0]["id"], "open")

    def test_incomplete_model_reply_never_reaches_tool_dispatch(self):
        self._script({**answer("Partial", ("probe", "run_command", {"root": str(self.root), "command": "echo bad"})),
                      "complete": False})
        with self.assertRaisesRegex(ProviderError, "incomplete"):
            self.runtime.route("Probe the project.")
        self.assertEqual(self.purposes, ["main_chat"])
        self.assertEqual(self.runtime.actions.list(), [])
        rows = self.runtime.store.messages("router")
        self.assertEqual([row["role"] for row in rows], ["user", "assistant"])
        self.assertNotIn("Partial", str(rows))

    def test_history_read_recovers_original_page_without_native_thinking(self):
        row = self.runtime.store.add_message("router", "user", "原文开头\n" + "内容\n" * 5_000)
        self.runtime.store.add_message("router", "assistant", {
            "role": "assistant", "content": "Visible answer", "wire": {
                "provider_family": "anthropic", "original_content_blocks": [{"type": "redacted_thinking", "data": "private-native-block"}],
            },
        })
        locator = f"router/messages/{row['id']}"

        def check(messages):
            result = next(item["content"] for item in messages if item.get("tool_call_id") == "history")
            page = json.loads(result)
            self.assertEqual(page["messages"][0]["locator"], locator)
            self.assertTrue(page["messages"][0]["content"].startswith("原文开头\n"))
            self.assertIsNotNone(page["cursor"])
            self.assertNotIn("private-native-block", result)
            return answer("Read the first page.")

        self._script(answer("", ("history", "history_read", {"locator": locator})), check)
        self.assertEqual(self.runtime.route("Read the first page.")["status"], "completed")
        self.assertEqual(self.runtime.store.messages("router")[0]["content"], row["content"])

    def _chat_wait(self, *, interrupt):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        active, finish = threading.Event(), threading.Event()

        def work(messages):
            active.set()
            finish.wait(8)
            return answer("Done.")

        self._script(work, lambda messages: answer("", ("await", "read_ticket", {
            "ticket_id": ticket_id, "wait_for_result": True})), answer("Ready."))
        ticket_id = self.runtime.create_ticket(project["id"], "Report on this implementation.")["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                self.assertTrue(active.wait(4))
                cursor = self.runtime.events.cursor()
                first = pool.submit(self.runtime.route, "等跑完告诉我结果。")
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    changed = self.runtime.events.read(cursor, timeout=0.25)
                    if changed:
                        cursor = changed[-1]["id"]
                    if (self.runtime.chat_messages()["turn"] or {}).get("waiting_ticket_id") == ticket_id:
                        break
                else:
                    self.fail("Chat did not expose the ticket it is waiting for")
                self.assertFalse(first.done())
                if interrupt:
                    second = pool.submit(self.runtime.route, "先告诉我这个工程在哪。")
                    self.assertEqual(first.result(timeout=3)["status"], "interrupted")
                    self.assertEqual(second.result(timeout=3)["content"], "Ready.")
                    self.assertEqual(self.runtime.ticket(ticket_id)["status"], "running")
                    self.assertIn("先告诉我这个工程在哪", str(self.requests[-1]))
            finally:
                finish.set()
            if not interrupt:
                self.assertEqual(first.result(timeout=4)["content"], "Ready.")
                self.assertEqual(json.loads(self.requests[-1][-1]["content"])["ticket"]["status"], "completed")
        self._wait(ticket_id, "completed")
        self.assertNotIn("waiting_ticket_id", self.runtime.chat_messages()["turn"])
        self.assertEqual(self.purposes.count("main_chat"), 2)
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_chat_waits_for_result_without_extra_model_calls(self):
        self._chat_wait(interrupt=False)

    def test_new_input_wakes_chat_without_halting_the_background_ticket(self):
        self._chat_wait(interrupt=True)

    def _close_while_editing(self):
        project_id = self.runtime.save_contract(self.root, self.contract)["project"]["id"]
        editing = threading.Event()

        def interrupted(messages):
            editing.set()
            self.runtime._active[1].wait(5)
            return answer("", ("late", "write_file", {"path": "source.txt", "content": "0"}))

        self._script(answer("", ("edit", "write_file", {"path": "source.txt", "content": "2"})), interrupted)
        ticket = self.runtime.create_ticket(project_id, "Bring elapsed down to 2.", {
            "criteria": {"speed": {"metric": "elapsed", "op": "at_most", "value": 2}},
            "budget_grant": {"max_cycles": 1, "max_model_calls_per_cycle": 4}})
        self.assertTrue(editing.wait(5))
        self.runtime.close()
        return ticket["id"]

    def test_turbo_reopen_keeps_the_same_unplanned_draft_and_spent_budget(self):
        ticket_id = self._close_while_editing()
        with patch("ascendfirst.providers.ProviderRegistry.complete",
                   return_value=answer("", ("check", "run_eval", {}))) as model:
            self.runtime = Runtime(self.state)
            self.addCleanup(self.runtime.close)
            self._wait(ticket_id, "delivered")
        detail = self.runtime.tickets_service.detail(ticket_id)
        self.assertEqual(detail["consumed"]["model_calls"], 3)
        self.assertEqual(detail["consumed"]["cycles"], 1)
        self.assertEqual(detail["inputs"], [])
        self.assertEqual(detail["cycles"][0]["plan"]["status"], "not_requested")
        self.assertEqual([r["metrics"]["elapsed"] for r in detail["runs"]], [3, 2])
        self.assertEqual(model.call_count, 1)
        self.assertEqual(model.call_args.kwargs["purpose"], "ticket_coder")
        # An intact tool group resumes in place. Adding another opening here
        # would split the provider's signed continuation.
        self.assertTrue(detail["cycles"][0]["progress"]["recovered"])
        last = model.call_args.args[0][-1]
        self.assertEqual((last["role"], last["tool_call_id"]), ("tool", "edit"))
        self.assertTrue(json.loads(last["content"])["changed"])
        self.assertEqual((self.root / "source.txt").read_bytes(), b"3\r\n")

    def test_reopen_in_confirmation_mode_leaves_work_paused(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        ticket_id = self._close_while_editing()
        reopened = Runtime(self.state)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.ticket(ticket_id)["status"], "paused")

    def test_reopen_with_an_unsettled_run_cannot_repeat_device_work(self):
        ticket_id = self._close_while_editing()
        store = Store(self.state)
        try:
            store.write("UPDATE runs SET status='running' WHERE ticket_id=?", (ticket_id,))
            store.write("UPDATE cycles SET status='running' WHERE ticket_id=?", (ticket_id,))
            store.update_ticket(ticket_id, status="running")
        finally:
            store.close()
        with patch("ascendfirst.providers.ProviderRegistry.complete") as model:
            reopened = Runtime(self.state)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.ticket(ticket_id)["status"], "paused")
            self.assertEqual([run["status"] for run in reopened.store.runs(ticket_id)], ["stale"])
            model.assert_not_called()

    def test_reopen_will_not_execute_changed_protected_files(self):
        ticket_id = self._close_while_editing()
        draft = self.state / "tickets" / ticket_id / "attempts" / "1" / "draft"
        (draft / "verify.py").write_text("raise AssertionError('changed')")
        with patch("ascendfirst.providers.ProviderRegistry.complete") as model:
            self.runtime = Runtime(self.state)
            self.addCleanup(self.runtime.close)
            result = self._wait(ticket_id, "blocked")
            self.assertIn("protected", result["summary"])
            self.assertEqual(len(self.runtime.store.runs(ticket_id)), 1)
            model.assert_not_called()

    def test_pause_skips_stale_write_and_reopen_recovers_running_ticket(self):
        project_id = self.runtime.save_contract(self.root, self.contract)["project"]["id"]
        started, released = threading.Event(), threading.Event()

        def complete(messages, tools=(), model_id=None, **options):
            started.set()
            released.wait(4)
            return answer("", ("write", "write_file", {"path": "source.txt", "content": "0"}))

        self.runtime.providers.complete = complete
        ticket_id = self.runtime.create_ticket(project_id, "Try a change.")["id"]
        try:
            self.assertTrue(started.wait(4))
            self.assertEqual(self.runtime.pause_ticket(ticket_id)["status"], "paused")
        finally:
            released.set()
        self.runtime.close()
        author = self.state / "tickets" / ticket_id / "attempts" / "1" / "draft" / "source.txt"
        self.assertEqual(author.read_bytes(), b"3\r\n")
        store = Store(self.state)
        try:
            store.update_ticket(ticket_id, status="running")
        finally:
            store.close()
        reopened = Runtime(self.state)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.ticket(ticket_id)["status"], "paused")


if __name__ == "__main__":
    unittest.main()
