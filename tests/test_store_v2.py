"""Database-boundary and content-addressing checks for Stage 1."""

import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ascendfirst.store import APPLICATION_ID, SCHEMA_VERSION, Store, StoreError, encode, now
from ascendfirst.workboard import work_status


TABLES = {
    "chat_file_edits": "action_id turn_id base_id original summary",
    "settings": "key version value",
    "projects": "id name root version archived",
    "turns": "id client_key digest status epoch model_rev context created_at",
    "messages": "seq turn_id group_no role body wire meta created_at",
    "actions": "id request_key digest origin kind subject params bindings policy_rev status receipt created_at updated_at",
    "tickets": "id project_id grant_id goal spec version status attempt_no baseline_run_id champion_run_id summary queued_at",
    "inputs": "seq ticket_id action_id kind body",
    "cycles": "ticket_id attempt_no cut base_run_id plan progress status",
    "work_items": ("id ticket_id parent_id role read_only status input_cut attempt_no generation session_id "
                   "brief context result created_at updated_at"),
    "work_events": "id ticket_id source_id recipient_id operation_key kind payload created_at claimed_at",
    "source_versions": "id ticket_id work_id input_cut parent_id merge_parent_id source_hash kind files metadata created_at",
    "runs": "id ticket_id attempt_no parent_run_id ref_run_id source_hash eval_key status units manifest result created_at",
    "artifacts": "run_id sample stage name hash size",
    "deliveries": "id ticket_id attempt_no run_id digest manifest created_at",
    "memory": "id scope topic version",
    "revisions": "id version source author body anchors conditions state pinned digest updated_at",
    "citations": "id version ref hash relation conditions",
    "fragments": "fid kind scope owner rev offset norm",
    "search": "norm",
}
INDEXES = {
    "chat_file_turn": ("turn_id",),
    "msg_group": ("turn_id", "group_no", "seq"), "inbox": ("status", "created_at", "id"),
    "queue": ("status", "queued_at", "id"), "project_tickets": ("project_id", "status", "id"),
    "steer": ("ticket_id", "seq"), "reuse": ("ticket_id", "eval_key", "status"),
    "lineage": ("ticket_id", "parent_run_id"), "attempts": ("ticket_id", "attempt_no", "created_at"),
    "work_queue": ("ticket_id", "input_cut", "status", "created_at"),
    "work_session": ("session_id",),
    "work_inbox": ("ticket_id", "recipient_id", "claimed_at"),
    "source_history": ("ticket_id", "created_at", "id"),
    "run_history": ("ticket_id", "created_at", "id", "units"),
    "run_open": ("ticket_id",), "run_closed": ("ticket_id",),
    "run_source": ("ticket_id", "source_hash", "created_at", "id", "ref_run_id", "status"),
    "run_values": ("ticket_id", "source_hash", None),
    "version_runs": ("ticket_id", None),  # Expression columns have no name in PRAGMA index_info.
    "refs": ("ref", "id", "version"),
}
A_HASH = "a" * 64
B_HASH = "b" * 64
V1_DELIVERIES = """CREATE TABLE deliveries (
    id TEXT PRIMARY KEY NOT NULL,
    ticket_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL CHECK(typeof(attempt_no)='integer' AND attempt_no>=1),
    run_id TEXT NOT NULL,
    digest TEXT NOT NULL CHECK(length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'),
    manifest TEXT NOT NULL CHECK(json_valid(manifest)),
    created_at TEXT NOT NULL,
    UNIQUE (ticket_id, attempt_no),
    FOREIGN KEY (ticket_id, attempt_no) REFERENCES cycles(ticket_id, attempt_no),
    FOREIGN KEY (ticket_id, run_id) REFERENCES runs(ticket_id, id)
);"""
ADD_DELIVERY = "INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)"


