"""User journeys with real drafts, immutable CPU evaluations and scripted model replies."""

import io
import json
import zipfile
from collections import deque

from ascendfirst import calculation
from ascendfirst.providers import ProviderError

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def call(name, **arguments):
    return {"id": name, "name": name, "arguments": arguments}


def reply(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


def results(messages):
    return {row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"}


def current(messages):
    return json.loads(next(row["content"].split("\n", 1)[1] for row in reversed(messages)
                           if row["content"].startswith("Recorded inputs for this cycle:")))


class ResearchDialogue(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        self.steps = {"ticket_planner": deque(), "ticket_coder": deque()}
        self.calls = []
        self.runtime.providers.complete = self.model
        (self.project_dir / "size").write_text("100")
        (self.project_dir / "check.py").write_text(
            "from pathlib import Path\nimport json,sys\n"
            "n = int(Path('size').read_text())\n"
            "if n < 10: print('Insufficient capacity for the tail group')\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified': n >= 10, 'metrics': {'words': n}}))\n")
        self.project = self.request("POST", "/api/projects", {"root": str(self.project_dir)})
        self.request("PUT", f'/api/projects/{self.project["id"]}/contract', {
            "writable": ["size"],
            "stages": {"test": {"command": ["{python}", "{source_dir}/check.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "words", "unit": "word", "direction": "min"}],
            "acceptance": {"comparison_anchor": "baseline", "paired_pairs": 0},
        })

    def model(self, messages, *, purpose, tools, **kwargs):
        self.calls.append((purpose, list(messages), {entry["name"] for entry in tools}))
        step = self.steps[purpose].popleft()
        if isinstance(step, Exception):
            raise step
        return step(messages) if callable(step) else step

    def submit(self, **limits):
        ticket = self.request("POST", "/api/tickets", {"project_id": self.project["id"],
            "goal": "帮我把占用降下来。别丢掉尾组，保留一个可以取用的版本。",
            "options": {"budget_grant": {"max_evals": 5, "max_cycles": 4, **limits}, "distill": False}})
        detail = self.wait_until(lambda: self.request("GET", "/api/tickets/" + ticket["id"]),
                                 lambda row: row["status"] not in {"queued", "running"})
        return detail

    def source(self, ticket):
        package = self.runtime.evaluator.export_delivery_zip(ticket["id"], ticket["last_delivery"]["id"])
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            return archive.read("source/size")

    def test_ask_for_advice_on_unmeasured_fix_after_failed_trial(self):
        question = "第一次缩小后漏了尾组。我补了预留空间，修订稿尚未运行。这个改法有覆盖遗漏吗？"
        suggestion = "最新草稿比失败版本多留了空间，先验证边界是否恢复，再决定能不能继续缩小。"

        def consult(messages):
            situation = json.loads(messages[-1]["content"])
            failed = next(run for run in situation["evidence"] if run["id"] != situation["baseline_run_id"])
            return reply(call("read_file", path="size"), call("read_run", run_id=failed["id"], artifact="source/size"),
                         call("history_read", locator=situation["previous_cycle"]["history"]))

        def ask(messages):
            run = results(messages)["run_eval"]
            return reply(call("write_file", path="size", content="14"),
                         call("request_plan", reason="尾组缺失", unresolved=question, evidence_refs=[run["id"]]))

        self.steps["ticket_planner"].extend([consult, reply(content=suggestion)])
        self.steps["ticket_coder"].extend([
            reply(call("write_file", path="size", content="7"), call("run_eval"), content="先试一版紧凑编码。"),
            ask, reply(call("read_file", path="size")), reply(call("deliver", summary="修订稿未经验证，保留原版。"))])
        detail = self.submit()
        self.assertEqual(detail["status"], "delivered", detail["summary"])
        planner = [(msgs, tools) for role, msgs, tools in self.calls if role == "ticket_planner"]
        self.assertEqual(self.calls[0][0], "ticket_coder")
        self.assertEqual(len(planner), 2)
        self.assertFalse(planner[-1][1].intersection({"run_command", "run_eval", "edit_file", "write_file"}))
        self.assertEqual("calculate_python" in planner[-1][1], calculation.available())
        facts = json.loads(planner[0][0][-1]["content"])
        self.assertNotIn("previous_approach", facts)
        self.assertEqual(facts["previous_cycle"]["note"], question)
        self.assertIsNone(facts["draft_run_id"])
        readings = results(planner[-1][0])
        self.assertEqual(readings["read_file"]["content"], "14")
        self.assertEqual(readings["read_run"]["content"], "7")
        self.assertIn(question, json.dumps(readings["history_read"], ensure_ascii=False))
        coder = [msgs for role, msgs, _ in self.calls if role == "ticket_coder"]
        self.assertEqual(current(coder[-1])["plan"]["approach"], suggestion)
        self.assertEqual(results(coder[-1])["read_file"]["content"], "14")
        self.assertIn("先试一版紧凑编码。", [row.get("content") for row in coder[-1]])
        self.assertEqual(detail["consumed"]["evals"], 2)
        self.assertEqual(self.source(detail), b"100")
        self.assertEqual((self.project_dir / "size").read_text(), "100")
        self.assertEqual(self.request("GET", "/api/chat/messages")["messages"], [])

    def test_two_questions_about_one_draft_and_a_duplicate_do_not_force_an_evaluation(self):
        tail = "尾组有十个值，容量下界是什么？"
        format_question = "同一稿要保留原文件格式，在哪里确认？"

        def ask(question):
            def request(messages):
                return reply(call("request_plan", reason="核对当前版本", unresolved=question,
                                  evidence_refs=[current(messages)["baseline"]["id"]]))
            return request

        advice = "先保证末组完整，容量至少为十。"
        self.steps["ticket_planner"].extend([reply(content=advice), reply(content="在现有检查器中查看读取方式。")])
        self.steps["ticket_coder"].extend([ask(tail), ask(tail), ask(format_question),
            reply(call("write_file", path="size", content="10"), call("run_eval")),
            reply(call("deliver", summary="末组完整，仍为十进制文本。"))])
        detail = self.submit()
        self.assertEqual(detail["status"], "delivered", detail["summary"])
        self.assertEqual(self.source(detail), b"10")
        self.assertEqual(detail["consumed"]["evals"], 2)
        facts = [json.loads(messages[-1]["content"]) for role, messages, _ in self.calls if role == "ticket_planner"]
        self.assertEqual([item["unresolved"] for item in facts], [tail, format_question])
        calls = [messages for role, messages, _ in self.calls if role == "ticket_coder"]
        receipt = results(calls[2])["request_plan"]
        self.assertEqual(receipt["status"], "already_answered")
        self.assertEqual(receipt["advice"]["approach"], advice)

    def test_unfinished_work_and_its_rationale_survive_an_intervening_output_limit(self):
        note = "大组能省空间。最末一组还有漏算风险，下一轮要核对尾组。"
        self.steps["ticket_coder"].extend([
            reply(call("continue_cycle", summary=note)),
            reply(call("write_file", path="size", content="21"), content="已给尾组留出余量。"),
            ProviderError("Truncated", "output_incomplete", "length"),
            reply(call("run_eval")), reply(call("deliver", summary="尾组通过，打包。"))])
        detail = self.submit()
        self.assertEqual(detail["status"], "delivered", detail["summary"])
        self.assertEqual(self.source(detail), b"21")
        self.assertEqual(detail["consumed"]["cycles"], 3)
        records = current(self.calls[-1][1])
        self.assertEqual(records["previous_cycle"]["attempt_no"], 1)
        self.assertEqual(records["previous_cycle"]["note"], note)
        self.assertNotIn("advice_from_attempt", records)
        self.assertEqual(records["interruption"], "output_incomplete")
        self.assertEqual(records["resumed_from_attempt"], 2)
        self.assertIn("已给尾组留出余量。", [m.get("content") for m in self.calls[-1][1]])
        self.assertEqual(detail["consumed"]["evals"], 2)
        self.assertEqual(sum(r == "ticket_planner" for r, _, _ in self.calls), 0)
