"""Intake and environment selection from a user's point of view."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.eval import ProjectContract, manifest, protected, run_snapshot, ssh_client
from ascendfirst.environments import Environments

if __package__:
    from .test_prepare_env import _wheel
    from .test_server import WorkspaceCase
else:
    from test_prepare_env import _wheel
    from test_server import WorkspaceCase


def contract_in(root, check):
    (root / "verify.py").write_text(check, encoding="utf-8")
    contract = ProjectContract({
        "name": "Affine", "writable": ["operator.py"],
        "stages": {"verify": {"command": ["{python}", "-I", "-B", "{source_dir}/verify.py", "{result_path}"]}},
        "target": {"type": "local", "env": {"ORIGINAL_SECRET": "original-only"}},
    }, root)
    contract.save()
    return contract


class EnvironmentJourneys(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.contract = contract_in(self.project_dir, 'import sys\nfrom pathlib import Path\n'
                                    'Path(sys.argv[1]).write_text(\'{"verified":true}\')\n')
        self.project = self.runtime.store.save_project({"root": str(self.project_dir)})["id"]
        self.discovery = patch("ascendfirst.environments.discover_ssh_targets", return_value=[])
        self.connections = self.discovery.start()
        self.addCleanup(self.discovery.stop)
        self.e = self.runtime.environments

    def test_choosing_a_live_editor_destination_does_not_contact_other_hosts_or_rewrite_project(self):
        self.connections.return_value = [{"id": "one", "host": "private-a", "source": "vscode_window",
                                          "observed_at": None},
                                         {"id": "two", "host": "private-b", "source": "remote_ssh_resolved",
                                          "observed_at": None}]
        facts = {"interpreters": [{"path": "/opt/python"}], "cann": {"soc": "fixture", "npu_arch": "X",
                 "installations": [{"version": "x.y"}]}}
        with patch("ascendfirst.environments.ssh_route", return_value="connection-A") as route, \
                patch("ascendfirst.environments._inspect", return_value=facts) as inspect:
            candidates = self.e.probe()
            self.assertNotIn("private-", json.dumps(candidates))
            route.assert_not_called()
            inspect.assert_not_called()
            selection = {"target_id": "vscode:one", "python": "/opt/python", "env": {"SDK_HOME": "/sdk"},
                         "packages": ["build-tool==2.3"]}
            with self.assertRaisesRegex(ValueError, "Probe"):
                self.e.bind(self.contract, selection)
            self.assertEqual(self.e.probe(selection["target_id"])["connection"], "verified")
            inspect.assert_called_once()
            self.assertEqual(inspect.call_args.args[0]["host"], "private-a")
            approval = self.runtime.request_approval("create_ticket", {
                "project_id": self.project, "goal": "用现在连着的环境做验证。", "options": {"environment": selection}})
            preview = self.request("GET", "/api/approvals/" + approval["id"])
            self.assertNotIn("bindings", preview)
            self.assertEqual(preview["execution_target"]["host"], "private-a")
            self.assertEqual(preview["execution_target"]["python"], "/opt/python")
            self.assertEqual(preview["execution_target"]["packages"], ["build-tool==2.3"])
            self.assertEqual(preview["execution_target"]["environment_keys"], ["SDK_HOME"])
            self.assertNotIn("original-only", json.dumps(preview))
            # The SSH alias still exists, but now addresses another instance.
            route.return_value = "connection-C"
            with self.assertRaises(ActionConflict):
                self.runtime.confirm_approval(approval["id"], expected_digest=approval["digest"])
            self.assertEqual(self.runtime.store.tickets(), [])
            self.assertEqual(ProjectContract.load(self.project_dir).as_dict(), self.contract.as_dict())

    def test_host_facts_fill_project_variables_and_reject_retyping_a_short_marketing_name(self):
        sdk = {"set_env": "/kit/A/set_env.sh", "version": "17.test", "npu_arch": "90001"}
        facts = {"interpreters": [{"path": "/bin/python"}], "cann": {
            "soc": "VendorSample900", "installations": [sdk],
            "npu_smi": {"names": ["Sample900-partition2"]}}}
        variables = {"EXPECT_DEVICE": "soc", "PLATFORM_FLAG": "npu_arch", "SOURCE_ME": "set_env",
                     "KIT_RELEASE": "cann_version"}
        contract = ProjectContract({**self.contract.as_dict(), "environment_bindings": variables})
        with self.assertRaisesRegex(ValueError, "Probe"):
            self.e.bind(contract, None)
        with patch("ascendfirst.environments._inspect", return_value=facts):
            self.e.probe("local")
        bound = self.e.bind(contract, {"target_id": "local"})
        self.assertEqual({var: bound.target["env"][var] for var in variables},
                         {"EXPECT_DEVICE": "VendorSample900", "PLATFORM_FLAG": "90001",
                          "SOURCE_ME": "/kit/A/set_env.sh", "KIT_RELEASE": "17.test"})
        self.assertEqual(bound.target["product"], "VendorSample900")
        self.assertNotIn("EXPECT_DEVICE", contract.target.get("env", {}))
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.e.bind(contract, {"target_id": "local", "env": {"EXPECT_DEVICE": "Sample900"}})
        with self.assertRaisesRegex(ValueError, "No matching"):
            self.e.bind(contract, {"target_id": "local", "env": {"SOURCE_ME": "/not/observed"}})

    def test_sdk_choice_uses_the_selected_toolkits_architecture_and_version_together(self):
        contract = ProjectContract({**self.contract.as_dict(),
                                    "environment_bindings": {"SETUP": "set_env", "ARCH": "npu_arch",
                                                              "SDK": "cann_version"}})
        facts = {"interpreters": [{"path": "/bin/python"}], "cann": {"installations": [
            {"set_env": "/old/init", "version": "1", "npu_arch": "111"},
            {"set_env": "/new/init", "version": "2-rc", "npu_arch": "222"}]}}
        with patch("ascendfirst.environments._inspect", return_value=facts):
            self.e.probe("local")
        with self.assertRaisesRegex(ValueError, "Multiple"):
            self.e.bind(contract, {"target_id": "local"})
        bound = self.e.bind(contract, {"target_id": "local", "env": {"SETUP": "/new/init"}})
        self.assertEqual((bound.target["arch"], bound.target["cann_version"]), ("222", "2-rc"))
        self.assertEqual(bound.target["env"]["SDK"], "2-rc")
        with self.assertRaisesRegex(ValueError, "No matching"):
            self.e.bind(contract, {"target_id": "local", "env": {"SETUP": "/new/init", "SDK": "1"}})
        with self.assertRaisesRegex(ValueError, "environment_bindings"):
            ProjectContract({**self.contract.as_dict(), "environment_bindings": {"TOKEN": "unrelated"}})

    def test_rechecking_a_project_ssh_target_can_add_evidence_without_expanding_authority(self):
        data = {**self.contract.as_dict(), "environment_bindings": {"SETUP": "set_env"},
                "target": {"type": "ssh", "host": "lab", "resource_id": "shared"}}
        ProjectContract(data).save()
        self.connections.return_value = [{"id": alias, "host": alias, "source": "vscode_window",
                                          "observed_at": None} for alias in ("lab", "other")]
        facts = {"interpreters": [{"path": "/opt/python"}],
                 "cann": {"soc": "Example", "installations": [{"version": "x", "set_env": "/sdk/setup"}]}}

        def binding(host="lab", **changes):
            return self.runtime._ticket_binding(self.project, "Use this project's device.",
                                                {"environment": {"target_id": "vscode:" + host, **changes}})

        with patch("ascendfirst.environments.ssh_route", return_value="route"), \
                patch("ascendfirst.environments._inspect", return_value=facts):
            self.e.probe("vscode:lab")
            self.e.probe("vscode:other")
            granted = binding()
            self.assertTrue(granted["project_execution"])
            target = granted["execution_grant"]["contract"]["target"]
            self.assertEqual(target["route_digest"], "route")
            self.assertEqual(target["env"]["SETUP"], "/sdk/setup")
            self.assertEqual(target["resource_id"], "shared")
            self.assertEqual(ProjectContract.load(self.project_dir).target, data["target"])
            for args in ({"host": "other"}, {"python": "/opt/python"}, {"env": {"EXTRA": "value"}},
                         {"packages": ["new-dependency"]}):
                with self.subTest(args=args):
                    self.assertFalse(binding(**args)["project_execution"])
            data["target"]["route_digest"] = "different-route"
            ProjectContract(data).save()
            self.assertFalse(binding()["project_execution"])

    def test_same_endpoint_keeps_project_settings_but_moving_hosts_leaves_secrets_behind(self):
        facts = {"interpreters": [{"path": "/opt/python"}]}
        self.runtime.store.set_setting("targets", [
            {"type": "ssh", "id": "a", "host": "same"}, {"type": "ssh", "id": "b", "host": "another"}])
        with patch("ascendfirst.environments.ssh_route", return_value="route"), \
                patch("ascendfirst.environments._inspect", return_value=facts):
            for key in ("local", "saved:a", "saved:b"):
                self.assertNotIn("original-only", json.dumps(self.e.probe(key)))
            selected = self.e.bind(self.contract, {"target_id": "local", "env": {"MODE": "test"}})
            self.assertEqual(selected.target["env"], {"ORIGINAL_SECRET": "original-only", "MODE": "test"})
            self.contract.target.update(type="ssh", host="same", python="/opt/python")
            same = self.e.bind(self.contract, {"target_id": "saved:a"})
            self.assertEqual(same.target["python"], "/opt/python")
            self.assertIn("ORIGINAL_SECRET", same.target["env"])
            other = self.e.bind(self.contract, {"target_id": "saved:b"})
            self.assertNotIn("ORIGINAL_SECRET", other.target.get("env", {}))
            self.assertNotIn("python", other.target)

    def test_a_saved_target_remains_usable_without_editor_history(self):
        self.runtime.store.set_setting("targets", [{"id": "lab", "name": "Lab", "type": "ssh", "host": "actual",
                                                   "env": {"TOKEN": "never-to-model"}}])
        with patch("ascendfirst.environments.ssh_route", return_value="route"), \
                patch("ascendfirst.environments._inspect", return_value={"interpreters": [{"path": "/py"}]}):
            before = self.e.probe()
            self.assertNotIn("never-to-model", json.dumps(before))
            key = next(t["id"] for t in before["targets"] if t["source"] == "saved")
            report = self.e.probe(key)
            self.assertNotIn("never-to-model", json.dumps(report))
            with self.assertRaises(ValueError):
                self.e.bind(self.contract, {"target_id": key, "python": "/not-inspected"})
            selected = self.e.bind(self.contract, {"target_id": key, "python": "/py"})
            self.assertEqual(selected.target["env"], {"TOKEN": "never-to-model"})
            self.assertEqual(selected.target["host"], "actual")
            self.runtime.store.set_setting("targets", [])
            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.e.bind(self.contract, {"target_id": key})

    def test_no_commands_from_a_repo_can_be_embedded_in_the_read_only_probe(self):
        with patch("ascendfirst.environments._inspect") as execute:
            for args in ({"target_id": "-oProxyCommand=invalid"}, {"target_id": "remote-somewhere"},
                         {"target_id": "local", "executables": ["pwd;id"]},
                         {"target_id": "local", "modules": ["file/submodule"]}):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    self.e.probe(**args)
            execute.assert_not_called()
        with patch.dict(os.environ, {"PROGRAMDATA": "configured", "MODEL_PASSWORD": "never"}):
            ssh, env = ssh_client("lab")
            self.assertIn("BatchMode=yes", ssh)
            for option in ("-a", "-x", "ControlMaster=no", "ControlPath=none", "ClearAllForwardings=yes"):
                self.assertIn(option, ssh)
            self.assertIn("PROGRAMDATA", env)
            self.assertNotIn("MODEL_PASSWORD", env)

    def test_real_local_interpreter_works_with_no_editor_or_device(self):
        probe = self.e.probe("local", modules=["math", "not_installed_here"])
        self.assertEqual(probe["connection"], "verified")
        self.assertTrue(probe["interpreters"])
        self.assertFalse(probe["interpreters"][0]["modules"]["not_installed_here"])
        self.assertNotIn(str(Path.home()), json.dumps(probe))
        approved = self.runtime.request_approval("create_ticket", {
            "project_id": self.project, "goal": "只做现成校验", "options": {
                "environment": {"target_id": "local"}, "criteria": {"correct": {"op": "verified"}}}})
        ticket = self.runtime.confirm_approval(approved["id"], expected_digest=approved["digest"])["result"]
        finished = self.wait_until(lambda: self.runtime.ticket_details(ticket["id"]),
                                   lambda t: t["status"] not in {"queued", "running"})
        self.assertEqual(finished["status"], "delivered")
        self.assertEqual(finished["consumed"]["model_calls"], 0)
        self.assertEqual(ProjectContract.load(self.project_dir).target, self.contract.target)


class DependenciesInEvaluation(unittest.TestCase):
    def test_install_only_in_the_evaluation_directory_and_use_the_installed_package(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = root / "repo"
            wheels = project / "wheelhouse"
            wheels.mkdir(parents=True)
            _wheel(wheels, "tiny-golden", "1.2", "def golden(x): return x*2+1\n")
            contract = contract_in(project, '''import json, sys, os, tiny_golden
from pathlib import Path
assert Path(sys.executable).parent.parent == Path(os.environ['VIRTUAL_ENV'])
Path(sys.argv[1]).write_text(json.dumps({'verified': tiny_golden.golden(-3) == -5}))
''')
            contract.target["packages"] = ["tiny-golden==1.2"]
            before = manifest(project)
            sealed = protected(contract, before)
            evidence = run_snapshot(contract, project, sealed, root / "one", None)
            self.assertTrue(evidence["verified"], evidence)
            self.assertEqual(evidence["preparation"]["packages"], [
                {"name": "tiny-golden", "version": "1.2", "source": "wheelhouse"}])
            self.assertFalse((project / "venv").exists())
            self.assertEqual(manifest(project), before)
            contract.target["packages"] = ["missing-local-wheel"]
            bad = run_snapshot(contract, project, sealed, root / "two", None)
            self.assertEqual(bad["status"], "environment_unavailable")
            self.assertEqual(bad["stages"], [])
            self.assertFalse(bad["verified"])
            self.assertEqual(bad["preparation"]["step"], "install")
