"""Real ticket dispatch, private files, paired CPU runs and source history, with scripted model decisions."""
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from ascendfirst.delivery import candidate_zip
from ascendfirst.store import Store
from ascendfirst.version_merge import find_git

if __package__:
    from . import test_autonomous_work as harness
else:
    import test_autonomous_work as harness

delegate, finish, tools, write = harness.delegate, harness.finish, harness.tools, harness.write

BASE = "x=0\n# Shared lines between independently editable locations\n# Test data\ny=0\n"
A = BASE.replace("x=0", "x=1")
B = BASE.replace("y=0", "y=1")
OVERLAP = BASE.replace("x=0", "x=2")
COMBO = A.replace("y=0", "y=1")
LATER = A.replace("x=1", "x=9")


def receipts(messages):
    start = max(i for i, m in enumerate(messages) if m["role"] == "user")
    return [json.loads(m["content"]) for m in messages[start + 1:] if m["role"] == "tool"]


class WorkCapacity(unittest.TestCase):
    open = harness.AutonomousWork.open
    submit = harness.AutonomousWork.submit
    respond = harness.AutonomousWork.respond
    wait = harness.AutonomousWork.wait

    def test_single_slot_can_reawaken_an_issuer_after_serial_handoffs(self):
        with patch.dict(os.environ, ASCENDFIRST_WORK_CONCURRENCY="1"):
            harness.AutonomousWork.setUp(self)
        self.assertEqual(self.app.work_concurrency, 1)
        participants = []

        def play(facts, messages, role, session):
            participants.append((facts["work_id"], session))
            if facts.get("returned_work"):
                return tools(finish("reviewed", close_ticket=True))
            if not facts["can_conclude"]:
                return tools(write(91), finish("done"))
            return tools(delegate("try", reply_to="issuer"), finish("handed off"))

        self.submit(play)
        self.wait("completed")
        self.assertEqual(len(participants), 3)
        self.assertEqual(participants[0], participants[2])
        self.assertNotEqual(participants[1], participants[0])

    def test_host_can_run_more_than_four_workers_without_role_quotas(self):
        with patch.dict(os.environ, ASCENDFIRST_WORK_CONCURRENCY="6"):
            harness.AutonomousWork.setUp(self)
        self.assertEqual(self.app.work_concurrency, 6)
        peers = ["planner", "coder", "coder", "planner", "coder", "planner"]
        ready = threading.Barrier(len(peers), timeout=12)
        sessions = {}

        def play(facts, messages, role, session):
            if not facts["can_conclude"]:
                with self.lock:
                    sessions[session] = role
                ready.wait()
                return tools(finish(facts["assignment"]))
            if "returns" in facts:
                return tools(finish("reviewed", close_ticket=True))
            return tools(*(delegate(f"peer {i}", r) for i, r in enumerate(peers)), finish("dispatched"))

        self.submit(play)
        self.wait("completed", timeout=20)
        self.assertEqual(sorted(sessions.values()), sorted("ticket_" + r for r in peers))


