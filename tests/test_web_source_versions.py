"""Read source history over the authenticated web API from an empty project."""

import threading
from unittest.mock import patch
from urllib.parse import urlencode

from ascendfirst.server import TOKEN_HEADER
from ascendfirst.store import new_id
from ascendfirst.tickets import Tickets
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class WebSourceVersionTests(WorkspaceCase):
    def setUp(self):
        # Claim work explicitly so the scheduler never contacts a model.
        with patch.object(Tickets, "start"):
            super().setUp()
        self.runtime.evaluator.lock_dir = self.root / "locks"
        self.runtime.actions.set_policy("confirm", roots=[str(self.project_dir)], expected_version=0)

    def create_inline_ticket(self, goal):
        approval = self.runtime.request_approval("create_ticket", {
            "root": str(self.project_dir),
            "goal": goal,
            "contract": {
                "writable": ["src/value.txt"],
                "python_check": (
                    "def check(source_dir, work_dir):\n"
                    "    value = source_dir / 'src' / 'value.txt'\n"
                    "    return value.is_file() and value.read_text().strip() in {'first', 'second'}\n"
                ),
            },
        })
        self.assertEqual(approval["status"], "pending")
        accepted = self.request("POST", f"/api/approvals/{approval['id']}/approve", {
            "expected_digest": approval["digest"],
        })["approval"]
        self.assertEqual(accepted["status"], "succeeded", accepted)
        return accepted["receipt"]["id"]

    def versions(self, ticket_id, *, status=200, **query):
        path = f"/api/tickets/{ticket_id}/versions"
        if query:
            path += "?" + urlencode(query)
        return self.request("GET", path, headers={TOKEN_HEADER: self.token}, status=status)

    def test_versions_distinguish_first_file_from_later_edit(self):
        self.assertEqual(list(self.project_dir.iterdir()), [])
        ticket_id = self.create_inline_ticket("Create and revise a draft value")
        service = self.runtime.tickets_service
        claimed, cut = service._claim(ticket_id)
        cancel = threading.Event()
        draft = self.runtime.evaluator.prepare(ticket_id)
        board = WorkBoard(service, self.runtime.ticket(claimed["id"]), cut, cancel, draft)
        board.dispatch("coder", "Write the draft value")
        actor = WorkAgent(board, board.claim())
        empty_id = actor.item["context"]["version_id"]

        self.request("GET", f"/api/tickets/{ticket_id}/versions", status=403)
        self.assertEqual(self.versions(ticket_id, version_id=empty_id)["files"], [])

        actor.write_file("src/value.txt", "first\n")
        first_id = actor.save_version()["version_id"]
        actor.edit_file("src/value.txt", "second", start_line=1)
        second_id = actor.save_version()["version_id"]
        self.assertEqual(list(self.project_dir.iterdir()), [])

        listed = {version["version_id"] for version in self.versions(ticket_id)["versions"]}
        self.assertTrue({empty_id, first_id, second_id} <= listed)
        first = self.versions(ticket_id, version_id=first_id, compare_to=empty_id)
        self.assertEqual(first["parents"], [empty_id])
        self.assertEqual(first["files"], [{"path": "src/value.txt", "change": "added"}])
        second = self.versions(ticket_id, version_id=second_id, compare_to=first_id)
        self.assertEqual(second["parents"], [first_id])
        self.assertEqual(second["files"], [{"path": "src/value.txt", "change": "modified"}])
        changes = self.versions(ticket_id, version_id=second_id, compare_to=first_id,
                                path="src/value.txt", offset=0)
        self.assertIn("-first\n+second\n", changes["content"])

        other_ticket = self.create_inline_ticket("Check a separate draft")
        self.assertEqual(self.versions(other_ticket)["versions"], [])
        self.versions(other_ticket, version_id=first_id, status=400)
        self.versions(ticket_id, version_id=second_id, compare_to=new_id(), status=400)
