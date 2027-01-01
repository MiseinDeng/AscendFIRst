import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ascendfirst.actions import ActionConflict, ActionService, ExecutionGrant, file_write_binding
from ascendfirst.eval import ProjectContract, manifest, safe_path
from ascendfirst.store import Store


class Crash(BaseException):
    """Simulate a crash after claim while keeping the already committed database."""


class ActionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.state = base / "state"
        self.root = base / "project"
        self.root.mkdir()
        self.store = Store(self.state)
        self.addCleanup(self.store.close)
        self.actions = ActionService(self.store)
        self.project = self.store.save_project({"root": str(self.root)})
        self.command = {"root": str(self.root), "command": "probe"}
        self.contract_data = {"writable": ["src/**"], "trusted_execution": ["src/check.txt"],
                              "stages": {"verify": ["verify"], "measure": ["measure"]}}
        self.source = self.root / "src"
        self.source.mkdir()
        self.code = self.source / "kernel.txt"
        self.check = self.source / "check.txt"
        self.code.write_bytes(b"kernel-v1")
        self.check.write_bytes(b"check-v1")
        self.contract = ProjectContract.from_dict(self.contract_data, root=self.root)
        self.contract.save()

    def _command_handler(self, handler):
        self.actions.register("run_command", lambda args: {"root": args["root"]}, handler)

    def _policy(self, mode, **options):
        return self.actions.set_policy(mode, expected_version=self.actions.policy()["revision"], **options)

    def _writes(self):
        def bindings(args):
            if set(args) != {"root", "path", "content"} or not isinstance(args["content"], str):
                raise ValueError("Write needs root, path, and content")
            root = Path(args["root"])
            path = safe_path(root, args["path"])
            writable = self.contract.allows(path.relative_to(root).as_posix())
            return {"root": str(root), "path": str(path), "protected": not writable, "draft_writable": writable,
                    "file_change": file_write_binding(path, args["content"].encode("utf-8"))}

        def handler(args, action):
            path = Path(action["bindings"]["path"])
            path.write_bytes(args["content"].encode("utf-8"))
            return {"path": str(path)}

        self.actions.register("write_file", bindings, handler)

    def test_a01_sixteen_parallel_confirmations_claim_once(self):
        called = []
        self._command_handler(lambda args, row: called.append(row["id"]) or {"exit_code": 0})
        proposed = self.actions.propose("run_command", self.command)
        barrier = threading.Barrier(16)

        def confirm():
            barrier.wait(timeout=5)
            try:
                return self.actions.confirm(proposed["id"])["status"]
            except ActionConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=16) as pool:
            outcomes = list(pool.map(lambda _: confirm(), range(16)))
        self.assertEqual(outcomes.count("succeeded"), 1)
        self.assertEqual(outcomes.count("conflict"), 15)
        self.assertEqual(called, [proposed["id"]])

    def test_a02_recovery_does_not_replay_unresolved_command(self):
        self._command_handler(lambda *_: self.fail("Claim alone must not execute"))
        proposed = self.actions.create_action("run_command", self.command, request_key="crash")
        self.actions.claim_action(proposed["id"], proposed["digest"], proposed["policy_rev"])
        self.assertEqual(self.actions.get(proposed["id"])["status"], "running")
        reopened = ActionService(self.store)
        self.assertEqual(reopened.recover_inflight_actions()[0]["status"], "unknown")
        self.assertEqual(reopened.recover(), [])
        with self.assertRaises(ActionConflict):
            reopened.confirm(proposed["id"])

    def test_a03_request_replays_receipt_and_conflicting_inputs_return_409(self):
        calls = []
        self._command_handler(lambda args, row: calls.append(args) or {"exit_code": 0})
        first = self.actions.propose("run_command", self.command, request_key="request-1")
        self.actions.confirm(first["id"])
        same = self.actions.propose("run_command", dict(reversed(list(self.command.items()))), request_key="request-1")
        self.assertEqual((same["id"], same["receipt"]), (first["id"], {"exit_code": 0}))
        with self.assertRaises(ActionConflict) as conflict:
            self.actions.propose("run_command", {**self.command, "command": "different"}, request_key="request-1")
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertEqual(calls, [{**self.command, "workspace": "copy"}])
        with self.assertRaises(ActionConflict):
            self.actions.propose("run_command", {**self.command, "workspace": "project"}, request_key="request-1")

    def test_a04_contract_binding_and_policy_revision_are_rechecked(self):
        calls = []
        project = self.project

        def validator(args):
            contract = ProjectContract.load(self.root)
            return {"root": str(self.root), "grant": ExecutionGrant.freeze(contract, {"runs": 2}, self.state).as_dict()}

        self.actions.register("create_ticket", validator, lambda args, row: calls.append(row["id"]))
        request = {"project_id": project["id"], "goal": "Keep exact latency and memory limits."}
        proposed = self.actions.propose("create_ticket", request)
        updated = {**self.contract_data, "stages": {"measure": ["measure"], "verify": ["verify"]}}
        ProjectContract.from_dict(updated, root=self.root).save()
        with self.assertRaisesRegex(ActionConflict, "bindings changed"):
            self.actions.confirm(proposed["id"])
        self.assertEqual(self.actions.get(proposed["id"])["status"], "expired")
        second = self.actions.propose("create_ticket", request)
        self._policy("project_turbo")
        with self.assertRaisesRegex(ActionConflict, "policy changed"):
            self.actions.confirm(second["id"])
        self.assertEqual(calls, [])

    def test_a05_source_write_does_not_extend_frozen_execution_grant(self):
        self._writes()
        self._policy("project_turbo")
        grant = ExecutionGrant.freeze(ProjectContract.load(self.root), {"runs": 3}, self.state)
        self.assertEqual(grant, ExecutionGrant.from_dict(grant.as_dict()))
        changed = self.actions.propose("write_file", {"root": str(self.root), "path": "src/kernel.txt", "content": "v2"})
        self.assertEqual(changed["status"], "succeeded")
        with self.assertRaisesRegex(ActionConflict, "baseline source changed"):
            grant.revalidate(ProjectContract.load(self.root), self.state)
        grant.validate_overlay(manifest(self.root, exclude=self.state), self.contract)
        protected = self.actions.propose("write_file", {"root": str(self.root), "path": "src/check.txt", "content": "v2"})
        self.assertEqual(protected["status"], "pending")
        self.actions.confirm(protected["id"])
        with self.assertRaisesRegex(ActionConflict, "trusted_execution_manifest"):
            grant.revalidate(ProjectContract.load(self.root), self.state, check_baseline=False)
        with self.assertRaisesRegex(ActionConflict, "protected"):
            grant.validate_overlay(manifest(self.root, exclude=self.state), self.contract)

    def test_a06_model_cannot_grant_scope_or_change_approval_mode(self):
        self._command_handler(lambda *_: {"exit_code": 0})
        for mode in ("confirm", "project_turbo", "unrestricted_turbo"):
            self._policy(mode)
            with self.assertRaises(PermissionError):
                self.actions.propose("set_approval_mode", {"mode": "unrestricted_turbo"})
            with self.assertRaises(PermissionError):
                self.actions.propose("set_roots", {"roots": [str(self.root.parent)]})
            with self.assertRaises(PermissionError):
                self.actions.propose("run_command", self.command, origin="control_plane", role="user")
            self.assertEqual(self.actions.policy()["mode"], mode)
        with self.assertRaises(ActionConflict):
            self.actions.set_policy("project_turbo", expected_version=0)
        self.assertEqual(self.store.get_setting("approval_policy")["mode"], "unrestricted_turbo")
        self._writes()
        self._policy("project_turbo")
        external = self.root.parent / "external"
        (external / "src").mkdir(parents=True)
        outside = self.actions.propose("write_file", {"root": str(external), "path": "src/kernel.txt", "content": "v2"})
        self.assertEqual(outside["status"], "pending")
        self.assertFalse((external / "src" / "kernel.txt").exists())

    def test_a07_ticket_coder_is_confined_to_draft_and_dedicated_eval(self):
        self._writes()
        self.actions.register("create_memory", lambda args: {}, lambda *_: self.fail("Coder wrote memory"))
        self.actions.register("run_eval", lambda args: {"valid_grant": True, **args}, lambda *_: {"verified": True})
        self._policy("unrestricted_turbo")
        draft = self.state / "tickets" / "t1" / "author"
        (draft / "src").mkdir(parents=True)
        attempt = {"ticket_id": "t1", "attempt_no": 2}
        options = {"role": "ticket_coder", "scope": {"draft_root": str(draft), **attempt}}
        permitted = self.actions.propose("write_file", {"root": str(draft), "path": "src/kernel.txt", "content": "v2"}, **options)
        self.assertEqual(permitted["status"], "succeeded")
        self.assertEqual(self.actions.propose("run_eval", attempt, **options)["receipt"], {"verified": True})
        with self.assertRaises(PermissionError):
            self.actions.propose("run_eval", {**attempt, "attempt_no": 1}, **options)
        with self.assertRaises(PermissionError):
            self.actions.propose("create_memory", {"topic": "result", "body": "evidence"}, **options)
        with self.assertRaises(PermissionError):
            self.actions.propose("write_file", {"root": str(self.state), "path": "model-secrets.json", "content": "v2"}, **options)
        with self.assertRaises(PermissionError):
            self.actions.propose("write_file", {"root": str(draft), "path": "src/check.txt", "content": "v2"}, **options)

    def test_a08_side_transfer_copies_text_without_capabilities(self):
        self._command_handler(lambda *_: self.fail("Side chat issued a command"))
        self._policy("unrestricted_turbo")
        for role, kwargs in (("side_chat", {}), ("general_coder", {"caller_role": "side_chat"})):
            with self.assertRaises(PermissionError):
                self.actions.propose("run_command", self.command, origin="side:tab", role=role, **kwargs)
        text = "  由主对话处理。\nOriginal scope retained as text only.  "
        self.assertEqual(self.actions.transfer_side("tab", text), {"origin": "forwarded", "role": "user", "content": text})
        messages = self.store.messages("router")
        self.assertEqual([(row["role"], row["content"]) for row in messages], [("user", text)])
        self.assertEqual(self.store.one("SELECT meta FROM messages WHERE seq=?", (messages[0]["id"],))["meta"],
                         '{"origin":"forwarded"}')
        self.assertEqual(self.actions.list(), [])

    def test_a09_closing_side_expires_pending_approval(self):
        self.actions.register("read_file", lambda args: {"path": str(self.code), "root": str(self.root)},
                              lambda *_: self.fail("Closed side executed pending read"))
        proposed = self.actions.propose("read_file", {"path": "src/kernel.txt", "root": str(self.root)},
                                        origin="side:tab", role="side_chat", require_confirmation=True)
        self.assertEqual(self.actions.expire_side("tab"), 1)
        self.assertEqual(self.actions.get(proposed["id"])["status"], "expired")
        with self.assertRaises(ActionConflict):
            self.actions.confirm(proposed["id"])
        with self.assertRaises(ActionConflict):
            self.actions.transfer_side("tab", "Late forward")

    def test_a10_wrong_parameter_shapes_never_reach_validator_or_handler(self):
        self.actions.register("run_command", lambda *_: self.fail("Invalid input reached validator"),
                              lambda *_: self.fail("Invalid input executed"))
        for arguments in ([], {**self.command, "command": []}, {**self.command, "command": [""]},
                          {**self.command, "command": ["probe", 1]}, {**self.command, "command": ["probe", "\0"]},
                          {**self.command, "timeout": True},
                          {**self.command, "timeout": float("inf")}, {**self.command, "runner_path": "custom.py"},
                          {**self.command, "role": "user"}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                self.actions.propose("run_command", arguments)
        self.assertEqual(self.actions.list(), [])

    def test_three_mode_matrix_applies_resource_grants_before_dispatch(self):
        existing = {"root": str(self.root), "path": str(self.code)}
        outside = {"root": str(self.root.parent), "path": str(self.root.parent / "unregistered")}
        read = {"root": str(self.root), "path": "src/kernel.txt"}
        write = {**read, "content": "v2"}
        ticket = {"project_id": self.project["id"], "goal": "measure carefully"}
        existing_grant = {"valid_grant": True, "budget_grant": {"runs": 2}}
        cases = [
            ("read_file", read, existing, "AAA"),
            ("read_file", read, outside, "CCA"),
            ("write_file", write, existing, "CAA"),
            ("write_file", write, {**existing, "protected": True}, "CCA"),
            ("write_file", write, outside, "CCA"),
            ("create_ticket", ticket, existing_grant, "CAA"),
            ("create_ticket", ticket, {"budget_grant": {"runs": 3}}, "CCA"),
            ("create_ticket", ticket, {"budget_grant": {"runs": 4}}, "CCC"),
            ("pause_ticket", {"ticket_id": "t"}, {}, "AAA"),
            ("run_command", self.command, existing, "CCA"),
            ("run_eval", {}, existing_grant, "AAA"),
            ("run_eval", {}, {}, "DDD"),
            ("create_memory", {"body": "Result", "topic": "test"}, {}, "CAA"),
            ("update_memory", {"card_id": "m", "expected_version": 1}, {"version_checked": True}, "CAA"),
            ("update_memory", {"card_id": "m", "expected_version": 1}, {"user_owned": True}, "CCC"),
            ("update_memory", {"card_id": "m", "expected_version": 1}, {}, "DDD"),
        ]
        for index, mode in enumerate(("confirm", "project_turbo", "unrestricted_turbo")):
            self._policy(mode, budget_grant={"runs": 3})
            for operation, params, bindings, decisions in cases:
                with self.subTest(mode=mode, operation=operation, bindings=bindings):
                    service = ActionService(self.store)
                    service.register(operation, lambda _: bindings, lambda *_: {"exit_code": 0})
                    decision = decisions[index]
                    if decision == "D":
                        with self.assertRaises(PermissionError):
                            service.propose(operation, params)
                    else:
                        proposed = service.propose(operation, params)
                        self.assertEqual(proposed["status"], "succeeded" if decision == "A" else "pending")

    def test_restart_recovers_database_commits_and_exact_file_digests(self):
        def create(args, row):
            self.store.create_ticket(args["project_id"], args["goal"], grant_id=row["id"])
            raise Crash()

        def steer(args, row):
            self.store.add_input(args["ticket_id"], row["id"], "steer", args["message"])
            raise Crash()

        def write(args, row):
            if args["content"] != "unchanged":
                Path(row["bindings"]["path"]).write_text(args["content"], encoding="utf-8")
            raise Crash()

        def binding(args):
            path = self.source / args["path"]
            return {"root": str(self.root), "path": str(path),
                    "file_change": file_write_binding(path, args["content"].encode("utf-8"))}

        self.actions.register("create_ticket", lambda _: {}, create)
        self.actions.register("steer_ticket", lambda _: {}, steer)
        self.actions.register("write_file", binding, write)

        def claim(kind, args):
            row = self.actions.create_action(kind, args)
            with self.assertRaises(Crash):
                self.actions.confirm(row["id"])
            return row["id"]

        created = claim("create_ticket", {"project_id": self.project["id"], "goal": "exact goal"})
        ticket_id = self.store.tickets()[0]["id"]
        steered = claim("steer_ticket", {"ticket_id": ticket_id, "message": "  exact steer\n"})
        written = claim("write_file", {"path": "created.txt", "content": "payload"})
        untouched = claim("write_file", {"path": "missing.txt", "content": "unchanged"})
        ambiguous = claim("write_file", {"path": "ambiguous.txt", "content": "expected"})
        (self.source / "ambiguous.txt").write_bytes(b"third value")
        recovered = {row["id"]: row for row in ActionService(self.store).recover()}
        self.assertEqual(recovered[created]["receipt"]["id"], ticket_id)
        self.assertEqual(recovered[steered]["receipt"]["id"], ticket_id)
        self.assertEqual(recovered[written]["status"], "succeeded")
        self.assertEqual(recovered[untouched]["status"], "failed")
        self.assertEqual(recovered[ambiguous]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
