import json
import unittest
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.workspace_targets import target_approval_preview
from ascendfirst.workspace_tools import OPERATIONS

if __package__:
    from . import test_agents as agents
else:
    import test_agents as agents


class WorkspaceOperations(unittest.TestCase):
    setUp = agents.AgentTests.setUp
    _script = agents.AgentTests._script
    _wait = agents.AgentTests._wait

    def propose(self, operation, **params):
        return self.runtime.router.workspace(operation, params)["approval"]

    def approve(self, proposal):
        self.assertEqual(proposal["status"], "pending")
        response = self.runtime.confirm_approval(proposal["id"], expected_digest=proposal["digest"])
        self.assertEqual(response["approval"]["status"], "succeeded", response["result"])
        return response["result"]

    def delivered(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        self._script(agents.answer("", ("send", "delegate", {
            "outcome": "verified_delivery", "options": {"criteria": {"checked": {"op": "verified"}}}})),
                     agents.answer("后台已接收"))
        result = self.runtime.route("验证工程", project_id=project["id"])
        return self._wait(result["ticket_id"], "delivered")

    def test_unknown_operation_explains_choices_in_the_same_receipt(self):
        def recover(messages):
            error = json.loads(messages[-1]["content"])
            self.assertEqual((error["code"], error["execution_state"]), ("unknown_operation", "not_run"))
            self.assertEqual({op for ops in error["available_operations"].values() for op in ops}, set(OPERATIONS))
            return agents.answer("", ("retry", "workspace", {"operation": "list_skills"}))

        self._script(agents.answer("", ("wrong", "workspace", {"operation": "unknown_method"})),
                     recover, agents.answer("已查看。"))
        self.assertEqual(self.runtime.route("查看已有技能")["status"], "completed")
        self.assertFalse(self.runtime.actions.list("pending"))

    def test_main_chat_discovers_and_registers_without_creating_a_contract_or_job(self):
        def register(messages):
            help = json.loads(messages[-1]["content"])
            self.assertEqual(set(help["operations"]), set(OPERATIONS))
            return agents.answer("", ("add", "workspace", {"operation": "register_project",
                                 "params": {"root": str(self.root), "name": "demo"}, "approval_reason": "Register demo."}))

        self._script(agents.answer("", ("usage", "workspace", {})), register)
        result = self.runtime.route("请登记工程")
        self.assertFalse(self.runtime.store.projects())
        action, = result["approvals"]
        project = self.approve(action)
        self.assertEqual(self.runtime.store.project(project["id"])["name"], "demo")
        self.assertFalse(self.runtime.store.tickets())
        self.assertFalse((self.root / "ascendfirst.json").exists())
        self.assertNotIn("workspace", [s.schema["name"] for s in self.runtime.router.schemas(intake=True)])
        with self.assertRaises(PermissionError):
            self.runtime.request_approval("workspace", action["params"], role="general_coder", caller_role="main_chat")

    def test_optional_skill_uses_existing_grant_and_is_frozen_on_mount(self):
        help = self.runtime.router.workspace()
        name = "bundled:remote-execution"
        self.assertIn(name, help["optional_skills"])
        with self.assertRaisesRegex(ValueError, "Unknown bundled"):
            self.propose("add_skill", path="bundled:../outside")
        approval = self.propose("add_skill", path=name)
        self.assertFalse(self.runtime.knowledge.skills())
        self.approve(approval)
        snapshot = self.runtime.knowledge.capture()
        skill, = self.runtime.knowledge.skills(snapshot=snapshot)
        self.assertEqual(skill["name"], "remote-execution")
        content = self.runtime.knowledge.read(skill["virtual_path"], snapshot=snapshot)["content"]
        self.assertIn("stage_launcher", content)

    def test_archive_binds_project_version_and_leaves_files_intact(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        stale = self.propose("archive_project", project_id=project["id"])
        self.runtime.store.save_project({"root": str(self.root), "name": "renamed"})
        with self.assertRaises(ActionConflict):
            self.runtime.confirm_approval(stale["id"], expected_digest=stale["digest"])
        self.assertFalse(self.runtime.store.project(project["id"])["archived"])
        saved = self.approve(self.propose("archive_project", project_id=project["id"]))
        self.assertTrue(saved["archived"])
        self.assertTrue((self.root / "source.txt").is_file())

    def test_web_chat_runs_siblings_and_receives_approved_registration_once(self):
        rt = self.runtime
        self._script(agents.answer("", ("register", "workspace", {"operation": "register_project",
                                     "params": {"root": str(self.root)}, "approval_reason": "Register this directory."}),
                             ("inspect", "list_projects", {})),
                     agents.answer("等待登记确认"), agents.answer("", ("refresh", "list_projects", {})),
                     agents.answer("已登记"))
        turn = rt.submit_chat("登记工程，同时查看现有工程。")["turn_id"]
        def completed():
            with rt._chat_condition:
                self.assertTrue(rt._chat_condition.wait_for(lambda: rt.store.one(
                    "SELECT status FROM turns WHERE id=?", (turn,))["status"] == "completed", timeout=5))
        completed()
        self.assertEqual(self.requests[1][-1]["tool_call_id"], "inspect")
        action, = rt.actions.list("pending")
        reply = rt.confirm_approval(action["id"], expected_digest=action["digest"], continue_turn=True)
        self.assertEqual(reply["continued_turn_id"], turn)
        completed()
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(json.loads(self.requests[2][-1]["content"])["result"]["id"], reply["result"]["id"])
        self.assertEqual(json.loads(self.requests[-1][-1]["content"])[0]["id"], reply["result"]["id"])
        self.assertEqual(sum(m["role"] == "approval" for m in rt.store.messages("router")), 1)

    def test_cannot_freeze_unverified_work_or_archive_an_active_job(self):
        project = self.runtime.store.save_project({"root": str(self.root)})
        with self.runtime._condition:
            ticket = self.runtime.store.create_ticket(project["id"], "pending review")
            with self.assertRaisesRegex(ValueError, "verified champion"):
                self.propose("freeze_delivery", ticket_id=ticket["id"])
            pending = self.propose("archive_project", project_id=project["id"])
            result = self.runtime.confirm_approval(pending["id"], expected_digest=pending["digest"])
            self.assertNotEqual(result["approval"]["status"], "succeeded")
            self.assertFalse(self.runtime.store.project(project["id"])["archived"])
            self.runtime.stop_ticket(ticket["id"])

    def test_target_actions_return_ids_without_connecting_or_revealing_launcher(self):
        project = self.runtime.save_contract(self.root, self.contract)["project"]
        with patch.object(self.runtime.environments, "probe", side_effect=AssertionError("no probe")):
            target = self.approve(self.propose("save_target", target={"type": "local", "name": "cpu"}))
            self.assertEqual(self.runtime.router.workspace("list_targets")[0]["id"], target["id"])
            changed = self.approve(self.propose("bind_target", project_id=project["id"], target_id=target["id"]))
            self.assertEqual(changed["project_id"], project["id"])
            command = "private-launcher {command}"
            added = self.approve(self.propose("save_target", target={"name": "custom", "type": "custom", "command": command}))
            self.assertNotIn(command, str([added, self.runtime.router.workspace("list_targets")]))

    def test_unrestricted_can_reuse_only_the_existing_execution_settings(self):
        contract = {**self.contract, "target": {"type": "ssh", "host": "approved", "env": {"MODE": "current"}},
                    "budget": {"max_evals": 3}}
        project = self.runtime.save_contract(self.root, contract)["project"]
        path = self.root / "ascendfirst.json"
        original = path.read_bytes()
        self.runtime.store.set_setting("targets", [
            {"id": "same", "name": "Known alias", "type": "ssh", "host": "approved"},
            {"id": "other", "name": "Another alias", "type": "ssh", "host": "other"},
            {"id": "changed", "name": "Changed settings", "type": "ssh", "host": "approved",
             "env": {"MODE": "other"}},
        ])
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        with patch.object(self.runtime.environments, "probe", side_effect=AssertionError("bind must not connect")):
            args = {"project_id": project["id"], "target_id": "same"}
            reused = self.runtime.router.workspace("bind_target", args, approval_reason="Routine explanation")["approval"]
            self.assertEqual(reused["status"], "succeeded")
            self.assertEqual(reused["receipt"]["project_id"], project["id"])
            self.assertEqual(path.read_bytes(), original)
            for target in ("other", "changed"):
                with self.subTest(target=target):
                    moved = self.runtime.router.workspace("bind_target", {**args, "target_id": target},
                                                          approval_reason="Already saved")["approval"]
                    self.assertEqual(moved["status"], "pending")
            added = self.propose("save_target", target={"name": "New target", "type": "local"})
            self.assertEqual(added["status"], "pending")
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.runtime.store.tickets())

    def test_bind_target_preview_hides_settings_and_falls_back_when_records_change(self):
        project = self.runtime.save_contract(self.root, self.contract, name="Existing project")["project"]
        target = {"id": "remote", "name": "Known target", "type": "ssh", "host": "known-ssh",
                  "env": {"MY_SECRET": "private value"}, "credential": "private credential"}
        self.runtime.store.set_setting("targets", [target])
        action = self.propose("bind_target", project_id=project["id"], target_id="remote")
        self.assertEqual(action["status"], "pending")
        self.assertEqual(target_approval_preview(self.runtime, action), {
            "project_name": "Existing project", "target_name": "Known target", "type": "ssh", "host": "known-ssh",
        })
        self.runtime.store.set_setting("targets", [{**target, "name": "Different name"}])
        self.assertEqual(target_approval_preview(self.runtime, action), {"project_name": "Existing project"})
        self.runtime.store.save_project({"root": str(self.root), "name": "Different project name"})
        self.assertEqual(target_approval_preview(self.runtime, action), {})
        with self.assertRaises(ActionConflict):
            self.runtime.confirm_approval(action["id"], expected_digest=action["digest"])

    def test_ticket_history_freeze_and_grant_reuse(self):
        ticket = self.delivered()
        args = {"ticket_id": ticket["id"]}
        run, = self.runtime.router.workspace("ticket_history", args)["runs"]
        self.assertEqual(run["id"], ticket["champion_run_id"])
        frozen = self.propose("freeze_delivery", **args)
        self.assertEqual(frozen["status"], "succeeded")
        deliveries = self.runtime.router.workspace("ticket_history", {**args, "kind": "deliveries"})["deliveries"]
        self.assertEqual(frozen["receipt"]["run_id"], deliveries[0]["run_id"])
        self.assertEqual(len(self.runtime.store.runs(ticket["id"])), 1)
        with patch.object(self.runtime, "distill_ticket", return_value=[{}]) as distill:
            proposal = self.propose("distill", **args)
            distill.assert_not_called()
            self.assertEqual(self.approve(proposal)["cards"], 1)
        with patch.object(self.runtime, "replan_ticket", return_value=ticket) as replan:
            planned = self.propose("replan", **args)
            self.assertEqual(planned["status"], "succeeded")
            replan.assert_called_once_with(ticket["id"], "", expected_version=ticket["version"])

    def test_budget_increase_is_explicit_and_version_bound(self):
        self.runtime.set_advanced_settings({"max_evals": 5})
        ticket = self.delivered()
        key = ticket["id"]
        old = self.runtime.ticket_details(key)["budget"]["max_evals"]
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        grant = self.propose("extend_budget", ticket_id=key, budget={"max_evals": old + 1})
        stale = self.propose("extend_budget", ticket_id=key, budget={"max_evals": old + 2})
        self.assertEqual(self.runtime.ticket_details(key)["budget"]["max_evals"], old)
        self.approve(grant)
        with self.assertRaises(ActionConflict):
            self.runtime.confirm_approval(stale["id"], expected_digest=stale["digest"])
        self.assertEqual(self.runtime.ticket_details(key)["budget"]["max_evals"], old + 1)

    def test_local_materials_and_restore_use_existing_services(self):
        skill = self.root / "explain"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: explain\ndescription: Explain\n---\nPrivate instruction", encoding="utf-8")
        registered = self.approve(self.propose("add_skill", path=str(skill)))
        self.assertIn(registered["id"], [s["id"] for s in self.runtime.router.workspace("list_skills")])
        disabled = self.approve(self.propose("toggle_skill", skill_id=registered["id"], enabled=False))
        self.assertFalse(disabled["enabled"])
        self.approve(self.propose("mount_docs", path=str(skill), name="manual"))
        self.assertIn("manual", str(self.runtime.router.workspace("list_mounts")))
        card = self.runtime.memory.save({"title": "test", "body": "old body"})
        self.runtime.memory.save({"body": "updated"}, card["id"], expected_version=1)
        revisions = self.runtime.router.workspace("memory_versions", {"card_id": card["id"]})
        self.assertEqual([r["version"] for r in revisions], [2, 1])
        self.assertNotIn("old body", str(revisions))
        receipt = self.approve(self.propose("restore_memory", card_id=card["id"], target_version=1))
        self.assertEqual(receipt["version"], 3)
        self.assertEqual(self.runtime.memory.get(card["id"])["body"], "old body")
        self.assertNotIn("old body", str(receipt))