@unittest.skipUnless(find_git(), "Concurrent edits within one file use optional Git")
class ParallelVersions(unittest.TestCase):
    open = harness.AutonomousWork.open
    submit = harness.AutonomousWork.submit
    respond = harness.AutonomousWork.respond
    wait = harness.AutonomousWork.wait
    drafts = harness.AutonomousWork.drafts

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.lock = threading.Lock()
        self.calls, self.errors = [], []
        self.root = self.home / "project"
        self.root.mkdir()
        with patch.dict(os.environ, ASCENDFIRST_WORK_CONCURRENCY="4"):
            self.open()

    def exercise(self, joint, *, valid=True, conflict=False, edited_after=False):
        alt = OVERLAP if conflict else B
        catalog = {BASE: 100, A: 80, alt: 90, COMBO: joint}
        (self.root / "variant").write_bytes(BASE.encode())
        (self.root / "verify.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "v = Path('variant').read_text()\n"
            f"cost = {catalog!r}[v]\n"
            f"verified = v != {COMBO!r} or {valid!r}\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified': verified, 'metrics': {'cost': cost}}))\n",
            encoding="utf-8")
        self.project = self.app.save_contract(self.root, {
            "writable": ["variant"], "trusted_execution": ["verify.py"],
            "stages": {"test": {"command": ["{python}", "{source_dir}/verify.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
            "acceptance": {"paired_pairs": 1, "comparison_anchor": "champion"}})["project"]["id"]

        gate = threading.Barrier(4, timeout=12)
        peers = {"audit A", "audit B", "build A", "build B"}
        active, review_ids, branch_ids, captured = {}, [], {}, {}

        def play(f, messages, role, session):
            title = f["assignment"]
            previous = receipts(messages)
            if title in peers:
                if not previous:
                    self.assertFalse(f["can_conclude"])
                    self.assertEqual(f["workspace"]["version_id"], f["baseline_run_id"])
                    with self.lock:
                        active[title] = (f["role"], f["work_id"], session)
                    gate.wait()
                    return tools(("read_file", {"path": "variant"}))
                self.assertEqual(previous[0]["content"], BASE)
                if role == "ticket_planner":
                    return tools(finish(title))
                extra = [write(LATER)] if edited_after and title == "build A" else []
                return tools(write(A if title == "build A" else alt),
                             ("run_eval", {"paired_with": "champion"}), *extra, finish(title))

            if title == "evaluate combination":
                self.assertEqual(f["workspace"]["version_id"], captured["merge"])
                if not previous:
                    return tools(("read_file", {"path": "variant"}))
                self.assertEqual(previous[0]["content"], COMBO)
                return tools(("run_eval", {"paired_with": "champion"}), finish("tested"))

            self.assertTrue(f["can_conclude"])
            if "returns" not in f:
                return tools(delegate("audit A", "planner", read_only=True), delegate("audit B", "planner"),
                             delegate("build A"), delegate("build B"), finish("dispatched"))
            if not previous:
                review_ids.append(f["work_id"])
                if "merge" in captured:
                    return tools(("read_version", {}))
                return tools(*[("read_work", {"work_id": wid}) for wid in f["returns"]])
            if "merge" in captured:
                captured["final_champion_version"] = previous[0]["champion"]
                return tools(finish("review complete", close_ticket=True))
            if not branch_ids:
                returned = {r["content"]: r for r in previous}
                self.assertTrue(peers <= returned.keys())
                for route in ("build A", "build B"):
                    branch_ids[route] = returned[route]["runs"][-1]
                captured["draft_a"] = returned["build A"]["returned_version_id"]
                return tools(("merge_versions", {"left": branch_ids["build A"], "right": branch_ids["build B"]}))
            receipt = previous[-1]
            if conflict:
                self.assertEqual(receipt["code"], "merge_conflict")
                self.assertEqual(receipt["conflicts"], [{"path": "variant", "reason": "content_conflict"}])
                return tools(finish("conflict, keep both versions", close_ticket=True))
            self.assertFalse(receipt["draft_changed"])
            self.assertEqual(receipt["base"], f["baseline_run_id"])
            captured["merge"] = receipt["version_id"]
            return tools(delegate("evaluate combination", from_version=captured["merge"]),
                         finish("evaluate separately"))

        self.submit(play, max_model_calls=32, max_evals=30)
        detail = self.wait("completed", timeout=30)
        self.assertEqual(sorted(w[0] for w in active.values()), ["coder", "coder", "planner", "planner"])
        self.assertEqual(len({w[1] for w in active.values()}), 4)
        self.assertEqual(len({w[2] for w in active.values()}), 4)
        self.assertEqual(len(review_ids), 1 if conflict else 2)
        self.assertEqual((self.root / "variant").read_text(), BASE)
        drafts = self.drafts(detail)
        self.assertEqual(drafts["build A"], LATER if edited_after else A)
        self.assertEqual(drafts["build B"], alt)
        self.assertEqual(captured["draft_a"] != branch_ids["build A"], edited_after)
        if not conflict:
            self.assertEqual(drafts["evaluate combination"], COMBO)
        self.app.close()
        store = Store(self.home / "state")
        self.addCleanup(store.close)
        versions = store.query("SELECT * FROM source_versions WHERE ticket_id=?", (self.ticket,))
        merges = [r for r in versions if r["kind"] == "merge"]
        self.assertEqual(len(merges), 0 if conflict else 1)
        if not conflict:
            self.assertEqual(merges[0]["id"], captured["merge"])
            self.assertEqual(merges[0]["parent_id"], branch_ids["build A"])
            self.assertEqual(merges[0]["merge_parent_id"], branch_ids["build B"])
        if edited_after:
            later = next(r for r in versions if r["id"] == captured["draft_a"])
            self.assertEqual(later["parent_id"], branch_ids["build A"])
            blob = json.loads(later["files"])["variant"]["hash"]
            self.assertEqual(store.read_object(blob).decode(), LATER)
            self.assertNotIn(blob, store.orphan_objects())
        runs = store.runs(self.ticket)
        for run in runs:
            saved = run["manifest"]
            on_disk = Path(saved["source_dir"]).parent / "manifest.json"
            self.assertEqual(json.loads(on_disk.read_text(encoding="utf-8")), saved)
            self.assertIn(saved["version_id"], {r["id"] for r in versions})
        # The automatic comparison against the initial baseline has a separate receipt.
        candidate_ids = [r["id"] for r in runs if r["manifest"].get("work_id")]
        self.assertEqual(len(candidate_ids), 2 if conflict else 3)
        expected = {detail["baseline_run_id"]: BASE, branch_ids["build A"]: A, branch_ids["build B"]: alt}
        if not conflict:
            merged_id, = set(candidate_ids) - set(branch_ids.values())
            expected[merged_id] = COMBO
            record = store.run(merged_id)
            self.assertEqual(record["ref_run_id"], branch_ids["build A"])
            self.assertEqual(record["parent_run_id"], branch_ids["build A"])
            self.assertEqual(record["evidence"]["verified"], valid)
            self.assertEqual(record["manifest"]["version_id"], captured["merge"])
        winner_id = store.one("SELECT champion_run_id FROM tickets WHERE id=?", (self.ticket,))["champion_run_id"]
        winner = store.run(winner_id)
        self.assertEqual(winner_id, merged_id if valid and not conflict and joint < 80 else branch_ids["build A"])
        if not conflict:
            self.assertEqual(winner["manifest"]["version_id"], captured["final_champion_version"])
        for rid, text in expected.items():
            saved = store.run(rid)
            with zipfile.ZipFile(io.BytesIO(candidate_zip(store, saved))) as archive:
                self.assertEqual(archive.read("source/variant").decode(), text)

    def test_improves(self):
        self.exercise(65)

    def test_regresses(self):
        self.exercise(95)

    def test_incorrect(self):
        self.exercise(50, valid=False)

    def test_conflicting_text(self):
        self.exercise(0, conflict=True)

    def test_draft_moved_past_evaluation(self):
        self.exercise(65, edited_after=True)
