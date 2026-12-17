"""A published stage remains available across an interruption in its active attempt."""

import hashlib
import http.client
import io
import json
from contextlib import contextmanager, closing
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from ascendfirst.runtime import Runtime
from ascendfirst.server import WorkspaceServer
from ascendfirst.tickets import Tickets


def tool_reply(*calls):
    return {"content": "", "tool_calls": [{"id": call_id, "name": name, "arguments": arguments}
                                           for call_id, name, arguments in calls]}


def measure(cost):
    return tool_reply((f"edit-{cost}", "write_file", {"path": "variant", "content": str(cost)}),
                      (f"measure-{cost}", "run_eval", {}))


def wait_for_gate(gate, cancel):
    deadline = time.monotonic() + 12
    while not gate.wait(0.01):
        if cancel():
            raise InterruptedError("The workspace interrupted the scripted model")
        if time.monotonic() >= deadline:
            raise TimeoutError("The scripted model gate was not released")


class StageRecoveryTest(unittest.TestCase):
    def open_runtime(self, responder):
        # Install the scripted endpoint before the real startup scheduler claims persisted work.
        with patch.object(Tickets, "start"):
            runtime = Runtime(self.root / "state", work_protocol=1)
        self.addCleanup(runtime.close)
        runtime.providers.complete = responder
        runtime.tickets_service.start()
        return runtime

    @contextmanager
    def serving(self, runtime):
        with WorkspaceServer(runtime, port=0, web_dir=self.root) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                yield server.server_port
            finally:
                server.shutdown()
                thread.join(2)

    def fetch_stage(self, port, ticket, receipt, *, latest=False):
        route = f"/api/tickets/{ticket}" + ("/delivery" if latest else f"/deliveries/{receipt['id']}")
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as peer:
            peer.request("GET", route)
            response = peer.getresponse()
            content = response.read()
            self.assertEqual(response.status, 200, content[:500])
            self.assertEqual(response.getheader("Content-Type"), "application/zip")
            self.assertEqual(response.getheader("ETag"), f'"{receipt["digest"]}"')
        self.assertEqual(hashlib.sha256(content).hexdigest(), receipt["digest"])
        return content

    def test_restart_resumes_the_attempt_and_keeps_both_distinct_stage_archives(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = self.root / "example"
        project.mkdir()
        (project / "variant").write_text("100", encoding="utf-8")
        (project / "measure.py").write_text(
            "from pathlib import Path\nimport json,sys\n"
            "cost=int(Path('variant').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified':cost>0,'metrics':{'cost':cost}}))\n",
            encoding="utf-8",
        )
        shutdown_point, never_release = threading.Event(), threading.Event()
        first_steps = iter((measure(90), tool_reply(("stage-90", "deliver", {"summary": "Verified cost 90"})), None))

        def before_shutdown(messages, *, purpose, cancel=None, **kwargs):
            self.assertEqual(purpose, "ticket_coder")
            response = next(first_steps)
            if response is None:
                shutdown_point.set()
                wait_for_gate(never_release, cancel)
                raise AssertionError("The old model call unexpectedly continued")
            return response

        first = self.open_runtime(before_shutdown)
        registered = first.save_contract(project, {
            "writable": ["variant"], "stages": {"measure": {
                "command": ["{python}", "{source_dir}/measure.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
            "acceptance": {"paired_pairs": 1, "comparison_anchor": "baseline"},
        })["project"]
        ticket = first.create_ticket(registered["id"], "Keep each verified milestone and continue reducing cost.", {
            "continue_research": True, "distill": False, "budget_grant": {"max_evals": 6, "max_model_calls": 10},
            "criteria": {"cost": {"metric": "cost", "op": "improve_percent", "value": 5}},
        })["id"]
        self.assertTrue(shutdown_point.wait(10), first.ticket_details(ticket))
        running = first.ticket_details(ticket)
        self.assertEqual(running["status"], "running")
        self.assertEqual(len(running["deliveries"]), 1)
        original = running["last_delivery"]
        self.assertEqual(original["attempt_no"], running["attempt_no"])
        with self.serving(first) as port:
            original_zip = self.fetch_stage(port, ticket, original, latest=True)
        first.close()

        resumed, reused = threading.Event(), threading.Event()
        replay_stage, allow_new_run = threading.Event(), threading.Event()
        resumed_messages, replay_messages = [], []
        next_steps = iter(("resume", "reused", "deliver"))

        def after_shutdown(messages, *, purpose, cancel=None, **kwargs):
            self.assertEqual(purpose, "ticket_coder")
            step = next(next_steps)
            if step == "resume":
                resumed_messages.extend(messages)
                resumed.set()
                wait_for_gate(replay_stage, cancel)
                return tool_reply(("repeat-90", "deliver", {"summary": "The same verified cost 90"}))
            if step == "reused":
                replay_messages.extend(messages)
                reused.set()
                wait_for_gate(allow_new_run, cancel)
                return measure(75)
            return tool_reply(("stage-75", "deliver", {"summary": "Verified cost 75"}),
                              ("finish", "finish", {"summary": "Both measured stages are available"}))

        reopened = self.open_runtime(after_shutdown)
        self.assertTrue(resumed.wait(10), reopened.ticket_details(ticket))
        resumed_detail = reopened.ticket_details(ticket)
        self.assertEqual(resumed_detail["status"], "running")
        self.assertEqual(resumed_detail["attempt_no"], original["attempt_no"])
        self.assertTrue(resumed_detail["cycles"][-1]["progress"]["recovered"])
        self.assertEqual(resumed_detail["baseline_run_id"], running["baseline_run_id"])
        self.assertTrue(any(original["id"] in message.get("content", "") for message in resumed_messages),
                        "The resumed Coder did not receive the persisted stage receipt")
        with self.serving(reopened) as port:
            self.assertEqual(self.fetch_stage(port, ticket, original, latest=True), original_zip)
            replay_stage.set()
            self.assertTrue(reused.wait(10), reopened.ticket_details(ticket))
            self.assertEqual([stage["id"] for stage in reopened.ticket_details(ticket)["deliveries"]], [original["id"]])
            self.assertEqual(json.loads(replay_messages[-1]["content"])["delivery_id"], original["id"])
            allow_new_run.set()
            with reopened._condition:
                self.assertTrue(reopened._condition.wait_for(
                    lambda: reopened.ticket_details(ticket)["wait_reason"] == "no_new_evidence", timeout=12),
                    reopened.ticket_details(ticket))
            updated = reopened.ticket_details(ticket)
            current, retained = updated["deliveries"]
            self.assertEqual(retained, original)
            self.assertEqual(current["attempt_no"], original["attempt_no"])
            self.assertNotEqual(current["run_id"], original["run_id"])
            self.assertEqual(current["run_id"], updated["champion_run_id"])
            self.assertEqual(self.fetch_stage(port, ticket, retained), original_zip)
            current_zip = self.fetch_stage(port, ticket, current, latest=True)
        with zipfile.ZipFile(io.BytesIO(original_zip)) as archive:
            self.assertEqual(archive.read("source/variant"), b"90")
        with zipfile.ZipFile(io.BytesIO(current_zip)) as archive:
            self.assertEqual(archive.read("source/variant"), b"75")
        self.assertEqual((project / "variant").read_text(encoding="utf-8"), "100")