class StoreV2Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.store = Store(self.root)
        self.addCleanup(self.store.close)

    def ticket(self, goal="Improve", **kwargs):
        project = self.store.save_project({"root": str(self.root)})
        return self.store.create_ticket(project["id"], goal, **kwargs)

    def run_fact(self, run_id, ticket, *, store=None, **overrides):
        fields = {"id": run_id, "ticket_id": ticket["id"], "attempt_no": ticket["attempt_no"],
                  "parent_run_id": None, "ref_run_id": None, "source_hash": A_HASH, "eval_key": B_HASH,
                  "status": "stages_passed", "units": 1, "manifest": "{}", "result": "{}", "created_at": now()}
        fields.update(overrides)
        (store or self.store).write("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", tuple(fields.values()))

    def test_ticket_briefs_count_work_without_exposing_assignment_data(self):
        active, past, empty = (self.ticket(goal, options={"work_protocol": 2})
                               for goal in ("Active work", "Past work", "Without work"))
        assignments = [
            (active, "planner", "running"), (active, "coder", "running"), (active, "coder", "running"),
            (active, "planner", "queued"), (active, "coder", "waiting"),
            (active, "planner", "suspended"), (active, "coder", "finished"),
            (past, "coder", "cancelled"), (past, "planner", "failed"), (past, "planner", "blocked"),
        ]
        stamp = now()
        with self.store.transaction() as db:
            db.executemany("""INSERT INTO work_items(id,ticket_id,role,status,input_cut,attempt_no,session_id,
                          brief,context,result,created_at,updated_at) VALUES (?,?,?,?,0,1,?,?,?,?,?,?)""",
                           [(f"work-{index}", ticket["id"], role, status, f"session-{index}", "Private brief",
                             '{"text":"Private context"}', '{"summary":"Private result"}', stamp, stamp)
                            for index, (ticket, role, status) in enumerate(assignments)])
        briefs = {ticket["id"]: ticket for ticket in self.store.ticket_briefs()}
        for ticket, counts in [(active, {"planning": 1, "implementing": 2}),
                               (past, {"planning": 0, "implementing": 0})]:
            detailed = work_status(self.store, ticket["id"], lambda text: text)["work_counts"]
            self.assertEqual(briefs[ticket["id"]]["ticket_briefing"]["work_counts"], {**detailed, **counts})
        self.assertNotIn("work_counts", briefs[empty["id"]]["ticket_briefing"])
        self.assertNotIn("Private", encode(briefs))

    def make_v1_workspace(self):
        root = self.root / "old-workspace"
        # The parent tables are shared by V1 and V2. Freeze the old delivery DDL
        # independently so this fixture cannot inherit the new uniqueness rule.
        with closing(Store(root)) as seeded:
            project = seeded.save_project({"root": str(root), "name": "Earlier project"})
            ticket = seeded.create_ticket(project["id"], "Retain the verified source", ticket_id="original",
                                          status="delivered")
            other = seeded.create_ticket(project["id"], "Another ticket", ticket_id="other")
            self.run_fact("previous-run", ticket, store=seeded)
            self.run_fact("next-run", ticket, store=seeded, parent_run_id="previous-run")
            self.run_fact("other-run", other, store=seeded)
            seeded.write("UPDATE tickets SET baseline_run_id='previous-run', champion_run_id='previous-run' WHERE id='original'")
            seeded.write("UPDATE cycles SET base_run_id='previous-run' WHERE ticket_id='original'")
            archive = seeded.put_object(b"existing immutable delivery")
            path = seeded.path
        old = ("old-delivery", "original", 1, "previous-run", archive["hash"], encode({"summary": "旧交付"}), now())
        new = ("new-delivery", "original", 1, "next-run", archive["hash"], encode({"summary": "A later run"}), now())
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("DROP TABLE source_versions")
            db.execute("DROP INDEX version_runs")
            db.execute("DROP TABLE work_events")
            db.execute("DROP TABLE work_items")
            db.execute("DROP TABLE deliveries")
            db.execute(V1_DELIVERIES)
            db.execute("PRAGMA user_version=1")
            db.execute(ADD_DELIVERY, old)
            with self.assertRaisesRegex(sqlite3.IntegrityError, r"UNIQUE constraint failed: deliveries\.ticket_id"):
                db.execute(ADD_DELIVERY, new)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        return root, path, old, new

    def test_v2_migration_preserves_ticket_identity_and_rolls_back_partial_upgrade(self):
        path = self.root / "old"
        with closing(Store(path)) as old:
            project = old.save_project({"root": str(path)})
            ticket = old.create_ticket(project["id"], "preserve v2 ticket")
            db_path = old.path
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DROP TABLE source_versions")
            db.execute("DROP INDEX version_runs")
            db.execute("DROP TABLE work_items")
            db.execute("PRAGMA user_version=2")
        with self.assertRaises(sqlite3.DatabaseError):
            Store(path)
        with closing(sqlite3.connect(db_path)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='work_items'").fetchone())
            db.execute("DROP TABLE work_events")
        with closing(Store(path)) as updated:
            self.assertEqual(updated.ticket(ticket["id"]), ticket)
            self.assertEqual(updated.query("SELECT * FROM work_items"), [])
            self.assertEqual(updated.query("PRAGMA foreign_key_check"), [])

    def test_v3_upgrade_keeps_existing_tickets_and_starts_with_empty_version_index(self):
        path = self.root / "prior"
        with closing(Store(path)) as old:
            project = old.save_project({"root": str(path)})
            ticket = old.create_ticket(project["id"], "keep legacy ticket")
            db_path = old.path
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DROP TABLE source_versions")
            db.execute("DROP INDEX version_runs")
            db.execute("PRAGMA user_version=3")
        with closing(Store(path)) as upgraded:
            self.assertEqual(upgraded.ticket(ticket["id"]), ticket)
            self.assertEqual(upgraded.query("SELECT * FROM source_versions"), [])
            self.assertEqual(upgraded.query("PRAGMA foreign_key_check"), [])

    def test_reopening_a_current_database_adds_the_run_history_index_once(self):
        path = self.root / "before-run-history"
        with closing(Store(path)) as old:
            project = old.save_project({"root": str(path)})
            ticket = old.create_ticket(project["id"], "Keep existing runs")
            self.run_fact("legacy-run", ticket, store=old, units=4)
            before = old.run("legacy-run")
            old.write("DROP INDEX run_history")
        for _ in range(2):
            with closing(Store(path)) as reopened:
                self.assertEqual(reopened.one("PRAGMA user_version"), {"user_version": SCHEMA_VERSION})
                self.assertEqual(reopened.run("legacy-run"), before)
                self.assertEqual([column["name"] for column in reopened.query("PRAGMA index_info(run_history)")],
                                 ["ticket_id", "created_at", "id", "units"])
                self.assertEqual(reopened.query("PRAGMA foreign_key_check"), [])

    def test_exact_schema_and_durability(self):
        self.assertEqual(self.store.path.name, "workspace-v2.sqlite3")
        for pragma, value in (("application_id", APPLICATION_ID), ("user_version", SCHEMA_VERSION),
                              ("foreign_keys", 1), ("synchronous", 2), ("busy_timeout", 5000),
                              ("journal_mode", "wal"), ("integrity_check", "ok")):
            self.assertEqual(next(iter(self.store.one(f"PRAGMA {pragma}").values())), value)
        self.assertEqual(self.store.query("PRAGMA foreign_key_check"), [])
        tables = self.store.query("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'search_%'")
        self.assertEqual({row["name"] for row in tables}, set(TABLES))
        for name, columns in TABLES.items():
            self.assertEqual([row["name"] for row in self.store.query(f"PRAGMA table_info({name})")], columns.split())
        indexes = self.store.query("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")
        self.assertEqual({row["name"] for row in indexes}, set(INDEXES))
        for name, columns in INDEXES.items():
            self.assertEqual(tuple(row["name"] for row in self.store.query(f"PRAGMA index_info({name})")), columns)
        self.assertIn("tokenize='trigram'", self.store.one("SELECT sql FROM sqlite_master WHERE name='search'")["sql"])

    def test_upgrade_refuses_wrong_database_and_unknown_version(self):
        legacy_path = self.root / "workspace.sqlite3"
        with sqlite3.connect(legacy_path) as legacy:
            legacy.execute("CREATE TABLE original (value TEXT)")
            legacy.execute("INSERT INTO original VALUES ('keep')")
        legacy.close()
        original = legacy_path.read_bytes()
        self.assertEqual(self.store.projects(), [])
        self.assertEqual(legacy_path.read_bytes(), original)
        for app_id, version in ((APPLICATION_ID, SCHEMA_VERSION + 1), (20, SCHEMA_VERSION), (0, 0)):
            path = self.root / f"{app_id}-{version}"
            path.mkdir()
            database = path / "workspace-v2.sqlite3"
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE untouched (id INTEGER)")
                db.execute(f"PRAGMA application_id={app_id}")
                db.execute(f"PRAGMA user_version={version}")
            db.close()
            before = database.read_bytes()
            with self.assertRaises(StoreError):
                Store(path)
            self.assertEqual(database.read_bytes(), before)

    def test_v1_upgrade_preserves_old_delivery_and_allows_another_run_in_the_same_attempt(self):
        root, _, old, new = self.make_v1_workspace()
        with closing(Store(root)) as upgraded:
            self.assertEqual(upgraded.one("PRAGMA user_version"), {"user_version": SCHEMA_VERSION})
            self.assertEqual(upgraded.one("PRAGMA application_id"), {"application_id": APPLICATION_ID})
            existing = upgraded.one("SELECT * FROM deliveries WHERE id=?", (old[0],))
            self.assertEqual(tuple(existing.values()), old)
            self.assertEqual(upgraded.read_object(existing["digest"]), b"existing immutable delivery")
            self.assertEqual(upgraded.project(upgraded.ticket("original")["project_id"])["name"], "Earlier project")
            self.assertEqual(upgraded.ticket("original")["champion_run_id"], "previous-run")
            self.assertEqual(upgraded.one("SELECT base_run_id FROM cycles WHERE ticket_id='original' AND attempt_no=1"),
                             {"base_run_id": "previous-run"})
            self.assertEqual(upgraded.run("next-run")["parent_run_id"], "previous-run")
            upgraded.write(ADD_DELIVERY, new)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE constraint failed"):
                upgraded.write(ADD_DELIVERY, ("duplicate", *new[1:]))
            for attempt, run_id in ((1, "other-run"), (2, "next-run")):
                with self.subTest(attempt=attempt, run_id=run_id), self.assertRaisesRegex(
                        sqlite3.IntegrityError, "FOREIGN KEY constraint failed"):
                    upgraded.write(ADD_DELIVERY, ("wrong-binding", "original", attempt, run_id, *new[4:]))
            self.assertEqual(upgraded.query("PRAGMA foreign_key_check"), [])
        with closing(Store(root)) as reopened:
            self.assertEqual(reopened.one("PRAGMA user_version"), {"user_version": SCHEMA_VERSION})
            records = reopened.query("SELECT * FROM deliveries ORDER BY rowid")
            self.assertEqual([tuple(row.values()) for row in records], [old, new])
            self.assertIsNone(reopened.one("SELECT name FROM sqlite_master WHERE name='deliveries_v1'"))
            self.assertEqual(reopened.query("PRAGMA foreign_key_check"), [])

    def test_v1_migration_rolls_back_when_an_existing_delivery_has_a_broken_parent(self):
        root, path, old, _ = self.make_v1_workspace()
        broken = ("broken-delivery", "other", 1, "previous-run", *old[4:])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute(ADD_DELIVERY, broken)
            old_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='deliveries'").fetchone()[0]
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY constraint failed"):
            Store(root)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='deliveries'").fetchone()[0], old_sql)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='deliveries_v1'").fetchone())
            self.assertEqual(db.execute("SELECT * FROM deliveries ORDER BY rowid").fetchall(), [old, broken])

    def test_cross_ticket_and_attempt_bindings_are_rejected(self):
        a, b = self.ticket("a"), self.ticket("b")
        self.run_fact("a1", a)
        self.run_fact("b1", b)
        for column in ("champion_run_id", "baseline_run_id"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.write(f"UPDATE tickets SET {column}='b1' WHERE id=?", (a["id"],))
        for column in ("parent_run_id", "ref_run_id"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.run_fact("bad", a, **{column: "b1"})
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_fact("bad", a, attempt_no=200)
        for attempt, run_id in ((2, "a1"), (1, "b1")):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.write("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)",
                                 ("bad", a["id"], attempt, run_id, A_HASH, "{}", now()))
        self.store.write("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)",
                         ("delivery", a["id"], 1, "a1", A_HASH, "{}", now()))
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.write("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)",
                             ("duplicate", a["id"], 1, "a1", A_HASH, "{}", now()))
        self.assertEqual(self.store.query("SELECT id FROM deliveries"), [{"id": "delivery"}])
        self.assertEqual(self.store.query("PRAGMA foreign_key_check"), [])

    def test_strict_versioning_and_paused_attempt(self):
        self.assertEqual(self.store.set_setting("prefs", {"theme": "night"}, expected_version=0), 1)
        self.assertEqual(self.store.set_setting("prefs", {"theme": "day"}, expected_version=1), 2)
        self.assertIsNone(self.store.set_setting("prefs", None, expected_version=1))
        self.assertEqual(self.store.get_setting_record("prefs"),
                         {"key": "prefs", "version": 2, "value": {"theme": "day"}})
        for invalid in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.store.set_setting("bad", [invalid])
        ticket = self.ticket(status="running")
        self.run_fact("candidate", ticket)
        paused = self.store.update_ticket(ticket["id"], status="paused", expected_version=1)
        sql = """UPDATE tickets SET champion_run_id='candidate',version=version+1
                 WHERE id=? AND status='running' AND attempt_no=? AND version=? AND champion_run_id IS ?"""
        args = (ticket["id"], ticket["attempt_no"], ticket["version"], ticket["champion_run_id"])
        self.assertEqual(self.store.write(sql, args), 0)
        resumed = self.store.advance_attempt(ticket["id"], status="running", expected_version=paused["version"])
        self.assertEqual(resumed["attempt_no"], 2)
        self.assertEqual(self.store.write(sql, args), 0)
        self.assertIsNone(self.store.ticket(ticket["id"])["champion_run_id"])
        for invalid in ({"units": -1}, {"units": 1.5}, {"source_hash": "bad"}, {"status": "invented"},
                        {"result": '{"tokens":NaN}'}):
            with self.assertRaises(sqlite3.IntegrityError):
                self.run_fact("invalid", resumed, **invalid)

    def test_fact_constraints_archive_and_history(self):
        ticket = self.ticket()
        with self.assertRaises(ValueError):
            self.store.update_ticket(ticket["id"], spec={})
        self.assertTrue(self.store.archive_project(ticket["project_id"]))
        self.assertEqual(self.store.projects(), [])
        self.assertTrue(self.store.project(ticket["project_id"])["archived"])
        self.assertEqual(self.store.ticket(ticket["id"])["goal"], "Improve")
        with self.assertRaises(ValueError):
            self.store.create_ticket(ticket["project_id"], "Incorrectly use archived project")
        parent = self.store.add_message("router", "user", "Begin")
        self.store.add_message("router", "assistant", {"role": "assistant", "content": "Reply"})
        self.assertEqual([row["role"] for row in self.store.messages("router")], ["user", "assistant"])
        self.store.clear_messages("router")
        self.assertEqual(self.store.messages("router"), [])
        self.assertEqual(self.store.one("SELECT count(*) AS count FROM messages")["count"], 2)
        child = self.store.add_message("router", "user", "Resume")
        self.assertEqual([row["id"] for row in self.store.chat_page(after=parent["id"])["messages"]], [child["id"]])

    def test_fts_rollback_and_deferred_revision(self):
        with self.store.transaction() as db:
            db.execute("INSERT INTO memory VALUES ('card','workspace','topic',1)")
            db.execute("INSERT INTO revisions VALUES ('card',1,'user','user','raw','[]','{}','active',0,?,?)",
                       (A_HASH, now()))
            fid = db.execute("""INSERT INTO fragments(kind,scope,owner,rev,offset,norm)
                                VALUES ('memory','workspace','card',1,0,'matrix tiling')""").lastrowid
            db.execute("INSERT INTO search(rowid,norm) VALUES (?,'matrix tiling')", (fid,))
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as db:
                db.execute("INSERT INTO search(search,rowid,norm) VALUES ('delete',?,'matrix tiling')", (fid,))
                db.execute("DELETE FROM fragments WHERE fid=?", (fid,))
                raise RuntimeError("rollback both writes")
        self.assertEqual(self.store.query("SELECT rowid FROM search WHERE search MATCH ?", ("tiling",)),
                         [{"rowid": fid}])
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.write("UPDATE memory SET version=2 WHERE id='card'")
        self.assertEqual(self.store.query("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.store.one("PRAGMA integrity_check"), {"integrity_check": "ok"})

    def test_content_addressed_objects_and_orphans(self):
        data = b"immutable artifact\r\n"
        payload = self.root / "source.bin"
        payload.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(self.store.put_object(payload), {"hash": digest, "size": len(data)})
        self.assertEqual(self.store.put_object(data), {"hash": digest, "size": len(data)})
        self.assertEqual(self.store.read_object(digest), data)
        self.assertTrue(self.store.verify_object(digest, len(data)))
        self.assertEqual(self.store.orphan_objects(), [digest])
        ticket = self.ticket()
        self.run_fact("r1", ticket)
        self.store.write("INSERT INTO artifacts VALUES ('r1',0,'build','log',?,?)", (digest, len(data)))
        self.assertEqual(self.store.orphan_objects(), [])
        source = self.store.put_object(b"kernel source")
        archive = self.store.put_object(b"delivery archive")
        self.assertEqual(self.store.orphan_objects(), sorted([source["hash"], archive["hash"]]))
        self.store.write("UPDATE runs SET manifest=? WHERE id='r1'", (encode({"source": {"kernel": source}}),))
        self.store.write("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)",
                         ("d1", ticket["id"], 1, "r1", archive["hash"], "{}", now()))
        self.assertEqual(self.store.orphan_objects(), [])
        self.store.object_path(digest).write_bytes(b"corrupt")
        self.assertFalse(self.store.verify_object(digest))
        with self.assertRaises(StoreError):
            self.store.read_object(digest)
        with self.assertRaises(StoreError):
            self.store.put_object(data)
        with self.assertRaises(ValueError):
            self.store.object_path("../source.bin")
        self.assertEqual({path.name for path in self.store.objects_dir.iterdir()},
                         {digest, source["hash"], archive["hash"]})


if __name__ == "__main__":
    unittest.main()
