import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ascendfirst.agent import json_text
from ascendfirst.eval import manifest, source_identity
from ascendfirst.runtime import Runtime
from ascendfirst.server import public_event
from ascendfirst.store import new_id
from ascendfirst.tickets import Tickets
from ascendfirst.work_activity import WorkActivity, public_status
from ascendfirst.work_agent import WorkAgent
from ascendfirst.work_progress import planner_progress
from ascendfirst.workboard import WorkBoard


class WorkProgressTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with patch.object(Tickets, "start"):
            self.app = Runtime(self.home / "state", work_protocol=2)
        self.addCleanup(self.app.close)
        root = self.home / "project"
        root.mkdir()
        (root / "variant").write_text("100", encoding="utf-8")
        (root / "check.py").write_text(
            "import json,sys\nfrom pathlib import Path\n"
            "cost=int(Path('variant').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified':cost>0,'metrics':{'cost':cost}}))\n",
            encoding="utf-8")
        project = self.app.save_contract(root, {
            "writable": ["variant"], "trusted_execution": ["check.py"],
            "stages": {"check": {"command": ["{python}", "-B", "check.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "direction": "min", "unit": "points"}],
            "acceptance": {"paired_pairs": 1, "comparison_anchor": "champion"},
        })["project"]["id"]
        self.ticket_id = self.app.create_ticket(project, "Verify and reduce cost.", {
            "continue_research": True,
            "budget_grant": {"max_evals": 20, "max_cycles": 1},
        })["id"]
        self.service = self.app.tickets_service
        claimed, cut = self.service._claim(self.ticket_id)
        cancel = threading.Event()
        draft = self.service._prepare(claimed, cut, cancel)
        self.board = WorkBoard(self.service, self.app.ticket(self.ticket_id), cut, cancel, draft)
        self.baseline = self.board.ticket["baseline_run_id"]

    def planner(self):
        self.board.dispatch("planner", "Review the current evidence", kind="review", key=new_id())
        return self.board.claim()

    def delegate(self, planner):
        return self.board.dispatch("coder", "Compare the latest draft with the approved reference", owner=planner)

    def settle(self, item, status="finished", **facts):
        source = source_identity(manifest(self.board.root(item["id"])))
        self.board.settle(item, status, {"outcome": "complete", "summary": "previous private opinion",
                                        "source_hash": source, **facts})

    def recent(self, item):
        return planner_progress(self.board, item, self.service.detail(self.ticket_id))

    def test_live_activity_tracks_two_claims_without_exposing_their_input_or_taking_model_turns(self):
        planner = self.planner()
        self.delegate(planner)
        coder = self.board.claim()
        ready, release = threading.Event(), threading.Event()
        cursor = self.app.events.cursor()
        calls = []
        snapshot = {}
        evaluate = self.app.evaluator.evaluate

        def observe_eval(*args, **kwargs):
            details = self.app.ticket_details(self.ticket_id)
            snapshot.update({row["id"]: row.get("activity") for row in details["work_items"]})
            return evaluate(*args, **kwargs)

        def respond(messages, *, purpose, **kwargs):
            calls.append(purpose)
            status = ""
            if purpose == "ticket_coder":
                status = "这版改动正在做对照测试"
                commands = [("write_file", {"path": "variant", "content": "85"}), ("run_eval", {}),
                            ("finish", {"summary": "evaluated"})]
            elif messages[-1]["role"] != "tool":
                status = "核对冠军的实现细节"
                commands = [("read_version", {"version_id": self.baseline, "path": "variant"})]
            else:
                ready.set()
                self.assertTrue(release.wait(8))
                commands = [("finish", {"summary": "inspected"})]
            return {"content": "[status] " + status + "\nnot public" if status else "",
                    "reasoning_content": "internal reasoning", "tool_calls": [
                {"id": new_id(), "name": name, "arguments": args} for name, args in commands]}

        self.app.providers.complete = respond
        with ThreadPoolExecutor(1) as pool, patch.object(self.app.evaluator, "evaluate", observe_eval):
            audit = pool.submit(WorkAgent(self.board, planner).run)
            try:
                self.assertTrue(ready.wait(6))
                WorkAgent(self.board, coder).run()
            finally:
                release.set()
            audit.result()
        self.assertEqual(calls, ["ticket_planner", "ticket_planner", "ticket_coder"])
        self.assertEqual(snapshot[planner["id"]]["text"], "核对冠军的实现细节")
        self.assertEqual(snapshot[coder["id"]]["text"], "这版改动正在做对照测试")
        self.assertFalse(any("activity" in row for row in self.service.detail(self.ticket_id)["work_items"]))
        events = [public_event(e) for e in self.app.events.read(cursor) if e["type"] == "work.activity"]
        for item in (planner, coder):
            observations = [e["payload"] for e in events if e["ticket_id"] == self.ticket_id
                            and e["payload"]["work_id"] == item["id"]]
            self.assertIn({"work_id": item["id"], "role": item["role"], "active": True,
                           **snapshot[item["id"]]}, observations)
            self.assertEqual(observations[-1], {"work_id": item["id"], "role": item["role"], "active": False})
        self.assertNotIn("variant", json_text(events))
        self.assertNotIn(self.baseline, json_text(events))
        self.assertNotIn("internal reasoning", json_text(events))
        self.assertNotIn("not public", json_text(events))

    def test_activity_is_transient_deduplicated_and_cannot_leak_across_claims(self):
        planner = self.planner()
        msg = {"content": "[status] 对照 v12 和 v18 的改动", "tool_calls": [{"name": "read_version"}]}
        with WorkActivity(self.board, planner) as live:
            live.observe(msg)
            cursor = self.app.events.cursor()
            for _ in range(100):
                live.observe(msg)
            self.assertEqual(self.app.events.cursor(), cursor)
            self.assertIsNone(self.service.activities.get(planner["id"], planner["generation"] + 1))
            self.assertNotIn("activity", self.service.focused_detail(self.ticket_id)["work_items"][0])
            live.observe({**msg, "content": "[status] 复查上次结果"})
            self.assertEqual(live.current["text"], "复查上次结果")
            live.observe({**msg, "content": "untagged"})
            self.assertEqual(live.current, {})
            live.observe(msg)
            self.app.pause_ticket(self.ticket_id)
            live.observe(msg)
            self.assertFalse(self.service.activities.active)
            self.assertNotIn("activity", self.app.ticket_details(self.ticket_id)["work_items"][0])

    def test_public_status_never_infers_a_caption_from_private_or_unmarked_output(self):
        calls = [{"name": "run_command", "arguments": {"command": "[status] raw"}}]
        for content in ("", None, "unmarked", "analysis\n[status] wrong line", "[status]  ",
                        "[status] [private draft or method]", "[status] api_key=abcde",
                        "[status] example-secret", "[status] hidden\x00value"):
            self.assertIsNone(public_status({"content": content, "reasoning_content": "[status] hidden",
                                             "tool_calls": calls}, lambda text: text.replace("example-secret", "*")))
        self.assertIsNone(public_status({"content": "[status] plain answer"}, str))
        self.assertEqual(public_status({"content": "[status] Checking v91", "tool_calls": calls}, str), "Checking v91")
        phrase = "核查两版的源码差异，判断能否合并到 v91。"
        self.assertEqual(public_status({"content": "[status] " + phrase, "tool_calls": calls}, str), phrase)
        def unavailable(text):
            raise RuntimeError("redactor unavailable")
        self.assertIsNone(public_status({"content": "[status] example", "tool_calls": calls}, unavailable))

    def test_matching_handoffs_report_drafts_and_references_separately_from_waiting(self):
        first = self.planner()
        self.assertEqual(self.recent(first), {})
        receipt = self.delegate(first)
        retry = self.delegate(first)
        self.assertTrue(retry["reused"])
        self.assertEqual(receipt["work_id"], retry["work_id"])
        unedited = self.board.claim()
        self.settle(unedited, runs=[self.baseline])
        self.settle(first)

        second = self.planner()
        self.delegate(second)
        edited = self.board.claim()
        actor = WorkAgent(self.board, edited)
        (actor.root / "variant").write_text("120", encoding="utf-8")
        probe = actor.run_probe()
        self.settle(edited, "waiting", wait_for="private pending observation", runs=[probe["id"]])
        self.settle(second)

        third = self.planner()
        self.delegate(third)
        command_wait = self.board.claim()
        self.settle(command_wait, "waiting", pending=[new_id()])
        self.settle(third)

        review = self.planner()
        queued = self.delegate(review)["work_id"]
        facts = self.recent(review)
        self.assertEqual(facts["handoffs"], {
            "matching": 4, "last_work_id": queued, "last_status": "queued",
            "changed_drafts": 1, "unchanged_drafts": 1, "returns_with_refs": 2,
            "returns_with_new_run_refs": 1, "explicit_waits": 1, "pending_commands": 1,
            "in_flight": 1, "last_returned_work_id": edited["id"],
        })
        self.assertEqual(self.board.list(edited["id"])["runs"], [probe["id"]])
        self.assertEqual(facts["evaluations"], {"formal_runs": 0, "probe_runs": 1, "last_probe_id": probe["id"]})
        text = json.dumps(facts, allow_nan=False)
        for private in ("previous private opinion", "private pending observation", "approved reference", str(self.home)):
            self.assertNotIn(private, text)

        self.board.store.write("UPDATE work_items SET input_cut=input_cut+1 WHERE id=?", (unedited["id"],))
        self.assertEqual(self.recent(review)["handoffs"]["matching"], 3)

    def test_evaluations_distinguish_physical_repeats_probes_and_automatic_comparisons(self):
        planner = self.planner()
        self.delegate(planner)
        coder = self.board.claim()
        actor = WorkAgent(self.board, coder)
        variant = actor.root / "variant"
        variant.write_text("110", encoding="utf-8")
        first = actor.run_eval(paired_with="champion")
        reused = actor.run_eval(paired_with="champion")
        self.assertTrue(reused["reused"])
        self.assertEqual(first["id"], reused["id"])
        repeated = actor.run_eval(paired_with="champion", remeasure=True)
        self.assertNotEqual(first["id"], repeated["id"])
        variant.write_text("120", encoding="utf-8")
        actor.run_eval(paired_with="champion")
        actor.run_probe()
        variant.write_text("80", encoding="utf-8")
        winner = actor.run_eval(paired_with="champion")
        comparison = self.app.evaluator.compare_champion_to_baseline(self.app.ticket(self.ticket_id))
        self.settle(coder, runs=actor.observed)

        facts = self.recent(planner)["evaluations"]
        self.assertEqual(facts, {
            "formal_runs": 4, "probe_runs": 1, "sources": 3, "repeat_measurements": 1, "promoted": 1,
            "paired_medians": 4, "nonpositive_paired_medians": 3,
            "last_run": {"id": winner["id"], "status": winner["status"], "ref_run_id": self.baseline,
                         "paired_median_pct": 20.0, "valid_pairs": 1},
        })
        self.assertNotIn(comparison["id"], json_text(facts))
        self.board.store.write("UPDATE work_items SET input_cut=input_cut+1 WHERE id=?", (coder["id"],))
        self.assertEqual(self.recent(planner), {})

    def test_same_source_control_and_incomplete_measurements_do_not_supply_pair_medians(self):
        planner = self.planner()
        self.delegate(planner)
        actor = WorkAgent(self.board, self.board.claim())
        same = actor.run_eval(paired_with="champion")
        self.assertIsNotNone(same["evidence"]["paired"]["median_improvement_percent"])
        self.assertNotIn("paired_medians", self.recent(planner)["evaluations"])

        (actor.root / "variant").write_text("110", encoding="utf-8")
        incomplete = actor.run_eval(paired_with="champion")
        self.board.store.write("""UPDATE runs SET result=json_set(result,'$.measurement_issues',json_array(?))
                                WHERE id=?""", ("different observed conditions", incomplete["id"]))
        facts = self.recent(planner)["evaluations"]
        self.assertEqual(facts["formal_runs"], 2)
        self.assertEqual(facts["last_run"]["ref_run_id"], self.baseline)
        self.assertNotIn("paired_median_pct", facts["last_run"])
        self.assertNotIn("paired_medians", facts)


if __name__ == "__main__":
    unittest.main()
