"""Offline coverage for reusable methods and evidence scoped to one execution target."""

import json
import sys
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ascendfirst.environment_methods import HINTS, METHODS
from ascendfirst.environments import OBSERVATIONS, Environments
from ascendfirst.eval import ProjectContract, SshRoute, manifest, protected, run_snapshot, ssh_route
from ascendfirst.launcher_artifacts import stage_launcher_artifact
from ascendfirst.workspace_targets import apply_target, change_target, target_binding

if __package__:
    from .test_agents import answer
    from .test_server import WorkspaceCase
else:
    from test_agents import answer
    from test_server import WorkspaceCase


METHOD = "From the workspace host, use the dedicated launcher in the approved local configuration."
NOTE = "Use the verified local launcher and verify the destination before each new job."
SOURCE = {"message_id": 1, "turn_id": "fixture", "quote_digest": "fixture-for-verified-call"}
FACTS = {"interpreters": [{"path": "/external/bin/python"}], "cann": {"soc": "Fixture", "installations": []}}


class EnvironmentRegistry(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.project = self.runtime.store.save_project({"root": str(self.project_dir)})["id"]
        self.env = self.runtime.environments
        self.runtime.evaluator.lock_dir = self.root / "resource-locks"
        self.store = self.runtime.store
        mock_probe = patch("ascendfirst.environments._inspect", return_value=FACTS)
        self.inspection = mock_probe.start()
        self.addCleanup(mock_probe.stop)

    def propose(self, receipt_id, **kwargs):
        return self.env.methods.propose(self.runtime, name="Reusable", method=METHOD, note=NOTE, target_id="local",
                                        receipt_id=receipt_id, project_id=self.project, source=SOURCE, **kwargs)

    def test_verified_method_saved_once_and_reusable_in_another_project(self):
        receipt = self.env.probe("local", origin="turn-one")
        identifier = receipt["receipt_id"]
        with self.assertRaises(ValueError):
            self.propose(identifier, turn_id="different-turn")
        saved = self.propose(identifier, turn_id="turn-one")
        self.assertEqual(saved["status"], "saved")
        self.assertEqual(saved["version"], 1)
        chosen = saved["target_id"]
        self.assertEqual(self.runtime.router.read_environment_method(),
                         {"scope": "workspace", "methods": [{"target_id": chosen, "name": "Reusable", "version": 1}]})
        self.assertEqual(self.propose(identifier, turn_id="turn-one"), {**saved, "status": "already_saved"})
        restarted = Environments(self.store, self.runtime.evaluator)
        self.assertEqual(self.request("GET", "/api/decisions")["methods"], [])
        self.assertEqual(len(self.store.get_setting("targets")), 1)
        self.assertEqual(self.runtime.knowledge.skills(), [])
        self.assertNotIn(METHOD, json.dumps(saved))

        other = self.root / "another"
        other.mkdir()
        source = ProjectContract({"stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, other)
        source.save()
        before = (other / "ascendfirst.json").read_bytes()
        bound = restarted.bind(source, {"target_id": chosen})
        self.assertEqual(bound.target["environment_id"], chosen)
        self.assertEqual(bound.target["method_version"], 1)
        self.assertEqual(restarted.read_method(chosen, frozen=bound.target)["method"], METHOD)
        self.assertEqual((other / "ascendfirst.json").read_bytes(), before)
        summary = self.request("GET", "/api/environments")
        self.assertNotIn(METHOD, json.dumps(summary))
        key = chosen.removeprefix("saved:")
        self.assertEqual(self.request("GET", f"/api/environments/{key}")["method"]["method"], METHOD)
        self.request("PUT", f"/api/environments/{key}", {"name": "Renamed"})
        self.assertEqual(restarted.read_method(chosen, frozen=bound.target)["version"], 1)
        self.request("PUT", f"/api/environments/{key}", {"active": False})
        self.assertFalse(self.runtime.router.read_environment_method()["methods"])
        self.assertNotIn(chosen, [row["id"] for row in self.env.probe()["targets"]])
        with self.assertRaises(ValueError):
            restarted.read_method(chosen, frozen=bound.target)
        self.assertEqual(bound.target["environment_id"], chosen)
        self.request("DELETE", f"/api/environments/{key}")
        self.assertIsNone(self.env.observation(chosen))
        self.assertEqual(self.store.get_setting(METHODS), {})

    def test_explicit_project_binding_freezes_method_for_later_tickets_only(self):
        contract = ProjectContract({"stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, self.project_dir)
        contract.save()
        path = self.project_dir / "ascendfirst.json"
        original = path.read_bytes()
        observation = self.env.probe("local", origin="one")
        chosen = self.propose(observation["receipt_id"], turn_id="one")["target_id"]

        def grant():
            return self.runtime._ticket_binding(self.project, "Read current rules")["execution_grant"]

        self.assertNotIn("method_version", grant()["contract"]["target"])
        args = {"project_id": self.project, "target_id": chosen}
        binding = target_binding(self.runtime, "bind_target", args)
        apply_target(self.runtime, "bind_target", args, binding)
        self.assertEqual(path.read_bytes(), original)
        first = grant()
        ticket = {"spec": {"execution_grant": first}}
        frozen = first["contract"]["target"]
        self.assertEqual(self.env.ticket_summary(ticket)["target_id"], chosen)
        self.assertEqual(frozen["method_version"], 1)
        self.assertNotIn(METHOD, json.dumps(first))
        self.assertEqual(self.env.read_method(chosen, frozen=frozen)["method"], METHOD)

        # One ticket can override the default without changing it.
        self.env.probe("local", origin="override")
        override = self.runtime._ticket_binding(self.project, "This ticket only", {"environment": {"target_id": "local"}})
        self.assertNotIn("method_version", override["execution_grant"]["contract"]["target"])
        self.assertEqual(grant()["contract"]["target"], frozen)
        update = self.env.probe(chosen, origin="two")
        self.env.methods.propose(self.runtime, name="Reusable", method="Changed method", target_id=chosen,
                                 receipt_id=update["receipt_id"], turn_id="two")
        self.assertEqual(grant()["contract"]["target"]["method_version"], 2)
        self.assertEqual(self.runtime._ticket_contract(ticket, self.store.project(self.project)).target, frozen)
        with self.assertRaises(ValueError):
            self.env.read_method(chosen, frozen=frozen)
        change_target(self.runtime, chosen.removeprefix("saved:"), {"active": False}, metadata=True)
        with self.assertRaisesRegex(ValueError, "bound environment"):
            grant()
        self.assertEqual(self.runtime._ticket_contract(ticket, self.store.project(self.project)).target, frozen)

    def test_one_receipt_type_is_sufficient_without_a_separate_hint(self):
        receipt = self.env.probe("local", origin="turn")
        args = dict(name="Reusable", method=METHOD, receipt_id=receipt["receipt_id"], turn_id="turn")
        for wrong in ({}, {"target_id": "local", "command": ["launcher"]}):
            with self.assertRaisesRegex(ValueError, "exactly one") as exc:
                self.env.methods.propose(self.runtime, **args, **wrong)
            self.assertEqual(exc.exception.details["execution_state"], "not_run")
        self.assertFalse(self.env.methods.index()["methods"])
        saved = self.env.methods.propose(self.runtime, **args, target_id="local")
        self.assertEqual(self.env.read_method(saved["target_id"])["note"], "")
        self.assertEqual(self.env.methods.index()["methods"][0]["version"], 1)

    def test_no_secret_or_project_path_saved_and_legacy_hints_stay_manageable(self):
        receipt = self.env.probe("local")["receipt_id"]
        other = self.root / "another"
        other.mkdir()
        second = self.store.save_project({"root": str(other)})["id"]
        unicode_root = self.root / "第二个工程"
        unicode_root.mkdir()
        self.store.save_project({"root": str(unicode_root)})
        for project, body in ((self.project, "API_TOKEN=example0123"), (self.project, str(self.project_dir / "private")),
                              (None, (other / "private").as_posix()), (second, json.dumps(str(self.project_dir / "x"))),
                              (None, "workspace = " + json.dumps(str(unicode_root / "out")))):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.env.methods.propose(self.runtime, name="Bad", method=body, project_id=project,
                                         note=NOTE, receipt_id=receipt, target_id="local")
        self.assertFalse(self.store.get_setting(METHODS, {}))
        self.assertFalse(self.store.get_setting("targets", []))
        self.store.set_setting(HINTS, {"legacy": {"id": "old", "name": "Hint", "note": NOTE}})
        hints = self.request("GET", "/api/environment-hints")["hints"]
        self.assertEqual(hints[0]["note"], NOTE)
        self.request("DELETE", "/api/environment-hints/" + hints[0]["id"])
        self.assertEqual(self.env.methods.hints(), [])

    def test_goal_edit_on_a_legacy_ticket_neither_resolves_nor_grants_a_project_route(self):
        contract = ProjectContract({"target": {"type": "ssh", "host": "old"},
                                    "stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, self.project_dir)
        contract.save()
        ticket = self.store.create_ticket(self.project, "Old ticket", {"contract": contract.as_dict()}, status="paused")
        with patch("ascendfirst.environments.ssh_route") as route:
            self.runtime.steer_ticket(ticket["id"], "Only check verification", {"criteria": {"ok": {"op": "verified"}}})
            route.assert_not_called()
            self.inspection.assert_not_called()
        self.assertNotIn("execution_grant", self.store.ticket(ticket["id"])["spec"])

    def test_project_default_pins_resolved_route_and_locks_destination_across_transports(self):
        outputs = [b"host one\nhostname Lab.invalid\nport 22\nuser a\n",
                   b"host two\nhostname lab.invalid\nport 22\nuser b\nproxyjump intermediary\n",
                   b"host three\nhostname lab.invalid\nport 123\nuser b\n"]
        with patch("ascendfirst.eval.ssh_client", return_value=(["client", "fixture"], {})), \
                patch("ascendfirst.eval.subprocess.run", side_effect=[
                    SimpleNamespace(returncode=0, stdout=s) for s in outputs]):
            direct, alternate, different = [ssh_route(name) for name in ("one", "two", "three")]
        self.assertNotEqual(direct, alternate)
        self.assertEqual(direct.resource, alternate.resource)
        self.assertNotEqual(direct.resource, different.resource)
        project = ProjectContract({"target": {"type": "ssh", "host": "one"},
                                   "stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, self.project_dir)
        project.save()
        with patch("ascendfirst.environments.ssh_route", return_value=direct):
            binding = self.runtime._ticket_binding(self.project, "Verify project default")
            self.assertTrue(binding["project_execution"])
            frozen = binding["execution_grant"]["contract"]["target"]
            self.assertEqual(frozen["route_digest"], direct)
            self.assertEqual(frozen["observed_resource_id"], direct.resource)
            self.assertEqual(ProjectContract.load(self.project_dir).target, project.target)
            self.inspection.assert_not_called()
        with patch("ascendfirst.environments.ssh_route", return_value=alternate), self.assertRaisesRegex(
                ValueError, "differs from the saved destination"):
            self.env.bind(ProjectContract.from_dict(binding["execution_grant"]["contract"]), None)

    def test_new_method_for_previously_linked_ssh_route_requires_the_same_destination(self):
        target = {"type": "ssh", "id": "lab", "host": "one", "python": "python3"}
        self.store.set_setting("targets", [target])
        ProjectContract({"stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, self.project_dir).save()
        args = {"project_id": self.project, "target_id": "lab"}
        apply_target(self.runtime, "bind_target", args, target_binding(self.runtime, "bind_target", args))
        contract = ProjectContract.load(self.project_dir)
        self.assertNotIn("route_digest", contract.target)
        with patch("ascendfirst.environments.ssh_route", return_value=SshRoute("route", "device")):
            receipt = self.env.probe("saved:lab", origin="this-turn")
            self.env.methods.propose(self.runtime, name="Lab", method=METHOD, target_id="saved:lab",
                                     receipt_id=receipt["receipt_id"], turn_id="this-turn")
            grant = self.env.bind(contract, None, project_id=self.project)
            self.assertEqual(grant.target["method_version"], 1)
            self.assertEqual(grant.target["observed_resource_id"], "device")
        for changed in (SshRoute("different-route", "device"), SshRoute("route", "another-device")):
            with patch("ascendfirst.environments.ssh_route", return_value=changed), self.assertRaisesRegex(
                    ValueError, "bound environment"):
                self.env.bind(contract, None, project_id=self.project)
        self.assertNotIn("route_digest", ProjectContract.load(self.project_dir).target)

    def test_frozen_ticket_does_not_borrow_evidence_for_another_interpreter(self):
        target = {"type": "ssh", "id": "lab", "host": "one", "python": "python3"}
        self.store.set_setting("targets", [target])
        contract = ProjectContract({"stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, self.project_dir)
        selection = {"target_id": "saved:lab"}
        with patch("ascendfirst.environments.ssh_route", return_value=SshRoute("r", "same")):
            self.env.probe("saved:lab")
            frozen = self.env.bind(contract, selection)
            ticket = {"spec": {"environment": selection, "execution_grant": {"contract": frozen.as_dict()}}}
            self.assertEqual(self.env.ticket_summary(ticket)["connection"], "verified")
            self.store.set_setting("targets", [{**target, "python": "other"}])
            self.env.probe("saved:lab")
            self.assertEqual(self.env.details("lab")["target"]["connection"], "verified")
            old = self.env.ticket_summary(ticket)
            self.assertEqual(old["connection"], "unconfirmed")
            self.assertEqual(old["capabilities"], [])
            self.assertIsNone(old["observed_at"])

    def test_same_resource_uses_same_lock_and_stale_inspection_cannot_bind(self):
        self.store.set_setting("targets", [{"id": key, "name": key, "type": "ssh", "host": host}
                                          for key, host in (("lab", "entry-a"), ("lab2", "entry-b"))])
        with patch("ascendfirst.environments.ssh_route", side_effect=lambda host: SshRoute(host, "same-physical")):
            self.assertTrue(all(row["connection"] == "unconfirmed" for row in self.env.list_configured()))
            self.inspection.assert_not_called()
            for key in ("saved:lab", "saved:lab2"):
                self.env.probe(key)
            contract = ProjectContract({"stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, self.project_dir)
            active = self.env.bind(contract, {"target_id": "saved:lab"})
            with self.runtime.evaluator._resource(active, None) as (_, marker):
                listed = {row["id"]: row for row in self.env.list_configured()}
                self.assertTrue(listed["lab"]["busy"])
                self.assertTrue(listed["lab2"]["busy"])
                marker.touch()
                self.assertEqual(self.env.details("lab2")["target"]["occupancy"], "cleanup_unknown")
            records = self.store.get_setting(OBSERVATIONS)
            records["saved:lab"]["observed_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
            self.store.set_setting(OBSERVATIONS, records)
            self.assertEqual(self.env.details("lab")["target"]["connection"], "stale")
            with self.assertRaisesRegex(ValueError, "Probe"):
                self.env.bind(contract, {"target_id": "saved:lab"})

    def test_custom_launcher_uses_completed_authorized_command_without_claiming_probe_evidence(self):
        completed = {"exit_code": 0, "cancelled": False, "timed_out": False, "stdout": "ready", "stderr": ""}
        with patch("ascendfirst.runtime.run_command", return_value=completed):
            action = self.runtime.request_approval("run_command", {"root": str(self.project_dir),
                       "command": "approved-launcher --fixture --verify", "workspace": "fresh"}, scope={"turn_id": "this-turn"})
            if action["status"] == "pending":
                self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])
        action = self.runtime.actions.get(action["id"])
        self.assertEqual(action["status"], "succeeded", action["receipt"])
        self.assertEqual(action["bindings"]["_authority"]["scope"]["turn_id"], "this-turn")
        common = {"name": "Custom", "method": METHOD, "note": NOTE, "receipt_id": action["id"],
                  "project_id": self.project, "turn_id": "this-turn", "source": SOURCE}
        with self.assertRaises(ValueError):
            self.env.methods.propose(self.runtime, **common, command=["different-launcher", "{argv}"])
        with self.assertRaises(ValueError):
            self.env.methods.propose(self.runtime, **common, command=["approved-launcher", "{argv}"])
        with self.assertRaises(ValueError):
            self.env.methods.propose(self.runtime, **common, command=["approved-launcher", "--other-destination", "{argv}"])
        saved = self.env.methods.propose(self.runtime, **common, command=["approved-launcher", "--fixture", "{argv}"])
        chosen = saved["target_id"]
        self.assertEqual(self.env.read_method(chosen)["receipt"]["kind"], "completed_command")
        self.assertEqual(self.env.probe(chosen)["connection"], "unconfirmed")
        self.inspection.assert_not_called()
        contract = ProjectContract({"stages": {"verify": ["echo", "ok"]}, "writable": ["x.txt"]}, self.project_dir)
        bound = self.env.bind(contract, {"target_id": chosen})
        self.assertEqual(bound.target["command"], ["approved-launcher", "--fixture", "{argv}"])
        self.assertEqual(bound.target["method_version"], 1)

    def test_verified_method_without_a_quote_is_deduplicated_across_restarts(self):
        self.store.set_setting("targets", [{"name": "Fixture", "type": "ssh", "host": "fixture", "id": "fixture"}])
        with patch("ascendfirst.environments.ssh_route", return_value="mock-route"):
            receipt = self.env.probe("saved:fixture", origin="turn")
            args = {"name": "Fixture", "method": METHOD, "note": NOTE, "receipt_id": receipt["receipt_id"],
                    "turn_id": "turn", "project_id": self.project, "target_id": "saved:fixture"}
            saved = self.env.methods.propose(self.runtime, **args)
            self.assertEqual(saved["status"], "saved")
            self.assertNotIn("source", self.env.read_method(saved["target_id"]))
            restarted = Environments(self.store)
            repeat = restarted.methods.propose(self.runtime, **args)
            self.assertEqual(repeat, {**saved, "status": "already_saved"})
            receipt = restarted.probe("saved:fixture", origin="turn2")
            updated = restarted.methods.propose(self.runtime, **{**args, "receipt_id": receipt["receipt_id"],
                                                                "turn_id": "turn2", "method": METHOD + " Changed."})
            self.assertEqual(updated["version"], 2)
            self.assertEqual(updated["target_id"], saved["target_id"])
            self.assertEqual(len(self.store.get_setting("targets")), 1)

    def test_authorized_automatic_reproduction_can_offer_a_method(self):
        runtime = self.runtime
        runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        replies = iter([answer("", ("connect", "run_command", {"command": "reviewed-launcher --destination --connect",
                                                               "workspace": "copy"})), answer("Connected.")])
        runtime.providers.complete = lambda *_args, **_kwargs: next(replies)
        completed = {"exit_code": 0, "cancelled": False, "timed_out": False, "stdout": "ready", "stderr": ""}
        with patch("ascendfirst.runtime.run_command", return_value=completed):
            reply = runtime.route("Check the proposed external connection.", project_id=self.project)
        action, = reply["approvals"]
        self.assertEqual(action["status"], "succeeded")
        turn_id = action["bindings"]["_authority"]["scope"]["turn_id"]
        proposal = {"name": "Remote launcher", "method": METHOD, "note": NOTE, "receipt_id": action["id"],
                    "project_id": self.project, "turn_id": turn_id,
                    "command": ["reviewed-launcher", "--destination", "{argv}"]}
        saved = self.env.methods.propose(runtime, **proposal)
        self.assertEqual(saved["status"], "saved")
        self.assertIn("invocation_digest", self.env.read_method(saved["target_id"])["receipt"])
        self.assertFalse(runtime.actions.list("pending"))

    def test_standalone_reproduction_with_selected_project_respects_existing_grants(self):
        runtime = self.runtime
        launcher = {"command": f'"{sys.executable}" launch.py --check',
                    "runner_path": "launch.py", "runner_content": "from sys import argv\nassert argv[1:] == ['--check']\n",
                    "workspace": "default"}
        replies = iter([answer("", ("outside", "run_command", launcher)), answer("Stopped."),
                        answer("", ("ambiguous", "run_command", {**launcher, "project_id": self.project})),
                        answer("", ("verify", "run_command", launcher)), answer("Done.")])
        runtime.providers.complete = lambda *_args, **_kwargs: next(replies)
        runtime.route("Inspect the scope.", project_id=self.project)
        self.assertFalse(runtime.actions.list("pending"))
        self.assertFalse((runtime.default_workspace / "launch.py").exists())
        runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        action, = runtime.route("Reproduce outside this project.", project_id=self.project)["approvals"]
        self.assertEqual(action["status"], "succeeded", action)
        self.assertTrue(action["bindings"]["default_workspace"])
        self.assertFalse((self.project_dir / "launch.py").exists())
        proposal = self.env.methods.propose(runtime, name="Test", method=METHOD, note=NOTE, receipt_id=action["id"],
                     project_id=self.project, turn_id=action["bindings"]["_authority"]["scope"]["turn_id"],
                     command=[sys.executable, "launch.py", "{argv}"])
        self.assertEqual(proposal["status"], "saved")
        self.assertEqual(self.env.read_method(proposal["target_id"])["method"], METHOD)

    def test_unfamiliar_client_from_help_to_review_without_a_discovery_or_approval_prerequisite(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        client = self.root / "fixture-client.py"
        client.write_text("import sys, subprocess\n"
                          "if sys.argv[1:] == ['--help']: print('use execute -- followed by the command')\n"
                          "elif sys.argv[1:3] == ['execute', '--']: raise SystemExit(subprocess.call(sys.argv[3:]))\n"
                          "else: raise SystemExit(2)\n", encoding="utf-8")
        script = ("import sys, subprocess\n"
                  f"raise SystemExit(subprocess.call([sys.executable, {str(client)!r}, 'execute', '--', *sys.argv[1:]]))\n")
        requests = []

        def complete(messages, **_):
            def result(identifier):
                return next(json.loads(row["content"]) for row in messages if row.get("tool_call_id") == identifier)
            requests.append(messages)
            if len(requests) == 1:
                return answer("", ("help", "run_command", {"command": f'"{sys.executable}" "{client}" --help'}))
            if len(requests) == 2:
                self.assertIn("execute --", str(result("help")["result"]))
                return answer("", ("verify", "run_command", {"workspace": "default",
                    "runner_path": "standalone.py", "runner_content": script,
                    "command": f'"{sys.executable}" standalone.py "{sys.executable}" -V'}))
            if len(requests) == 3:
                receipt = result("verify")
                self.assertEqual(receipt["result"]["exit_code"], 0)
                return answer("", ("offer", "propose_environment_method", {
                    "name": "Fixture client", "method": METHOD, "note": NOTE,
                    "receipt_id": receipt["approval"]["id"], "command": [sys.executable, "standalone.py", "{argv}"]}))
            if len(requests) == 4:
                self.assertEqual(result("offer")["status"], "saved")
                return answer("", ("independent", "save_file", {"path": "report.txt", "content": "ready"}))
            return answer("Ready.")

        self.runtime.providers.complete = complete
        hint = {"id": "unrelated", "source": "fixture", "host": "other-service"}
        with patch("ascendfirst.environments.discover_ssh_targets", return_value=[hint]) as discovery, \
                patch("ascendfirst.environments.ssh_route") as route:
            self.runtime.route("Use the supplied client and write the report.", project_id=self.project)
            discovery.assert_not_called()
            route.assert_not_called()
        self.inspection.assert_not_called()
        self.assertEqual((self.project_dir / "report.txt").read_text(encoding="utf-8"), "ready")
        self.assertFalse(self.runtime.actions.list("pending"))
        self.assertFalse(self.runtime.questions.pending())
        chosen, = self.store.get_setting(METHODS)
        self.assertEqual(Environments(self.store).read_method(chosen)["method"], METHOD)

    def test_mismatched_or_chained_reproduction_is_not_a_success_receipt(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        completed = {"exit_code": 0, "cancelled": False, "timed_out": False, "stdout": "ready", "stderr": ""}
        args = {"root": str(self.project_dir), "workspace": "copy"}
        with patch("ascendfirst.runtime.run_command", return_value=completed):
            action = self.runtime.request_approval("run_command", {**args, "command": "launcher --probe --check && good"},
                                                    scope={"turn_id": "fixture"})
        self.assertEqual(action["status"], "succeeded")
        with self.assertRaises(ValueError):
            self.env.methods.propose(self.runtime, name="Fixture", method=METHOD, note=NOTE, receipt_id=action["id"],
                                     project_id=self.project, turn_id="fixture", command=["launcher", "--probe", "{argv}"])
        self.assertFalse(self.store.get_setting(METHODS, {}))

    def test_reproduced_independent_script_is_pinned_and_change_requires_new_evidence(self):
        runtime = self.runtime
        runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        proof = "from subprocess import call\nfrom sys import argv\nraise SystemExit(0 if argv[1:] == ['--check'] else call(argv[1:]))\n"
        command = f'"{sys.executable}" launcher.py --check'
        responses = iter([answer("", ("reproduce", "run_command", {"command": command, "workspace": "copy",
            "runner_path": "launcher.py", "runner_content": proof})), answer("Reproduced.")])
        runtime.providers.complete = lambda *_args, **_kwargs: next(responses)
        action, = runtime.route("Reproduce the independent environment launcher locally.", project_id=None)["approvals"]
        self.assertEqual(action["status"], "succeeded", action["receipt"])
        script = runtime.default_workspace / "launcher.py"
        setup = {"name": "Pinned launcher", "method": METHOD, "note": NOTE, "receipt_id": action["id"],
                 "project_id": None, "turn_id": action["bindings"]["_authority"]["scope"]["turn_id"]}
        with self.assertRaises(ValueError):
            self.env.methods.propose(runtime, **setup, command=[sys.executable, "substitute.py", "{argv}"])
        result = self.env.methods.propose(runtime, **setup, command=[sys.executable, "launcher.py", "{argv}"])
        chosen = result["target_id"]
        self.assertEqual(self.env.read_method(chosen)["receipt"]["script"]["path"], str(script))
        self.assertNotIn(proof, json.dumps(result))
        self.assertFalse(self.request("GET", "/api/decisions")["methods"])
        script.write_text("# unrelated file\npass\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.env.read_method(chosen)
        changed = self.env.details(chosen.removeprefix("saved:"))
        self.assertIsNone(changed["method"])
        self.assertNotIn("unrelated file", json.dumps(changed))
        script.write_bytes(proof.encode())
        initial = ProjectContract({"stages": {"verify": [sys.executable, "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('{\"verified\":true}')", "{result_path}"]},
            "writable": ["x.txt"]}, self.project_dir)
        contract = self.env.bind(initial, {"target_id": chosen})
        with self.assertRaisesRegex(ValueError, "pinned local file"):
            ProjectContract({**contract.as_dict(), "target": {**contract.target, "type": "ssh", "host": "fixture"}})
        source = manifest(self.project_dir)
        sealed = protected(contract, source)
        verified = run_snapshot(contract, self.project_dir, sealed, self.root / "verified-launcher", None)
        self.assertTrue(verified["verified"], verified)
        rendered = [sys.executable, str(script), "work"]
        with stage_launcher_artifact(contract.target, rendered, self.root) as launched:
            self.assertNotEqual(launched[1], rendered[1])
            script.write_text("pass\n", encoding="utf-8")
            self.assertEqual(Path(launched[1]).read_bytes(), proof.encode())
        self.assertFalse(Path(launched[1]).exists())
        result = run_snapshot(contract, self.project_dir, sealed, self.root / "stale-launcher", None)
        self.assertEqual(result["status"], "environment_unavailable")
        self.assertEqual(result["stages"], [])
        self.assertIn("launcher script changed", result["error"])

    def test_model_can_read_in_turn_without_recording_the_proposal_or_method(self):
        requests = []
        user = "Inspect the fixture and remember its reusable environment method."

        def complete(messages, **_):
            requests.append(messages)
            if len(requests) == 1:
                return answer("", ("probe", "probe_environment", {"target_id": "local"}))
            if len(requests) == 2:
                receipt = next(json.loads(row["content"]) for row in messages if row.get("tool_call_id") == "probe")
                original, = self.store.handoff_messages(self.project, turn_id=self.runtime.router.turn_id)
                return {**answer(METHOD, ("propose", "propose_environment_method", {
                    "name": "Reusable", "method": METHOD, "note": NOTE, "receipt_id": receipt["receipt_id"],
                    "target_id": "local", "source_quote": {"message_id": original["id"], "text": user}})),
                        "reasoning_content": METHOD}
            if len(requests) == 3:
                self.assertIn(METHOD, json.dumps(messages))
                return answer("The review is ready.")
            if len(requests) == 4:
                self.assertNotIn(METHOD, json.dumps(messages))
                return answer("", ("read", "read_environment_method", {"target_id": chosen}))
            self.assertIn(METHOD, json.dumps(messages))
            return answer("The approved method is available.")

        self.runtime.providers.complete = complete
        self.runtime.route(user, project_id=self.project)
        chosen, = self.store.get_setting(METHODS)
        self.assertEqual(self.request("GET", "/api/decisions")["methods"], [])
        self.runtime.route("Read the approved method for this work.", project_id=self.project)
        self.assertEqual(len(requests), 5)
        messages = self.store.messages("router")
        self.assertTrue(any(row["role"] == "tool" for row in messages))
        self.assertNotIn(METHOD, json.dumps(messages))
        self.assertNotIn(NOTE, json.dumps(messages))
