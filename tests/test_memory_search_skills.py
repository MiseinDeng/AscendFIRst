"""Stage 3 acceptance checks for durable memory, retrieval, and frozen sources."""

import hashlib
import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ascendfirst.context import ContextOverflow
from ascendfirst.knowledge import Knowledge
from ascendfirst.memory import ExperienceMemory, MemoryConflict
from ascendfirst.search import SearchIndex
from ascendfirst.store import Store, encode, now


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class MemorySearchSkillsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.index = self.store.search_index
        self.memory = ExperienceMemory(self.store)
        self.knowledge = Knowledge(self.store.state_dir, self.store, self.index)

    def project(self, name="project"):
        root = self.root / name
        root.mkdir(exist_ok=True)
        return self.store.save_project({"root": str(root)})

    def ticket(self):
        return self.store.create_ticket(self.project()["id"], "Measure the exact case")

    def run_record(self, ticket, name, *, parent=None, passed=True, identity=None):
        status = "independent_reference_verified" if passed else "failed"
        manifest = {"diff": "+ planned change", "identity": identity or {}}
        result = {"verified": passed, "metrics": {"latency": 9}, "stages": {
            "compile": {"exit_code": 0 if passed else 2, "stderr": "" if passed else "missing declaration"},
        }}
        self.store.write("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (name, ticket["id"], ticket["attempt_no"], parent, None, digest(name),
                          digest("eval" + name), status, 1, encode(manifest), encode(result), now()))
        return self.store.run(name)

    def test_c01_short_unicode_instr_and_long_trigram(self):
        index = SearchIndex(self.store)
        index.replace("knowledge", "p", "manual", "r", "UB id 精度 对齐 unique_trigram_text")
        index.replace("knowledge", "out", "private", "r", "UB id 精度 对齐 unique_trigram_text")
        with patch.object(self.store, "query", wraps=self.store.query) as query:
            for term in ("id", "ub", "精度", "对齐", "unique_trigram"):
                hits = index.search(term, scopes={"p"})
                self.assertEqual([hit["owner"] for hit in hits], ["manual"])
            sql = [(call.args[0], call.args[1]) for call in query.call_args_list]
        self.assertTrue(any("instr(" in statement and "精度" in args for statement, args in sql))
        self.assertTrue(any("search MATCH" in statement and '"unique_trigram"' in args for statement, args in sql))

    def test_c02_five_bilingual_cases_use_write_time_anchors_or_query_alternatives(self):
        cases = [("内网穿透", "ProxyJump"), ("双缓冲", "TQue"), ("精度对齐", "max_abs_error"),
                 ("访存瓶颈", "MTE2 stall"), ("核间同步", "SyncAll")]
        manuals = self.root / "manuals"
        manuals.mkdir()
        for _, english in cases:
            (manuals / f"{digest(english)}.md").write_text(f"Use {english} with care.", encoding="utf-8")
        mount = self.knowledge.mount(manuals, "manuals")
        for i, (chinese, english) in enumerate(cases):
            with self.subTest(chinese=chinese):
                if i % 2:
                    hits = self.index.search([chinese, english], scopes={mount["scope"]}, limit=1, kinds={"knowledge"})
                    self.assertEqual(hits[0]["owner"], f"docs/manuals/{digest(english)}.md")
                else:
                    card = self.memory.save({"title": f"Note {i}", "body": f"Use {english}.", "anchors": [chinese]})
                    hits = self.index.search(chinese, scopes={"workspace"}, limit=1, kinds={"memory"})
                    self.assertEqual(hits[0]["owner"], card["id"])
                self.assertIn(english, hits[0]["snippet"])

    def test_c03_anchors_stay_ahead_of_295_interference_hits_and_branches_interleave(self):
        index = SearchIndex(self.store)
        with self.store.transaction() as db:
            for i in range(295):
                index.replace("knowledge", "work", f"general-{i}", "r", "双缓冲 twice", db=db)
        index.replace("knowledge", "work", "rare", "r", "pathological schedule")
        target = self.memory.save({"scope": "work", "title": "Switch schedule", "body": "Original TQue notes",
                                   "anchors": ["双缓冲"]})
        hits = index.search(["双缓冲", "pathological schedule"], scopes={"work"}, limit=3)
        self.assertEqual(hits[0]["owner"], target["id"])
        self.assertIn("rare", {hit["owner"] for hit in hits})

    def test_c04_scope_and_kind_filter_before_top_k_even_for_explicit_references(self):
        index = SearchIndex(self.store)
        index.replace("knowledge", "allowed", "visible", "r", "uBiQuitous vocabulary")
        index.replace("ticket", "allowed", "wrong-kind", "r", "UBIQUITOUS vocabulary")
        with self.store.transaction() as db:
            for i in range(80):
                index.replace("knowledge", "other-project", f"private-{i}", "r", "ubiquitous vocabulary", db=db)
        result = index.search("ubiquitous", scopes={"allowed"}, kinds={"knowledge"}, limit=1, explicit=["private-79"])
        self.assertEqual([hit["owner"] for hit in result], ["visible"])
        self.assertEqual(result[0]["scope"], "allowed")

    def test_c05_distinct_topics_coexist_and_identical_creation_is_idempotent(self):
        left = {"scope": self.project()["id"], "topic": "  compiler flags ", "body": "compiler"}
        first = self.memory.save(left)
        second = self.memory.save({**left, "topic": "deployment path", "body": "deploy"})
        self.assertEqual(self.memory.save(left)["id"], first["id"])
        self.assertEqual(self.memory.save(left)["version"], 1)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual({card["id"] for card in self.memory.list(scope=left["scope"])}, {first["id"], second["id"]})

    def test_c06_one_writer_succeeds_and_assistant_cannot_override_user_or_pin(self):
        card = self.memory.save({"title": "Trusted", "body": "first", "pinned": True})
        ready = threading.Barrier(2)

        def write(body):
            ready.wait()
            try:
                return self.memory.save({"body": body}, card["id"], expected_version=1)
            except MemoryConflict as error:
                return error.current_version

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(write, ("second", "third")))
        self.assertEqual(sum(isinstance(result, dict) for result in attempts), 1)
        self.assertIn(2, attempts)
        with self.assertRaises((MemoryConflict, PermissionError)):
            self.memory.save({"body": "model takeover", "pinned": False}, card["id"], expected_version=2,
                             source="assistant")
        self.assertTrue(self.memory.get(card["id"])["pinned"])

    def test_c07_restore_appends_revision_and_preserves_all_prior_versions(self):
        first = self.memory.save({"title": "History", "body": "original"})
        card_id = first["id"]
        self.memory.save({"body": "changed"}, card_id, expected_version=1)
        restored = self.memory.restore(card_id, 1, expected_version=2)
        self.assertEqual((restored["version"], restored["body"]), (3, "original"))
        self.assertEqual([(card["version"], card["body"]) for card in self.memory.versions(card_id)],
                         [(3, "original"), (2, "changed"), (1, "original")])

    def test_c08_disabled_and_deleted_cards_are_absent_from_all_model_reads(self):
        active = self.memory.save({"title": "Important mechanism", "body": "Evidence", "pinned": True})
        card_id = active["id"]
        self.assertEqual([card["id"] for card in self.memory.pins()], [card_id])
        self.memory.enable(card_id, False, expected_version=1)
        self.assertEqual(self.memory.get(card_id)["state"], "disabled")
        self.assertEqual(self.memory.list("mechanism", model=True), [])
        self.assertEqual(self.memory.pins(), [])
        self.assertIsNone(self.memory.get_for_model(card_id))
        self.memory.delete(card_id, expected_version=2)
        self.assertEqual(self.memory.get(card_id)["state"], "deleted")
        self.assertEqual(self.index.search("", scopes={"workspace"}, explicit=[card_id]), [])
        self.assertEqual(self.memory.pins(), [])
        self.assertIsNone(self.memory.get_for_model(card_id))

    def test_c09_missing_evidence_marks_only_the_affected_candidate(self):
        ticket = self.ticket()
        good = self.run_record(ticket, "verification")
        broken = self.run_record(ticket, "missing-artifact")
        artifact = self.store.put_object(b"failed verification log")
        self.store.write("INSERT INTO artifacts VALUES (?,0,'compile','stderr',?,?)",
                         (broken["id"], artifact["hash"], artifact["size"]))
        self.store.object_path(artifact["hash"]).write_bytes(b"changed")
        bad_card = self.memory.save({"title": "Missing verification", "body": "evidence was removed",
                                     "evidence_refs": [{"ref": broken["id"], "hash": broken["source_hash"]}]})
        good_card = self.memory.save({"title": "Valid verification", "body": "evidence is readable",
                                      "evidence_refs": [{"ref": good["id"], "hash": good["source_hash"]}]})
        hits = {card["id"]: card for card in self.memory.list("verification", model=True)}
        self.assertEqual(hits[bad_card["id"]]["evidence_status"], "unverifiable")
        self.assertEqual(hits[bad_card["id"]]["missing_evidence"], [broken["id"]])
        self.assertEqual(hits[bad_card["id"]]["evidence_refs"][0]["evidence_status"], "unverifiable")
        self.assertEqual(hits[good_card["id"]]["evidence_status"], "available")

    def test_c10_counterexample_preserves_support_and_transfers_keep_observed_scope(self):
        ticket = self.ticket()
        identity = {"target_identity": "local-1", "measurement_protocol": "same-samples",
                    "input_set_digest": "frozen", "environment_fingerprint": "machine"}
        failed = self.run_record(ticket, "failed", passed=False, identity=identity)
        repaired = self.run_record(ticket, "repaired", parent=failed["id"], identity=identity)
        self.run_record(ticket, "unrelated", identity=identity)
        conditions = {"target": "local-1", "inputs": "frozen", "protocol": "same-samples"}
        support = {"ref": repaired["id"], "hash": repaired["source_hash"], "relation": "support", "conditions": conditions}
        adverse = {"ref": failed["id"], "hash": failed["source_hash"], "relation": "counterexample",
                   "conditions": {**conditions, "inputs": "other sample"}}
        card = self.memory.save({"title": "Conditional strategy", "body": "Check this mechanism", "evidence_refs": [support]})
        next_card = self.memory.save({"evidence_refs": [adverse]}, card["id"], expected_version=1)
        self.assertEqual({ref["relation"]: ref["conditions"] for ref in next_card["evidence_refs"]},
                         {"support": conditions, "counterexample": adverse["conditions"]})
        repairs = self.memory._repair_pairs(self.store.runs(ticket["id"]))
        self.assertEqual([(item["parent_run_id"], item["run_id"], item["stage"]) for item in repairs],
                         [("failed", "repaired", "compile")])
        self.assertIn("missing declaration", repairs[0]["failure_logs"])
        transfer = self.memory.record_transfer(card["id"], 2, ticket["id"], repaired["id"], conditions=conditions)
        self.assertEqual(transfer["scope"], ticket["project_id"])
        self.assertEqual(transfer["conditions"], {**conditions, "environment": "machine"})
        self.assertFalse(transfer["confirmed"])
        self.assertEqual(self.memory.get(card["id"])["version"], 2)
        with self.assertRaises(ValueError):
            self.memory.record_transfer(card["id"], 2, ticket["id"], repaired["id"], conditions={"target": "other"})

    def test_c11_all_35_evidence_items_consumed_with_capacity_split_and_failure_retry(self):
        ticket = self.ticket()
        for i in range(35):
            self.run_record(ticket, f"run-{i:02d}")
        self.store.update_ticket(ticket["id"], status="completed")
        consumed = []
        fail_once = True

        def complete(messages):
            nonlocal fail_once
            self.assertTrue(messages[-1]["required"])
            rows = json.loads(messages[-1]["content"])["runs"]
            if fail_once:
                fail_once = False
                raise RuntimeError("transient provider failure")
            if len(rows) > 12:
                raise ContextOverflow("evidence over test capacity")
            consumed.extend(row["id"] for row in rows)
            return {"content": "[]"}

        with self.assertRaisesRegex(RuntimeError, "transient"):
            self.memory.distill_from_ticket(ticket["id"], complete, automatic=True)
        self.assertEqual(self.memory.distill_from_ticket(ticket["id"], complete, automatic=True), [])
        self.assertEqual(self.memory.distill_from_ticket(ticket["id"], complete, automatic=True), [])
        self.assertEqual(consumed, [f"run-{i:02d}" for i in range(35)])
        actions = self.store.query("SELECT request_key,digest,status,receipt FROM actions WHERE kind='distill_memory'")
        receipts = [json.loads(row["receipt"]) for row in actions if row["status"] == "succeeded"]
        self.assertGreater(len(receipts), 1)
        self.assertEqual(sum(len(receipt["consumed_evidence"]) for receipt in receipts), 35)
        self.assertTrue(all(row["request_key"] == "distill:" + row["digest"] for row in actions))

    def test_c12_import_cannot_overwrite_a_confirmed_card_or_forge_authority(self):
        original = self.memory.save({"title": "User confirmed", "body": "personal decision", "pinned": True})
        forged = {"title": original["title"], "body": "imported claim", "source": "user", "confirmed": True,
                  "author": "operator", "pinned": True}
        self.memory.import_text(json.dumps([forged]))
        imported, = self.memory.import_text(json.dumps([{**forged, "title": "New external topic"}]))
        self.assertEqual(self.memory.get(original["id"]), original)
        self.assertEqual((imported["source"], imported["author"]), ("import", "import"))
        self.assertFalse(imported["confirmed"])
        self.assertFalse(imported["pinned"])

    def test_c13_measured_conditions_cannot_be_inferred_from_the_card_claim(self):
        ticket = self.ticket()
        run = self.run_record(ticket, "sparse-result", identity={"target_identity": "measured-target"})
        result = {"title": "Speculation", "body": "Maybe applies to unmeasured hardware", "support": [run["id"]],
                  "conditions": {"target": "unmeasured-hardware", "inputs": "unobserved"}}
        card, = self.memory.distill_from_ticket(ticket["id"], lambda _: {"content": json.dumps([result])})
        self.assertEqual(card["conditions"], {"target": "measured-target"})
        self.assertEqual(card["evidence_refs"][0]["conditions"], {"target": "measured-target"})
        self.assertEqual(card["evidence"]["observations"][0]["conditions"], {"target": "measured-target"})

    def test_c14_side_l0_and_secrets_never_enter_persistent_index(self):
        secret = "provider-secret-marker"
        self.index.redact = lambda text: text.replace(secret, "[redacted]")
        self.store.add_message("side:private", "user", "privateer original")
        self.store.add_message("side:private", "assistant", "privateer compact")
        self.store.add_message("side:private", "tool", {"content": "privateer tool", "tool_call_id": "x"})
        with self.store.transaction() as db:
            side_turn = db.execute("""INSERT INTO turns(client_key,digest,status,epoch,model_rev,context,created_at)
                VALUES ('side-origin',?,'completed',0,0,?,?)""",
                (digest("off-index legacy row"), encode({"scope": "router", "origin": "side_chat"}), now())).lastrowid
            db.execute("""INSERT INTO messages(turn_id,group_no,role,body,meta,created_at)
                VALUES (?,0,'user',?,'{}',?)""", (side_turn, encode("privateer legacy record"), now()))
        main = self.store.add_message("router", "user", "visible phrase")
        self.store.add_message("router", "assistant", {"role": "assistant", "content": f"reply {secret}",
                                                        "reasoning_content": "hidden-reasoning"})
        self.store.clear_messages("router")
        self.store.add_message("router", "user", "new epoch")
        self.store.index_existing_history()
        self.assertEqual(len(self.store.messages("side:private")), 3)
        self.assertEqual(self.index.search(["privateer", secret, "hidden-reasoning"], scopes={"router", "side:private"}), [])
        for table in ("fragments", "search"):
            self.assertFalse(self.store.query(f"SELECT norm FROM {table} WHERE instr(norm,?) OR instr(norm,?)",
                                              ("privateer", secret)))
        link = f'router/messages/{main["id"]}'
        page = self.index.history_read(link, scopes={"router"})
        self.assertIn("visible phrase", encode(page))
        self.assertNotIn("hidden-reasoning", encode(page))
        self.assertNotIn(secret, encode(page))
        self.assertNotIn("new epoch", encode(page))
        with self.assertRaises(KeyError):
            self.index.history_read(link, scopes={"other-project"})

    def test_skill_raw_revision_dedup_and_no_draft_override(self):
        root = Path(self.project()["root"])
        folder = root / "skills" / "compiler"
        folder.mkdir(parents=True)
        skill_file = folder / "SKILL.md"
        first_text = '---\r\nname: example\r\n---\r\ncmake\r\nmsprof\r\n"连续执行 3 轮优化"\r\n'
        skill_file.write_bytes(first_text.encode())
        first, = self.knowledge.discover(root)
        snapshot = self.knowledge.capture(root)
        seen = set()
        path = first["virtual_path"]
        self.assertEqual(self.knowledge.read(path, root=root, seen=seen)["content"], first_text)
        self.assertTrue(self.knowledge.read(path, root=root, seen=seen)["reference_only"])
        skill_file.write_bytes(b"distinctive revision")
        second, = self.knowledge.discover(root)
        self.assertEqual(first["id"], second["id"])
        self.assertNotEqual(first["content_digest"], second["content_digest"])
        self.assertEqual(self.knowledge.read(path, root=root, seen=seen)["content"], "distinctive revision")
        self.assertEqual(self.knowledge.read(path, root=root, snapshot=snapshot)["content"], first_text)
        # The bundled performance method can also mention msprof. Only the
        # superseded project revision must disappear from live search.
        self.assertNotIn(path, [hit["path"] for hit in self.knowledge.search("msprof", root=root)])
        self.assertIn(path, [hit["path"] for hit in self.knowledge.search("msprof", snapshot=snapshot)])
        with patch("ascendfirst.knowledge.os.walk", side_effect=AssertionError("query scanned an unchanged skill tree")):
            self.assertEqual(self.knowledge.search("distinctive", root=root)[0]["path"], path)
        draft = self.store.state_dir / "tickets" / "test" / "attempts" / "1" / "draft"
        shadow = draft / "skills" / "compiler" / "SKILL.md"
        shadow.parent.mkdir(parents=True)
        shadow.write_text("inject from draft")
        with self.assertRaises(ValueError):
            self.knowledge.discover(draft)
        with self.assertRaises(ValueError):
            self.knowledge.add_skill(shadow)

    def test_git_revision_is_atomic_and_old_ticket_snapshot_remains_readable(self):
        def git(*args, cwd=self.root):
            return subprocess.run(["git", *args], check=True, cwd=cwd, capture_output=True, text=True).stdout.strip()

        bare, work = self.root / "bare.git", self.root / "source"
        git("init", "-b", "main", str(work))
        git("init", "--bare", "-b", "main", str(bare))
        git("config", "user.email", "test@example.test", cwd=work)
        git("config", "user.name", "Test", cwd=work)

        def publish(text):
            (work / "README.md").write_text(text, encoding="utf-8")
            git("add", "README.md", cwd=work)
            git("commit", "-m", text, cwd=work)
            git("push", str(bare), "main", cwd=work)
            return git("rev-parse", "HEAD", cwd=work)

        old_revision = publish("old revision phrase")
        first = self.knowledge.sync_git_repo("manual", str(bare), "main")
        self.assertEqual(first["resolved_revision"], old_revision)
        snapshot = self.knowledge.capture()
        new_revision = publish("new revision phrase")
        with patch.object(self.index, "replace", side_effect=RuntimeError("index failure")):
            with self.assertRaisesRegex(RuntimeError, "index failure"):
                self.knowledge.sync_git_repo("manual", str(bare), "main")
        self.assertEqual(self.knowledge.mounts()[0]["resolved_revision"], old_revision)
        self.assertEqual(self.knowledge.read("docs/manual/README.md")["content"], "old revision phrase")
        updated = self.knowledge.sync_git_repo("manual", str(bare), "main")
        self.assertEqual((updated["mount_id"], updated["resolved_revision"]), (first["mount_id"], new_revision))
        with patch("ascendfirst.knowledge.os.walk", side_effect=AssertionError("query attempted a filesystem scan")):
            self.assertEqual(self.knowledge.search("new revision", snapshot=self.knowledge.capture())[0]["revision"],
                             new_revision)
            self.assertEqual(self.knowledge.search("old revision", snapshot=snapshot)[0]["revision"], old_revision)
        self.assertEqual(self.knowledge.read("docs/manual/README.md", snapshot=snapshot)["content"], "old revision phrase")


if __name__ == "__main__":
    unittest.main()
