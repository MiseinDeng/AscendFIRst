"""Probe receipts distinguish discovery, route resolution and inspection failures."""

import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ascendfirst.environments import OBSERVATIONS, Environments, project_execution
from ascendfirst.eval import ProjectContract
from ascendfirst.feedback import ToolProblem, tool_failure
from ascendfirst.store import Store


class EnvironmentProbeErrors(unittest.TestCase):
    def setUp(self):
        self.target = {"id": "lab", "name": "Lab", "type": "ssh", "host": "private.example",
                       "env": {"TOKEN": "fixture-secret"}}
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "state")
        self.addCleanup(self.store.close)
        self.store.set_setting("targets", [self.target])
        self.environments = Environments(self.store)
        self.contract = ProjectContract({"stages": {"verify": ["python", "verify.py"]}}, Path(directory))
        discovery = patch("ascendfirst.environments.discover_ssh_targets", return_value=[])
        self.addCleanup(discovery.stop)
        discovery.start()

    def failure(self, code, phase, connection, target_id="saved:lab", **options):
        if connection == "responded":
            receipt = self.environments.probe(target_id, **options)
            self.assertIs(receipt["partial"], True)
            self.assertNotIn("ticket_options", receipt)
            observed = self.environments.observation(target_id)
            self.assertEqual(observed["id"], receipt["receipt_id"])
            self.assertNotEqual(observed["connection"], "verified")
            with self.assertRaisesRegex(ValueError, "successfully"):
                self.environments.successful_probe(target_id, receipt["receipt_id"])
        else:
            with self.assertRaises(ToolProblem) as error:
                self.environments.probe(target_id, **options)
            receipt = tool_failure(error.exception)
        self.assertEqual((receipt["code"], receipt["phase"], receipt["connection"]), (code, phase, connection))
        self.assertTrue(receipt["next_step"])
        self.assertIn("checks", receipt)
        rendered = json.dumps(receipt)
        for sensitive in ("private.example", "fixture-secret", "/private/key", "raw probe output"):
            self.assertNotIn(sensitive, rendered)
        return receipt

    @patch("ascendfirst.environments._inspect")
    @patch("ascendfirst.environments.ssh_route", return_value="changed")
    def test_ticket_probe_never_lists_others_or_bypasses_an_approved_route(self, route, inspect):
        target = {**self.target, "route_digest": "approved"}
        bound = self.environments.probe_bound
        candidates = bound(target, "saved:lab")
        self.assertEqual(candidates["targets"], [{"id": "saved:lab", "type": "ssh"}])
        self.assertNotIn("fixture-secret", json.dumps(candidates))
        route.assert_not_called()
        for destination, selected, code in [
            (target, "local", "unbound_target"),
            ({**target, "stage_launcher": ["wrap", "{argv}"]}, "saved:lab", "wrapped_target"),
            (target, "saved:lab", "unverified_route"),
        ]:
            with self.assertRaises(ToolProblem) as caught:
                bound(destination, "saved:lab", selected)
            result = tool_failure(caught.exception)
            self.assertEqual((result["code"], result["execution_state"]), (code, "not_run"))
            self.assertIn("next_step", result)
        inspect.assert_not_called()
        route.return_value = "approved"
        inspect.return_value = {"machine": "fixture"}
        result = bound(target, "saved:lab", "saved:lab", modules=["yaml"])
        self.assertEqual(result["machine"], "fixture")
        inspect.assert_called_once_with(target, (), ("yaml",), None)
        self.assertEqual(self.store.get_setting(OBSERVATIONS, {}), {})

    def test_discovery_does_not_contact_candidates_and_explains_missing_or_ambiguous_ids(self):
        with patch("ascendfirst.environments.ssh_route") as route, \
                patch("ascendfirst.environments.run_command") as execute:
            discovery = self.environments.probe()
            self.assertFalse(discovery["discovery"]["exhaustive"])
            self.assertFalse(discovery["discovery"]["remote_contacted"])
            self.failure("target_not_found", "target_selection", "not_attempted", "saved:unknown")
            self.store.set_setting("targets", [self.target, {**self.target, "host": "other.example"}])
            receipt = self.failure("ambiguous_target", "target_selection", "not_attempted")
            self.assertEqual(receipt["matches"], 2)
            self.failure("invalid_probe_request", "request_validation", "not_attempted",
                         executables=["cat /private/key"])
        route.assert_not_called()
        execute.assert_not_called()

    def test_a_saved_route_cannot_silently_move_to_a_different_host(self):
        self.target.update(route_digest="original", stage_launcher=["entry", "{argv}"])
        self.store.set_setting("targets", [self.target])
        with patch("ascendfirst.environments.ssh_route", return_value="other"), \
                patch("ascendfirst.environments.run_command") as command:
            self.failure("ssh_route_changed", "route_resolution", "not_attempted")
            command.assert_not_called()
        observation = self.environments.observation("saved:lab")
        self.assertNotEqual(observation["connection"], "verified")
        self.assertFalse(observation["facts"])

    def test_failed_route_resolution_does_not_attempt_inspection_or_reuse_old_observation(self):
        route_errors = (
            (FileNotFoundError("/private/key"), "ssh_client_unavailable"),
            (subprocess.TimeoutExpired(["ssh", "private.example"], 10), "ssh_route_timed_out"),
            (OSError("raw probe output: fixture-secret"), "ssh_route_unavailable"),
        )
        with patch("ascendfirst.environments.run_command") as execute:
            for failure, code in route_errors:
                with self.subTest(code=code), patch("ascendfirst.environments.ssh_route", side_effect=failure):
                    self.environments._record("saved:lab", self.target, {**self.target, "route_digest": "old-route"},
                                              {"interpreters": [{"path": "/fixture/python"}]})
                    self.failure(code, "route_resolution", "not_attempted")
                    observation = self.environments.observation("saved:lab")
                    self.assertNotEqual(observation["connection"], "verified")
                    self.assertFalse(observation["facts"])
            self.target["host"] = "ssh://private.example"
            self.store.set_setting("targets", [self.target])
            self.failure("invalid_ssh_destination", "route_resolution", "not_attempted")
        execute.assert_not_called()

    @patch("ascendfirst.environments.ssh_route", return_value="approved-route")
    @patch("ascendfirst.environments.run_command")
    def test_probe_reports_interpreter_exit_distinctly_from_unconfirmed_connection(self, execute, route):
        result = {"cancelled": False, "timed_out": False, "exit_code": 0, "stdout": "raw probe output",
                  "stderr": "fixture-secret /private/key"}
        cases = (
            ({"timed_out": True}, "probe_timed_out", "unconfirmed"),
            ({"exit_code": 255}, "ssh_probe_incomplete", "unconfirmed"),
            ({"exit_code": 127}, "interpreter_unavailable", "responded"),
            ({"exit_code": 1}, "probe_failed", "responded"),
            ({}, "invalid_probe_response", "responded"),
            ({"stdout": '{"interpreters": [{"path": false}]}'}, "invalid_probe_response", "responded"),
            ({"stdout": '{"interpreters": []}'}, "interpreter_unavailable", "responded"),
        )
        for updates, code, connection in cases:
            with self.subTest(updates=updates):
                execute.return_value = {**result, **updates}
                self.failure(code, "read_only_probe", connection)
        execute.side_effect = OSError("cannot start /private/key")
        self.failure("probe_could_not_run", "read_only_probe", "unconfirmed")
        observation = self.environments.observation("saved:lab")
        self.assertNotEqual(observation["connection"], "verified")
        self.assertFalse(observation["facts"])

    @patch("ascendfirst.environments.ssh_route", return_value="approved-route")
    @patch("ascendfirst.environments.ssh_client", return_value=(["ssh", "fixture"], {}))
    @patch("ascendfirst.environments.run_command")
    def test_prerequisites_are_observed_even_without_python(self, execute, client, route):
        execute.return_value = {"cancelled": False, "timed_out": False, "exit_code": 127,
            "stdout": "", "stderr": "AF_MISSING setsid_wait\nAF_MISSING /private/key\nAF_PREREQUISITES_CHECKED\n"}
        receipt = self.failure("interpreter_unavailable", "read_only_probe", "responded")
        self.assertEqual(receipt["ssh_prerequisites"], {"state": "failed", "missing": ["setsid_wait"]})
        self.assertEqual(receipt["checks"]["command"]["state"], "verified")
        self.assertEqual(receipt["checks"]["workload"]["state"], "unknown")
        execute.assert_called_once()

    @patch("ascendfirst.environments.ssh_route", return_value="approved-route")
    @patch("ascendfirst.environments.ssh_client", return_value=(["ssh", "fixture"], {}))
    @patch("ascendfirst.environments.run_command")
    def test_bind_reuses_partial_ssh_evidence_and_explains_safe_alternatives(self, execute, client, route):
        selected = {"target_id": "saved:lab"}
        execute.return_value = {"cancelled": False, "timed_out": False, "exit_code": 127,
                                "stdout": "raw probe output", "stderr": "fixture-secret /private/key"}
        partial = self.failure("interpreter_unavailable", "read_only_probe", "responded")
        shell = self.environments.bind(self.contract, selected)
        self.assertEqual(shell.target["route_digest"], "approved-route")
        self.assertEqual(shell.target["environment_id"], "saved:lab")
        self.assertFalse(project_execution(self.contract, shell))
        self.assertNotIn("python", shell.target)
        self.assertEqual(self.environments.observation("saved:lab")["connection"], "responded")
        for selection in ({**selected, "packages": ["numpy==2.1.0"]}, {**selected, "python": "/unobserved/python"}):
            with self.subTest(selection=selection), self.assertRaises(ToolProblem) as caught:
                self.environments.bind(self.contract, selection)
            failure = tool_failure(caught.exception)
            self.assertEqual((failure["code"], failure["inspection_status"]), ("interpreter_unavailable", "partial"))
            self.assertEqual((failure["receipt_id"], failure["execution_state"]), (partial["receipt_id"], "not_run"))
            self.assertEqual(failure["checks"], partial["checks"])
            self.assertEqual(failure["checks"]["connection"]["state"], "verified")
            self.assertEqual(failure["checks"]["command"]["state"], "verified")
            self.assertEqual(failure["checks"]["python"]["state"], "failed")
            self.assertEqual(failure["checks"]["workload"]["state"], "unknown")
            self.assertIn("options.environment.python", failure["available"]["python"])
            self.assertIn("options.environment.stage_launcher", failure["available"]["stage_launcher"])
            self.assertIn("target_id", failure["available"]["custom_target"])
            self.assertIn("read_environment_method", failure["available"]["saved_method"])
            self.assertNotIn("fixture-secret", json.dumps(failure))
        wrapped = self.environments.bind(self.contract, {**selected, "stage_launcher": ["approved-entry", "{argv}"]})
        self.assertEqual(wrapped.target["stage_launcher"], ["approved-entry", "{argv}"])
        self.assertFalse(project_execution(self.contract, wrapped))
        execute.assert_called_once()
        client.assert_called_once()

    @patch("ascendfirst.environments.ssh_route", return_value="approved-route")
    @patch("ascendfirst.environments._inspect", return_value={"interpreters": [{"path": "/opt/python"}]})
    def test_binding_distinguishes_missing_expired_and_changed_inspections(self, inspect, route):
        selected = {"target_id": "saved:lab", "python": "/opt/python"}

        def unavailable(state):
            with self.assertRaises(ToolProblem) as caught:
                self.environments.bind(self.contract, selected)
            failure = tool_failure(caught.exception)
            self.assertEqual((failure["code"], failure["inspection_status"]), ("probe_required", state))

        unavailable("missing")
        self.environments.probe("saved:lab")
        record = self.environments.observation("saved:lab")
        self.store.set_setting(OBSERVATIONS, {"saved:lab": {**record, "observed_at": "2000-01-01T00:00:00+00:00"}})
        unavailable("expired")
        self.store.set_setting(OBSERVATIONS, {"saved:lab": record})
        route.return_value = "changed-route"
        unavailable("changed")
        route.return_value = "approved-route"
        self.store.set_setting("targets", [{**self.target, "python": "/opt/python"}])
        unavailable("changed")
        inspect.assert_called_once()
        refreshed = self.environments.probe("saved:lab")
        self.assertEqual(refreshed["connection"], "verified")
        self.assertEqual(self.environments.bind(self.contract, selected).target["python"], "/opt/python")

    @patch("ascendfirst.environments.run_command")
    def test_malformed_optional_inventory_does_not_discard_host_or_device_facts(self, execute):
        for inventory in (None, {"installations": [None], "device_count": 2, "tools": "unknown"},
                          {"installations": [{"version": []}], "tools": {"invalid": "no"}}):
            with self.subTest(inventory=inventory):
                execute.return_value = {"cancelled": False, "timed_out": False, "exit_code": 0,
                    "stdout": json.dumps({"interpreters": [{"path": "/opt/python"}], "cann": inventory})}
                receipt = self.environments.probe("local")
                self.assertEqual(receipt["checks"]["python"]["state"], "verified")
                self.assertEqual(receipt["checks"]["toolchain"]["state"], "unknown")
                if inventory and "device_count" in inventory:
                    self.assertEqual(receipt["checks"]["device"]["state"], "verified")
                self.assertEqual(self.environments.list_configured()[0]["capabilities"], ["Python 3"])

    @patch("ascendfirst.environments.run_command")
    def test_local_probe_does_not_interpret_exit_255_as_ssh_error(self, execute):
        execute.return_value = {"cancelled": False, "timed_out": False, "exit_code": 255}
        self.failure("probe_failed", "read_only_probe", "not_applicable", "local")

    @patch("ascendfirst.environments.ssh_route", return_value="approved-route")
    @patch("ascendfirst.environments.run_command")
    def test_success_keeps_inspection_fields_and_ignores_unsolicited_response_fields(self, execute, route):
        facts = {"platform": "Linux", "machine": "example", "executables": {"make": True},
                 "interpreters": [{"path": "/opt/python"}], "cann": {"installations": []}}
        stdout = json.dumps({**facts, "target_id": "spoofed", "host": "private.example", "env": self.target["env"]})
        execute.return_value = {"cancelled": False, "timed_out": False, "exit_code": 0, "stdout": f"banner\n{stdout}"}
        receipt = self.environments.probe("saved:lab", executables=["make"])
        self.assertEqual(receipt["connection"], "verified")
        self.assertEqual(receipt["target_id"], "saved:lab")
        self.assertEqual(receipt["ticket_options"], {"environment": {"target_id": "saved:lab"}})
        self.assertEqual({key: receipt[key] for key in facts}, facts)
        self.assertNotIn("private.example", json.dumps(receipt))
        self.assertNotIn("fixture-secret", json.dumps(receipt))
        self.assertEqual(self.environments.observation("saved:lab")["facts"], facts)


