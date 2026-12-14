"""What a user can download while a job is finishing or being interrupted."""
import hashlib
import io
import json
import shutil
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class DeliveryPublicationTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        sample = Path(__file__).parents[1] / "examples" / "vector_add"
        shutil.copytree(sample, self.project_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        self.runtime.providers.complete = self.model
        self.final = "deliver"
        self.tickets = self.runtime.tickets_service

    def model(self, messages, *, purpose, **kwargs):
        if purpose == "ticket_planner":
            return {"content": '{"steps":["Verify the baseline."]}'}
        self.assertEqual(purpose, "ticket_coder")
        return {"content": "", "tool_calls": [
            {"id": "end", "name": self.final, "arguments": {"summary": "Use the verified version."}}]}

    def start_ticket(self):
        data = self.request("POST", "/api/tickets", {
            "project_id": self.project["id"], "goal": "Check vector addition. Deliver the reliable version."})
        self.ticket_id = data["id"]
        self.route = "/api/tickets/" + self.ticket_id

    def settled(self, status):
        ticket = self.wait_until(lambda: self.request("GET", self.route),
                                 lambda row: row["status"] not in {"queued", "running"})
        self.assertEqual(ticket["status"], status, ticket["summary"])
        return ticket

    def interrupt(self, action):
        # Exactly after the Coder has chosen the winner but before any ZIP work.
        preparing, resume = threading.Event(), threading.Event()
        original = self.tickets._phase

        def gate(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[4] == "delivery" and not preparing.is_set():
                preparing.set()
                if not resume.wait(8):
                    raise TimeoutError("Delivery remained gated")
            return result

        with patch.object(self.tickets, "_phase", side_effect=gate):
            self.start_ticket()
            try:
                self.assertTrue(preparing.wait(5))
                self.request("POST", self.route + "/" + action, {"message": "Keep the API unchanged."})
                self.request("GET", self.route + "/delivery", status=404)
                self.final = "finish"
            finally:
                resume.set()
            with self.runtime._condition:
                self.assertTrue(self.runtime._condition.wait_for(lambda: self.runtime._active is None, 5))
        detail = self.settled({"pause": "paused", "stop": "stopped", "steer": "completed"}[action])
        self.assertIsNone(detail["last_delivery"])
        self.assertEqual(detail["deliveries"], [])
        self.request("GET", self.route + "/delivery", status=404)

    def test_pause_before_freezing_prevents_late_publication(self):
        self.interrupt("pause")

    def test_stop_before_freezing_prevents_late_publication(self):
        self.interrupt("stop")

    def test_changed_requirements_invalidate_pending_delivery(self):
        self.interrupt("steer")

    def test_failed_settlement_cannot_make_an_archive_visible(self):
        original = self.tickets._set_state

        def fail_once(db, ticket, status, **kwargs):
            if status == "delivered":
                raise ValueError("Interruption during settlement")
            return original(db, ticket, status, **kwargs)

        with patch.object(self.tickets, "_set_state", side_effect=fail_once):
            self.start_ticket()
            self.settled("failed")
        self.request("GET", self.route + "/delivery", status=404)
        self.request("POST", self.route + "/restart", {})
        self.assertEqual(len(self.settled("delivered")["deliveries"]), 1)

    def test_finish_is_read_only_until_an_explicit_versioned_freeze(self):
        self.final = "finish"
        self.start_ticket()
        done = self.settled("completed")
        self.request("GET", self.route + "/delivery", status=404)
        self.request("POST", self.route + "/deliveries", {"expected_version": done["version"] - 1}, status=409)
        self.assertEqual(self.settled("completed")["deliveries"], [])
        first = self.request("POST", self.route + "/deliveries", {"expected_version": done["version"]})
        second = self.request("POST", self.route + "/deliveries", {"expected_version": done["version"]})
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["run_id"], done["champion_run_id"])
        after = self.settled("completed")
        self.assertEqual(len(after["deliveries"]), 1)
        self.assertEqual(after["consumed"], done["consumed"])
        self.assertEqual(after["version"], done["version"])
        content = self.request("GET", self.route + "/delivery", raw=True)
        self.assertEqual(hashlib.sha256(content).hexdigest(), first["digest"])
        with zipfile.ZipFile(io.BytesIO(content)) as delivery:
            self.assertEqual(json.loads(delivery.read("evaluation.json"))["champion"]["id"], first["run_id"])
        self.request("POST", self.route + "/restart", {})
        self.settled("completed")
        self.assertEqual(self.request("GET", self.route + "/deliveries/" + first["id"], raw=True), content)
        self.assertEqual(len(self.settled("completed")["deliveries"]), 1)
