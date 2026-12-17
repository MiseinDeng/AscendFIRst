import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.codex_draft import CodexDraft
from ascendfirst.eval import copy_snapshot
from ascendfirst.feedback import ToolProblem
from ascendfirst.runtime import Runtime
from ascendfirst.store import new_id, now
from ascendfirst.tickets import Tickets
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard


def write(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


class CodexDraftTests(unittest.TestCase):
    def context(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def setUp(self):
        self.base = Path(self.context(tempfile.TemporaryDirectory())).resolve()
        self.project = self.base / "project"
        for name in ("src/main.cpp", "src/keep.cpp", "README.md", "verify.sh", "AGENTS.md",
                     "src/AGENTS.override.md", ".state/private.txt", ".codex/config.toml",
                     ".agents/skills/private/SKILL.md", ".git/hooks/post-checkout", ".husky/pre-commit",
                     "src/.env.local", "src/key.PEM", ".ssh/config", ".aws/config"):
            write(self.project, name, name.encode())
        write(self.project, "secret.bin", b"\xff\xfe")
        self.context(patch.object(Tickets, "_queue_head", return_value=None))
        self.runtime = Runtime(self.base / "state")
        self.addCleanup(self.runtime.close)
        project = self.runtime.save_contract(self.project, {
            "writable": ["src/**"], "trusted_execution": ["verify.sh", "secret.bin"],
            "stages": {"build": {"command": ["{python}", "-c", "pass"]}},
        })["project"]
        ticket_id = self.runtime.create_ticket(project["id"], "Check native draft synchronization")["id"]
        self.runtime.store.write("UPDATE tickets SET status='running' WHERE id=?", (ticket_id,))
        self.runtime.store.write("UPDATE cycles SET status='running' WHERE ticket_id=?", (ticket_id,))
        ticket = self.runtime.ticket(ticket_id)
        self.board = WorkBoard(self.runtime.tickets_service, ticket, 0, Event(), None)

    def actor(self, *, read_only=False):
        identity = new_id()
        self.runtime.store.write("""INSERT INTO work_items(id,ticket_id,role,read_only,status,input_cut,attempt_no,
                                  generation,session_id,brief,context,result,created_at,updated_at)
                                  VALUES(?,?,'coder',?,'running',0,1,1,?,'test','{}','{}',?,?)""",
                                 (identity, self.board.ticket_id, int(read_only), new_id(), now(), now()))
        live = self.board.directory / identity / "draft"
        copy_snapshot(self.project, live, project=True)
        return WorkAgent(self.board, self.board.get(identity))

    def test_copies_source_and_only_syncs_authorized_paths(self):
        actor = self.actor()
        keep = actor.root / "src/keep.cpp"
        stat_before = keep.stat()
        with CodexDraft(actor) as draft:
            native = draft.root
            self.assertNotEqual(native, actor.root)
            self.assertFalse(native.is_relative_to(self.base))
            self.assertEqual((native / "verify.sh").read_bytes(), b"verify.sh")
            for relative in (".git", ".state", ".codex", ".agents", ".husky", "AGENTS.md",
                             "src/AGENTS.override.md", "secret.bin", "ascendfirst.json",
                             "src/.env.local", "src/key.PEM", ".ssh", ".aws"):
                self.assertFalse((native / relative).exists(), relative)
            (native / "src/main.cpp").rename(native / "src/renamed.cpp")
            write(native, "src/extra.cpp", b"extra")
            write(native, "build/output.o", b"scratch")
            self.assertFalse((actor.root / "src/renamed.cpp").exists())
            self.assertEqual(draft.sync(), {"added": ["src/extra.cpp", "src/renamed.cpp"],
                                           "modified": [], "deleted": ["src/main.cpp"],
                                           "ignored": ["build/output.o"]})
            self.assertEqual((actor.root / "src/renamed.cpp").read_bytes(), b"src/main.cpp")
            self.assertFalse((actor.root / "build").exists())
            self.assertFalse((actor.root / "src/main.cpp").exists())
            write(native, "src/main.cpp", b"restored")
            self.assertEqual(draft.sync()["added"], ["src/main.cpp"])
        self.assertFalse(native.exists())
        self.assertEqual((keep.stat().st_ino, keep.stat().st_mtime_ns), (stat_before.st_ino, stat_before.st_mtime_ns))
        self.assertEqual((actor.root / ".codex/config.toml").read_bytes(), b".codex/config.toml")

    def test_protected_changes_reject_the_whole_batch(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            write(draft.root, "src/main.cpp", b"new")
            (draft.root / "verify.sh").unlink()
            write(draft.root, ".codex/config.toml", b"new")
            with self.assertRaises(ToolProblem) as raised:
                draft.sync()
            self.assertEqual(raised.exception.code, "codex_protected_files")
            self.assertEqual(raised.exception.details["paths"], [".codex/config.toml", "verify.sh"])
            self.assertEqual((actor.root / "src/main.cpp").read_bytes(), b"src/main.cpp")
            self.assertEqual((actor.root / "verify.sh").read_bytes(), b"verify.sh")

    def test_private_trusted_material_is_verified_without_copying_it(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            self.assertFalse((draft.root / "ascendfirst.json").exists())
            write(actor.root, "ascendfirst.json", b"tampered")
            with self.assertRaisesRegex(ActionConflict, "protected execution material"):
                draft.sync()

    def test_hard_links_and_moves_outside_the_grant_are_rejected(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            linked = draft.root / "src/linked.cpp"
            os.link(self.project / "src/main.cpp", linked)
            with self.assertRaisesRegex(ToolProblem, "link or special file"):
                draft.sync()
            linked.unlink()
            (draft.root / "src/main.cpp").rename(draft.root / "outside.cpp")
            with self.assertRaisesRegex(ToolProblem, "outside the write grant"):
                draft.sync()
            self.assertTrue((actor.root / "src/main.cpp").is_file())
            self.assertFalse((actor.root / "outside.cpp").exists())

    def test_rejects_new_host_content_and_refresh_requires_no_unsynced_source(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            write(draft.root, "src/main.cpp", b"native")
            actor.write_file("src/main.cpp", "host")
            with self.assertRaisesRegex(ToolProblem, "live draft or its source version changed"):
                draft.sync()
            with self.assertRaisesRegex(ToolProblem, "Sync the pending Codex source changes"):
                draft.refresh()
            self.assertEqual((actor.root / "src/main.cpp").read_bytes(), b"host")
            write(draft.root, "src/main.cpp", b"src/main.cpp")
            scratch = write(draft.root, "build/cache", b"cached")
            draft.refresh()
            self.assertEqual((draft.root / "src/main.cpp").read_bytes(), b"host")
            self.assertEqual(scratch.read_bytes(), b"cached")
            write(draft.root, "src/main.cpp", b"synced")
            self.assertEqual(draft.sync()["modified"], ["src/main.cpp"])

    def test_rejects_new_source_head_even_when_the_files_match(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            actor.save_version("host checkpoint")
            write(draft.root, "src/main.cpp", b"native")
            with self.assertRaisesRegex(ToolProblem, "source version changed"):
                draft.sync()

    def test_stale_generation_and_read_only_claims_cannot_write(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            write(draft.root, "src/main.cpp", b"native")
            self.runtime.store.write("UPDATE work_items SET generation=generation+1 WHERE id=?", (actor.work_id,))
            with self.assertRaises(InterruptedError):
                draft.sync()
            self.assertEqual((actor.root / "src/main.cpp").read_bytes(), b"src/main.cpp")
        actor = self.actor(read_only=True)
        with CodexDraft(actor) as draft:
            write(draft.root, "src/main.cpp", b"unauthorized")
            with self.assertRaisesRegex(ToolProblem, "protected draft files"):
                draft.sync()

    def test_rolls_back_before_returning_a_failed_batch(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            write(draft.root, "src/main.cpp", b"native")
            write(draft.root, "src/extra.cpp", b"new")
            original_host = draft._host

            def interrupt_after_publish():
                if (actor.root / "src/extra.cpp").exists():
                    raise InterruptedError("simulated interruption during recheck")
                return original_host()

            with patch.object(draft, "_host", side_effect=interrupt_after_publish):
                with self.assertRaises(InterruptedError):
                    draft.sync()
            self.assertEqual((actor.root / "src/main.cpp").read_bytes(), b"src/main.cpp")
            self.assertFalse((actor.root / "src/extra.cpp").exists())
            self.assertEqual(draft.sync()["modified"], ["src/main.cpp"])

    def test_rollback_preserves_a_file_written_by_an_interleaving_writer(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            write(draft.root, "src/main.cpp", b"native")
            original_host = draft._host

            def interleave_during_recheck():
                if (actor.root / "src/main.cpp").read_bytes() == b"native":
                    write(actor.root, "src/main.cpp", b"newer external result")
                return original_host()

            with patch.object(draft, "_host", side_effect=interleave_during_recheck):
                with self.assertRaises(ToolProblem) as raised:
                    draft.sync()
            self.assertEqual(raised.exception.code, "codex_draft_recovery")
            self.assertEqual((actor.root / "src/main.cpp").read_bytes(), b"newer external result")
            backups = list(actor.root.parent.glob("codex-import-*/backup/src/main.cpp"))
            self.assertEqual([path.read_bytes() for path in backups], [b"src/main.cpp"])

    def test_cleanup_does_not_remove_a_replaced_workspace(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            native = draft.root
            original = native.with_name(native.name + "-original")
            native.rename(original)
            self.addCleanup(shutil.rmtree, original)
            native.mkdir()
            self.addCleanup(shutil.rmtree, native)
            outside = write(native, "unrelated", b"preserve")
            with self.assertRaisesRegex(ToolProblem, "workspace directory was replaced"):
                draft.sync()
        self.assertEqual(outside.read_bytes(), b"preserve")

    @unittest.skipIf(os.name == "nt", "Windows source manifests do not retain executable bits")
    def test_executable_bits_are_synchronized(self):
        actor = self.actor()
        with CodexDraft(actor) as draft:
            (draft.root / "src/main.cpp").chmod(0o750)
            self.assertEqual(draft.sync()["modified"], ["src/main.cpp"])
        self.assertEqual(stat.S_IMODE((actor.root / "src/main.cpp").stat().st_mode) & 0o111, 0o110)
