"""An existing project that never heard of the workbench's result format."""

import io
import json
import os
import shlex
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.agent import ROUTER_SCOPE, AgentLoop, MainChatAgent, file_read, file_search
from ascendfirst.eval import ProjectContract, VERIFIED, manifest, protected, run_snapshot
from ascendfirst.feedback import ToolProblem, run_diagnostic
from ascendfirst.runtime import Runtime


FILES = {
    "README.md": """
        # Existing affine-vector project

        Edit kernel.py to improve the implementation. Keep its interface and output.
        Run these commands in order with the same output directory:

        python scripts/compile_operator.py OUTPUT
        python scripts/known_answers.py OUTPUT
        python scripts/measure_ns.py OUTPUT

        The second step reports explicit comparisons to fixed answers.
        The third step reports median_ns, a positive elapsed time per call. Lower is better.
    """,
    "kernel.py": """
        def affine(values):
            return [2 * value + 1 for value in values]
    """,
    "scripts/compile_operator.py": """
        import marshal
        import sys
        from pathlib import Path

        source = Path(__file__).resolve().parents[1] / "kernel.py"
        output = Path(sys.argv[1])
        output.mkdir(parents=True, exist_ok=True)
        (output / "kernel.code").write_bytes(marshal.dumps(compile(source.read_text(), "kernel.py", "exec")))
    """,
    "scripts/known_answers.py": """
        import json
        import marshal
        import sys
        from pathlib import Path

        namespace = {}
        exec(marshal.loads((Path(sys.argv[1]) / "kernel.code").read_bytes()), namespace)
        cases = [([], []), ([0, -2, 7], [1, -3, 15]), ([9, 2], [19, 5])]
        observed = [namespace["affine"](values) for values, _ in cases]
        expected = [answer for _, answer in cases]
        print(json.dumps({"matches": observed == expected, "checked": len(cases),
                          "actual": observed, "expected": expected}))
    """,
    "scripts/measure_ns.py": """
        import json
        import marshal
        import statistics
        import sys
        import time
        from pathlib import Path

        namespace = {}
        exec(marshal.loads((Path(sys.argv[1]) / "kernel.code").read_bytes()), namespace)
        affine = namespace["affine"]
        values = tuple(range(-256, 256))
        affine(values)
        samples = []
        for _ in range(7):
            start = time.perf_counter_ns()
            for _ in range(96):
                affine(values)
            samples.append((time.perf_counter_ns() - start) / 96)
        print(json.dumps({"median_ns": statistics.median(samples), "samples_ns": samples}))
    """,
}


# The model proposes this adapter as part of the frozen stage command. The original project
# scripts and its working tree stay untouched. Test execution uses actual Python child processes.
ADAPT = textwrap.dedent("""
    import json
    import subprocess
    import sys
    from pathlib import Path

    stage, script, work, result = sys.argv[1:]
    finished = subprocess.run([sys.executable, "-B", script, str(Path(work) / "build")],
                              cwd=work, text=True, capture_output=True)
    print(finished.stdout, end="")
    print(finished.stderr, end="", file=sys.stderr)
    if finished.returncode:
        raise SystemExit(finished.returncode)
    if stage == "build":
        raise SystemExit(0)
    data = json.loads(finished.stdout)
    destination = Path(result)
    destination.with_name("project-result.json").write_text(json.dumps(data), encoding="utf-8")
    report = ({"verified": data["matches"] is True and data["checked"] > 0}
              if stage == "verify" else {"metrics": {"latency_ns": data["median_ns"]}})
    destination.write_text(json.dumps(report), encoding="utf-8")
""")


def proposed_contract():
    stages = {}
    for stage, entry in (("build", "compile_operator"), ("verify", "known_answers"), ("bench", "measure_ns")):
        command = ["{python}", "-B", "-c", ADAPT, stage, f"{{source_dir}}/scripts/{entry}.py",
                   "{work_dir}", "{result_path}"]
        stages[stage] = {"command": command}
        if stage != "build":
            stages[stage]["artifacts"] = ["project-result.json"]
    return {
        "name": "Existing affine-vector project",
        "stages": stages,
        "writable": ["kernel.py"],
        "trusted_execution": ["scripts"],
        "metrics": [{"name": "latency_ns", "direction": "min", "unit": "ns"}],
        "acceptance": {"require_verify": True, "primary_metric": "latency_ns"},
    }


class ProjectIntakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "already-working-project"
        for name, content in FILES.items():
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")

    def requested_action(self, runtime, goal, *, project_id=None):
        # Produce the normal persisted user turn without opening a model endpoint.
        with patch.object(MainChatAgent, "run", return_value={
                "role": "assistant", "content": "检查现有工程。", "status": "completed"}):
            runtime.route(goal, project_id=project_id)
        agent = MainChatAgent(runtime)
        agent.turn_id = None
        agent.material_project = project_id
        agent.material_root = self.project if project_id else None
        summary, = agent.list_user_messages()["messages"]
        original, = runtime.store.handoff_messages(project_id, ids=[summary["id"]])
        agent.turn_id = original["turn_id"]
        return agent, original

    def requested_intake(self, runtime, *, project_id=None, goal=None):
        goal = goal or f"这个已有工程在 {self.project}，用它原来的验证和计时，保持接口并开始优化。"
        agent, original = self.requested_action(runtime, goal, project_id=project_id)
        args = {} if project_id else {"root": str(self.project)}
        handoff = agent.delegate(outcome="verified_delivery", **args)["terminal"]
        self.assertEqual(handoff["status"], "preparing")
        self.assertEqual(handoff["request"]["message_ids"], [original["id"]])
        self.assertEqual(handoff["request"]["project_id"], project_id)
        self.assertEqual(Path(handoff["request"]["root"]), self.project.resolve())
        agent.intake = handoff["request"]
        return agent, original

    def test_new_reference_is_reviewable_and_runs_against_the_snapshot(self):
        code = """def check(source_dir, work_dir):
    from pathlib import Path
    from kernel import affine
    assert Path.cwd() == source_dir
    assert f"{source_dir}" != f"{work_dir}"
    (work_dir / "note").write_text("diagnostic", encoding="utf8")
    return {"verified": affine([1, -3]) == [3, -5], "cases": 2}
"""
        data = {"python_check": code, "writable": ["kernel.py"]}
        contract = ProjectContract(data, self.project)
        view = contract.as_dict()
        self.assertEqual(code, view["stages"]["python_check"]["script"])
        self.assertNotIn("python_check", view)
        self.assertEqual(view, ProjectContract(view).as_dict())
        for index, expected in enumerate([True, False]):
            if index:
                (self.project / "kernel.py").write_text("def affine(values): return values", encoding="utf-8")
            directory = self.root / f"calibration{index}"
            observed = run_snapshot(contract, self.project, protected(contract, manifest(self.project)), directory, None)
            self.assertEqual(observed["verified"], expected, observed)
            self.assertEqual((directory / "note").read_text(), "diagnostic")
            self.assertFalse((self.project / "note").exists())
            self.assertEqual(json.loads((directory / "stages/python_check/result.json").read_text())["cases"], 2)
        for valid in ("def check(a, b, extra=1): pass", "def check(a, /, *args): pass"):
            ProjectContract({"python_check": valid}, self.project)
        for invalid in ["wrong syntax!", "def work(source_dir, work_dir): return True", 23,
                        "def check(source): pass", "def check(a, b, c): pass", "def check(a, b, *, c): pass"]:
            with self.subTest(invalid=invalid), self.assertRaises(ToolProblem) as caught:
                ProjectContract({"python_check": invalid}, self.project)
            self.assertEqual(caught.exception.code, "invalid_check")

    def test_inline_check_cannot_report_literal_success_as_verification(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        runtime.actions.set_policy("confirm", roots=[str(self.project)], expected_version=0)
        agent, _ = self.requested_intake(runtime)
        for script in ("def check(source, work): return True", "def check(source, work): return {'verified': True}"):
            with self.subTest(script=script), self.assertRaises(ToolProblem) as caught:
                agent.create_ticket(contract={"python_check": script, "writable": ["kernel.py"]})
            self.assertEqual(caught.exception.code, "constant_verdict")
        self.assertEqual(runtime.actions.list("pending"), [])

    def test_changed_workspace_and_unreadable_evidence_explain_the_correct_repair(self):
        for index, (stage, code, expected, hint) in enumerate([
            ({"command": ["{python}", "-c", "open('demo.exe','w').close()"]},
             "protected_changed", "added demo.exe", "{work_dir}"),
            ({"command": ["{python}", "-c", "import json; print(json.dumps(dict(verified=True)))"],
              "stdout_json": {"verified": "passed"}}, "invalid_stage_report", "'passed'", "field"),
            ({"command": ["{python}", "-c", "pass"]}, "invalid_stage_report", "boolean verified", "read_run"),
        ]):
            contract = ProjectContract({"stages": {"verify": stage}}, self.project)
            run = run_snapshot(contract, self.project, protected(contract, manifest(self.project)),
                               self.root / f"bad{index}", None)
            feedback = run_diagnostic({"id": "trial", "status": run["status"], "evidence": run})
            self.assertFalse(run["verified"])
            self.assertEqual(feedback["code"], code)
            self.assertIn(expected, feedback["error"])
            self.assertIn(hint, feedback["next_step"])

    def test_unchanged_project_scripts_can_use_their_own_stdout_field_names(self):
        data = proposed_contract()
        data["stages"] = {
            "compile": {"command": ["{python}", "scripts/compile_operator.py", "{work_dir}"]},
            "check": {"command": ["{python}", "scripts/known_answers.py", "{work_dir}"],
                      "verify": True, "stdout_json": {"verified": "matches"}},
            "time": {"command": ["{python}", "scripts/measure_ns.py", "{work_dir}"],
                     "stdout_json": {"metrics": {"latency_ns": "median_ns"}}}}
        original = manifest(self.project)
        contract = ProjectContract(data, self.project)
        saved = {}
        result = run_snapshot(contract, self.project, protected(contract, original), self.root / "trial", None,
                              preserve=lambda stage, name, value: saved.update({(stage, name): value}))
        self.assertEqual(result["status"], VERIFIED)
        self.assertEqual(json.loads(saved["check", "stdout"])["checked"], 3)
        samples = json.loads(saved["time", "stdout"])["samples_ns"]
        self.assertEqual(len(samples), 7)
        self.assertEqual(result["metrics"], {"latency_ns": statistics.median(samples)})
        self.assertEqual(manifest(self.project), original)

    def test_ambiguous_or_missing_stdout_evidence_never_passes(self):
        check = self.project / "scripts" / "speak.py"
        data = proposed_contract()
        message = {"verified": "ok", "metrics": {"latency_ns": "ns"}}
        data["stages"] = {"test": {"command": ["{python}", "scripts/speak.py"],
                                    "verify": True, "stdout_json": message}}
        contract = ProjectContract(data, self.project)
        for index, stdout in enumerate(['{"ok":1,"ns":2}', '{"ok":"true","ns":2}', '{"ok":false,"ns":2}',
                                        '{"ok":true}', '{"ok":true,"ns":true}', '{"ok":true,"ns":null}',
                                        '{"ns":2}', 'log\n{"ok":true,"ns":2}', '[]', '{} {}',
                                        '{"ok":false,"ok":true,"ns":2}']):
            with self.subTest(stdout=stdout):
                check.write_text(f"print({stdout!r})", encoding="utf8")
                evidence = run_snapshot(contract, self.project, protected(contract, manifest(self.project)),
                                        self.root / f"trial{index}", None)
                self.assertFalse(evidence["verified"])
                self.assertNotEqual(evidence["status"], VERIFIED)
        for mapping in ({"verified": ""}, {}, "ok", {"verified": "ok", "metrics": {"made_up": "ns"}},
                        {"metrics": {"latency_ns": "ns"}}, {"verified": "ok", "mystery": "ns"}):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                data["stages"]["test"]["stdout_json"] = mapping
                ProjectContract(data, self.project)

    def test_contract_read_and_search_share_the_public_view_even_if_the_file_is_invalid(self):
        data = proposed_contract()
        data["target"] = {"type": "ssh", "host": "private-endpoint", "env": {"CONFIG": "private-token"}}
        data["stages"]["build"]["command"].append("private-launcher-option")
        contract = ProjectContract(data, self.project)
        contract.save()
        contents = file_read(self.project, "ascendfirst.json")
        self.assertEqual(contents["projection"], "research_contract")
        public = json.loads(contents["content"])
        self.assertEqual(public["target"]["env_keys"], ["CONFIG"])
        self.assertNotIn("private-", contents["content"])
        self.assertEqual(file_search(self.project, "private-"), [])
        self.assertEqual(file_search(self.project, "latency_ns")[0]["projection"], "research_contract")
        file = self.project / "ascendfirst.json"
        self.assertIn("private-launcher-option", file.read_text(encoding="utf8"))
        file.write_text('{"target":{"host":"private-endpoint"}', encoding="utf8")
        self.assertNotIn("private-", file_read(self.project, file.name)["content"])
        self.assertEqual(file_search(self.project, "private-"), [])

    def test_incoming_work_in_another_session_cannot_interrupt_an_existing_ticket(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        scope = "ticket:active"
        loop = AgentLoop(runtime, scope, "continue", [], ticket_id="active")
        runtime.store.add_message(scope, "user", "original")
        last = runtime.store.messages(scope)[-1]["id"]
        runtime.store.add_message("ticket:other", "user", "unrelated")
        self.assertFalse(loop._steered(last))
        runtime.store.add_message(scope, "user", "stop")
        self.assertTrue(loop._steered(last))
        runtime.store.clear_messages(scope)
        self.assertFalse(loop._steered(last))

    def test_existing_scripts_provide_independent_verification_and_a_real_timing(self):
        self.assertFalse((self.project / "ascendfirst.json").exists())
        original = manifest(self.project)
        contract = ProjectContract.from_dict(proposed_contract(), self.project)
        run_dir = self.root / "run"
        run_dir.mkdir()
        saved = {}

        def preserve(stage, name, value):
            saved[stage, name] = value.read_bytes() if isinstance(value, Path) else value

        result = run_snapshot(contract, self.project, protected(contract, original), run_dir, None,
                              preserve=preserve)
        self.assertEqual(result["status"], VERIFIED)
        self.assertEqual([step["name"] for step in result["stages"]], ["build", "verify", "bench"])
        verification = json.loads(saved["verify", "files/project-result.json"])
        self.assertEqual(verification["actual"], verification["expected"])
        self.assertEqual(verification["checked"], 3)
        timing = json.loads(saved["bench", "files/project-result.json"])
        self.assertEqual(len(timing["samples_ns"]), 7)
        self.assertTrue(all(sample > 0 for sample in timing["samples_ns"]))
        self.assertEqual(result["metrics"]["latency_ns"], timing["median_ns"])
        self.assertEqual(manifest(self.project), original)
        self.assertTrue((run_dir / "build" / "kernel.code").is_file())
        self.assertFalse((self.project / "ascendfirst.json").exists())

    def test_approved_save_registers_project_but_has_no_ticket_continuation(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        # The user authorized reading this directory earlier, without registering the project or allowing commands.
        runtime.actions.set_policy("confirm", roots=[str(self.project)], expected_version=0)
        agent, original = self.requested_action(
            runtime, f"请为 {self.project} 保存已有验证和计时方式的配置，确认后只保存配置，这次不开始优化。",
        )
        self.assertEqual(runtime.store.projects(), [])
        self.assertFalse((self.project / "ascendfirst.json").exists())
        listing = agent.list_files(root=str(self.project))
        self.assertIn("README.md", {entry["path"] for entry in listing})
        guide = agent.read_file("README.md", root=str(self.project))
        self.assertIn("scripts/known_answers.py", json.dumps(guide, ensure_ascii=False))

        proposed = agent.save_contract(str(self.project), proposed_contract())["approval"]
        self.assertEqual(proposed["status"], "pending")
        self.assertFalse((self.project / "ascendfirst.json").exists())
        applied = runtime.confirm_approval(proposed["id"], True, expected_digest=proposed["digest"])
        self.assertEqual(applied["approval"]["status"], "succeeded")
        self.assertTrue((self.project / "ascendfirst.json").is_file())
        self.assertEqual(runtime.store.projects()[0]["root"], str(self.project.resolve()))
        summary, = agent.list_user_messages()["messages"]
        self.assertEqual(summary["id"], original["id"])
        self.assertTrue(original["content"].startswith(summary["preview"]))
        self.assertTrue(summary["truncated"])
        self.assertEqual(runtime.actions.list("pending"), [])
        self.assertEqual(runtime.store.tickets(), [])

    def test_root_without_read_authorization_requires_visible_approval(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        proposed = MainChatAgent(runtime).list_files(root=str(self.project))
        self.assertEqual(proposed["approval"]["kind"], "list_files")
        self.assertEqual(proposed["approval"]["status"], "pending")
        self.assertEqual(runtime.store.projects(), [])

    def test_inline_ticket_requires_read_scope_and_cannot_override_a_file_contract(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        agent, original = self.requested_intake(runtime)
        args = {"root": str(self.project), "contract": proposed_contract(), "message_ids": [original["id"]]}
        with self.assertRaisesRegex(PermissionError, "Authorize reading"):
            agent.create_ticket(**args)

        runtime.actions.set_policy("unrestricted_turbo", roots=[str(self.project)],
                                   budget_grant={"max_evals": 50}, expected_version=0)
        with self.assertRaisesRegex(ValueError, "either project_id"):
            agent.create_ticket(project_id="some-project", **args)
        with self.assertRaisesRegex(ValueError, "Contract root must match"):
            agent.create_ticket(**{**args, "contract": {**args["contract"], "root": str(self.root)}})
        approved = agent.create_ticket(**args)["approval"]
        self.assertEqual(approved["status"], "pending")
        self.assertEqual(runtime.store.tickets(), [])
        runtime.confirm_approval(approved["id"], False, expected_digest=approved["digest"])

        contract = ProjectContract.from_dict(proposed_contract(), self.project)
        path = contract.save()
        original_bytes = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "has a saved contract"):
            agent.create_ticket(**args)
        with self.assertRaisesRegex(ValueError, "has a saved contract") as error:
            agent.create_ticket(**{**args, "contract": {"python_check": {"from_copy": "missing.py"}}})
        self.assertEqual(error.exception.code, "saved_contract")
        self.assertIn("Omit contract", error.exception.next_step)
        self.assertEqual(path.read_bytes(), original_bytes)
        self.assertEqual(runtime.store.projects(), [])

    def test_ordered_steps_need_unambiguous_names_and_bind_the_order_to_approval(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        runtime.store.save_project({"root": str(self.project)})
        contract = proposed_contract()
        steps = [{"name": name, **stage} for name, stage in contract["stages"].items()]
        params = {"root": str(self.project), "goal": "执行旧工程自己的流程", "contract": contract}
        for malformed in ([steps[0], steps[0]], [None], [{"command": ["a"]}], [], "verify"):
            with self.subTest(malformed=malformed), self.assertRaises(ToolProblem) as raised:
                runtime.request_approval("create_ticket", {**params, "contract": {**contract, "stages": malformed}})
            self.assertEqual(raised.exception.code, "invalid_stages")
            self.assertIn("execution order", raised.exception.next_step)
        approval = runtime.request_approval("create_ticket", params, request_key="same")
        contract["stages"] = steps
        self.assertEqual(runtime.request_approval("create_ticket", params, request_key="same")["id"], approval["id"])
        self.assertEqual(steps[0]["name"], "build")
        steps.reverse()
        with self.assertRaises(ActionConflict):
            runtime.request_approval("create_ticket", params, request_key="same")

    def test_selected_old_project_needs_no_second_folder_grant_or_manual_path_cleanup(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        project = runtime.store.save_project({"root": str(self.project)})["id"]
        self.assertEqual(runtime.actions.policy()["roots"], [])
        agent, _ = self.requested_intake(runtime, project_id=project, goal="用现有脚本把已选工程验证完。")
        with self.assertRaisesRegex(ValueError, "No registered project"):
            agent.create_ticket()
        with self.assertRaisesRegex(ValueError, "matching references"):
            agent.create_ticket(project_id=project, root=str(self.root), contract=proposed_contract())
        with self.assertRaisesRegex(ValueError, "visible to this turn and project"):
            agent.create_ticket(root=str(self.root), contract=proposed_contract())
        with self.assertRaisesRegex(PermissionError, "Authorize reading"):
            runtime._inline_contract(self.root, proposed_contract())
        contract = proposed_contract()
        names = ["transform", "check", "benchmark"]
        contract["stages"] = [{"name": label, **step, "verify": name == "verify"}
                              for label, (name, step) in zip(names, contract["stages"].items())]
        replayed = json.loads(json.dumps(contract, sort_keys=True))
        approval = agent.create_ticket(project_id=project, root=".", contract=replayed,
                                       options={"criteria": {"pass": {"op": "verified"}}})["approval"]
        self.assertEqual(list(approval["params"]["contract"]["stages"]), names)
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(approval["bindings"]["read_basis"], "registered")
        self.assertEqual(runtime.store.tickets(), [])
        created = runtime.confirm_approval(approval["id"], expected_digest=approval["digest"])["result"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            row = runtime.store.ticket(created["id"])
            if row["status"] not in {"running", "queued"}:
                break
            time.sleep(.02)
        self.assertEqual(row["status"], "delivered", row["summary"])
        self.assertEqual(row["project_id"], project)
        self.assertEqual(row["spec"]["read_basis"], "registered")
        run, = runtime.store.runs(created["id"])
        self.assertEqual([step["name"] for step in run["evidence"]["stages"]], names)
        self.assertEqual(runtime.actions.policy()["roots"], [])
        self.assertFalse((self.project / "ascendfirst.json").exists())
        runtime.store.archive_project(project)
        with self.assertRaises((KeyError, PermissionError)):
            agent.control_ticket(created["id"], "restart")

    def test_inline_registration_and_ticket_are_both_rejected_if_the_source_changes_after_preview(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        runtime.actions.set_policy("confirm", roots=[str(self.project)], expected_version=0)
        agent, original = self.requested_intake(runtime)
        approval = agent.create_ticket(root=str(self.project), contract=proposed_contract(),
                                       message_ids=[original["id"]])["approval"]
        (self.project / "kernel.py").write_text("def affine(values):\n    return []\n", encoding="utf-8")
        with self.assertRaises(ActionConflict):
            runtime.confirm_approval(approval["id"], True, expected_digest=approval["digest"])
        self.assertEqual(runtime.store.projects(), [])
        self.assertEqual(runtime.store.tickets(), [])
        self.assertFalse((self.project / "ascendfirst.json").exists())

    def test_inline_registration_is_rolled_back_when_ticket_insertion_fails(self):
        runtime = Runtime(self.root / "state")
        self.addCleanup(runtime.close)
        runtime.actions.set_policy("confirm", roots=[str(self.project)], expected_version=0)
        agent, original = self.requested_intake(runtime)
        approval = agent.create_ticket(root=str(self.project), contract=proposed_contract(),
                                       message_ids=[original["id"]])["approval"]
        with patch.object(runtime.store, "create_ticket", side_effect=RuntimeError("test storage failure")):
            accepted = runtime.confirm_approval(approval["id"], True, expected_digest=approval["digest"])
        self.assertEqual(accepted["approval"]["status"], "failed")
        self.assertEqual(runtime.store.projects(), [])
        self.assertEqual(runtime.store.tickets(), [])

    def test_one_approval_starts_an_existing_project_using_the_original_request(self):
        runtime = Runtime(self.root / "state", work_protocol=1)
        self.addCleanup(runtime.close)
        runtime.actions.set_policy("confirm", roots=[str(self.project)], expected_version=0)
        runtime.tickets_service.planner = SimpleNamespace(
            plan=lambda *args, **kwargs: {"approach": "Check the retained build, verification and latency evidence."})
        runtime.tickets_service._coder_factory = lambda *args, **kwargs: SimpleNamespace(
            run=lambda: {"outcome": "complete", "summary": "Existing build and verification passed."})
        agent, original = self.requested_intake(runtime)
        self.assertIn("scripts/measure_ns.py", json.dumps(agent.read_file("README.md", root=str(self.project))))
        source = manifest(self.project)
        approval = agent.create_ticket(
            root=str(self.project), contract=proposed_contract(), message_ids=[original["id"]],
            options={"budget_grant": {"max_cycles": 1, "max_evals": 1, "max_physical_runs": 1}},
        )["approval"]
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(runtime.store.projects(), [])
        self.assertEqual(runtime.store.tickets(), [])
        pending, = runtime.actions.list("pending")
        self.assertEqual(pending["id"], approval["id"])
        accepted = runtime.confirm_approval(approval["id"], True, expected_digest=approval["digest"])
        self.assertEqual(accepted["approval"]["status"], "succeeded", accepted["result"])
        project, = runtime.store.projects()
        created, = runtime.store.tickets()
        self.assertEqual(created["project_id"], project["id"])
        self.assertEqual(created["goal"], original["content"])

        def wait_for_completion(ticket_id):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                view = runtime.store.ticket(ticket_id)
                if view["status"] not in {"queued", "running"}:
                    return view
                time.sleep(0.02)
            self.fail(f"Ticket {ticket_id} did not settle")

        created = wait_for_completion(created["id"])
        self.assertEqual(created["status"], "completed", created)
        self.assertEqual(created["spec"]["contract"], created["spec"]["execution_grant"]["contract"])
        baseline = runtime.store.run(created["baseline_run_id"])
        self.assertEqual(baseline["status"], VERIFIED)
        self.assertGreater(baseline["evidence"]["metrics"]["latency_ns"], 0)
        self.assertEqual([row["role"] for row in runtime.store.messages(ROUTER_SCOPE)].count("user"), 1)
        self.assertEqual(runtime.actions.list("pending"), [])
        self.assertEqual(manifest(self.project), source)
        self.assertFalse((self.project / "ascendfirst.json").exists())

        extended = runtime.extend_ticket_budget(created["id"], {"max_cycles": 2, "max_evals": 2},
                                                expected_version=created["version"])
        self.assertEqual(extended["spec"]["contract"], created["spec"]["contract"])
        self.assertEqual(extended["spec"]["execution_grant"]["budget_grant"]["max_evals"], 2)
        runtime.restart_ticket(created["id"])
        restarted = wait_for_completion(created["id"])
        self.assertEqual(restarted["status"], "completed")
        self.assertEqual(restarted["attempt_no"], created["attempt_no"] + 1)
        self.assertEqual(restarted["baseline_run_id"], baseline["id"])
        self.assertFalse((self.project / "ascendfirst.json").exists())
        approved = runtime.actions.set_policy("confirm", roots=[], expected_version=1)
        self.assertEqual(approved["roots"], [])
        with self.assertRaisesRegex(PermissionError, "Authorize reading"):
            runtime.extend_ticket_budget(created["id"], {"max_evals": 3}, expected_version=restarted["version"])
        with self.assertRaisesRegex(PermissionError, "Authorize reading"):
            agent.control_ticket(created["id"], "restart")

    def test_user_reopens_an_approved_intake_and_downloads_without_another_model_call(self):
        self.check_intake_delivery(confirm=True)

    def test_project_turbo_user_can_start_existing_engineering_project_without_approval(self):
        self.check_intake_delivery(confirm=False)

    def test_intake_corrects_reserved_options_and_delivers_under_the_original_delegation(self):
        goal = "请用现有验证脚本核验一次，通过就交付，当前不用持续优化。"
        brief = "沿用已有的逐项校验。"
        with closing(Runtime(self.root / "state")) as runtime:
            project = runtime.store.save_project({"root": str(self.project)})["id"]
            rejected = []

            def call(name, identifier, **arguments):
                return {"content": "", "tool_calls": [{"name": name, "id": identifier, "arguments": arguments}]}

            def model(messages, *, purpose, **kwargs):
                if purpose == "main_chat":
                    return call("delegate", "verified-request", outcome="verified_delivery", brief=brief,
                                options={"criteria": {"correct": {"op": "verified"}}})
                self.assertEqual(purpose, "project_intake")
                last = messages[-1]
                if last["role"] != "tool":
                    return call("create_ticket", "wrong-outcome", contract=proposed_contract(),
                                options={"continue_research": True})
                result = json.loads(last["content"])
                self.assertEqual(result.get("code"), "delegation_fields", result)
                rejected.append(last["tool_call_id"])
                self.assertEqual(runtime.actions.list(), [])
                if last["tool_call_id"] == "wrong-outcome":
                    return call("create_ticket", "wrong-brief", contract=proposed_contract(),
                                options={"research_note": "替换成另一个工作要求。"})
                return call("create_ticket", "frozen-contract", contract=proposed_contract())

            runtime.providers.complete = model
            result = runtime.route(goal, project_id=project)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(rejected, ["wrong-outcome", "wrong-brief"])
            action, = runtime.actions.list("succeeded")
            self.assertEqual(action["kind"], "create_ticket")
            self.assertEqual(action["params"]["goal"], goal)
            self.assertEqual(action["params"]["options"]["research_note"], brief)
            self.assertFalse(action["params"]["options"].get("continue_research"))
            ticket_id = action["receipt"]["id"]
            with runtime._condition:
                settled = runtime._condition.wait_for(
                    lambda: runtime.ticket(ticket_id)["status"] not in {"queued", "running"}, timeout=6)
            self.assertTrue(settled, runtime.ticket(ticket_id)["summary"])
            ticket = runtime.tickets_service.detail(ticket_id)
            self.assertEqual(ticket["status"], "delivered")
            self.assertEqual(ticket["goal"], goal)
            self.assertEqual(ticket["spec"]["research_note"], brief)
            self.assertFalse(ticket["assessment"]["continue_research"])
            self.assertEqual(ticket["assessment"]["status"], "met")

    def test_intake_can_confirm_but_cannot_expand_the_selected_user_messages(self):
        old_goal = "上次请改实现并持续优化。"
        goal = "这次只核验现有版本，通过就交付。"
        with closing(Runtime(self.root / "state")) as runtime:
            project = runtime.store.save_project({"root": str(self.project)})["id"]
            _, earlier = self.requested_action(runtime, old_goal, project_id=project)
            selected = []

            def call(name, identifier, **arguments):
                return {"content": "", "tool_calls": [{"name": name, "id": identifier, "arguments": arguments}]}

            def model(messages, *, purpose, **kwargs):
                if purpose == "main_chat":
                    return call("delegate", "verify-current", outcome="verified_delivery",
                                options={"criteria": {"correct": {"op": "verified"}}})
                self.assertEqual(purpose, "project_intake")
                last = messages[-1]
                if last["role"] != "tool":
                    return call("list_user_messages", "visible-originals")
                result = json.loads(last["content"])
                if last["tool_call_id"] == "visible-originals":
                    visible = {row["preview"]: row["id"] for row in result["messages"]}
                    self.assertEqual(visible[old_goal], earlier["id"])
                    selected.append(visible[goal])
                    return call("create_ticket", "expand-delegation", contract=proposed_contract(),
                                message_ids=[earlier["id"], *selected])
                self.assertEqual(last["tool_call_id"], "expand-delegation")
                self.assertEqual(result.get("code"), "delegation_fields", result)
                self.assertEqual(runtime.actions.list(), [])
                return call("create_ticket", "confirm-selection", contract=proposed_contract(),
                            message_ids=selected)

            runtime.providers.complete = model
            result = runtime.route(goal, project_id=project)
            self.assertEqual(result["status"], "completed")
            action, = runtime.actions.list("succeeded")
            self.assertEqual(action["kind"], "create_ticket")
            self.assertEqual(action["params"]["originals"], [{"id": selected[0], "content": goal}])
            ticket, = runtime.store.tickets()
            self.assertEqual(ticket["goal"], goal)
            self.assertFalse(ticket["spec"].get("continue_research"))

    def check_intake_delivery(self, *, confirm):
        state = self.root / "state"
        goal = "请沿用这个工程自己的脚本验收，通过后把可直接使用的源码和核验结果交给我。"
        diagnostic = "INTAKE-LOCAL-TRACE-73"
        argv = [sys.executable, "-B", "-c", f"print({diagnostic!r})"]
        command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        if confirm:
            (self.project / "diagnostic.log").write_text(diagnostic, encoding="utf-8")
        original = manifest(self.project)
        purposes = []

        def call(name, identifier, **arguments):
            return {"content": "", "tool_calls": [{"name": name, "id": identifier, "arguments": arguments}]}

        def model(messages, *, purpose, tools, **kwargs):
            purposes.append(purpose)
            schemas = {tool["name"]: tool["parameters"] for tool in tools}
            names = schemas.keys()
            self.assertIn(goal, [row["content"] for row in messages if row["role"] == "user"])
            if purposes == ["main_chat"]:
                self.assertTrue({"delegate", "save_contract", "run_command"} <= names)
                self.assertFalse({"create_ticket", "delegate_coder"} & names)
                schema = schemas["delegate"]
                self.assertEqual(schema["required"], ["outcome"])
                self.assertEqual(set(schema["properties"]["outcome"]["enum"]),
                                 {"ongoing_research", "verified_delivery", "temporary_reply"})
                self.assertTrue({"message_id", "message_ids"} <= schema["properties"].keys())
                self.assertFalse({"continue_research", "research_note"} &
                                 schema["properties"]["options"].get("properties", {}).keys())
                return call("delegate", "request", outcome="verified_delivery",
                            options={"criteria": {"correct": {"op": "verified"}}})
            self.assertEqual(purpose, "project_intake")
            self.assertTrue({"run_command", "create_ticket"} <= names)
            self.assertNotIn("delegate", names)
            self.assertFalse({"message_id", "message_ids"} & schemas["create_ticket"]["properties"].keys())
            if len(purposes) == 2:
                if confirm:
                    return call("read_file", "preflight", path="diagnostic.log")
                return call("run_command", "preflight", command=command)
            self.assertEqual(purposes, ["main_chat", "project_intake", "project_intake"])
            self.assertIn(diagnostic, json.dumps(messages, ensure_ascii=False))
            return call("create_ticket", "frozen", contract=proposed_contract())

        with closing(Runtime(state)) as runtime:
            project = runtime.store.save_project({"root": str(self.project)})["id"]
            if confirm:
                runtime.actions.set_policy("confirm", expected_version=0)
            runtime.providers.complete = model
            self.assertFalse((self.project / "ascendfirst.json").exists())
            response = runtime.route(goal, project_id=project)
            if confirm:
                self.assertEqual(response["status"], "approval_required")
                proposal, = runtime.actions.list("pending")
                self.assertEqual(runtime.store.tickets(), [])
                accepted = runtime.confirm_approval(proposal["id"], expected_digest=proposal["digest"])
                self.assertNotIn("continued_turn_id", accepted)
                self.assertEqual(accepted["approval"]["status"], "succeeded")
                ticket_id = accepted["result"]["id"]
            else:
                self.assertEqual(response["status"], "completed")
                self.assertEqual(runtime.actions.list("pending"), [])
                preflight, proposal = sorted(runtime.actions.list("succeeded"), key=lambda row: row["kind"],
                                             reverse=True)
                self.assertEqual(preflight["kind"], "run_command")
                self.assertIn(diagnostic, preflight["receipt"]["stdout"])
                ticket_id = proposal["receipt"]["id"]
            self.assertEqual(proposal["kind"], "create_ticket")
            self.assertEqual(proposal["params"]["goal"], goal)
            turn_id = proposal["bindings"]["_authority"]["scope"]["turn_id"]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                ticket = runtime.ticket(ticket_id)
                if ticket["status"] not in {"queued", "running"}:
                    break
                time.sleep(.02)
            self.assertEqual(ticket["status"], "delivered", ticket["summary"])
            self.assertEqual(purposes, ["main_chat", "project_intake", "project_intake"])
            record, = runtime.store.runs(ticket_id)
            self.assertEqual(record["status"], VERIFIED)

        with closing(Runtime(state)) as reopened:
            with patch.object(reopened.providers, "complete", side_effect=AssertionError("Unexpected model call")) as model_call:
                history = reopened.chat_messages()["messages"]
                self.assertEqual([row["content"] for row in history if row["role"] == "user"], [goal])
                self.assertTrue(any(row.get("ticket_id") == ticket_id for row in history))
                self.assertNotIn(diagnostic, json.dumps(history, ensure_ascii=False))
                replay = reopened.store.chat_context(turn_id)
                self.assertNotIn(diagnostic, json.dumps(replay, ensure_ascii=False))
                intake = reopened.store.chat_context(turn_id, intake=True)
                self.assertIn(diagnostic, json.dumps(intake, ensure_ascii=False))
                self.assertEqual(reopened.actions.get(proposal["id"])["receipt"]["id"], ticket_id)
                if not confirm:
                    self.assertIn(diagnostic, reopened.router.read_approval(preflight["id"], "stdout")["text"])
                delivered = reopened.tickets_service.detail(ticket_id)["last_delivery"]
                archive = reopened.evaluator.export_delivery_zip(ticket_id, delivered["id"])
                with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                    self.assertEqual(bundle.read("source/kernel.py"), (self.project / "kernel.py").read_bytes())
                    report = json.loads(bundle.read("artifacts/1/verify/files/project-result.json"))
                    self.assertEqual(report["checked"], 3)
                    self.assertEqual(report["actual"], report["expected"])
                model_call.assert_not_called()
        self.assertEqual(manifest(self.project), original)
        self.assertFalse((self.project / "ascendfirst.json").exists())


if __name__ == "__main__":
    unittest.main()
