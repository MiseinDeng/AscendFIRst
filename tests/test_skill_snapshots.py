import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ascendfirst.feedback import ToolProblem
from ascendfirst.runtime import Runtime
from ascendfirst.tickets import Tickets


class SkillSnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.project = self.root / "project"
        self.skill = self.write_skill(self.project, "local-check")
        (self.project / "README.md").write_text("Fixture project.", encoding="utf-8")
        self.attachment = self.skill / "method.md"
        self.attachment.write_text("attachment A", encoding="utf-8")
        queue = patch.object(Tickets, "_queue_head", return_value=None)
        queue.start()
        self.addCleanup(queue.stop)
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)
        self.runtime.actions.set_policy("confirm", roots=[str(self.project)], expected_version=0)
        self.knowledge = self.runtime.knowledge

    @staticmethod
    def write_skill(root, name):
        directory = root / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(f"---\nname: {name}\n---\nProject guide.\n", encoding="utf-8")
        return directory

    def propose(self, goal, *, root=None):
        contract = {"python_check": "def check(source_dir, work_dir):\n    return (source_dir / 'README.md').is_file()\n"}
        return self.runtime.request_approval("create_ticket", {
            "root": str(root or self.project), "goal": goal, "contract": contract,
        })

    def confirm(self, approval):
        self.assertEqual(approval["status"], "pending")
        return self.runtime.confirm_approval(approval["id"], expected_digest=approval["digest"])

    def ticket_snapshot(self, goal):
        receipt = self.confirm(self.propose(goal))
        self.assertEqual(receipt["approval"]["status"], "succeeded", receipt["result"])
        ticket_id = receipt["result"]["id"]
        self.assertEqual(self.runtime.store.runs(ticket_id), [])
        return self.runtime.store.ticket(ticket_id)["spec"]["knowledge_snapshot"]

    def skill_revision(self, snapshot):
        skill, = self.knowledge.skills(snapshot=snapshot)
        self.assertEqual(skill["name"], "local-check")
        return skill

    def legacy_ticket(self):
        receipt = self.confirm(self.propose("Legacy ticket"))
        self.assertEqual(receipt["approval"]["status"], "succeeded", receipt["result"])
        return self.without_snapshot(receipt["result"]["id"])

    def without_snapshot(self, ticket_id):
        self.runtime.store.write("UPDATE tickets SET spec=json_remove(spec,'$.knowledge_snapshot') WHERE id=?",
                                 (ticket_id,))
        return self.runtime.ticket(ticket_id)

    def test_existing_snapshot_does_not_read_the_live_project(self):
        receipt = self.confirm(self.propose("Original ticket"))
        self.assertEqual(receipt["approval"]["status"], "succeeded", receipt["result"])
        current = self.runtime.ticket(receipt["result"]["id"])
        with patch.object(self.knowledge, "_prepare_ticket_snapshot") as prepare:
            self.assertEqual(self.runtime.ensure_ticket_materials(current["id"]), current)
            prepare.assert_not_called()

    def test_legacy_snapshot_is_current_scoped_and_shared_without_changing_ticket(self):
        legacy = self.legacy_ticket()
        other = self.root / "other"
        self.write_skill(other, "unrelated")
        self.runtime.store.save_project({"root": str(other)})
        self.attachment.write_text("attachment as of recovery", encoding="utf-8")

        with patch.object(self.knowledge, "_prepare_ticket_snapshot", wraps=self.knowledge._prepare_ticket_snapshot) as prepare:
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(self.runtime.ensure_ticket_materials, legacy["id"]) for _ in range(2)]
                recovered, same = [future.result() for future in futures]
            prepare.assert_called_once_with(self.project)
        self.assertEqual(recovered, same)
        snapshot = recovered["spec"]["knowledge_snapshot"]
        self.assertEqual(snapshot["capture_source"], "current_authorized_project_backfill")
        self.assertGreaterEqual(snapshot["captured_at"], legacy["spec"]["approved_at"])
        skill = self.skill_revision(snapshot)
        path = f"{skill['prefix']}/method.md"
        self.assertEqual(self.knowledge.read(path, snapshot=snapshot)["content"], "attachment as of recovery")
        self.assertEqual(self.runtime.ticket(legacy["id"]), legacy)
        self.assertEqual(self.runtime.store.runs(legacy["id"]), [])
        self.attachment.write_text("new attachment after recovery", encoding="utf-8")
        with patch.object(self.knowledge, "_prepare_ticket_snapshot") as prepare:
            self.assertEqual(self.runtime.ensure_ticket_materials(legacy["id"]), recovered)
            prepare.assert_not_called()
        self.runtime.close()
        reopened = Runtime(self.root / "state")
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.ensure_ticket_materials(legacy["id"]), recovered)
        self.assertEqual(reopened.knowledge.read(path, snapshot=snapshot)["content"], "attachment as of recovery")

    def test_legacy_registered_project_uses_its_original_read_basis(self):
        saved = self.runtime.save_contract(self.project, {
            "writable": ["README.md"], "stages": {"verify": {"command": ["{python}", "-c", "pass"]}},
        })
        ticket = self.runtime.create_ticket(saved["project"]["id"], "Legacy registered ticket")
        legacy = self.without_snapshot(ticket["id"])
        self.runtime.actions.set_policy("confirm", roots=[], expected_version=1)
        snapshot = self.runtime.ensure_ticket_materials(legacy["id"])["spec"]["knowledge_snapshot"]
        self.assertEqual(self.skill_revision(snapshot)["name"], "local-check")

    def test_legacy_read_authorization_is_rechecked_before_committing(self):
        legacy = self.legacy_ticket()
        capture = self.knowledge._prepare_ticket_snapshot

        def revoke_after_prefetch(root):
            staged = capture(root)
            self.runtime.actions.set_policy("confirm", roots=[], expected_version=1)
            return staged

        with patch.object(self.knowledge, "_prepare_ticket_snapshot", side_effect=revoke_after_prefetch):
            with self.assertRaises(ToolProblem) as error:
                self.runtime.ensure_ticket_materials(legacy["id"])
        self.assertEqual(error.exception.code, "ticket_materials_unavailable")
        self.assertIsNone(self.runtime.store.get_setting(f"knowledge.ticket_backfill:{legacy['id']}"))
        self.assertEqual(self.runtime.ticket(legacy["id"]), legacy)
        with patch.object(self.knowledge, "_prepare_ticket_snapshot") as prepare:
            with self.assertRaises(ToolProblem):
                self.runtime.ensure_ticket_materials(legacy["id"])
            prepare.assert_not_called()

    def test_legacy_project_replaced_at_the_same_path_is_never_scanned(self):
        legacy = self.legacy_ticket()
        self.project.rename(self.root / "moved")
        self.write_skill(self.project, "different-project")
        with patch.object(self.knowledge, "_prepare_ticket_snapshot") as prepare:
            with self.assertRaises(ToolProblem):
                self.runtime.ensure_ticket_materials(legacy["id"])
            prepare.assert_not_called()
        self.assertEqual(self.runtime.ticket(legacy["id"]), legacy)

    def test_legacy_ticket_without_a_valid_original_grant_is_never_scanned(self):
        legacy = self.legacy_ticket()
        self.runtime.store.write("UPDATE actions SET status='failed' WHERE id=?", (legacy["grant_id"],))
        with patch.object(self.knowledge, "_prepare_ticket_snapshot") as prepare:
            with self.assertRaises(ToolProblem):
                self.runtime.ensure_ticket_materials(legacy["id"])
            prepare.assert_not_called()

    def test_first_inline_ticket_and_later_ticket_freeze_distinct_attachment_versions(self):
        self.assertEqual(self.runtime.store.projects(), [])
        with self.assertRaisesRegex(ValueError, "requires a registered project"):
            self.knowledge.capture(self.project)
        other = self.root / "other"
        self.write_skill(other, "unrelated")
        self.runtime.store.save_project({"root": str(other)})

        first = self.ticket_snapshot("First ticket")
        old = self.skill_revision(first)
        self.assertEqual(first["project_root"], str(self.project))
        self.assertEqual(len(self.runtime.store.projects()), 2)
        self.attachment.write_text("attachment B", encoding="utf-8")
        second = self.ticket_snapshot("Second ticket")
        new = self.skill_revision(second)
        self.assertEqual(old["id"], new["id"])
        self.assertEqual(old["content_digest"], new["content_digest"])
        self.assertNotEqual(old["revision"], new["revision"])
        path = f"{old['prefix']}/method.md"
        self.assertEqual(self.knowledge.read(path, snapshot=first)["content"], "attachment A")
        self.assertEqual(self.knowledge.read(path, snapshot=second)["content"], "attachment B")

    def test_unmodified_catalog_and_capture_reuse_archive_and_nested_changes_publish(self):
        first = self.ticket_snapshot("First ticket")
        old = self.skill_revision(first)
        with patch.object(self.knowledge, "_tree", side_effect=AssertionError("unchanged tree was walked")):
            self.assertEqual(self.knowledge.skills(self.project)[0]["revision"], old["revision"])
            self.assertEqual(self.skill_revision(self.knowledge.capture(self.project))["revision"], old["revision"])

        nested = self.skill / "references" / "walkthrough"
        nested.mkdir(parents=True)
        added = nested / "step.md"
        added.write_text("nested attachment", encoding="utf-8")
        second = self.knowledge.capture(self.project)
        path = f"{old['prefix']}/references/walkthrough/step.md"
        method = f"{old['prefix']}/method.md"
        self.assertEqual(self.knowledge.read(path, snapshot=second)["content"], "nested attachment")
        self.attachment.rename(nested / "renamed.md")
        added.unlink()
        third = self.knowledge.capture(self.project)
        self.assertNotEqual(self.skill_revision(second)["revision"], self.skill_revision(third)["revision"])
        for absent in (path, method):
            with self.assertRaises(KeyError):
                self.knowledge.read(absent, snapshot=third)
        self.assertEqual(self.knowledge.read(path, snapshot=second)["content"], "nested attachment")
        self.assertEqual(self.knowledge.read(method, snapshot=first)["content"], "attachment A")

    def test_optional_source_change_after_prefetch_does_not_prevent_first_registration(self):
        optional_path = self.write_skill(self.root / "optional-library", "workspace-note")
        optional = self.knowledge.add_skill(optional_path)
        attachment = optional_path / "method.md"
        attachment.write_text("before capture", encoding="utf-8")
        approval = self.propose("First ticket")
        prepare = self.knowledge._prepare_ticket_snapshot

        def change_after_prefetch(root):
            result = prepare(root)
            attachment.write_text("changed after prefetch", encoding="utf-8")
            return result

        with patch.object(self.knowledge, "_prepare_ticket_snapshot", side_effect=change_after_prefetch):
            receipt = self.confirm(approval)
        self.assertEqual(receipt["approval"]["status"], "succeeded", receipt["result"])
        ticket = self.runtime.store.ticket(receipt["result"]["id"])
        self.assertEqual(self.skill_revision(ticket["spec"]["knowledge_snapshot"])["name"], "local-check")
        self.assertEqual(len(self.runtime.store.projects()), 1)
        self.assertEqual(len(self.runtime.store.tickets()), 1)
        frozen = self.ticket_snapshot("New ticket after attachment edit")
        self.assertEqual(self.knowledge.read(f"{optional['prefix']}/method.md", snapshot=frozen)["content"],
                         "changed after prefetch")

    def test_unreadable_optional_skill_is_omitted_and_disabled_skill_is_never_opened(self):
        self.runtime.store.save_project({"root": str(self.project)})
        disabled_path = self.write_skill(self.project, "disabled") / "SKILL.md"
        unavailable_path = self.write_skill(self.project, "unavailable") / "SKILL.md"
        unavailable_path.write_bytes(b"\xff")
        disabled = next(row for row in self.knowledge.skills(self.project) if row["name"] == "disabled")
        self.knowledge.toggle_skill(disabled["id"], False, root=self.project)
        disabled_path.write_bytes(b"\xff")
        self.knowledge._skill_cache.clear()
        original = self.knowledge._freeze_skill

        def checked(path, *args, **kwargs):
            if path == disabled_path:
                self.fail("Disabled Skill source was opened")
            return original(path, *args, **kwargs)

        with patch.object(self.knowledge, "_freeze_skill", side_effect=checked):
            self.assertEqual({row["name"]: row["enabled"] for row in self.knowledge.skills(self.project)},
                             {"disabled": False, "local-check": True})
            snapshot = self.ticket_snapshot("Continue on the available sources")
        active = self.skill_revision(snapshot)
        self.assertIn("Project guide.", self.knowledge.read(active["virtual_path"], snapshot=snapshot)["content"])
        with self.assertRaises(KeyError):
            self.knowledge.read(disabled["virtual_path"], snapshot=snapshot)

    def test_unavailable_frozen_skill_does_not_hide_the_remaining_catalog(self):
        self.write_skill(self.project, "another")
        snapshot = self.ticket_snapshot("Freeze two optional references")
        catalog = self.knowledge.skills(snapshot=snapshot)
        removed = next(row for row in catalog if row["name"] == "local-check")
        self.runtime.store.set_setting("knowledge.revision:" + removed["scope"], None)
        active, = self.knowledge.skills(snapshot=snapshot)
        self.assertEqual(active["name"], "another")
        self.assertIn("Project guide.", self.knowledge.read(active["virtual_path"], snapshot=snapshot)["content"])
        with self.assertRaises(KeyError):
            self.knowledge.read(removed["virtual_path"], snapshot=snapshot)

    def test_failed_ticket_insert_rolls_back_project_registration(self):
        approval = self.propose("First ticket")
        with patch.object(self.runtime.store, "create_ticket", side_effect=OSError("injected failure")):
            receipt = self.confirm(approval)
        self.assertEqual(receipt["approval"]["status"], "failed")
        self.assertEqual(receipt["result"]["error"], "injected failure")
        self.assertEqual(self.runtime.store.projects(), [])
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_permission_is_rechecked_after_prefetch(self):
        approval = self.propose("First ticket")
        prepare = self.knowledge._prepare_ticket_snapshot

        def revoke_after_prefetch(root):
            result = prepare(root)
            self.runtime.actions.set_policy("confirm", roots=[], expected_version=1)
            return result

        with patch.object(self.knowledge, "_prepare_ticket_snapshot", side_effect=revoke_after_prefetch):
            receipt = self.confirm(approval)
        self.assertEqual(receipt["approval"]["status"], "failed")
        self.assertIn("Authorize reading this project directory", receipt["result"]["error"])
        self.assertEqual(self.runtime.store.projects(), [])
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_unauthorized_root_never_reaches_ticket_snapshot_prefetch(self):
        other = self.root / "other"
        self.write_skill(other, "unrelated")
        with patch.object(self.knowledge, "_prepare_ticket_snapshot") as prepare:
            with self.assertRaisesRegex(PermissionError, "Authorize reading this project directory"):
                self.propose("Ticket outside approved root", root=other)
            prepare.assert_not_called()
        self.assertEqual(self.runtime.store.projects(), [])
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_external_symlinks_are_not_captured(self):
        other = self.root / "other"
        outside = self.write_skill(other, "unrelated")
        try:
            (self.skill / "outside.md").symlink_to(outside / "SKILL.md")
            (self.skill / "outside").symlink_to(outside, target_is_directory=True)
        except (NotImplementedError, OSError) as error:
            self.skipTest(f"Symlinks unavailable: {error}")
        # Execution grants reject linked project entries. A skill can also be
        # selected independently of the files included in an execution grant.
        with self.assertRaisesRegex(ValueError, "Directory links are unsupported"):
            self.propose("Project with links")
        self.runtime.store.save_project({"root": str(self.project)})
        project_skill = self.knowledge.capture(self.project)

        self.knowledge.skill_directory.mkdir(exist_ok=True)
        self.skill.rename(self.knowledge.skill_directory / self.skill.name)
        ticket_skill = self.ticket_snapshot("Project with a user skill")
        for frozen in (project_skill, ticket_skill):
            prefix = self.skill_revision(frozen)["prefix"]
            self.assertEqual(self.knowledge.read(f"{prefix}/method.md", snapshot=frozen)["content"], "attachment A")
            for relative in ("outside.md", "outside/SKILL.md"):
                with self.assertRaises(KeyError):
                    self.knowledge.read(f"{prefix}/{relative}", snapshot=frozen)


if __name__ == "__main__":
    unittest.main()
