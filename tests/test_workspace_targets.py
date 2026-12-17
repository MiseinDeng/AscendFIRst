import json
import tempfile
import unittest
from pathlib import Path

from ascendfirst.actions import ActionConflict
from ascendfirst.runtime import Runtime
from ascendfirst.workspace_targets import apply_target, target_binding, target_list


class WorkspaceTargetsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.runtime = Runtime(self.root / "state")
        self.addCleanup(self.runtime.close)

    def saved(self, *targets):
        self.runtime.store.set_setting("targets", list(targets))

    def test_list_and_save_hide_private_fields_and_keep_them_on_edit(self):
        custom = {"id": "custom", "name": "Existing launcher", "type": "custom",
                  "command": "hidden-launcher {command}", "env": {"TOKEN": "private-env"},
                  "credential": "private-credential"}
        self.saved(custom)
        listed = target_list(self.runtime)
        self.assertEqual(listed, [{"id": "custom", "name": "Existing launcher", "type": "custom",
                                  "environment_keys": ["TOKEN"], "has_command": True}])
        edit = {"target": {"id": "custom", "name": "Renamed launcher", "type": "custom"}}
        result = apply_target(self.runtime, "save_target", edit, target_binding(self.runtime, "save_target", edit))
        self.assertEqual(result["target"]["name"], "Renamed launcher")
        self.assertEqual(self.runtime.store.get_setting("targets"), [{**custom, "name": "Renamed launcher"}])
        for field in ("env", "password", "credential"):
            with self.assertRaises(ValueError):
                target_binding(self.runtime, "save_target", {"target": {**edit["target"], field: "secret"}})
        create = {"target": {"name": "New SSH target", "type": "ssh", "host": "tester@fixture"}}
        pending = target_binding(self.runtime, "save_target", create)
        created = apply_target(self.runtime, "save_target", create, pending)["target"]
        self.assertEqual(created["host"], "tester@fixture")
        with self.assertRaises(ActionConflict):
            apply_target(self.runtime, "save_target", create, pending)

    def test_editing_destination_does_not_forward_hidden_settings(self):
        old = {"id": "remote", "name": "One", "type": "ssh", "host": "one",
               "stage_launcher": ["old-entry", "{argv}"], "python": "/old/python",
               "resource_id": "first", "env": {"TOKEN": "secret"}, "credential": "private",
               "route_digest": "old"}
        self.saved(old)
        change = {"target": {"id": "remote", "name": "Two", "type": "ssh", "host": "two"}}
        grant = target_binding(self.runtime, "save_target", change)
        apply_target(self.runtime, "save_target", change, grant)
        self.assertEqual(self.runtime.store.get_setting("targets"), [change["target"]])

    def test_bind_preserves_same_destination_fields_and_rejects_changed_original(self):
        root = self.root / "project"
        root.mkdir()
        path = root / "ascendfirst.json"
        original = {"stages": {"z-verify": ["fixture"], "a-benchmark": ["fixture"]},
                    "target": {"type": "ssh", "host": "tester@fixture", "env": {"KEEP": "old-secret"}},
                    "local_extension": {"retain": True}}
        path.write_text(json.dumps(original), encoding="utf-8")
        project = self.runtime.store.save_project({"root": str(root), "name": "Sample"})
        target = {"id": "remote", "name": "Remote", "type": "ssh", "host": "tester@fixture",
                  "env": {"SAVED": "saved-value"}, "credential": "private-workspace-only",
                  "stage_launcher": ["enter", "{argv}"]}
        self.saved(target)
        args = {"project_id": project["id"], "target_id": "remote"}
        binding = target_binding(self.runtime, "bind_target", args)
        self.saved({**target, "env": {"SAVED": "changed-after-approval"}})
        with self.assertRaises(ActionConflict):
            apply_target(self.runtime, "bind_target", args, binding)
        self.saved(target)
        binding = target_binding(self.runtime, "bind_target", args)
        path.write_text(json.dumps(original) + "\n", encoding="utf-8")
        with self.assertRaises(ActionConflict):
            apply_target(self.runtime, "bind_target", args, binding)
        binding = target_binding(self.runtime, "bind_target", args)
        self.assertNotIn("old-secret", json.dumps(binding))
        result = apply_target(self.runtime, "bind_target", args, binding)
        self.assertNotIn("saved-value", json.dumps(result))
        updated = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(updated, {**original, "target": {**original["target"], "stage_launcher": ["enter", "{argv}"], "env": {
            "KEEP": "old-secret", "SAVED": "saved-value"}}})
        self.assertEqual(list(updated["stages"]), list(original["stages"]))


if __name__ == "__main__":
    unittest.main()
