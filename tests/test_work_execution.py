from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from threading import BoundedSemaphore, Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.feedback import ToolProblem
from ascendfirst.runtime import Runtime
from ascendfirst.store import Store, new_id, now
from ascendfirst.tickets import Tickets
from ascendfirst.work_execution import WORK_TOOL_INVOCATION, _work_scope, close_execution, execution_tools


PLATFORM_CLIENT = """\
from hashlib import sha256
import json
from pathlib import Path
import sys
import time

directory, operation, job_id, *options = sys.argv[1:]
jobs = Path(directory)
request_path = jobs / (job_id + ".request.json")
result_path = jobs / (job_id + ".result.json")
if operation == "submit":
    with (jobs / (job_id + ".submissions")).open("a", encoding="utf-8") as attempts:
        attempts.write("submitted\\n")
    request = {"job_id": job_id, "input": "fixture workload", "status": "queued"}
    try:
        with request_path.open("x", encoding="utf-8") as handle:
            json.dump(request, handle)
    except FileExistsError:
        request = json.loads(request_path.read_text(encoding="utf-8"))
    if options == ["lose-reply"]:
        time.sleep(5)
    print(json.dumps(request))
elif operation == "complete":
    request = json.loads(request_path.read_text(encoding="utf-8"))
    result = {"job_id": job_id, "status": "completed",
              "input_sha256": sha256(request["input"].encode()).hexdigest(),
              "result": request["input"].upper()}
    staged = result_path.with_suffix(".tmp")
    staged.write_text(json.dumps(result), encoding="utf-8")
    staged.replace(result_path)
else:
    record = result_path if result_path.is_file() else request_path
    print(record.read_text(encoding="utf-8"))
"""


class FakeTerminal:
    def __init__(self, command, cwd):
        self.command = command
        self.cwd = Path(cwd)
        self.running = True
        self.expired = False
        self.inputs = []

    def exchange(self, text, wait_ms, *, page_bytes):
        if text:
            self.inputs.append(text)
        return {"stdout": "fixture output", "stderr": "", "exit_code": None, "running": self.running}

    def close(self):
        self.running = False
        self.expired = True


class WorkExecutionFixture(unittest.TestCase):
    target = None

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        (self.project / "kernel.py").write_text("original", encoding="utf-8")
        (self.project / "verify.py").write_text("trusted verifier", encoding="utf-8")
        (self.project / "sealed.bin").write_bytes(b"\xff\xfe")
        queue = patch.object(Tickets, "_queue_head", return_value=None)
        queue.start()
        self.addCleanup(queue.stop)
        self.runtime = Runtime(root / "state", enable_terminal=True)
        self.addCleanup(self.runtime.close)
        contract = {"name": "Work test", "writable": ["kernel.py"],
                    "trusted_execution": ["verify.py", "sealed.bin", "ascendfirst.json"],
                    "stages": {"build": {"command": ["{python}", "-c", "pass"]}}}
        if self.target is not None:
            contract["target"] = self.target
        project = self.runtime.save_contract(self.project, contract)["project"]
        self.ticket = self.runtime.create_ticket(project["id"], "Verify the isolated work execution path")["id"]
        self.runtime.store.write("UPDATE tickets SET status='running' WHERE id=?", (self.ticket,))
        self.runtime.actions.set_policy("confirm", expected_version=0)

    def actor(self, role, *, read_only=False, deadline_at=None):
        identity, session = new_id(), new_id()
        self.runtime.store.write("""INSERT INTO work_items(id,ticket_id,role,read_only,status,input_cut,attempt_no,
                                  generation,session_id,brief,context,result,created_at,updated_at)
                                  VALUES(?,?,?,?,'running',0,1,1,?,'test','{}','{}',?,?)""",
                                 (identity, self.ticket, role, int(read_only), session, now(), now()))
        root = self.runtime.store.state_dir / "tickets" / self.ticket / "work" / identity / "draft"
        root.mkdir(parents=True)
        (root / "kernel.py").write_text(role, encoding="utf-8")
        (root / "verify.py").write_text("trusted verifier", encoding="utf-8")
        (root / "sealed.bin").write_bytes((self.project / "sealed.bin").read_bytes())
        (root / "ascendfirst.json").write_bytes((self.project / "ascendfirst.json").read_bytes())
        return SimpleNamespace(runtime=self.runtime, ticket_id=self.ticket, work_id=identity, role=role,
                               session_id=session, root=root, attempt_no=1, input_cut=0, generation=1,
                               deadline_at=deadline_at, read_only=read_only, pending=[],
                               _active=lambda: self.runtime.store.ticket(self.ticket))

    @staticmethod
    def tool(actor, name="run_command"):
        return next(spec.handler for spec in execution_tools(actor) if spec.schema["name"] == name)

    @staticmethod
    def invoke(invocation, handler, **arguments):
        token = WORK_TOOL_INVOCATION.set(invocation)
        try:
            return handler(**arguments)
        finally:
            WORK_TOOL_INVOCATION.reset(token)

    def confirm(self, receipt, allow=True):
        action = self.runtime.actions.get(receipt["receipt_id"])
        return self.runtime.confirm_approval(action["id"], allow, expected_digest=action["digest"])

    def set_mode(self, mode):
        self.runtime.actions.set_policy(mode, expected_version=self.runtime.actions.policy()["revision"])

    def advance_slice(self):
        store = self.runtime.store
        with store.transaction() as db:
            ticket = store.ticket(self.ticket, db=db)
            db.execute("UPDATE cycles SET status='completed' WHERE ticket_id=? AND attempt_no=?",
                       (self.ticket, ticket["attempt_no"]))
            return store.advance_attempt(self.ticket, status="running", db=db)["attempt_no"]

    def reclaim(self, actor, attempt):
        self.runtime.store.write("UPDATE work_items SET status='running',generation=generation+1,attempt_no=? WHERE id=?",
                                 (attempt, actor.work_id))
        actor.attempt_no = attempt
        actor.generation += 1

    def fixture_command(self, command, cwd, timeout, *, cancel):
        self.assertFalse(cancel())
        self.assertNotEqual(cwd, str(self.project))
        self.assertEqual((Path(cwd) / "verify.py").read_text(encoding="utf-8"), "trusted verifier")
        self.assertFalse((Path(cwd) / "sealed.bin").exists())
        self.assertFalse((Path(cwd) / "ascendfirst.json").exists())
        (Path(cwd) / "verify.py").write_text("scratch verifier", encoding="utf-8")
        content = (Path(cwd) / "kernel.py").read_text(encoding="utf-8")
        (Path(cwd) / "kernel.py").write_text("changed by fixture", encoding="utf-8")
        return {"stdout": content, "stderr": "", "exit_code": 0}

