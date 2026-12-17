"""Follow two actual research cycles through the model wire without contacting a provider."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst.runtime import Runtime

if __package__:
    from .test_ticket_briefing import response
else:
    from test_ticket_briefing import response


FIELD = "contract.input_set"
WANTED = "frame-q361"
GOAL = f"先核对 {WANTED} 的参数，再检查当前算子。保持输出一致。"
CHANGE = f"补看 {WANTED} 的边缘输入，保持原有目标。"


class LargeProjectBriefTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        project = root / "operator"
        project.mkdir()
        (project / "operator_impl.py").write_text("def identity(value):\n    return value\n", encoding="utf-8")
        (project / "verify.py").write_text(
            "from pathlib import Path\nimport json, sys\nfrom operator_impl import identity\n"
            "result = dict(verified=identity((5, 8)) == (5, 8), metrics={'units': 1})\n"
            "Path(sys.argv[1]).write_text(json.dumps(result), encoding='utf-8')\n", encoding="utf-8",
        )
        self.samples = [
            {"case": f"frame-q{index:03d}", "layout": [16 + index % 5, 32 + index % 7],
             "notes": "用固定边界值检查末尾元素，保留原有通道顺序。" * 21}
            for index in range(366)
        ]
        self.sample = self.samples[361]
        self.late_marker = "尾部样本：右侧保留间隔"
        self.sample["notes"] = (self.late_marker + '，字面包含引号 " 和反斜杠 \\。\n') * 60
        self.runtime = Runtime(root / "fixture-state", work_protocol=1)
        self.addCleanup(self.runtime.close)
        self.runtime.providers.save({"id": "synthetic", "model": "synthetic", "protocol": "openai_compatible",
                                     "base_url": "http://provider.invalid/v1", "context_window": 32768})
        self.project = self.runtime.save_contract(project, {
            "writable": ["operator_impl.py"], "target": "local", "input_set": self.samples,
            "metrics": [{"name": "units", "direction": "min"}],
            "stages": {"verify": {"command": ["{python}", "-B", "{source_dir}/verify.py", "{result_path}"], "verify": True}},
        })["project"]["id"]

    def settled(self, ticket_id):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            ticket = self.runtime.ticket_details(ticket_id)
            if ticket["status"] not in {"queued", "running"}:
                self.assertEqual(ticket["status"], "completed", ticket["summary"])
                return ticket
            time.sleep(0.02)
        self.fail("The local research fixture did not finish")

    def test_each_role_starts_with_a_small_brief_and_reads_the_same_late_sample(self):
        checkpoint = None
        page_offset = None
        collected = ""
        seen = []
        count = 0
        phases = [("coder", (GOAL,)), ("planner", (GOAL, CHANGE)), ("coder", (GOAL, CHANGE))]

        def read(call_id, **arguments):
            return response(calls=[(call_id, "read_ticket_input", {"field": FIELD, **arguments})])

        def simulated(_profile, _key, wire, _budget, _discovery):
            nonlocal checkpoint, page_offset, collected, count
            request = json.loads(wire)
            role, goals = phases[len(seen)]
            count += 1
            self.assertLessEqual(count, 30, "The late sample should take only a few paged reads")
            messages = request["messages"]
            if checkpoint is None:
                tools = {tool["function"]["name"]: tool["function"] for tool in request["tools"]}
                self.assertEqual("run_eval" in tools, role == "coder")
                self.assertTrue({"field", "query", "offset"} <= tools["read_ticket_input"]["parameters"]["properties"].keys())
                texts = [item["content"] for item in messages if isinstance(item.get("content"), str)]
                for goal in goals:
                    self.assertTrue(any(goal in text for text in texts), goal)
                self.assertFalse(any(self.late_marker in text for text in texts))
                if role == "coder":
                    facts = next(text.split("\n", 1)[1] for text in reversed(texts)
                                 if text.startswith("Recorded inputs for this cycle:\n"))
                else:
                    facts = texts[-1]
                locator = json.loads(facts)["contract"]["input_set"]
                self.assertEqual(locator["field"], FIELD)
                self.assertGreater(locator["chars"], 32_768)
                checkpoint = "seek"
                return read(f"seek-{count}", query=WANTED, offset=0)

            self.assertEqual(messages[-1]["role"], "tool")
            page = json.loads(messages[-1]["content"])
            self.assertNotIn("error", page)
            if checkpoint == "seek":
                marker = page["offset"] + page["content"].index(WANTED)
                self.assertGreater(marker, 32_768)
                page_offset = max(0, marker - 48)
                collected = ""
                checkpoint = "read"
                return read(f"read-{count}", offset=page_offset)

            self.assertEqual(page["offset"], page_offset)
            collected += page["content"]
            marker = collected.index(WANTED)
            beginning = collected.rindex("{", 0, marker)
            try:
                item, _ = json.JSONDecoder().raw_decode(collected, beginning)
            except json.JSONDecodeError:
                self.assertIsNotNone(page["next_offset"], "Page ended before the sample was complete")
                self.assertEqual(page["next_offset"], page_offset + len(page["content"]))
                page_offset = page["next_offset"]
                return read(f"read-{count}", offset=page_offset)
            self.assertEqual(item, self.sample)
            seen.append(role)
            checkpoint = None
            if role == "planner":
                return response('保留原始目标，用已核对的输入继续检查。')
            return response(calls=[(f"finish-{count}", "finish", {"summary": "已核对固定输入。"})])

        with patch("ascendfirst.providers._request", simulated):
            ticket = self.runtime.create_ticket(self.project, GOAL, {"model_id": "synthetic"})
            first = self.settled(ticket["id"])
            self.assertEqual(seen, ["coder"])
            self.runtime.steer_ticket(ticket["id"], CHANGE)
            latest = self.settled(ticket["id"])
        self.assertEqual(seen, ["coder", "planner", "coder"])
        self.assertEqual(latest["goal"], GOAL)
        self.assertEqual(latest["baseline_run_id"], first["baseline_run_id"])
