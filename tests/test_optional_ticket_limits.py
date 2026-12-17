import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst.budget import fits
from ascendfirst.runtime import Runtime
from ascendfirst.tickets import CycleLimit, Tickets


class OptionalTicketLimitsTests(unittest.TestCase):
    def workspace(self, protocol, *, start=True):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = root / "operator"
        project.mkdir()
        for number in range(42):
            (project / f"input_{number}.txt").write_text(f"Evidence {number}\n", encoding="utf-8")
        (project / "verify.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified': True, 'metrics': {'cost': 100}}))\n",
            encoding="utf-8",
        )
        with patch.object(Tickets, "start"):
            runtime = Runtime(root / "state", work_protocol=protocol)
        self.addCleanup(runtime.close)
        calls = []

        def respond(messages, *, purpose, **kwargs):
            self.assertEqual(purpose, "ticket_coder")
            number = len(calls)
            calls.append(number)
            name, args = ("read_file", {"path": f"input_{number}.txt"}) if number < 42 else (
                "finish", {"summary": "Reviewed the available evidence and finished."})
            if name == "finish" and protocol == 2:
                args["close_ticket"] = True
            return {"content": "", "tool_calls": [{"id": str(number), "name": name, "arguments": args}]}

        runtime.providers.complete = respond
        project_id = runtime.save_contract(project, {
            "writable": ["kernel.py"],
            "stages": {"test": {"command": ["{python}", "{source_dir}/verify.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
        })["project"]["id"]
        if start:
            runtime.tickets_service.start()
        return runtime, project_id, calls

    def submit(self, runtime, project_id, **budget):
        return runtime.create_ticket(project_id, "Look for an improvement", {
            "distill": False, "budget_grant": budget,
            "criteria": {"cost": {"metric": "cost", "op": "improve_percent", "value": 5}},
        })["id"]

    def settled(self, runtime, ticket):
        with runtime._condition:
            self.assertTrue(runtime._condition.wait_for(
                lambda: runtime.store.ticket(ticket)["status"] not in {"queued", "running"}, timeout=15))
        return runtime.ticket_details(ticket)

    def test_both_work_protocols_pass_the_former_fortieth_call_in_one_cycle(self):
        for protocol in (1, 2):
            with self.subTest(protocol=protocol):
                runtime, project, calls = self.workspace(protocol)
                ticket = self.submit(runtime, project)
                result = self.settled(runtime, ticket)
                self.assertEqual(len(calls), 43, result["summary"])
                self.assertEqual(result["budget"], {})
                self.assertEqual([item["progress"]["model_calls"] for item in result["cycles"]], [43])
                self.assertEqual(result["consumed"]["model_calls"], 43)
                self.assertIn("Reviewed the available evidence", result["summary"] + str(result["cycles"][-1]["progress"]))

    def test_explicit_per_cycle_and_total_model_limits_are_still_enforced(self):
        for protocol in (1, 2):
            for limit in ("max_model_calls", "max_model_calls_per_cycle"):
                with self.subTest(protocol=protocol, limit=limit):
                    runtime, project, calls = self.workspace(protocol)
                    result = self.settled(runtime, self.submit(runtime, project, max_cycles=1, **{limit: 3}))
                    self.assertEqual(len(calls), 3, result["summary"])
                    self.assertEqual(result["consumed"]["model_calls"], 3)
                    self.assertEqual(result["budget"][limit], 3)

    def test_repair_accounting_survives_without_a_limit_and_cancel_and_deadline_still_apply(self):
        runtime, project, _ = self.workspace(2, start=False)
        service = runtime.tickets_service
        ticket = self.submit(runtime, project, max_seconds=60)
        claimed, cut = service._claim(ticket)
        cancel = threading.Event()
        args = (ticket, claimed["attempt_no"], cut, cancel, "repairs", "max_repairs_per_cycle")
        service._reserve(*args)
        service._reserve(*args)
        self.assertEqual(runtime.ticket_details(ticket)["consumed"]["repairs"], 2)
        deadline = runtime.store.ticket_deadline(claimed)
        with patch("ascendfirst.tickets.time.time", return_value=deadline + 1):
            with self.assertRaisesRegex(CycleLimit, "time budget"):
                service._reserve(*args)
        cancel.set()
        with self.assertRaises(InterruptedError):
            service._reserve(*args)
        self.assertEqual(runtime.ticket_details(ticket)["consumed"]["repairs"], 2)

    def test_explicit_per_cycle_limits_cannot_be_removed_from_an_existing_grant(self):
        runtime, project, _ = self.workspace(1, start=False)
        budget = {"max_repairs_per_cycle": 0, "max_model_calls_per_cycle": 40}
        ticket = self.submit(runtime, project, **budget)
        service = runtime.tickets_service
        claimed, cut = service._claim(ticket)
        with self.assertRaisesRegex(CycleLimit, "repairs budget"):
            service._reserve(ticket, claimed["attempt_no"], cut, threading.Event(), "repairs", "max_repairs_per_cycle")
        self.assertEqual(service.budget(claimed), budget)
        self.assertFalse(fits({}, budget))
        self.assertFalse(fits({"max_model_calls_per_cycle": 40}, budget))
        self.assertTrue(fits({}, {}))
