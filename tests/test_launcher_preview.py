import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.actions import ExecutionGrant
from ascendfirst.environments import Environments
from ascendfirst.eval import ProjectContract
from ascendfirst.server import WorkspaceHandler
from ascendfirst.store import Store


class LauncherPreviewTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = root.name
        self.handler = WorkspaceHandler.__new__(WorkspaceHandler)
        self.handler.server = SimpleNamespace(runtime=SimpleNamespace(
            _redact=lambda text: text.replace("fixture-provider-credential", "[redacted]")))

    def approval(self, contract, args):
        return {"id": "fixture-approval", "kind": "create_ticket", "status": "pending", "params": args,
                "bindings": {"execution_grant": ExecutionGrant.freeze(contract, {}).as_dict()}}

    def test_environment_launcher_override_is_shown_for_each_stage(self):
        spec = {
            "stages": {"build": ["{python}", "build script.py", "{stage_dir}"],
                       "verify": {"command": ["{python}", "{script}"], "verify": True,
                                  "timeout": 12, "script": "print('verified')"}},
            "target": {"type": "local", "stage_launcher": ["old-run", "{argv}"]},
        }
        contract = ProjectContract(spec, root=self.root)
        selection = {"target_id": "local", "stage_launcher": ["job", "--cwd", "{workspace}", "{argv}", "--wait"]}
        state = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(Path(state) / "state")
        self.addCleanup(store.close)
        environments = Environments(store)
        with patch("ascendfirst.environments._inspect", return_value={"interpreters": [{"path": "/fixture/python"}]}):
            environments.probe("local")
        effective = environments.bind(contract, selection)
        approval = self.approval(effective, {"project_id": "existing-project", "options": {"environment": selection}})
        original = deepcopy(approval)

        preview = self.handler._public_approval(approval)

        self.assertEqual(preview["execution_stages"], [
            {"name": "build", "command": ["job", "--cwd", "{workspace}", "{python}", "build script.py",
                                         "{stage_dir}", "--wait"]},
            {"name": "verify", "command": ["job", "--cwd", "{workspace}", "{python}", "{script}", "--wait"],
             "verify": True, "timeout": 12, "script": "print('verified')"},
        ])
        self.assertEqual(approval, original)
        self.assertEqual(preview["arguments"]["options"]["environment"], {"target_id": "local"})

    def test_inline_launcher_redacts_credentials_without_reordering_arguments(self):
        spec = {"stages": {"verify": ["verify.py"]}, "target": {
            "type": "ssh", "host": "lab", "env": {"PLATFORM_TOKEN": "fixture-target-secret"},
            "stage_launcher": ["job", "--token", "fixture-inline-token", "API_KEY=fixture-inline-key",
                               "Authorization: Bearer fixture-inline-auth", "fixture-provider-credential", "{argv}"],
        }}
        approved = self.approval(ProjectContract(spec, root=self.root), {"contract": spec})

        preview = self.handler._public_approval(approved)

        self.assertEqual(preview["execution_stages"][0]["command"], [
            "job", "--token", "[redacted]", "API_KEY=[redacted]", "Authorization:[redacted]", "[redacted]", "verify.py"])
        self.assertEqual(preview["execution_target"]["environment_keys"], ["PLATFORM_TOKEN"])
        for secret in ("fixture-target-secret", "fixture-inline-token", "fixture-inline-key",
                       "fixture-inline-auth", "fixture-provider-credential"):
            self.assertNotIn(secret, json.dumps(preview))

    def test_array_custom_runner_is_visible_once_and_expanded(self):
        spec = {"target": {"type": "custom", "command": ["run", "{argv}"]},
                "stages": {"verify": ["verify.py", "an argument"]}}
        approval = self.approval(ProjectContract(spec, root=self.root), {"contract": spec})
        preview = self.handler._public_approval(approval)
        self.assertEqual(preview["execution_stages"][0]["command"], ["run", "verify.py", "an argument"])
        self.assertNotIn("command", preview["arguments"]["contract"]["target"])

    def test_contract_without_stage_launcher_retains_existing_preview(self):
        spec = {"target": {"type": "custom", "command": ["run", "{command}"]},
                "stages": {"verify": ["verify.py", "an argument"]}}
        approval = self.approval(ProjectContract(spec, root=self.root), {"contract": spec})

        preview = self.handler._public_approval(approval)

        self.assertEqual(preview["execution_stages"], [{"name": "verify", "command": ["verify.py", "an argument"]}])
        self.assertEqual(preview["arguments"], approval["params"])