class EnvironmentLauncherBinding(unittest.TestCase):
    @staticmethod
    def contract(target):
        return ProjectContract({"target": target, "stages": {"verify": {"command": ["python", "verify.py"]}}},
                               Path.cwd())

    def setUp(self):
        self.launcher = ["run-env", "existing", "{argv}"]
        self.replacement = ["run-env", "different", "{argv}"]
        self.lab = {"id": "lab", "type": "ssh", "host": "one"}
        self.other = {"id": "other", "type": "ssh", "host": "two"}
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "state")
        self.addCleanup(self.store.close)
        self.store.set_setting("targets", [self.lab, self.other])
        self.environments = Environments(self.store)
        inspect = patch("ascendfirst.environments._inspect", return_value={"interpreters": [{"path": "/opt/python"}]})
        route = patch("ascendfirst.environments.ssh_route", side_effect=lambda host: "approved-" + host)
        for mocked in (inspect, route):
            self.addCleanup(mocked.stop)
            mocked.start()
        for key in ("local", "saved:lab", "saved:other"):
            self.environments.probe(key)

    def test_local_launcher_is_inherited_only_as_already_approved_and_changes_require_approval(self):
        selection = {"target_id": "local"}
        project = self.contract({"type": "local", "stage_launcher": self.launcher})
        inherited = self.environments.bind(project, selection)
        self.assertEqual(inherited.target["stage_launcher"], self.launcher)
        self.assertTrue(project_execution(project, inherited))
        changed = self.environments.bind(project, {**selection, "stage_launcher": self.replacement})
        self.assertEqual(changed.target["stage_launcher"], self.replacement)
        self.assertFalse(project_execution(project, changed))
        plain = self.contract({"type": "local"})
        self.assertTrue(project_execution(plain, self.environments.bind(plain, selection)))
        self.assertFalse(project_execution(plain, inherited))
        self.assertFalse(project_execution(project, plain))
        self.assertFalse(project_execution(None, inherited))
        with self.assertRaises(ValueError):
            self.environments.bind(project, {**selection, "stage_launcher": None})

    def test_ssh_launcher_stays_on_the_same_endpoint_and_changes_require_approval(self):
        project = self.contract({"type": "ssh", "host": "one", "stage_launcher": self.launcher,
                                 "env": {"TOKEN": "original-endpoint-only"}})
        selection = {"target_id": "saved:lab"}
        inherited = self.environments.bind(project, selection)
        self.assertEqual(inherited.target["stage_launcher"], self.launcher)
        self.assertTrue(project_execution(project, inherited))
        changed = self.environments.bind(project, {**selection, "stage_launcher": self.replacement})
        self.assertFalse(project_execution(project, changed))
        moved = self.environments.bind(project, {"target_id": "saved:other"})
        self.assertNotIn("stage_launcher", moved.target)
        self.assertNotIn("TOKEN", moved.target.get("env", {}))
        self.assertFalse(project_execution(project, moved))

    def test_inherited_launcher_survives_missing_host_python_only_on_its_original_route(self):
        self.store.set_setting(OBSERVATIONS, {})
        project = self.contract({"type": "ssh", "host": "one", "stage_launcher": self.launcher})
        with patch("ascendfirst.environments._inspect") as inspect:
            bound = self.environments.bind(project, {"target_id": "saved:lab"})
            self.assertEqual(bound.target["stage_launcher"], self.launcher)
            self.assertTrue(project_execution(project, bound))
            for selection in ({"target_id": "saved:other"}, {"target_id": "saved:lab", "python": "/not-observed"}):
                with self.assertRaises(ToolProblem) as error:
                    self.environments.bind(project, selection)
                self.assertEqual(error.exception.code, "probe_required")
            inspect.assert_not_called()

    def test_wrapper_variables_without_host_evidence_do_not_inherit_project_permission(self):
        for key, target in [("local", {"type": "local"}), ("saved:lab", {"type": "ssh", "host": "one"})]:
            with self.subTest(key=key):
                project = ProjectContract({"target": {**target, "stage_launcher": self.launcher},
                    "environment_bindings": {"SDK_INIT": "set_env"}, "stages": {"check": ["echo", "sample"]}}, Path.cwd())
                bound = self.environments.bind(project, {"target_id": key, "stage_launcher": self.launcher,
                                                         "env": {"SDK_INIT": "/supplied/by/wrapper"}})
                self.assertFalse(project_execution(project, bound))

    def test_selection_cannot_override_an_invalid_saved_launcher(self):
        self.lab["stage_launcher"] = ["invalid-without-argv"]
        self.store.set_setting("targets", [self.lab, self.other])
        with self.assertRaises(ToolProblem) as error:
            self.environments.bind(self.contract({"type": "local"}),
                                   {"target_id": "saved:lab", "stage_launcher": self.launcher})
        self.assertEqual(error.exception.code, "invalid_launcher")


if __name__ == "__main__":
    unittest.main()
