import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.actions import MODEL_PERMISSION_REASON
from ascendfirst.codex_assist_draft import AssistDraft
from ascendfirst.coder import Coder
from ascendfirst.feedback import ToolProblem
from ascendfirst.runtime import Runtime


class AssistDraftTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.runtime = Runtime(self.base / "state")
        self.addCleanup(self.runtime.close)
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "main.txt").write_bytes(b"original")
        (self.project / "asset.bin").write_bytes(b"\xff\x00")
        (self.project / "AGENTS.md").write_bytes(b"private instructions")
        (self.project / ".state").mkdir()
        (self.project / ".state/private").write_bytes(b"private knowledge")
        self.project_id = self.runtime.store.save_project({"name": "Project", "root": str(self.project)})["id"]
        self.loop = SimpleNamespace(copy_files={})

    @contextmanager
    def main_chat(self):
        turn = self.runtime.store.add_message("router", "user", "Temporary help")
        with patch.object(self.runtime, "_chat_thread", threading.current_thread()), patch.object(
                self.runtime, "_chat_active", turn["turn_id"]):
            yield

    def test_registered_project_uses_only_the_existing_command_copy(self):
        with self.main_chat():
            coder = Coder(self.runtime, caller_role="main_chat", project_id=self.project_id)
            coder.write_file("main.txt", "previous experiment")
            with AssistDraft(coder, self.loop) as draft:
                native = draft.root
                self.assertEqual((native / "main.txt").read_bytes(), b"previous experiment")
                self.assertFalse((native / ".state").exists())
                self.assertFalse((native / "AGENTS.md").exists())
                # Native execution does not hold the command-copy lease.
                self.assertEqual(coder.read_file("main.txt")["content"], "previous experiment")
                (native / "main.txt").write_bytes(b"assist\r\n")
                (native / "new.txt").write_bytes(b"extra")
                (native / "output.bin").write_bytes(b"\xff\x00")
                self.assertEqual(draft.sync(), {"added": ["new.txt"], "modified": ["main.txt"],
                                                "ignored": ["output.bin"], "approvals": []})
                with self.runtime._command_copy(self.project) as copy:
                    self.assertEqual((copy / "main.txt").read_bytes(), b"assist\r\n")
                    self.assertFalse((copy / "output.bin").exists())
                self.assertEqual(self.loop.copy_files, {"main.txt": None, "new.txt": None})
                self.assertEqual(draft.sync()["modified"], [])
            self.assertFalse(native.exists())
        self.assertEqual((self.project / "main.txt").read_bytes(), b"original")
        self.assertFalse((self.project / "new.txt").exists())

    def test_deletes_and_binary_edits_never_import_text_from_the_same_batch(self):
        with self.main_chat():
            coder = Coder(self.runtime, caller_role="main_chat", project_id=self.project_id)
            with AssistDraft(coder, self.loop) as draft:
                (draft.root / "new.txt").write_bytes(b"extra")
                (draft.root / "main.txt").unlink()
                with self.assertRaises(ToolProblem) as error:
                    draft.sync()
                self.assertEqual(error.exception.code, "codex_assist_delete")
                (draft.root / "main.txt").write_bytes(b"original")
                (draft.root / "asset.bin").write_bytes(b"text")
                with self.assertRaisesRegex(ToolProblem, "only edit UTF-8 text files"):
                    draft.sync()
                with self.runtime._command_copy(self.project) as copy:
                    self.assertFalse((copy / "new.txt").exists())

    def test_stale_native_changes_are_rejected_and_host_changes_can_be_refreshed(self):
        with self.main_chat():
            coder = Coder(self.runtime, caller_role="main_chat", project_id=self.project_id)
            with AssistDraft(coder, self.loop) as draft:
                (draft.root / "main.txt").write_bytes(b"native edit")
                coder.write_file("main.txt", "host edit")
                with self.assertRaisesRegex(ToolProblem, "original files changed"):
                    draft.sync()
                with self.assertRaisesRegex(ToolProblem, "pending Codex changes"):
                    draft.refresh()
                (draft.root / "main.txt").write_bytes(b"original")
                draft.refresh()
                self.assertEqual((draft.root / "main.txt").read_bytes(), b"host edit")

    def test_default_workspace_uses_the_existing_pending_file_approval(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        with self.main_chat():
            coder = Coder(self.runtime, caller_role="main_chat")
            with AssistDraft(coder, self.loop) as draft:
                (draft.root / "new.txt").write_bytes(b"new default text")
                receipt = draft.sync()
                action, = receipt["approvals"]
                self.assertEqual((action["kind"], action["status"]), ("write_file", "pending"))
                self.assertEqual(receipt["added"], [])
                self.assertEqual(self.loop.copy_files, {})
                self.assertFalse((self.runtime.default_workspace / "new.txt").exists())
                self.assertEqual(draft.sync()["approvals"][0]["id"], action["id"])
            self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])
            self.assertEqual((self.runtime.default_workspace / "new.txt").read_bytes(), b"new default text")

    def test_default_workspace_returns_partial_writes_and_approvals_in_one_batch(self):
        with self.main_chat():
            (self.runtime.default_root() / "existing.txt").write_bytes(b"original")
            coder = Coder(self.runtime, caller_role="main_chat")
            with AssistDraft(coder, self.loop) as draft:
                (draft.root / "existing.txt").write_bytes(b"change requires confirmation")
                (draft.root / "new.txt").write_bytes(b"new default text")
                # The outer delegate tool has no user-facing approval reason.
                token = MODEL_PERMISSION_REASON.set("")
                try:
                    receipt = draft.sync()
                    self.assertEqual(MODEL_PERMISSION_REASON.get(), "")
                finally:
                    MODEL_PERMISSION_REASON.reset(token)
                self.assertEqual(receipt["added"], ["new.txt"])
                self.assertEqual(receipt["modified"], [])
                approval, = receipt["approvals"]
                self.assertEqual(approval["status"], "pending")
                self.assertEqual(approval["params"]["path"], "existing.txt")
                self.assertEqual(self.loop.copy_files, {"new.txt": None})
                self.assertEqual((self.runtime.default_workspace / "existing.txt").read_bytes(), b"original")
                self.assertEqual((self.runtime.default_workspace / "new.txt").read_bytes(), b"new default text")

    def test_bound_and_unbound_side_chat_cannot_use_an_assistance_draft(self):
        for project_id in (self.project_id, None):
            coder = Coder(self.runtime, caller_role="side_chat", origin="side:test", project_id=project_id)
            with self.subTest(project_id=project_id), self.assertRaisesRegex(PermissionError, "main chat"):
                AssistDraft(coder, self.loop)

    def test_unregistered_folder_is_not_promoted_to_a_writable_command_copy(self):
        unregistered = self.base / "unregistered"
        unregistered.mkdir()
        with self.main_chat():
            coder = Coder(self.runtime, caller_role="main_chat", root=unregistered)
            with self.assertRaisesRegex(PermissionError, "registered project"):
                with AssistDraft(coder, self.loop):
                    self.fail("An unregistered folder was opened for writing")

    def test_cancellation_and_project_archival_interrupt_sync(self):
        cancel = threading.Event()
        with self.main_chat():
            coder = Coder(self.runtime, caller_role="main_chat", project_id=self.project_id, cancel=cancel.is_set)
            with AssistDraft(coder, self.loop) as draft:
                (draft.root / "second.txt").write_bytes(b"work in progress")
                cancel.set()
                with self.assertRaises(InterruptedError):
                    draft.sync()
                cancel.clear()
                self.runtime.store.write("UPDATE projects SET archived=1 WHERE id=?", (self.project_id,))
                with self.assertRaisesRegex(PermissionError, "archived"):
                    draft.sync()
        self.assertFalse((self.project / "second.txt").exists())
