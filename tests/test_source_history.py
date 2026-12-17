"""Version boundaries across concurrent claims, steering, upgrades and published runs."""
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from ascendfirst.delivery import candidate_zip, source_available
from ascendfirst.eval import manifest, source_identity
from ascendfirst.feedback import ToolProblem
from ascendfirst.runtime import Runtime
from ascendfirst.source_versions import merge_bases
from ascendfirst.store import new_id
from ascendfirst.tickets import Tickets
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard


class SourceHistoryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with patch.object(Tickets, "start"):
            self.app = Runtime(self.home / "state", work_protocol=2)
        self.addCleanup(self.app.close)
        self.db = self.app.store
        self.service = self.app.tickets_service
        self.project = self.home / "project"
        self.project.mkdir()
        (self.project / "variant").write_bytes(b"100")
        (self.project / "branch").write_bytes(b"old")
        (self.project / "folder").mkdir()
        (self.project / "folder" / "child").write_bytes(b"old")
        (self.project / "check.py").write_text(
            "from pathlib import Path\nimport json,sys\n"
            "v=int(Path('variant').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified':v>0, 'metrics':{'cost':v}}))\n")
        self.spec = {
            "writable": ["**"], "trusted_execution": ["check.py"],
            "stages": {"check": {"command": ["{python}", "-B", "check.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
            "acceptance": {"paired_pairs": 1, "comparison_anchor": "champion"},
        }

    def start(self):
        project = self.app.save_contract(self.project, self.spec)["project"]["id"]
        self.ticket_id = self.app.create_ticket(project, "Reduce cost.", {
            "continue_research": True, "budget_grant": {"max_evals": 18, "max_cycles": 10}})["id"]
        self.claim_ticket()

    def claim_ticket(self):
        claimed, cut = self.service._claim(self.ticket_id)
        cancel = threading.Event()
        draft = self.service._prepare(claimed, cut, cancel)
        self.board = WorkBoard(self.service, self.app.ticket(self.ticket_id), cut, cancel, draft)
        self.baseline = self.board.ticket["baseline_run_id"]

    def actor(self, **params):
        receipt = self.board.dispatch("coder", new_id(), **params)
        claim = self.board.claim()
        self.assertEqual(receipt["work_id"], claim["id"])
        return WorkAgent(self.board, claim)

    def settle(self, actor):
        self.board.settle(actor.item, "finished", {"source_hash": source_identity(manifest(actor.root)),
                                                 "summary": "complete", "runs": actor.observed})

    def problem(self, code, fn, *args, **kwargs):
        with self.assertRaises(ToolProblem) as failure:
            fn(*args, **kwargs)
        self.assertEqual(failure.exception.code, code, failure.exception)
        return failure.exception

    def test_reused_evaluation_is_visible_on_the_requesting_version(self):
        self.start()
        first, second = self.actor(), self.actor()
        for actor in (first, second):
            actor.write_file("variant", "90")
        measured = first.save_version(note="first branch")["version_id"]
        requested = second.save_version(note="second branch")["version_id"]
        original = first.run_eval("baseline")
        for _ in range(2):
            reused = second.run_eval("baseline")
            self.assertTrue(reused["reused"])
            self.assertEqual(reused["id"], original["id"])
            self.assertEqual(reused["physical_runs_added"], 0)
            self.assertEqual(reused["version_id"], measured)
            self.assertEqual(reused["requested_version_id"], requested)
        self.assertEqual(len(self.db.runs(self.ticket_id)), 2)
        observed = second.read_version(requested)
        self.assertEqual(observed["recent_run_ids"], [original["id"]])
        self.assertEqual(observed["recent_reused_run_ids"], [original["id"]])
        self.assertEqual(observed["reused_run_count"], 1)
        self.assertEqual(second.read_version()["champion"], measured)
        self.assertEqual(second.item["context"]["parent_run_id"], self.baseline)
        self.assertEqual(self.board.get(second.work_id)["context"]["parent_run_id"], original["id"])
        follow_up = self.actor(from_version=requested)
        self.assertEqual(follow_up.item["context"]["parent_run_id"], original["id"])

    def test_resuming_a_work_session_can_read_its_old_command_output(self):
        self.start()
        actions = self.app.actions
        actions.set_policy("unrestricted_turbo", expected_version=actions.policy()["revision"])
        first = self.actor()
        handler = lambda actor: next(tool.handler for tool in actor.schemas() if tool.schema["name"] == "run_command")
        with patch("ascendfirst.work_execution.run_command", return_value={"stdout": "previous output", "exit_code": 0}) as launch:
            receipt = handler(first)(command="fixture")
            self.assertEqual(receipt["status"], "succeeded")
            self.settle(first)
            resumed = self.actor(from_work=first.work_id, resume=True)
            self.assertEqual(resumed.session_id, first.session_id)
            self.assertNotEqual(resumed.work_id, first.work_id)
            page = handler(resumed)(receipt_id=receipt["receipt_id"], stream="stdout")
            self.assertEqual(page["content"], "previous output")
            self.assertEqual(page["issuing_work_id"], first.work_id)
            self.assertNotIn("terminal_available", handler(resumed)(receipt_id=receipt["receipt_id"]))
            outside = self.actor(from_work=first.work_id)
            self.problem("receipt_unavailable", handler(outside), receipt_id=receipt["receipt_id"])
            actions.set_policy("confirm", expected_version=actions.policy()["revision"])
            self.problem("receipt_unavailable", handler(resumed), receipt_id=receipt["receipt_id"])
            launch.assert_called_once()

    def test_knowledge_search_applies_the_path_before_limiting_results(self):
        requested = self.home / "manual_one"
        requested.mkdir()
        (requested / "guide.txt").write_text("matching topic from manual one", encoding="utf-8")
        self.app.knowledge.mount(requested, "manual_one")
        competing = self.home / "manual_two"
        competing.mkdir()
        for number in range(6):
            (competing / f"guide-{number}.txt").write_text("matching topic from manual two", encoding="utf-8")
        self.app.knowledge.mount(competing, "manual_two")
        self.start()
        actor = self.actor(read_only=True)
        for path in ("docs/manual_one", "docs/manual_one/guide.txt"):
            hits = actor.search_files("matching topic", path=path, limit=1, scope="knowledge")
            self.assertEqual([item["path"] for item in hits], ["docs/manual_one/guide.txt"])

    def test_selective_integration_keeps_unpicked_changes_and_honest_ancestry(self):
        self.start()
        a, b = self.actor(), self.actor()
        a.write_file("variant", "92")
        left = a.save_version()["version_id"]
        b.write_file("one", "x")
        b.write_file("two", "y")
        right = b.save_version(note="two changes")["version_id"]
        picker = a.merge_versions(left, right, paths=["one"])
        pick = picker["version_id"]
        index = a.read_version(pick, compare_to=left)
        self.assertEqual(index["files"], [{"path": "one", "change": "added"}])
        self.assertEqual(index["parents"], [left])
        self.assertEqual(index["picked_from"], right)
        self.assertEqual(index["paths"], ["one"])
        self.assertEqual(a.read_version(right)["note"], "two changes")
        self.assertNotIn("one", manifest(a.root))
        merged = a.merge_versions(pick, right)
        self.assertEqual(merged["base"], self.baseline)
        saved = merged["version_id"]
        self.assertEqual(a.read_version(saved)["parents"], [pick, right])
        self.assertEqual(a.read_version(saved, compare_to=pick)["files"], [{"path": "two", "change": "added"}])
        self.assertEqual(a.merge_versions(saved, right)["version_id"], saved)
        self.assertEqual(a.merge_versions(self.baseline, left)["version_id"], left)
        self.assertEqual(a.read_version()["champion"], self.baseline)
        self.assertEqual(len(self.db.runs(self.ticket_id)), 1)
        child = self.actor(from_version=saved)
        self.assertEqual([child.read_file(k)["content"] for k in ("variant", "one", "two")], ["92", "x", "y"])
        self.assertEqual(child.save_version()["version_id"], saved)
        self.problem("invalid_merge_paths", a.merge_versions, left, right, paths=["check.py"])
        self.problem("invalid_merge_paths", a.merge_versions, left, right, paths=["folder/child"])

    def test_criss_cross_requires_a_choice_and_preserves_both_contributions(self):
        self.start()
        a, b = self.actor(), self.actor()
        a.write_file("one", "left")
        b.write_file("two", "right")
        left = a.save_version()["version_id"]
        right = b.save_version()["version_id"]
        ab = a.merge_versions(left, right)["version_id"]
        ba = b.merge_versions(right, left)["version_id"]
        ambiguous = self.problem("merge_base_required", a.merge_versions, ab, ba)
        self.assertEqual(set(ambiguous.details["candidates"]), {left, right})
        self.problem("merge_base_required", a.merge_versions, ab, ba, base=self.baseline)
        v = a.merge_versions(ab, ba, base=right)["version_id"]
        self.assertEqual(a.read_version(v)["parents"], [ab, ba])
        self.assertEqual(a.read_version(v, compare_to=ab)["files"], [])
        self.assertEqual(merge_bases({"x": [], "y": []}, "x", "y"), set())

    def test_return_taken_during_a_wakeup_cannot_roll_back_peer(self):
        self.start()
        issuer, peer = self.actor(), self.actor()
        peer.write_file("variant", "90")
        sender = self.actor(owner=peer.item, reply_to="issuer")
        self.settle(peer)
        old = issuer.read_work(peer.work_id)["returned_version_id"]
        checkout = self.board.versions.checkout
        heads = []

        def wake_other_author(saved, path):
            self.settle(sender)
            new = WorkAgent(self.board, self.board.claim())
            self.assertEqual(new.work_id, peer.work_id)
            new.write_file("variant", "80")
            heads.append(new.save_version()["version_id"])
            checkout(saved, path)

        with patch.object(self.board.versions, "checkout", side_effect=wake_other_author):
            child = self.actor(owner=issuer.item, from_work=peer.work_id)
        self.assertEqual(self.board.versions.head(child.work_id), old)
        self.assertEqual(self.board.versions.head(peer.work_id), heads[0])
        self.assertEqual(issuer.read_version(heads[0])["parents"], [old])
        self.assertEqual(child.read_file("variant")["content"], "90")
        self.assertIsNone(issuer.read_work(peer.work_id)["returned_version_id"])
        self.assertEqual((peer.root / "variant").read_text(), "80")

    def test_legacy_baseline_is_imported_once_for_all_new_siblings(self):
        self.start()
        # Simulate a workspace upgraded from a receipt-only release.
        with self.db.transaction() as db:
            db.execute("UPDATE runs SET manifest=json_remove(manifest,'$.version_id') WHERE id=?", (self.baseline,))
            db.execute("DELETE FROM source_versions WHERE ticket_id=?", (self.ticket_id,))
        a, b = self.actor(), self.actor()
        self.assertEqual(a.read_version(self.baseline)["kind"], "legacy")
        self.assertEqual(a.read_version()["baseline"], self.baseline)
        a.write_file("x", "a")
        b.write_file("y", "b")
        left = a.save_version()["version_id"]
        right = b.save_version()["version_id"]
        self.assertEqual(a.merge_versions(left, right)["base"], self.baseline)
        self.assertEqual(self.db.one("SELECT count(*) n FROM source_versions WHERE kind='legacy'")["n"], 1)

    def test_superseded_version_is_readable_but_cannot_restore_an_old_assignment(self):
        self.start()
        self.assertEqual(self.board.cut, 0)
        old = self.actor()
        old.write_file("variant", "95")
        previous = old.save_version()["version_id"]
        self.settle(old)
        self.app.steer_ticket(self.ticket_id, "Use the original approach instead.")
        self.claim_ticket()
        current = self.actor()
        self.assertEqual(current.read_version(previous, path="variant")["content"], "95")
        self.problem("superseded_version", current.assign_work, "coder", "other", from_version=previous)
        self.problem("superseded_version", current.merge_versions, self.baseline, previous)
        self.assertTrue(current.assign_work("coder", "other", from_version=self.baseline)["accepted"])

    def test_read_only_access_scope_and_protected_material(self):
        self.start()
        reader = self.actor(read_only=True)
        exposed = {t.schema["name"] for t in reader.schemas()}
        self.assertIn("read_version", exposed)
        self.assertFalse(exposed.intersection({"save_version", "merge_versions"}))
        self.problem("version_path", reader.read_version, self.baseline, path="check.py")
        self.problem("version_unavailable", reader.read_version, new_id())
        self.problem("read_only", reader.assign_work, "coder", "write", read_only=False, from_version=self.baseline)
        with self.assertRaises(PermissionError):
            reader.save_version()
        with self.assertRaises(PermissionError):
            reader.merge_versions(self.baseline, self.baseline)
        other = self.actor()
        self.problem("conflicting_sources", other.assign_work, "coder", "test", from_version=self.baseline, resume=True)
        other.write_file("variant", "80")
        old = other.save_version()["version_id"]
        self.start()
        new = self.actor()
        self.problem("version_unavailable", new.read_version, old)
        self.problem("version_unavailable", new.assign_work, "coder", "test", from_version=old)
        (new.root / "check.py").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "protected"):
            new.save_version()

    def test_probe_and_remeasure_of_original_do_not_advance_a_private_head(self):
        from ascendfirst.eval import run_snapshot

        def omit_cost(*args, **kwargs):
            report = run_snapshot(*args, **kwargs)
            report["metrics"] = {}
            return report

        with patch("ascendfirst.eval.run_snapshot", side_effect=omit_cost):
            self.start()
        author = self.actor()
        author.write_file("variant", "90")
        saved = author.save_version()["version_id"]
        probe = author.run_probe()
        self.problem("version_unavailable", author.read_version, probe["id"])
        measured = author.remeasure_baseline()
        self.assertEqual(measured["version_id"], self.baseline)
        self.assertEqual(self.board.versions.head(author.work_id), saved)
        self.assertEqual(author.read_version(measured["id"], path="variant")["content"], "100")
        author.write_file("variant", "85")
        result = author.run_eval()
        self.assertEqual(author.read_version(result["id"])["parents"], [saved])
        self.assertEqual(author.read_version()["champion"], result["version_id"])

    def test_checked_out_file_directory_replacements_can_be_measured(self):
        self.start()
        a = self.actor()
        a.delete_file("branch")
        a.write_file("branch/child", "new")
        a.delete_file("folder/child")
        (a.root / "folder").rmdir()
        a.write_file("folder", "new")
        saved = a.save_version()["version_id"]
        restored = self.actor(from_version=saved)
        run = restored.run_eval()
        self.assertTrue(run["evidence"]["verified"])
        self.assertEqual(run["version_id"], saved)
        changed = self.db.run(run["id"])["manifest"]["source"]
        self.assertEqual(set(changed), {"ascendfirst.json", "check.py", "variant", "branch/child", "folder"})
        self.assertEqual({f["path"] for f in restored.read_version(saved)["files"]},
                         {"variant", "branch/child", "folder"})

    def test_an_empty_snapshot_differs_from_a_missing_snapshot(self):
        from ascendfirst.actions import ExecutionGrant
        from ascendfirst.eval import ProjectContract

        root = self.home / "inline"
        root.mkdir()
        (root / "discard").write_bytes(b"old")
        project = self.db.save_project({"root": str(root)})
        contract = ProjectContract.from_dict({
            "writable": ["**"], "stages": {"check": {"verify": True, "command": [
                "{python}", "-c", "import json,sys;json.dump(dict(verified=True),open(sys.argv[1],'w'))",
                "{result_path}"]}},
        }, root)
        grant = ExecutionGrant.freeze(contract, {"max_evals": 3}, exclude=self.db.state_dir)
        ticket = self.db.create_ticket(project["id"], "Verify.", {"execution_grant": grant.as_dict(),
                                       "work_protocol": 2}, status="running")["id"]
        draft = self.app.evaluator.prepare(ticket)
        (draft / "discard").unlink()
        empty = self.app.evaluator.evaluate(ticket)
        self.assertTrue(empty["evidence"]["verified"])
        self.assertTrue(source_available(empty))
        self.assertTrue(self.db.run_summaries(ticket)[-1]["source_available"])
        self.assertIn("-old", empty["diff"])
        self.assertEqual(empty["manifest"]["source"], {})
        version = empty["manifest"]["version_id"]
        self.assertEqual(self.db.one("SELECT files FROM source_versions WHERE id=?", (version,))["files"], "{}")
        with zipfile.ZipFile(io.BytesIO(candidate_zip(self.db, empty))) as archive:
            self.assertFalse(any(k.startswith("source/") for k in archive.namelist()))
        self.assertFalse(source_available({**empty, "manifest": {"source": {}}}))

    def test_missing_git_allows_manual_resolution_with_attribution(self):
        self.start()
        a, b = self.actor(), self.actor()
        a.write_file("variant", "90")
        left = a.save_version()["version_id"]
        b.write_file("variant", "80")
        right = b.save_version()["version_id"]
        with patch("ascendfirst.version_merge.find_git", return_value=None):
            error = self.problem("merge_conflict", a.merge_versions, left, right)
            self.assertEqual(error.details["conflicts"], [{"path": "variant", "reason": "git_unavailable"}])
        self.assertEqual(len(a.read_version()["versions"]), 3)
        self.assertEqual(a.read_file("variant")["content"], "90")
        self.assertEqual(b.read_file("variant")["content"], "80")
        manual = self.actor(from_version=left)
        manual.write_file("variant", "85")
        result = manual.save_version(note="resolved manually", adapted_from=[right])
        resolved = manual.read_version(result["version_id"])
        self.assertEqual(resolved["parents"], [left])
        self.assertEqual(resolved["adapted_from"], [right])
        self.assertEqual(a.read_version()["champion"], self.baseline)

    def test_chat_and_consultation_can_explain_a_version_without_reviving_its_owner(self):
        from ascendfirst.agent import MainChatAgent
        from ascendfirst.briefing import PlannerSession
        from ascendfirst.consult import ConsultationView

        self.start()
        author = self.actor()
        author.write_file("variant", "90")
        saved = author.save_version()["version_id"]
        observed = author.run_eval()
        author.write_file("variant", "85")
        self.settle(author)
        ticket = self.app.ticket(self.ticket_id)
        project = self.db.project(ticket["project_id"])
        chat = MainChatAgent(self.app)
        chat.material_project = project["id"]
        self.assertEqual(chat.read_ticket(self.ticket_id, status_only=True)["ticket"]["champion_version_id"], saved)
        self.assertEqual(chat.read_ticket(self.ticket_id, version={})["champion"], saved)
        selection = {"version_id": observed["id"], "compare_to": self.baseline, "path": "variant"}
        diff = chat.read_ticket(self.ticket_id, version=selection)
        self.assertTrue(diff["is_champion"])
        self.assertEqual(diff["content"], self.db.run(observed["id"])["diff"])
        self.assertIn("-100\n", diff["content"])
        self.assertIn("+90\n", diff["content"])
        view = ConsultationView(self.app, ticket, project, PlannerSession({}))
        self.assertIn("read_version", {t.schema["name"] for t in view.readers()})
        self.assertEqual(view.read_version(**selection)["content"], diff["content"])
        self.assertEqual(view.read_version(saved)["recent_run_ids"], [observed["id"]])
        self.assertEqual(view.read_work()["work"][0]["version_id"], self.board.versions.head(author.work_id))
        self.assertEqual(self.board.get(author.work_id)["status"], "finished")
        self.problem("invalid_version_query", chat.read_ticket, self.ticket_id, version={}, run_id=observed["id"])
        chat.material_project = new_id()
        with self.assertRaises(PermissionError):
            chat.read_ticket(self.ticket_id, version=selection)

    def test_checkpoint_survives_draft_removal_and_pages_without_editing_history(self):
        self.start()
        agent = self.actor()
        text = "保存的长文件\n" * 1000
        agent.write_file("example.txt", text)
        saved = agent.save_version()["version_id"]
        agent.delete_file("example.txt")
        for index in range(10):
            agent.write_file("changes", str(index))
            agent.save_version()
        ids, offset = [], 0
        while offset is not None:
            page = agent.read_version(offset=offset)
            ids.extend(r["version_id"] for r in page["versions"])
            offset = page["next_offset"]
        self.assertEqual(len(ids), 12)
        self.assertEqual(len(set(ids)), 12)
        self.assertIn(saved, ids)
        offset, chunks = 0, []
        while offset is not None:
            page = agent.read_version(saved, path="example.txt", offset=offset)
            chunks.append(page["content"])
            offset = page["next_offset"]
        self.assertEqual("".join(chunks), text)
        restored = self.actor(from_version=saved)
        self.assertEqual((restored.root / "example.txt").read_text(encoding="utf-8"), text)
        self.assertFalse((restored.root / "changes").exists())

    def test_object_integrity_checked_before_restore_or_new_merge_publication(self):
        self.start()
        a, b = self.actor(), self.actor()
        a.write_file("one", "left")
        b.write_file("two", "right")
        left = a.save_version()["version_id"]
        right = b.save_version()["version_id"]
        key = b.read_version(right, path="two")["file"]["hash"]
        self.db.object_path(key).write_bytes(b"wrong")
        self.problem("version_file_unavailable", a.read_version, right, path="two")
        self.problem("version_file_unavailable", a.assign_work, "coder", "restore", from_version=right)
        self.problem("version_file_unavailable", a.merge_versions, left, right)
        self.assertEqual(len(a.read_version()["versions"]), 3)
        self.assertEqual(len(a.read_work()["work"]), 2)
        self.assertEqual(self.board.versions.head(a.work_id), left)
        self.assertEqual(self.board.versions.head(b.work_id), right)