class WorkExecutionTests(WorkExecutionFixture):
    def test_work_measurements_retain_receipt_scope_and_never_increment_evaluation_budget(self):
        self.set_mode("unrestricted_turbo")
        output = json.dumps({"metrics": {"score": 3.5}, "metric_units": {"score": "points"},
                             "comparison_context": {"inputs": [91], "token": "hidden"}})
        with patch("ascendfirst.work_execution.run_command",
                   return_value={"stdout": output, "stderr": "", "exit_code": 0}) as launch:
            owner, other = self.actor("coder"), self.actor("planner")
            sent = self.tool(owner)(command="fixture")
            query = self.runtime.work_execution.measurements
            rows = query(owner, owner.work_id, 0)["measurements"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["receipt_id"], sent["receipt_id"])
            self.assertEqual(rows[0]["measurement"]["metrics"], {"score": 3.5})
            self.assertNotIn("hidden", json.dumps(rows))
            self.assertEqual(query(other, owner.work_id, 0)["measurements"], [])
            with self.assertRaises(ToolProblem):
                self.tool(other)(receipt_id=sent["receipt_id"])
            self.assertEqual(self.tool(owner)(receipt_id=sent["receipt_id"])["stdout"], output)
            self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.runtime.store.runs(self.ticket), [])
        self.assertIsNone(self.runtime.ticket(self.ticket)["champion_run_id"])

    def test_reading_a_delayed_measurement_acknowledges_only_that_command(self):
        self.set_mode("unrestricted_turbo")
        actor = self.actor("planner")
        entered, release, notified = Event(), Event(), Event()

        def run(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return {"exit_code": 0, "stdout": '{"metrics":{"cost":4}}'}

        query = self.runtime.work_execution.measurements
        with (patch("ascendfirst.work_execution.run_command", side_effect=run) as launch,
              patch.object(self.runtime, "_wake_work", side_effect=lambda _: notified.set())):
            try:
                action = self.invoke(("turn", 1, 0), self.tool(actor), command="trial")
                self.assertTrue(entered.wait(5))
                identifier = action["receipt_id"]
                page = query(actor, actor.work_id, 0)
                self.assertEqual(page["measurements"], [])
                self.assertEqual(page["unread_commands"], [{"receipt_id": identifier, "status": "running"}])
                self.assertEqual(actor.pending, [identifier])
            finally:
                release.set()
            self.assertTrue(notified.wait(5))
            self.assertEqual(query(actor, actor.work_id, 1)["measurements"], [])
            self.assertEqual(actor.pending, [identifier])
            returned = query(actor, actor.work_id, 0)
            self.assertNotIn("unread_commands", returned)
            self.assertEqual(returned["measurements"][0]["receipt_id"], identifier)
            self.assertEqual(actor.pending, [])
            self.assertEqual(self.tool(actor)(receipt_id=identifier)["measurement"]["metrics"], {"cost": 4})
            self.assertEqual(launch.call_count, 1)

    def test_same_explicit_host_permission_for_planner_and_coder(self):
        self.set_mode("unrestricted_turbo")
        with patch("ascendfirst.work_execution.run_command", side_effect=self.fixture_command) as launch:
            for role in ("planner", "coder"):
                actor = self.actor(role)
                receipt = self.tool(actor)(command="fixture")
                self.assertEqual(receipt["status"], "succeeded", receipt)
                self.assertEqual(receipt["stdout"], role)
                self.assertEqual((actor.root / "kernel.py").read_text(encoding="utf-8"), role)
                self.assertEqual((actor.root / "verify.py").read_text(encoding="utf-8"), "trusted verifier")
                self.assertEqual(self.tool(actor)(receipt_id=receipt["receipt_id"]), receipt)
            self.assertEqual(launch.call_count, 2)
        self.assertEqual((self.project / "kernel.py").read_text(encoding="utf-8"), "original")
        self.assertEqual((self.project / "verify.py").read_text(encoding="utf-8"), "trusted verifier")
        self.assertEqual(self.runtime.store.runs(self.ticket), [])

    def test_same_command_can_be_pending_for_two_distinct_draft_snapshots(self):
        planner, coder, duplicate = self.actor("planner"), self.actor("coder"), self.actor("coder")
        first = self.tool(coder)(command="fixture")
        independent = self.tool(planner)(command="fixture")
        self.assertEqual((first["status"], independent["status"]), ("pending", "pending"))
        self.assertNotEqual(first["receipt_id"], independent["receipt_id"])
        blocked = self.tool(duplicate)(command="fixture")
        self.assertEqual(blocked["status"], "previous_execution_unresolved")
        self.assertEqual(blocked["previous_work_id"], coder.work_id)
        self.assertEqual(blocked["previous_receipt_id"], first["receipt_id"])
        self.assertEqual(blocked["previous_status"], "pending")
        with self.assertRaises(ToolProblem) as unavailable:
            self.tool(duplicate)(receipt_id=blocked["previous_receipt_id"], stream="stdout")
        self.assertEqual(unavailable.exception.code, "receipt_unavailable")
        with patch("ascendfirst.work_execution.run_command", side_effect=self.fixture_command):
            self.assertEqual(self.confirm(first)["result"]["stdout"], "coder")
            self.assertEqual(self.confirm(independent)["result"]["stdout"], "planner")

    def test_rejected_command_cannot_be_started_by_another_role_after_policy_change(self):
        first = self.actor("coder")
        other = self.actor("planner")
        proposal = self.tool(first)(command="fixture")
        self.confirm(proposal, False)
        self.set_mode("unrestricted_turbo")
        with patch("ascendfirst.work_execution.run_command") as launch:
            receipt = self.tool(other)(command="fixture")
            self.assertEqual(receipt["status"], "previous_request_rejected")
            self.assertNotIn("previous_receipt_id", receipt)
            self.assertNotIn("previous_work_id", receipt)
        launch.assert_not_called()

    def test_host_command_timeout_is_explicit_or_bounded_by_the_ticket_deadline(self):
        self.set_mode("unrestricted_turbo")
        without_deadline = self.tool(self.actor("planner"))
        before_deadline = self.tool(self.actor("coder", deadline_at=time.time() + 240))
        result = {"stdout": "fixture", "stderr": "", "exit_code": 0}
        with patch("ascendfirst.work_execution.run_command", return_value=result) as launch:
            self.assertEqual(without_deadline(command="default compile")["status"], "succeeded")
            self.assertEqual(without_deadline(command="custom compile", timeout=180)["status"], "succeeded")
            self.assertEqual(before_deadline(command="compile within deadline")["status"], "succeeded")
            self.assertEqual(before_deadline(command="shorter than deadline", timeout=120)["status"], "succeeded")
        defaults, explicit, remaining, earlier = [call.args[2] for call in launch.call_args_list]
        self.assertIsNone(defaults)
        self.assertEqual((explicit, earlier), (180, 120))
        self.assertTrue(60 < remaining <= 240)

    def test_eval_grant_does_not_allow_host_command_and_denial_is_deduplicated(self):
        self.set_mode("project_turbo")
        actor = self.actor("coder")
        command = self.tool(actor)
        with patch("ascendfirst.work_execution.run_command") as launch:
            outside = command(command="fixture")
            self.assertEqual((outside["status"], outside["execution_state"]), ("outside_grant", "not_run"))
            self.assertFalse(self.runtime.actions.list("pending"))
            offered = command(command="fixture", approval_reason="Required diagnostic is unavailable in evaluation")
            self.assertEqual(offered["status"], "pending")
            self.assertEqual(offered["execution_state"], "not_run")
            self.assertIn("receipt_id", offered["next_step"])
            self.assertEqual(self.confirm(offered, False)["approval"]["status"], "rejected")
            (actor.root / "kernel.py").write_text("edited after rejection", encoding="utf-8")
            rejected = command(command="fixture", timeout=90, approval_reason="rephrased")
            self.assertEqual(rejected["receipt_id"], offered["receipt_id"])
            self.assertEqual((rejected["status"], rejected["execution_state"]), ("rejected", "not_run"))
            independent = self.tool(self.actor("planner"))(command="fixture")
            self.assertEqual(independent["status"], "previous_request_rejected")
            self.assertEqual(independent["execution_state"], "not_run")
            launch.assert_not_called()
        self.assertEqual(len([action for action in self.runtime.actions.list() if action["kind"] == "run_command"]), 1)

    def test_new_call_can_repeat_known_command_without_replaying_an_unknown_effect(self):
        self.set_mode("unrestricted_turbo")
        actor = self.actor("coder")
        command = self.tool(actor)
        unknown = {"stdout": "", "stderr": "", "exit_code": None, "timed_out": True}
        exited = {"stdout": "", "stderr": "check failed", "exit_code": 2}
        with patch("ascendfirst.work_execution.run_command", side_effect=[{
                "stdout": "checked", "stderr": "", "exit_code": 0}, exited, unknown]) as launch:
            first = self.invoke(("turn", 1, 0), command, command="fixture")
            self.assertEqual(first["status"], "succeeded")
            self.assertEqual(self.invoke(("turn", 1, 0), command, command="fixture"), first)
            second = command(command="fixture")
            self.assertNotEqual(second["receipt_id"], first["receipt_id"])
            self.assertEqual((second["status"], second["exit_code"]), ("failed", 2))
            third = self.invoke(("turn", 2, 0), command, command="fixture")
            self.assertNotEqual(third["receipt_id"], second["receipt_id"])
            self.assertEqual(third["status"], "unknown")
            self.assertEqual(third["execution_state"], "unknown")
            self.assertIn("external job", third["next_step"])
            (actor.root / "kernel.py").write_text("second edit", encoding="utf-8")
            self.assertEqual(command(command="fixture")["receipt_id"], third["receipt_id"])
            self.assertEqual(launch.call_count, 3)

    def test_repeat_observing_running_command_keeps_its_receipt_on_replay(self):
        self.set_mode("unrestricted_turbo")
        command = self.tool(self.actor("coder"))
        entered, finish = Event(), Event()

        def run(*args, **kwargs):
            entered.set()
            self.assertTrue(finish.wait(5))
            return {"stdout": "done", "stderr": "", "exit_code": 0}

        with (patch("ascendfirst.work_execution._COMMAND_INLINE_WAIT", 5),
              patch("ascendfirst.work_execution.run_command", side_effect=run) as launch,
              ThreadPoolExecutor() as pool):
            first = pool.submit(self.invoke, ("turn", 1, 0), command, command="fixture")
            try:
                self.assertTrue(entered.wait(5))
                running = self.invoke(("turn", 2, 0), command, command="fixture")
                self.assertEqual(running["status"], "running")
            finally:
                finish.set()
            completed = first.result(timeout=5)
            self.assertEqual(running["receipt_id"], completed["receipt_id"])
            self.assertEqual(self.invoke(("turn", 2, 0), command, command="fixture"), completed)
            self.assertNotEqual(self.invoke(("turn", 3, 0), command, command="fixture")["receipt_id"],
                                completed["receipt_id"])
            self.assertEqual(launch.call_count, 2)

    def test_detached_command_leaves_a_running_receipt_and_wakes_on_completion(self):
        self.set_mode("unrestricted_turbo")
        actor = self.actor("coder")
        command = self.tool(actor)
        entered, release, notified = Event(), Event(), Event()

        def run(arguments, cwd, timeout, *, cancel):
            if arguments == "long fixture":
                self.assertIsNone(timeout)
                entered.set()
                self.assertTrue(release.wait(5))
                self.assertFalse(cancel())
            return {"stdout": arguments, "exit_code": 0}

        def wake(action):
            if action["params"]["command"] == "long fixture":
                notified.set()

        with (patch("ascendfirst.work_execution.run_command", side_effect=run) as launch,
              patch.object(self.runtime, "_wake_work", side_effect=wake)):
            try:
                running = self.invoke(("turn", 1, 0), command, command="long fixture")
                self.assertTrue(entered.wait(5))
                self.assertEqual(running["status"], "running")
                self.assertTrue(running["background_work_command"])
                self.assertEqual(running["receipt_id"], self.invoke(("turn", 1, 0), command,
                                                                    command="long fixture")["receipt_id"])
                second = self.tool(self.actor("planner"))
                short = self.invoke(("another", 1, 0), second, command="short fixture")
                self.assertEqual(short["status"], "succeeded")
                self.assertNotIn("background_work_command", short)
                self.runtime.store.write("UPDATE tickets SET status='queued' WHERE id=?", (self.ticket,))
                self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
            finally:
                release.set()
            self.assertTrue(notified.wait(5))
            saved = self.runtime.actions.get(running["receipt_id"])
            self.assertEqual((saved["status"], saved["receipt"]["stdout"]), ("succeeded", "long fixture"))
            self.assertEqual(launch.call_count, 2)

    def test_detached_command_rechecks_policy_until_it_settles(self):
        self.set_mode("unrestricted_turbo")
        command = self.tool(self.actor("coder"))
        release, notified = Event(), Event()

        def run(*args, cancel):
            self.assertTrue(release.wait(5))
            self.assertTrue(cancel())
            return {"exit_code": None, "cancelled": True}

        with (patch("ascendfirst.work_execution.run_command", side_effect=run),
              patch.object(self.runtime, "_wake_work", side_effect=lambda _: notified.set())):
            try:
                running = self.invoke(("turn", 1, 0), command, command="fixture")
                self.assertEqual(running["status"], "running")
                self.set_mode("confirm")
            finally:
                release.set()
            self.assertTrue(notified.wait(5))
            saved = self.runtime.actions.get(running["receipt_id"])
            self.assertEqual(saved["status"], "unknown")
            self.assertTrue(saved["receipt"]["cancelled"])

    def test_full_background_pool_returns_a_repeatable_not_started_receipt(self):
        self.set_mode("unrestricted_turbo")
        command = self.tool(self.actor("coder"))
        occupied = BoundedSemaphore(1)
        occupied.acquire()
        with (patch.object(self.runtime.work_execution, "_command_slots", occupied),
              patch("ascendfirst.work_execution.run_command", return_value={"exit_code": 0}) as launch):
            refused = self.invoke(("turn", 1, 0), command, command="fixture")
            self.assertEqual((refused["status"], refused["started"], refused["execution_state"]),
                             ("failed", False, "not_run"))
            self.assertTrue(refused["capacity_wait"])
            launch.assert_not_called()
            occupied.release()
            self.assertEqual(self.invoke(("turn", 1, 0), command, command="fixture"), refused)
            accepted = self.invoke(("turn", 2, 0), command, command="fixture")
            self.assertEqual(accepted["status"], "succeeded")
            self.assertNotEqual(accepted["receipt_id"], refused["receipt_id"])
            launch.assert_called_once()

    def test_shutdown_settles_detached_active_and_queued_commands_without_notifying(self):
        self.set_mode("unrestricted_turbo")
        execution = self.runtime.work_execution
        state_dir = self.runtime.state_dir
        entered = Event()

        def run(*args, cancel):
            entered.set()
            deadline = time.monotonic() + 5
            while not cancel() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(cancel())
            return {"exit_code": None, "cancelled": True}

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(execution, "_commands", pool),
              patch("ascendfirst.work_execution.run_command", side_effect=run) as launch,
              patch.object(self.runtime, "_wake_work") as wake):
            try:
                first = self.invoke(("first", 1, 0), self.tool(self.actor("coder")), command="first fixture")
                self.assertTrue(entered.wait(5))
                second = self.invoke(("second", 1, 0), self.tool(self.actor("planner")), command="second fixture")
                self.assertEqual((first["status"], second["status"]), ("running", "running"))
            finally:
                self.runtime.close()
            launch.assert_called_once()
            wake.assert_not_called()
        saved = Store(state_dir)
        self.addCleanup(saved.close)
        active = saved.one("SELECT status,receipt FROM actions WHERE id=?", (first["receipt_id"],))
        queued = saved.one("SELECT status,receipt FROM actions WHERE id=?", (second["receipt_id"],))
        self.assertEqual(active["status"], "unknown")
        self.assertTrue(json.loads(active["receipt"])["cancelled"])
        self.assertEqual(queued["status"], "failed")
        self.assertFalse(json.loads(queued["receipt"])["started"])

    def test_saved_output_pages_continue_from_preview_without_relaunch_or_cross_work_access(self):
        self.set_mode("unrestricted_turbo")
        actor = self.actor("coder")
        command, other = self.tool(actor), self.tool(self.actor("planner"))
        stdout = '输出 "quoted"\n\t\\\n' * 850
        stderr = "diagnostic 零一二\n" * 900
        result = {"stdout": stdout, "stderr": stderr, "exit_code": 7}
        with patch("ascendfirst.work_execution.run_command", return_value=result) as launch:
            receipt = command(command="fixture")
            receipt_id = receipt["receipt_id"]
            self.assertEqual((receipt["status"], receipt["execution_state"], receipt["exit_code"]),
                             ("failed", "applied", 7))
            self.assertIn("stderr", receipt["next_step"])
            self.assertEqual(command(receipt_id=receipt_id), receipt)
            actor.pending.append(receipt_id)
            for stream, expected in (("stdout", stdout), ("stderr", stderr)):
                with self.subTest(stream=stream):
                    parts = [receipt[stream]]
                    self.assertLess(len(parts[0]), len(expected))
                    self.assertEqual(receipt[f"{stream}_chars"], len(expected))
                    offset = receipt[f"{stream}_next_offset"]
                    self.assertEqual(len(parts[0]), offset)
                    for _ in range(100):
                        page = command(receipt_id=receipt_id, stream=stream, offset=offset)
                        self.assertEqual((page["offset"], page["stream"], page["chars"]), (offset, stream, len(expected)))
                        self.assertTrue(page["content"])
                        parts.append(page["content"])
                        if page["next_offset"] is None:
                            break
                        self.assertEqual(page["next_offset"], offset + len(page["content"]))
                        offset = page["next_offset"]
                    self.assertEqual("".join(parts), expected)
                    self.assertEqual(command(receipt_id=receipt_id, stream=stream)["offset"], 0)
                    with self.assertRaises(ToolProblem) as outside:
                        command(receipt_id=receipt_id, stream=stream, offset=len(expected) + 1)
                    self.assertEqual(outside.exception.details["chars"], len(expected))
            with self.assertRaisesRegex(ToolProblem, "No command receipt"):
                other(receipt_id=receipt_id, stream="stdout", offset=0)
            self.assertEqual(actor.pending, [])
            self.assertEqual(launch.call_count, 1)
        saved = self.runtime.actions.get(receipt_id)["receipt"]
        self.assertEqual((saved["stdout"], saved["stderr"]), (stdout, stderr))

    def test_invalid_argument_combinations_never_propose_a_command_or_touch_a_terminal(self):
        actor = self.actor("coder")
        command, terminal = self.tool(actor), self.tool(actor, "terminal")
        missing = new_id()
        with (patch.object(self.runtime, "request_approval") as request,
              patch.object(self.runtime.work_execution.terminals, "adopt") as adopt):
            for arguments in ({"command": "fixture", "receipt_id": missing}, {"receipt_id": missing, "timeout": 3},
                              {"receipt_id": missing, "offset": 0}, {"command": "fixture", "stream": "stdout"},
                              {"receipt_id": missing, "stream": "file"}, {"receipt_id": missing, "stream": "stdout", "offset": -1},
                              {"command": "fixture", "timeout": 10**1000}):
                with self.subTest(arguments=arguments), self.assertRaises(ToolProblem) as error:
                    command(**arguments)
                self.assertEqual(error.exception.details["execution_state"], "not_run")
                self.assertTrue(error.exception.next_step)
            for operation, arguments in (("start", {"session_id": missing}), ("write", {"session_id": missing}),
                                        ("read", {"session_id": missing, "text": "extra"}), ("list", {"command": "fixture"}),
                                        ("close", {"session_id": missing, "wait_ms": -1}), ("bogus", {})):
                with self.subTest(operation=operation), self.assertRaises(ToolProblem) as error:
                    terminal(operation, **arguments)
                self.assertEqual(error.exception.details["execution_state"], "not_run")
                self.assertTrue(error.exception.next_step)
            request.assert_not_called()
            adopt.assert_not_called()

    def test_failure_before_launch_has_a_distinct_receipt_from_execution_failure(self):
        self.set_mode("unrestricted_turbo")
        command = self.tool(self.actor("coder"))
        with (patch.object(self.runtime.work_execution, "_copy", side_effect=PermissionError("Draft permission changed")),
              patch("ascendfirst.work_execution.run_command") as launch):
            receipt = command(command="fixture")
            self.assertEqual((receipt["status"], receipt["execution_state"], receipt["started"]),
                             ("failed", "not_run", False))
            self.assertIn("launch", receipt["next_step"])
            launch.assert_not_called()

    def test_cancelled_work_pending_approval_does_not_block_a_current_work(self):
        old, current = self.actor("coder"), self.actor("planner")
        offer = self.tool(old)(command="fixture")
        self.assertEqual(offer["status"], "pending")
        self.runtime.store.write("UPDATE work_items SET status='cancelled' WHERE id=?", (old.work_id,))
        fresh = self.tool(current)(command="fixture")
        self.assertEqual(fresh["status"], "pending")
        self.assertNotEqual(fresh["receipt_id"], offer["receipt_id"])
        with self.assertRaises(ActionConflict):
            self.confirm(offer)
        self.assertEqual(self.runtime.actions.get(offer["receipt_id"])["status"], "expired")
        self.assertEqual(self.runtime.actions.get(fresh["receipt_id"])["status"], "pending")

    def test_late_exact_approval_runs_in_waiting_work_and_resumed_session_can_query(self):
        actor = self.actor("planner")
        command = self.tool(actor)
        with patch("ascendfirst.work_execution.run_command", side_effect=self.fixture_command) as launch:
            offered = command(command="fixture")
            self.assertEqual(offered["status"], "pending")
            launch.assert_not_called()
            close_execution(actor)
            self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
            applied = self.confirm(offered)
            self.assertEqual(applied["approval"]["status"], "succeeded", applied["result"])
            self.runtime.store.write("UPDATE work_items SET status='running',generation=2 WHERE id=?", (actor.work_id,))
            actor.generation = 2
            self.assertEqual(command(receipt_id=offered["receipt_id"])["stdout"], "planner")
            retry = command(command="fixture")
            self.assertEqual(retry["status"], "pending")
            self.assertNotEqual(retry["receipt_id"], offered["receipt_id"])
            self.assertEqual(launch.call_count, 1)

    def test_waiting_approval_survives_independent_work_on_later_slices(self):
        current, independent = self.actor("planner"), self.actor("coder")
        command = self.tool(current)
        with patch("ascendfirst.work_execution.run_command", side_effect=self.fixture_command) as launch:
            waiting = command(command="fixture awaiting approval")
            self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (current.work_id,))
            close_execution(current)
            self.reclaim(independent, self.advance_slice())
            other = self.tool(independent)(command="different fixture")
            self.assertEqual(self.confirm(other)["approval"]["status"], "succeeded")
            self.assertEqual(self.runtime.actions.get(waiting["receipt_id"])["status"], "pending")
            latest = self.advance_slice()
            row = self.runtime.store.one("SELECT attempt_no,generation FROM work_items WHERE id=?", (current.work_id,))
            self.assertEqual(row, {"attempt_no": 1, "generation": 1})
            approved = self.confirm(waiting)
            self.assertEqual(approved["approval"]["status"], "succeeded", approved["result"])
            self.reclaim(current, latest)
            current.pending.clear()
            self.runtime.store.write("UPDATE work_items SET result=? WHERE id=?",
                                     (json.dumps({"command_receipts": [waiting["receipt_id"]]}), current.work_id))
            handed_off = self.invoke(("resumed turn", 1, 0), command, command="fixture awaiting approval")
            self.assertEqual(handed_off["receipt_id"], waiting["receipt_id"])
            result = command(receipt_id=waiting["receipt_id"])
            self.assertEqual(result["stdout"], "planner")
            self.assertEqual(self.invoke(("resumed turn", 1, 0), command, command="fixture awaiting approval"), result)
            retry = self.invoke(("resumed turn", 2, 0), command, command="fixture awaiting approval")
            self.assertEqual(retry["status"], "pending")
            self.assertNotEqual(retry["receipt_id"], waiting["receipt_id"])
            self.assertEqual(launch.call_count, 2)

    def test_cross_slice_approval_cannot_use_changed_budget_or_new_input(self):
        actor = self.actor("coder")
        command = self.tool(actor)
        with patch("ascendfirst.work_execution.run_command") as launch:
            waiting = command(command="fixture budget")
            self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
            latest = self.advance_slice()
            ticket = self.runtime.store.ticket(self.ticket)
            original = json.dumps(ticket["spec"])
            budget = ticket["spec"]["execution_grant"]["budget_grant"]
            budget["max_evals"] = budget.get("max_evals", 0) + 1
            self.runtime.store.write("UPDATE tickets SET spec=? WHERE id=?", (json.dumps(ticket["spec"]), self.ticket))
            with self.assertRaisesRegex(ActionConflict, "budget authorization changed"):
                self.confirm(waiting)

            self.runtime.store.write("UPDATE tickets SET spec=? WHERE id=?", (original, self.ticket))
            self.reclaim(actor, latest)
            waiting = command(command="fixture new input")
            self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
            self.advance_slice()
            # Record a new cut before the next scheduler claim observes it.
            self.runtime.store.add_input(self.ticket, ticket["grant_id"], "steer", {"message": "New direction"})
            with self.assertRaisesRegex(ActionConflict, "no longer execute commands"):
                self.confirm(waiting)
            launch.assert_not_called()

    def test_cross_slice_approval_cannot_start_after_waiting_work_has_been_reclaimed(self):
        actor = self.actor("planner")
        waiting = self.tool(actor)(command="fixture older claim")
        self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
        self.reclaim(actor, self.advance_slice())
        with patch("ascendfirst.work_execution.run_command") as launch:
            with self.assertRaisesRegex(ActionConflict, "no longer execute commands"):
                self.confirm(waiting)
            launch.assert_not_called()

    def test_approval_rechecks_draft_and_live_policy(self):
        actor = self.actor("coder")
        command = self.tool(actor)
        with patch("ascendfirst.work_execution.run_command") as launch:
            first = command(command="fixture change")
            (actor.root / "kernel.py").write_text("new draft", encoding="utf-8")
            with self.assertRaisesRegex(ActionConflict, "bindings changed"):
                self.confirm(first)
            second = command(command="fixture revoke")
            self.set_mode("project_turbo")
            with self.assertRaisesRegex(ActionConflict, "policy changed"):
                self.confirm(second)
            launch.assert_not_called()

    def test_read_only_deadline_and_stale_generation_cannot_execute(self):
        self.set_mode("unrestricted_turbo")
        actor = self.actor("planner", read_only=True)
        self.assertEqual(execution_tools(actor), [])
        actor.read_only = False
        with self.assertRaises(PermissionError):
            self.tool(actor)(command="fixture")
        expired = self.actor("coder", deadline_at=time.time() - 1)
        with self.assertRaisesRegex(PermissionError, "deadline expired"):
            self.tool(expired)(command="fixture")
        active = self.actor("planner")
        active.generation = 0
        with self.assertRaisesRegex(PermissionError, "no longer execute"):
            self.tool(active)(command="fixture")

    def test_terminal_pipe_ownership_and_policy_revocation(self):
        self.set_mode("unrestricted_turbo")
        planner, coder = self.actor("planner"), self.actor("coder")
        planner_terminal, coder_terminal = self.tool(planner, "terminal"), self.tool(coder, "terminal")
        with patch("ascendfirst.terminal_sessions.TerminalProcess", side_effect=FakeTerminal) as process:
            first = planner_terminal("start", command="fixture one")
            second = coder_terminal("start", command="fixture two")
            self.assertEqual([first["status"], second["status"]], ["succeeded", "succeeded"])
            with self.assertRaisesRegex(ValueError, "No live terminal"):
                coder_terminal("write", session_id=first["session_id"], text="sample\n")
            reply = planner_terminal("write", session_id=first["session_id"], text="\n")
            self.assertEqual(reply["status"], "succeeded")
            self.assertEqual(process.call_count, 2)
            close_execution(planner)
            self.assertEqual(planner_terminal("list")["sessions"], [])
            self.assertEqual(coder_terminal("list")["sessions"][0]["session_id"], second["session_id"])
            self.set_mode("confirm")
            with self.assertRaisesRegex(ValueError, "No live terminal"):
                coder_terminal("read", session_id=second["session_id"])

    def test_terminal_restarts_after_close_and_distinguishes_new_input_from_replay(self):
        self.set_mode("unrestricted_turbo")
        terminal = self.tool(self.actor("planner"), "terminal")
        processes = []

        def launch(command, cwd):
            child = FakeTerminal(command, cwd)
            processes.append(child)
            return child

        with patch("ascendfirst.terminal_sessions.TerminalProcess", side_effect=launch):
            starting = {"operation": "start", "command": "fixture"}
            first = self.invoke(("turn", 1, 0), terminal, **starting)
            identifier = first["session_id"]
            self.assertEqual(self.invoke(("turn", 2, 0), terminal, **starting), first)
            writing = {"operation": "write", "session_id": identifier, "text": "ping\n"}
            sent = self.invoke(("turn", 3, 0), terminal, **writing)
            self.assertEqual(self.invoke(("turn", 3, 0), terminal, **writing), sent)
            self.assertNotEqual(self.invoke(("turn", 4, 0), terminal, **writing)["receipt_id"], sent["receipt_id"])
            self.assertEqual(processes[0].inputs, ["ping\n", "ping\n"])
            terminal("close", session_id=identifier)
            self.assertEqual(self.invoke(("turn", 1, 0), terminal, **starting), first)
            self.assertEqual(self.invoke(("turn", 2, 0), terminal, **starting), first)
            self.assertEqual(self.invoke(("turn", 3, 0), terminal, **writing), sent)
            restarted = self.invoke(("turn", 5, 0), terminal, **starting)
            self.assertTrue(restarted["running"])
            self.assertNotEqual(restarted["session_id"], identifier)
            processes[1].running = False
            after_exit = self.invoke(("turn", 6, 0), terminal, **starting)
            self.assertTrue(after_exit["running"])
            self.assertNotEqual(after_exit["session_id"], restarted["session_id"])
            self.assertEqual(len(processes), 3)

    def test_approved_terminal_start_hands_off_once_to_the_same_work(self):
        for timing in ("before_return", "after_return", "after_reclaim"):
            with self.subTest(timing=timing):
                actor = self.actor("planner")
                processes = []

                def launch(command, cwd):
                    child = FakeTerminal(command, cwd)
                    processes.append(child)
                    return child

                with patch("ascendfirst.terminal_sessions.TerminalProcess", side_effect=launch):
                    ask = self.tool(actor, "terminal")("start", command="fixture platform client")
                    self.assertEqual(ask["status"], "pending", ask)
                    self.assertEqual(actor.pending, [ask["receipt_id"]])
                    if timing != "before_return":
                        close_execution(actor)
                        self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
                    if timing == "after_reclaim":
                        self.runtime.store.write("UPDATE work_items SET generation=2,status='running' WHERE id=?",
                                                 (actor.work_id,))
                    approved = self.confirm(ask)
                    self.assertEqual(approved["approval"]["status"], "succeeded", approved["result"])
                    if timing == "before_return":
                        close_execution(actor)
                    if timing != "after_reclaim":
                        self.runtime.store.write("UPDATE work_items SET generation=2,status='running' WHERE id=?",
                                                 (actor.work_id,))
                    self.assertTrue(processes[0].running)
                    actor.generation = 2
                    self.assertTrue(self.runtime.work_execution.has_open_terminal(actor))
                    result = self.tool(actor)(receipt_id=ask["receipt_id"])
                    self.assertTrue(result["terminal_available"])
                    self.assertEqual(actor.pending, [])
                    identifier = result["session_id"]
                    self.assertTrue(self.tool(actor, "terminal")("read", session_id=identifier)["running"])
                    blocked = self.tool(actor, "terminal")("write", session_id=identifier, text="unsafe to defer\n")
                    self.assertEqual(blocked["execution_state"], "not_run")
                    self.assertEqual(processes[0].inputs, [])
                    self.assertEqual(len(processes), 1)
                    close_execution(actor)
                    self.assertFalse(processes[0].running)
                    self.assertFalse(self.runtime.work_execution.has_open_terminal(actor))

    def test_draft_change_prevents_terminal_handoff(self):
        actor = self.actor("coder")
        processes = []

        def launch(command, cwd):
            child = FakeTerminal(command, cwd)
            processes.append(child)
            return child

        with patch("ascendfirst.terminal_sessions.TerminalProcess", side_effect=launch):
            ask = self.tool(actor, "terminal")("start", command="fixture platform client")
            self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
            self.assertEqual(self.confirm(ask)["approval"]["status"], "succeeded")
            close_execution(actor)
            (actor.root / "kernel.py").write_text("different draft", encoding="utf-8")
            self.runtime.store.write("UPDATE work_items SET generation=2,status='running' WHERE id=?",
                                     (actor.work_id,))
            actor.generation = 2
            result = self.tool(actor)(receipt_id=ask["receipt_id"])
            self.assertFalse(result["terminal_available"])
            self.assertFalse(processes[0].running)

    def test_terminal_can_start_and_handoff_across_distinct_unchanged_slices(self):
        actor = self.actor("planner")
        processes = []

        def launch(command, cwd):
            child = FakeTerminal(command, cwd)
            processes.append(child)
            return child

        with patch("ascendfirst.terminal_sessions.TerminalProcess", side_effect=launch):
            pending = self.tool(actor, "terminal")("start", command="fixture platform client")
            self.runtime.store.write("UPDATE work_items SET status='waiting' WHERE id=?", (actor.work_id,))
            close_execution(actor)
            self.advance_slice()
            applied = self.confirm(pending)
            self.assertEqual(applied["approval"]["status"], "succeeded", applied["result"])
            latest = self.advance_slice()
            self.reclaim(actor, latest)
            receipt = self.tool(actor)(receipt_id=pending["receipt_id"])
            self.assertTrue(receipt["terminal_available"])
            self.assertTrue(self.tool(actor, "terminal")("read", session_id=receipt["session_id"])["running"])
            self.assertEqual(len(processes), 1)
            close_execution(actor)
            self.assertFalse(processes[0].running)

    def test_platform_job_is_retrievable_from_independent_work_and_uncertain_submit_is_not_replayed(self):
        self.set_mode("unrestricted_turbo")
        platform = self.project.parent / "platform"
        platform.mkdir()
        client = self.project.parent / "platform_client.py"
        client.write_text(PLATFORM_CLIENT, encoding="utf-8")
        submitter, followup, interrupted = self.actor("coder"), self.actor("planner"), self.actor("coder")
        for actor in (submitter, followup, interrupted):
            (actor.root / client.name).write_text(PLATFORM_CLIENT, encoding="utf-8")

        def command(operation, job_id, *args):
            argv = [sys.executable, "-I", "-S", "-B", client.name, str(platform), operation, job_id, *args]
            return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)

        def complete(job_id):
            subprocess.run([sys.executable, "-I", "-S", "-B", str(client), str(platform), "complete", job_id],
                           cwd=platform, check=True, timeout=10)

        def check_result(job_id):
            complete(job_id)
            receipt = self.tool(followup)(command=command("status", job_id))
            self.assertEqual(receipt["status"], "succeeded", receipt)
            self.assertEqual(json.loads(receipt["stdout"]), {
                "job_id": job_id, "status": "completed", "result": "FIXTURE WORKLOAD",
                "input_sha256": sha256(b"fixture workload").hexdigest(),
            })

        accepted = self.tool(submitter)(command=command("submit", "job-complete"))
        self.assertEqual(accepted["status"], "succeeded", accepted)
        public = json.loads(accepted["stdout"])
        self.assertEqual(public["status"], "queued")
        close_execution(submitter)
        self.runtime.store.write("UPDATE work_items SET status='finished' WHERE id=?", (submitter.work_id,))
        check_result(public["job_id"])
        with self.assertRaisesRegex(ValueError, "No command receipt"):
            self.tool(followup)(receipt_id=accepted["receipt_id"])

        lost_reply = command("submit", "job-uncertain", "lose-reply")
        uncertain = self.tool(interrupted)(command=lost_reply, timeout=1.5)
        self.assertEqual(uncertain["status"], "unknown", uncertain)
        close_execution(interrupted)
        self.runtime.store.write("UPDATE work_items SET status='finished' WHERE id=?", (interrupted.work_id,))
        recovered = self.tool(followup)(command=lost_reply, timeout=8)
        self.assertEqual(recovered["status"], "previous_execution_unresolved", recovered)
        self.assertEqual(recovered["previous_status"], "unknown")
        self.assertEqual(recovered["execution_state"], "not_run")
        work = _work_scope(followup)
        with self.assertRaises(PermissionError):
            self.runtime.request_approval("run_command", {"root": str(followup.root), "workspace": "fresh",
                                                         "command": lost_reply, "work": work},
                                          role="ticket_planner", scope={"work": work})
        self.assertEqual((platform / "job-uncertain.submissions").read_text(encoding="utf-8").splitlines(),
                         ["submitted"])
        check_result("job-uncertain")
        self.assertEqual(self.runtime.store.runs(self.ticket), [])


if __name__ == "__main__":
    unittest.main()
