"""Real role routing, ticket scheduling and grants with an offline app-server transcript."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from unittest.mock import patch

from ascendfirst.agent import SideSession
from ascendfirst.codex_cli import CODEX_ID, EFFORT, MODEL, READ_PROFILE, WRITE_PROFILE, CodexTransportError
from ascendfirst.consult import consult_ticket
from ascendfirst.providers import ProviderError

if __package__:
    from . import test_autonomous_work as work, test_consult as consult
else:
    import test_autonomous_work as work
    import test_consult as consult


class Process:
    def __init__(self, path, script):
        self.path = path
        self.script = script
        self.responses = {}
        self.closed = threading.Event()
        self.interrupted = False
        self.started = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed.set()

    def call(self, method, params, timeout=15):
        if method == "thread/start":
            self.thread = params
            self.tools = {s["name"] for s in params["dynamicTools"]}
            return {"thread": {"id": "thread"}, "model": MODEL, "modelProvider": "openai",
                    "reasoningEffort": EFFORT, "approvalPolicy": "never",
                    "activePermissionProfile": {"id": params["permissions"]},
                    "runtimeWorkspaceRoots": [str(self.path)],
                    "sandbox": {"type": "readOnly" if params["permissions"] == READ_PROFILE else "workspaceWrite",
                                "networkAccess": False, "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}}
        if method == "turn/start":
            self.started += 1
            self.turn = params
            self.input = params["input"][0]["text"]
            self.events = self.script(self)
            return {"turn": {"id": "active"}}
        if method == "turn/interrupt":
            self.interrupted = True
            return {}
        raise AssertionError(method)

    def receive(self):
        try:
            return next(self.events)
        except StopIteration:
            raise AssertionError("The CLI should have been stopped by the ticket result.") from None

    def reply(self, request_id, result):
        self.responses[request_id] = result

    def value(self, request_id):
        return json.loads(self.responses[request_id]["contentItems"][0]["text"])

    @staticmethod
    def event(method, **params):
        return {"method": method, "params": {"threadId": "thread", "turnId": "active", **params}}

    @classmethod
    def tool(cls, request_id, name, args=None, *, call_id=None, **other):
        return {"id": request_id, **cls.event("item/tool/call", callId=call_id or f"c-{request_id}",
                                             tool=name, arguments=args if args is not None else {}, **other)}

    @classmethod
    def answer(cls, text):
        yield cls.event("item/completed", item={"type": "agentMessage", "text": text})
        yield cls.event("turn/completed", turn={"id": "active", "status": "completed"})


class CodexWork(unittest.TestCase):
    def start(self, script, roles=("coder", "planner"), *, consultation=False):
        self.t = consult.ForegroundConsultation() if consultation else work.AutonomousWork()
        self.t.setUp()
        self.app = self.t.runtime if consultation else self.t.app
        self.cli = []
        self.errors = []

        def make(path):
            def checked(proc):
                try:
                    yield from script(proc)
                except Exception as exc:
                    self.errors.append(exc)
                    raise
            proc = Process(path, checked)
            self.cli.append(proc)
            return proc

        self.enterContext(patch.object(self.app.codex, "process", side_effect=make))
        self.addCleanup(self.t.doCleanups)
        self.app.codex._marker.write_text("isolated", encoding="ascii")
        for role in roles:
            self.app.set_model_selection(role, CODEX_ID)

    def test_work_delegation_native_edit_and_single_evaluation_across_retry(self):
        def script(p):
            self.assertTrue(p.thread["ephemeral"])
            self.assertEqual((p.turn["model"], p.turn["effort"]), (MODEL, EFFORT))
            self.assertEqual(p.thread["approvalPolicy"], "never")
            self.assertEqual(p.thread["permissions"], WRITE_PROFILE)
            self.assertEqual(p.thread["runtimeWorkspaceRoots"], [str(p.path)])
            self.assertFalse(p.thread["allowProviderModelFallback"])
            self.assertFalse(p.tools & {"run_command", "terminal", "write_file", "edit_file",
                                        "read_file", "web_search", "create_ticket", "read_environment_method"})
            self.assertTrue({"skill_read", "read_work", "read_version", "search_official_docs",
                             "run_eval", "read_run", "finish"}.issubset(p.tools))
            yield p.event("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 73, "outputTokens": 5}})
            if "You are the Coder." in p.thread["developerInstructions"]:
                self.assertIn("only in the draft", p.input)
                self.assertEqual((p.path / "variant").read_text(), "100")
                (p.path / "variant").write_text("80")
                yield p.tool(1, "run_eval", call_id="eval")
                self.assertTrue(p.responses[1]["success"])
                self.assertEqual(p.value(1)["evidence"]["metrics"]["cost"], 80)
                yield p.event("error", willRetry=True)
                yield p.tool(2, "run_eval", call_id="eval")
                self.assertEqual(p.responses[1], p.responses[2])
                yield p.tool(3, "run_eval", {"remeasure": True}, call_id="eval")
                self.assertFalse(p.responses[3]["success"])
                yield p.tool(4, "finish", {"summary": "Evaluated."})
            elif '"returns"' in p.input:
                yield p.tool(1, "read_work")
                self.assertTrue(p.responses[1]["success"])
                yield p.tool(2, "finish", {"summary": "Reviewed.", "wait_for": "new evidence"})
            else:
                yield p.tool(1, "assign_work", {"role": "coder", "brief": "Change only in the draft."})
                self.assertTrue(p.responses[1]["success"])
                yield p.tool(2, "finish", {"summary": "Delegated."})

        self.start(script)
        self.t.submit(lambda *_: self.fail("A provider was called instead of the chosen executor"))
        detail = self.t.wait()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.t.calls, [])
        self.assertEqual(detail["consumed"]["model_calls"], 3)
        self.assertEqual(len(self.cli), 3)
        self.assertEqual(len(self.app.store.runs(self.t.ticket)), 2)
        self.assertEqual(self.app.store.run(detail["champion_run_id"])["evidence"]["metrics"]["cost"], 80)
        self.assertEqual((self.t.root / "variant").read_text(), "100")
        self.assertTrue(all(p.interrupted and p.started == 1 and p.closed.is_set() and not p.path.exists()
                            for p in self.cli))
        usage = detail["cycles"][-1]["progress"]["model_usage"]
        self.assertEqual(usage["ticket_coder"]["input_tokens"], 73)

    def test_restarted_cli_sees_saved_run_without_replaying_the_conversation(self):
        runs = []

        def script(p):
            if "You are the Coder." not in p.thread["developerInstructions"]:
                if '"returns"' in p.input:
                    yield p.tool(1, "finish", {"summary": "Reviewed.", "wait_for": "new evidence"})
                else:
                    yield p.tool(1, "assign_work", {"role": "coder", "brief": "Evaluate the draft."})
                    yield p.tool(2, "finish", {"summary": "Delegated."})
            elif not runs:
                (p.path / "variant").write_text("82")
                yield p.event("item/completed", item={"type": "agentMessage", "text": "prior assistant text"})
                yield p.tool(1, "run_eval")
                runs.append(p.value(1)["id"])
                raise CodexTransportError("private upstream message")
            else:
                self.assertEqual((p.path / "variant").read_text(), "82")
                facts = json.loads(p.input.split("Recorded inputs for this cycle:\n")[-1].splitlines()[0])
                self.assertEqual(facts["last_receipt"]["id"], runs[0])
                self.assertEqual(facts["last_receipt"]["tool"], "run_eval")
                self.assertNotIn("prior assistant text", p.input)
                self.assertNotIn("private upstream message", p.input)
                yield p.tool(2, "finish", {"summary": "Recovered measurement."})

        self.start(script)
        with patch("ascendfirst.continuation.next_check", return_value=time.time()):
            self.t.submit(lambda *_: self.fail("Unexpected model switch"))
            self.t.wait()
        self.assertEqual(len(self.errors), 1, self.errors)
        self.assertIsInstance(self.errors[0], CodexTransportError)
        self.assertEqual(len(self.app.store.runs(self.t.ticket)), 2)
        self.assertEqual(len(self.cli), 4)

    def test_bound_command_repairs_arguments_and_reads_the_current_coder_draft(self):
        from ascendfirst.eval import ProjectContract

        def script(p):
            self.assertIn("run_in_environment", p.tools)
            self.assertFalse(p.tools & {"run_command", "terminal", "read_environment_method"})
            if "You are the Coder." in p.thread["developerInstructions"]:
                (p.path / "variant").write_text("73")
                yield p.tool(1, "run_in_environment", {"argv": "print something"})
                self.assertFalse(p.responses[1]["success"])
                self.assertEqual(p.value(1)["execution_state"], "not_run")
                yield p.tool(2, "run_in_environment", {"argv": ["ls"], "target_id": "another"})
                self.assertFalse(p.responses[2]["success"])
                args = {"argv": [sys.executable, "-I", "-c", "print(open('variant').read())"]}
                yield p.tool(200, "run_in_environment", args)
                self.assertEqual(p.value(200)["status"], "outside_grant")
                self.assertEqual(self.app.store.query("SELECT id FROM actions WHERE kind='run_command'"), [])
                args["approval_reason"] = "Read the variant with the host launcher."
                yield p.tool(3, "run_in_environment", args, call_id="same-command")
                yield p.tool(4, "run_in_environment", args, call_id="same-command")
                self.assertEqual(p.responses[3], p.responses[4])
                result = p.value(4)
                self.assertEqual(result["status"], "pending", result)
                action = self.app.actions.get(result["receipt_id"])
                self.app.confirm_approval(action["id"], expected_digest=action["digest"])
                yield p.tool(201, "run_in_environment", {"receipt_id": result["receipt_id"]})
                result = p.value(201)
                for step in range(5, 65):
                    if result.get("status") != "running":
                        break
                    time.sleep(.05)
                    yield p.tool(step, "run_in_environment", {"receipt_id": result["receipt_id"]})
                    result = p.value(step)
                self.assertEqual(result["status"], "succeeded", result)
                self.assertEqual(result["stdout"].strip(), "73")
                self.assertEqual(result["execution_location"], "ticket_environment")
                yield p.tool(65, "finish", {"summary": "Observed the new draft. No formal evaluation."})
            elif '"returns"' in p.input:
                yield p.tool(1, "finish", {"summary": "Reviewed.", "wait_for": "new evidence"})
            else:
                yield p.tool(1, "assign_work", {"role": "coder", "brief": "Check variant."})
                yield p.tool(2, "finish", {"summary": "Delegated."})

        self.start(script)
        spec = ProjectContract.load(self.t.root).as_dict()
        spec.pop("root")
        spec["target"] = {"type": "local", "stage_launcher": [sys.executable, "-I", "-c",
                          "import subprocess,sys;sys.exit(subprocess.call(sys.argv[1:]))", "{argv}"]}
        self.app.save_contract(self.t.root, spec)
        self.app.actions.set_policy("unrestricted_turbo", expected_version=self.app.actions.policy()["revision"])
        self.t.submit(lambda *_: self.fail("Unexpected native provider"))
        detail = self.t.wait()
        self.assertEqual(self.errors, [])
        self.assertEqual((self.t.root / "variant").read_text(), "100")
        self.assertEqual(len(self.app.store.query("SELECT id FROM actions WHERE kind='run_command'")), 1)
        self.assertEqual(len(self.app.store.runs(self.t.ticket)), 1)
        self.assertEqual(detail["champion_run_id"], detail["baseline_run_id"])
        self.assertEqual(self.app.store.run(detail["champion_run_id"])["evidence"]["metrics"]["cost"], 100)

    def test_mixed_roles_scoped_permissions_and_bad_calls_are_repairable(self):
        def script(p):
            self.assertEqual(p.thread["permissions"], READ_PROFILE)
            self.assertFalse(p.tools & {"save_version", "deliver", "run_eval", "remeasure_baseline"})
            yield p.tool(1, "run_eval")
            yield p.tool(2, "finish", {"summary": "wrong turn"}, turnId="past")
            yield p.tool(3, "finish", {"summary": ["not a string"]})
            yield {"id": 4, **p.event("item/commandExecution/requestApproval")}
            self.assertTrue(all(not p.responses[i]["success"] for i in (1, 2, 3)))
            self.assertEqual(p.responses[4], {"decision": "decline"})
            yield p.tool(5, "finish", {"summary": "Read-only comparison."})

        self.start(script, ("coder",))

        def planner(facts, messages, role, _):
            self.assertEqual(role, "ticket_planner")
            if "returns" in facts:
                return work.tools(work.finish("Reviewed.", wait_for="more input"))
            return work.tools(work.delegate("Inspect.", read_only=True), work.finish())

        self.t.submit(planner)
        self.t.wait()
        self.assertEqual(self.errors, [])
        self.assertEqual(len(self.cli), 1)
        self.assertEqual(len(self.app.store.runs(self.t.ticket)), 1)

    def test_pause_interrupts_an_active_cli_and_does_not_publish_late_edits(self):
        running = threading.Event()

        def script(p):
            (p.path / "variant").write_text("5")
            running.set()
            while True:
                time.sleep(.01)
                yield None

        self.start(script)
        self.t.submit(lambda *_: self.fail("unexpected provider"))
        self.assertTrue(running.wait(5))
        cli = self.cli[0]
        self.app.pause_ticket(self.t.ticket)
        self.assertTrue(cli.closed.wait(3))
        self.assertTrue(cli.interrupted)
        self.assertEqual((self.t.root / "variant").read_text(), "100")
        self.assertEqual(len(self.app.store.runs(self.t.ticket)), 1)

    def test_foreground_planner_gets_scoped_readers_without_chat_history(self):
        def script(p):
            self.assertEqual(p.thread["permissions"], READ_PROFILE)
            self.assertFalse(p.thread["config"]["features.shell_tool"])
            self.assertEqual(p.thread["config"]["web_search"], "disabled")
            self.assertNotIn("Unrelated chat transcript", p.input)
            self.assertNotIn("Unrelated private goal", p.input)
            self.assertNotIn("create_ticket", p.tools)
            self.assertFalse(list(p.path.iterdir()))
            yield p.tool(1, "read_file", {"path": "kernel.txt"})
            self.assertIn("working original", str(p.value(1)))
            yield p.tool(2, "run_eval")
            self.assertFalse(p.responses[2]["success"])
            yield from p.answer("Checked the original.")

        self.start(script, roles=("planner",), consultation=True)
        reply = consult_ticket(self.t.chat, self.t.ticket, "What is running?")
        self.assertEqual(reply["content"], "Checked the original.")
        self.assertEqual(len(self.cli), 1)
        self.assertEqual(self.t.calls, [])
        self.assertFalse(self.cli[0].interrupted)
        self.assertFalse(self.cli[0].path.exists())

    def _chat(self, goal):
        turn = self.app.submit_chat(goal, project_id=None)["turn_id"]
        end = time.monotonic() + 6
        while time.monotonic() < end:
            row = self.app.store.one("SELECT status FROM turns WHERE id=?", (turn,))
            if row["status"] not in {"pending", "running"}:
                break
            time.sleep(.01)
        self.assertFalse(self.errors)
        self.assertEqual(row["status"], "completed", self.app.store.messages("router"))

    def test_chat_and_side_keep_their_provider_but_use_the_selected_scratch_coder(self):
        def script(p):
            self.assertNotIn("run_eval", p.tools)
            self.assertNotIn("create_ticket", p.tools)
            if p.thread["permissions"] == READ_PROFILE:
                self.assertEqual(p.thread["config"]["web_search"], "disabled")
                self.assertNotIn("write_file", p.tools)
                yield from p.answer("Checked the reference.")
            else:
                self.assertIn("Write one file", p.input)
                self.assertNotIn("run_command", p.tools)
                (p.path / "hello.py").write_text("print(1)", encoding="utf-8")
                yield from p.answer("File saved.")

        self.start(script, roles=("coder",))
        self.app.providers.save({"id": "ordinary", "model": "ordinary", "base_url": "http://127.0.0.1:1/v1"})
        self.app.set_model_selection("main", "ordinary")
        provider_calls = []
        receipts = []

        def route(messages, *, model_id, purpose, **_):
            provider_calls.append((model_id, purpose))
            if messages[-1]["role"] == "tool":
                receipts.append(json.loads(messages[-1]["content"]))
                return {"content": "Done."}
            if purpose == "side_chat":
                return work.tools(("delegate_coder", {"goal": "Review the reference."}))
            return work.tools(("delegate", {"outcome": "temporary_reply", "brief": "Write one file."}))

        self.app.providers.complete = route
        self._chat("Write a Python script.")
        self.assertTrue((self.app.default_workspace / "hello.py").exists(), (receipts, provider_calls, self.errors))
        self.assertEqual((self.app.default_workspace / "hello.py").read_text(), "print(1)")
        self.assertIn("hello.py", receipts[0]["copy_files"])
        side = SideSession("side", "owner", model_id="ordinary")
        result = side.run(self.app, "Ask the Coder for a quick review.")
        self.assertEqual(result["content"], "Done.")
        self.assertIn("Checked the reference.", str(receipts[1]))
        self.assertEqual(provider_calls, [("ordinary", "main_chat")] * 2 + [("ordinary", "side_chat")] * 2)
        self.assertEqual(len(self.cli), 2)
        self.assertFalse(self.app.store.query("SELECT id FROM tickets"))

    def test_intake_can_repair_a_contract_and_start_one_host_ticket(self):
        goal = "确认这份示例的读数是 3，给我验收结果。"

        def script(p):
            self.assertIn("create_ticket", p.tools)
            self.assertNotIn("run_command", p.tools)
            self.assertIn(goal, p.input)
            self.assertNotIn("unrelated private conversation", p.input)
            self.assertEqual((p.path / "source.txt").read_text(), "3")
            yield p.tool(1, "create_ticket", {"contract": {"writable": ["source.txt"], "stages": [
                {"name": "existing", "command": ["{python}", "-c", "pass"], "verify": True}]}})
            self.assertFalse(p.responses[1]["success"])
            self.assertIn("missing_report_channel", str(p.responses[1]))
            self.assertFalse(self.app.store.tickets())
            check = "def check(source_dir, work_dir): return (source_dir/'source.txt').read_text().strip() == '3'"
            yield p.tool(2, "create_ticket", {"contract": {"writable": [], "python_check": check},
                                             "options": {"criteria": {"initial": {"op": "verified"}}}})
            yield from p.answer("已交给工作台验收。")

        self.start(script, roles=("coder",))
        self.app.providers.save({"id": "ordinary", "model": "ordinary", "base_url": "http://127.0.0.1:1/v1"})
        self.app.set_model_selection("main", "ordinary")
        root = self.t.home / "unconfigured"
        root.mkdir()
        (root / "source.txt").write_text("3")
        project = self.app.store.save_project({"root": str(root), "name": "local"})
        answers = iter([{"content": "unrelated private conversation"},
                        work.tools(("delegate", {"outcome": "verified_delivery"})), {"content": "已接手。"}])

        def route(messages, *, model_id, purpose, **_):
            self.assertEqual((model_id, purpose), ("ordinary", "main_chat"))
            return next(answers)

        self.app.providers.complete = route
        self.app.route("A previous turn", project_id=project["id"])
        result = self.app.route(goal, project_id=project["id"])
        self.assertFalse(self.errors)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.cli), 1)
        created, = self.app.store.tickets()
        self.t.ticket = created["id"]
        self.t.wait(expected="delivered")
        self.assertEqual(len(self.app.store.runs(created["id"])), 1)

    def test_unconfirmed_or_broader_sandbox_stops_before_sending_work(self):
        self.start(lambda _: self.fail("No model input is allowed before the checks"),
                   roles=("planner",), consultation=True)
        original = Process.call

        def changed(process, method, params, **kwargs):
            reply = original(process, method, params, **kwargs)
            if method == "thread/start":
                change(reply)
            return reply

        for change in (lambda r: r["sandbox"].pop("networkAccess"),
                       lambda r: r["sandbox"].update(networkAccess=True),
                       lambda r: r["sandbox"].update(writableRoots=["other"]),
                       lambda r: r.update(activePermissionProfile={"id": "other"}),
                       lambda r: r.update(approvalPolicy="on-request"),
                       lambda r: r.update(runtimeWorkspaceRoots=[])):
            with self.subTest(change=change), patch.object(Process, "call", changed):
                with self.assertRaises(ProviderError) as raised:
                    consult_ticket(self.t.chat, self.t.ticket, "Read the original")
                self.assertEqual(raised.exception.code, "codex_thread_mismatch")
                self.assertEqual(self.cli[-1].started, 0)
                self.assertTrue(self.cli[-1].closed.is_set())

    def test_connection_change_aborts_a_live_tool_request(self):
        def script(p):
            self.app.codex.disconnect()
            yield p.tool(1, "read_file", {"path": "kernel.txt"})

        self.start(script, roles=("planner",), consultation=True)
        with self.assertRaises(ProviderError) as raised:
            consult_ticket(self.t.chat, self.t.ticket, "Read the original")
        self.assertEqual(raised.exception.code, "codex_disconnected")
        self.assertTrue(self.cli[0].interrupted)
        self.assertEqual(self.cli[0].responses, {})


if __name__ == "__main__":
    unittest.main()
