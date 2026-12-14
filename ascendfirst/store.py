"""Versioned workspace facts, short SQLite transactions, and immutable objects."""

import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from .history import handoff, source_kind


APPLICATION_ID = 0x41465632
SCHEMA_VERSION = 2
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_TICKET_STATES = "'queued','running','delivered','paused','blocked','completed','failed','stopped'"
_ACTION_STATES = "'pending','rejected','expired','running','succeeded','failed','unknown'"
_RUN_STATES = (
    "'running','independent_reference_verified','stages_passed','unverified','failed',"
    "'protected_changed','snapshot_changed','cancelled','timed_out','cleanup_unknown','stale','environment_unavailable'"
)
_FACT_TABLES = {
    "settings", "projects", "turns", "messages", "actions", "tickets", "inputs", "cycles",
    "runs", "artifacts", "deliveries", "memory", "revisions", "citations", "fragments", "search",
}


def _digest_constraint(column):
    return f"length({column})=64 AND {column} NOT GLOB '*[^0-9a-f]*'"


def _integer(column, minimum=0):
    return f"typeof({column})='integer' AND {column}>={minimum}"


_DELIVERIES = f"""CREATE TABLE deliveries (
    id TEXT PRIMARY KEY NOT NULL,
    ticket_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL CHECK({_integer('attempt_no', 1)}),
    run_id TEXT NOT NULL,
    digest TEXT NOT NULL CHECK({_digest_constraint('digest')}),
    manifest TEXT NOT NULL CHECK(json_valid(manifest)),
    created_at TEXT NOT NULL,
    UNIQUE (ticket_id, attempt_no, run_id, digest),
    FOREIGN KEY (ticket_id, attempt_no) REFERENCES cycles(ticket_id, attempt_no),
    FOREIGN KEY (ticket_id, run_id) REFERENCES runs(ticket_id, id)
);"""


SCHEMA = f"""
CREATE TABLE settings (
    key TEXT PRIMARY KEY NOT NULL,
    version INTEGER NOT NULL CHECK({_integer('version', 1)}),
    value TEXT NOT NULL CHECK(json_valid(value))
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    root TEXT NOT NULL UNIQUE,
    version INTEGER NOT NULL CHECK({_integer('version', 1)}),
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1))
);
CREATE TABLE turns (
    id INTEGER PRIMARY KEY,
    client_key TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL CHECK({_digest_constraint('digest')}),
    status TEXT NOT NULL CHECK(status IN ('pending','running','completed','failed','interrupted')),
    epoch INTEGER NOT NULL CHECK({_integer('epoch')}),
    model_rev INTEGER NOT NULL CHECK({_integer('model_rev')}),
    context TEXT NOT NULL CHECK(json_valid(context)),
    created_at TEXT NOT NULL
);
CREATE TABLE messages (
    seq INTEGER PRIMARY KEY,
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    group_no INTEGER NOT NULL CHECK({_integer('group_no')}),
    role TEXT NOT NULL CHECK(role IN ('system','developer','user','assistant','tool')),
    body TEXT NOT NULL CHECK(json_valid(body)),
    wire TEXT CHECK(wire IS NULL OR json_valid(wire)),
    meta TEXT NOT NULL CHECK(json_valid(meta)),
    created_at TEXT NOT NULL
);
CREATE TABLE actions (
    id TEXT PRIMARY KEY NOT NULL,
    request_key TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL CHECK({_digest_constraint('digest')}),
    origin TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    params TEXT NOT NULL CHECK(json_valid(params)),
    bindings TEXT NOT NULL CHECK(json_valid(bindings)),
    policy_rev INTEGER NOT NULL CHECK({_integer('policy_rev')}),
    status TEXT NOT NULL CHECK(status IN ({_ACTION_STATES})),
    receipt TEXT CHECK(receipt IS NULL OR json_valid(receipt)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE tickets (
    id TEXT PRIMARY KEY NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id),
    grant_id TEXT REFERENCES actions(id),
    goal TEXT NOT NULL,
    spec TEXT NOT NULL CHECK(json_valid(spec)),
    version INTEGER NOT NULL CHECK({_integer('version', 1)}),
    status TEXT NOT NULL CHECK(status IN ({_TICKET_STATES})),
    attempt_no INTEGER NOT NULL CHECK({_integer('attempt_no', 1)}),
    baseline_run_id TEXT,
    champion_run_id TEXT,
    summary TEXT NOT NULL DEFAULT '',
    queued_at TEXT NOT NULL,
    FOREIGN KEY (id, baseline_run_id) REFERENCES runs(ticket_id, id),
    FOREIGN KEY (id, champion_run_id) REFERENCES runs(ticket_id, id)
);
CREATE TABLE inputs (
    seq INTEGER PRIMARY KEY,
    ticket_id TEXT NOT NULL REFERENCES tickets(id),
    action_id TEXT NOT NULL UNIQUE REFERENCES actions(id),
    kind TEXT NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body))
);
CREATE TABLE cycles (
    ticket_id TEXT NOT NULL REFERENCES tickets(id),
    attempt_no INTEGER NOT NULL CHECK({_integer('attempt_no', 1)}),
    cut INTEGER NOT NULL CHECK({_integer('cut')}),
    base_run_id TEXT,
    plan TEXT NOT NULL CHECK(json_valid(plan)),
    progress TEXT NOT NULL CHECK(json_valid(progress)),
    status TEXT NOT NULL CHECK(status IN ({_TICKET_STATES})),
    PRIMARY KEY (ticket_id, attempt_no),
    FOREIGN KEY (ticket_id, base_run_id) REFERENCES runs(ticket_id, id)
);
CREATE TABLE runs (
    id TEXT PRIMARY KEY NOT NULL,
    ticket_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL CHECK({_integer('attempt_no', 1)}),
    parent_run_id TEXT,
    ref_run_id TEXT,
    source_hash TEXT NOT NULL CHECK({_digest_constraint('source_hash')}),
    eval_key TEXT NOT NULL CHECK({_digest_constraint('eval_key')}),
    status TEXT NOT NULL CHECK(status IN ({_RUN_STATES})),
    units INTEGER NOT NULL CHECK({_integer('units')}),
    manifest TEXT NOT NULL CHECK(json_valid(manifest)),
    result TEXT NOT NULL CHECK(json_valid(result)),
    created_at TEXT NOT NULL,
    UNIQUE (ticket_id, id),
    FOREIGN KEY (ticket_id, attempt_no) REFERENCES cycles(ticket_id, attempt_no),
    FOREIGN KEY (ticket_id, parent_run_id) REFERENCES runs(ticket_id, id),
    FOREIGN KEY (ticket_id, ref_run_id) REFERENCES runs(ticket_id, id)
);
CREATE TABLE artifacts (
    run_id TEXT NOT NULL REFERENCES runs(id),
    sample INTEGER NOT NULL CHECK({_integer('sample')}),
    stage TEXT NOT NULL,
    name TEXT NOT NULL,
    hash TEXT NOT NULL CHECK({_digest_constraint('hash')}),
    size INTEGER NOT NULL CHECK({_integer('size')}),
    PRIMARY KEY (run_id, sample, stage, name)
);
{_DELIVERIES}
CREATE TABLE memory (
    id TEXT PRIMARY KEY NOT NULL,
    scope TEXT NOT NULL CHECK(length(trim(scope))>0),
    topic TEXT NOT NULL CHECK(length(trim(topic))>0),
    version INTEGER NOT NULL CHECK({_integer('version', 1)}),
    UNIQUE (scope, topic),
    FOREIGN KEY (id, version) REFERENCES revisions(id, version) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE revisions (
    id TEXT NOT NULL REFERENCES memory(id),
    version INTEGER NOT NULL CHECK({_integer('version', 1)}),
    source TEXT NOT NULL CHECK(source IN ('user','assistant','ticket','import')),
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    anchors TEXT NOT NULL CHECK(json_valid(anchors)),
    conditions TEXT NOT NULL CHECK(json_valid(conditions)),
    state TEXT NOT NULL CHECK(state IN ('active','disabled','deleted')),
    pinned INTEGER NOT NULL CHECK(pinned IN (0,1)),
    digest TEXT NOT NULL CHECK({_digest_constraint('digest')}),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (id, version)
);
CREATE TABLE citations (
    id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK({_integer('version', 1)}),
    ref TEXT NOT NULL,
    hash TEXT NOT NULL CHECK({_digest_constraint('hash')}),
    relation TEXT NOT NULL,
    conditions TEXT NOT NULL CHECK(json_valid(conditions)),
    PRIMARY KEY (id, version, ref, relation),
    FOREIGN KEY (id, version) REFERENCES revisions(id, version)
);
CREATE TABLE fragments (
    fid INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    rev INTEGER NOT NULL CHECK({_integer('rev')}),
    offset INTEGER NOT NULL CHECK({_integer('offset')}),
    norm TEXT NOT NULL,
    UNIQUE (kind, scope, owner, rev, offset)
);
CREATE VIRTUAL TABLE search USING fts5(norm, content='fragments', content_rowid='fid', tokenize='trigram');
CREATE INDEX msg_group ON messages(turn_id, group_no, seq);
CREATE INDEX inbox ON actions(status, created_at, id);
CREATE INDEX queue ON tickets(status, queued_at, id);
CREATE INDEX project_tickets ON tickets(project_id, status, id);
CREATE INDEX steer ON inputs(ticket_id, seq);
CREATE INDEX reuse ON runs(ticket_id, eval_key, status);
CREATE INDEX lineage ON runs(ticket_id, parent_run_id);
CREATE INDEX attempts ON runs(ticket_id, attempt_no, created_at);
CREATE INDEX refs ON citations(ref, id, version);
"""


class StoreError(ValueError):
    pass


def new_id():
    return uuid.uuid4().hex


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def decode(row, fields):
    if row is not None:
        for field in fields:
            row[field] = json.loads(row[field])
    return row


def public_chat_row(row):
    meta = row["meta"]
    if meta.get("intake") is None:
        return row
    if isinstance(receipt := meta.get("handoff"), dict):
        # Only the receipt crosses contexts. Its tool call belongs to the project Coder.
        return {**row, "role": "assistant", "content": encode(receipt), "meta": {"handoff": receipt}}
    return None


def _row(cursor):
    row = cursor.fetchone()
    return dict(row) if row is not None else None


def _ticket(row):
    if row is None:
        return None
    decode(row, ("spec",))
    return {**row, "options": row["spec"].get("options", row["spec"]),
            "created_at": row["spec"].get("approved_at", row["queued_at"]), "updated_at": row["queued_at"]}


def _run(row):
    if row is None:
        return None
    decode(row, ("manifest", "result"))
    manifest, result = row["manifest"], row["result"]
    return {**row, "evidence": result.get("evidence", result),
            "source_dir": manifest.get("source_dir", ""), "diff": manifest.get("diff", result.get("diff", ""))}


class TurnConflict(ValueError):
    pass


# An omitted selection follows this chat. A JSON null explicitly clears it.
INHERIT_PROJECT = object()


class Store:
    def __init__(self, state_dir):
        from .search import SearchIndex

        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.objects_dir = self.state_dir / "objects"
        self.path = self.state_dir / "workspace-v2.sqlite3"
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._initialize()
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self.search_index = SearchIndex(self, resolvers={"ticket": self._resolve_ticket_fragment})
        except BaseException:
            self._db.close()
            raise

    def _initialize(self):
        with self.transaction() as db:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            names = {row["name"] for row in db.execute("SELECT name FROM sqlite_master")}
            if app_id == APPLICATION_ID:
                if version not in (1, SCHEMA_VERSION):
                    raise StoreError(f"Unsupported workspace database version {version}")
                if not _FACT_TABLES <= names:
                    raise StoreError("Workspace database is missing required tables")
                if version == 1:
                    # Multiple immutable results can now be issued in one active conversation.
                    db.execute("ALTER TABLE deliveries RENAME TO deliveries_v1")
                    db.execute(_DELIVERIES)
                    db.execute("INSERT INTO deliveries SELECT * FROM deliveries_v1 ORDER BY rowid")
                    db.execute("DROP TABLE deliveries_v1")
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                return
            if app_id or version or names:
                raise StoreError("Database identity does not match an AscendFIRst workspace")
            statement = ""
            for line in SCHEMA.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            db.execute(f"PRAGMA application_id={APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def transaction(self):
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            yield self._db

    def query(self, sql, params=()):
        with self._lock:
            return [dict(row) for row in self._db.execute(sql, params)]

    def one(self, sql, params=()):
        with self._lock:
            return _row(self._db.execute(sql, params))

    def write(self, sql, params=()):
        with self.transaction() as db:
            return db.execute(sql, params).rowcount

    def get_setting_record(self, key, *, db=None):
        sql = "SELECT key,version,value FROM settings WHERE key=?"
        row = self.one(sql, (key,)) if db is None else _row(db.execute(sql, (key,)))
        return decode(row, ("value",))

    def get_setting(self, key, default=None, *, db=None):
        record = self.get_setting_record(key, db=db)
        return record["value"] if record is not None else default

    def set_setting(self, key, value, *, expected_version=None, db=None):
        encoded = encode(value)
        with self.transaction() if db is None else nullcontext(db) as conn:
            row = conn.execute("SELECT version FROM settings WHERE key=?", (key,)).fetchone()
            version = row["version"] if row else 0
            if expected_version is not None and expected_version != version:
                return None
            conn.execute("""INSERT INTO settings(key,version,value) VALUES (?,?,?)
                            ON CONFLICT(key) DO UPDATE SET version=excluded.version,value=excluded.value""",
                         (key, version + 1, encoded))
            return version + 1

    def projects(self):
        return self.query("SELECT * FROM projects WHERE archived=0 ORDER BY name,id")

    def project(self, project_id):
        return self.one("SELECT * FROM projects WHERE id=?", (project_id,))

    def save_project(self, data, project_id=None, *, db=None):
        root = Path(data["root"]).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Project directory does not exist: {root}")
        with self.transaction() if db is None else nullcontext(db) as conn:
            existing = conn.execute("SELECT id FROM projects WHERE root=?", (str(root),)).fetchone()
            project_id = project_id or (existing["id"] if existing else new_id())
            conn.execute("""INSERT INTO projects(id,name,root,version) VALUES (?,?,?,1)
                          ON CONFLICT(id) DO UPDATE SET name=excluded.name,root=excluded.root,
                              version=projects.version+1,archived=0
                          WHERE projects.name!=excluded.name OR projects.root!=excluded.root OR projects.archived""",
                       (project_id, data.get("name") or root.name, str(root)))
            return _row(conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)))

    def archive_project(self, project_id, *, db=None):
        sql = "UPDATE projects SET archived=1,version=version+1 WHERE id=? AND archived=0"
        return bool(self.write(sql, (project_id,)) if db is None else db.execute(sql, (project_id,)).rowcount)

    def create_ticket(self, project_id, goal, options=None, *, grant_id=None, status="queued", ticket_id=None, db=None):
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("A natural-language goal is required")
        spec = {} if options is None else options
        if not isinstance(spec, dict):
            raise ValueError("Ticket spec must be a JSON object")
        ticket_id = ticket_id or new_id()
        with self.transaction() if db is None else nullcontext(db) as conn:
            project = conn.execute("SELECT archived FROM projects WHERE id=?", (project_id,)).fetchone()
            if project is None or project["archived"]:
                raise ValueError("An active project is required")
            conn.execute("""INSERT INTO tickets(id,project_id,grant_id,goal,spec,version,status,attempt_no,queued_at)
                            VALUES (?,?,?,?,?,1,?,1,?)""", (ticket_id, project_id, grant_id, goal, encode(spec), status, now()))
            conn.execute("""INSERT INTO cycles(ticket_id,attempt_no,cut,plan,progress,status)
                            VALUES (?,1,0,'{}','{}',?)""", (ticket_id, status))
            ticket = self.ticket(ticket_id, db=conn)
            self._index_ticket(conn, ticket)
            return ticket

    def ticket(self, ticket_id, *, db=None):
        sql = "SELECT * FROM tickets WHERE id=?"
        return _ticket(self.one(sql, (ticket_id,)) if db is None else _row(db.execute(sql, (ticket_id,))))

    def ticket_start(self, ticket, *, db=None):
        if ticket["spec"].get("approved_at"):
            return ticket["spec"]["approved_at"]
        # Legacy tickets already charged from proposal time. Keep their original cutoff.
        sql, params = "SELECT created_at FROM actions WHERE id=?", (ticket["grant_id"],)
        grant = self.one(sql, params) if db is None else db.execute(sql, params).fetchone()
        return grant["created_at"] if grant else ticket["queued_at"]

    def ticket_deadline(self, ticket, *, db=None):
        """The first absolute or elapsed bound wins, including across restarts."""
        budget = ticket["spec"].get("execution_grant", {}).get("budget_grant", {})
        deadline = budget.get("deadline_at")
        if isinstance(deadline, str):
            deadline = datetime.fromisoformat(deadline).timestamp()
        duration = budget.get("max_seconds")
        if duration is None:
            return deadline
        start = self.ticket_start(ticket, db=db)
        end = datetime.fromisoformat(start).timestamp() + duration
        return min(deadline, end) if deadline is not None else end

    def tickets(self):
        return [_ticket(row) for row in self.query("SELECT * FROM tickets ORDER BY queued_at,id")]

    def ticket_briefs(self):
        """One consistent read for the live UI. Never pull sources or logs into chat."""
        rows = self.query("""
            WITH revisions AS (
                SELECT ticket_id,max(seq) AS revision FROM inputs
                WHERE kind='steer' AND json_type(body,'$.changes')='object'
                      AND json_extract(body,'$.changes')<>'{}' GROUP BY ticket_id
            ), usage AS (
                SELECT ticket_id,count(*) AS evals,sum(units) AS physical_runs FROM runs GROUP BY ticket_id
            )
            SELECT t.id,t.project_id,t.goal,t.status,t.summary,t.version,t.attempt_no,t.queued_at,t.champion_run_id,
                   coalesce(r.revision,0) AS revision,coalesce(u.evals,0) AS evals,coalesce(u.physical_runs,0) AS units,
                   json_extract(t.spec,'$.execution_grant.budget_grant') AS budget,
                   json_extract(c.progress,'$.phase') AS phase,json_extract(c.progress,'$.wait_reason') AS waiting,
                   json_extract(c.progress,'$.stop_reason') AS stopped,
                   d.id AS delivery,d.run_id,d.digest,json_extract(d.manifest,'$.assessment.status') AS verdict,
                   json_extract(d.manifest,'$.assessment.revision') AS assessed,
                   json_extract(d.manifest,'$.assessment.baseline_run_id')=t.baseline_run_id
                   AND json_extract(d.manifest,'$.assessment.evidence_run_id')=(
                       SELECT observation.id FROM runs observation
                       WHERE observation.ticket_id=t.id AND observation.source_hash=champion.source_hash
                             AND observation.status='independent_reference_verified'
                       ORDER BY observation.created_at DESC,observation.id DESC LIMIT 1
                   ) AS same_evidence,
                   m.id AS met,m.run_id AS met_run,m.digest AS met_digest
            FROM tickets t LEFT JOIN cycles c ON c.ticket_id=t.id AND c.attempt_no=t.attempt_no
                 LEFT JOIN usage u ON u.ticket_id=t.id LEFT JOIN revisions r ON r.ticket_id=t.id
                 LEFT JOIN runs champion ON champion.id=t.champion_run_id
                 LEFT JOIN deliveries d ON d.id=(SELECT id FROM deliveries WHERE ticket_id=t.id
                                                 ORDER BY attempt_no DESC, rowid DESC LIMIT 1)
                 LEFT JOIN deliveries m ON m.id=(SELECT id FROM deliveries WHERE ticket_id=t.id
                     AND json_extract(manifest,'$.assessment.status')='met'
                     AND json_extract(manifest,'$.assessment.revision')=coalesce(r.revision,0)
                     ORDER BY attempt_no DESC, rowid DESC LIMIT 1)
            ORDER BY t.queued_at,t.id""")
        result = []
        for row in rows:
            status = row["status"]
            last = ({"id": row["delivery"], "run_id": row["run_id"], "digest": row["digest"],
                     "status": row["verdict"]} if row["delivery"] else None)
            met = ({"id": row["met"], "run_id": row["met_run"], "digest": row["met_digest"],
                    "status": "met"} if row["met"] else None)
            brief = {"current_phase": row["phase"] if status == "running" else status,
                     "wait_reason": row["waiting"] if status == "queued" else None,
                     "stop_reason": row["stopped"] if status not in {"queued", "running"} else None,
                     "budget": json.loads(row["budget"] or "{}"),
                     "consumed": {"evals": row["evals"], "physical_runs": row["units"]},
                     "last_delivery": last, "last_met_delivery": met}
            # An archive is historical. If the proof may have changed, leave the live
            # verdict to assess() in the detail view instead of guessing from the ZIP.
            if (last and row["same_evidence"] and row["assessed"] == row["revision"]
                    and row["run_id"] == row["champion_run_id"]):
                brief["assessment_status"] = row["verdict"]
            public = {key: row[key] for key in ("id", "project_id", "goal", "status", "summary", "version",
                                               "attempt_no", "queued_at", "champion_run_id")}
            result.append({**public, "ticket_briefing": brief})
        return result

    def update_ticket(self, ticket_id, *, expected_version=None, db=None, **fields):
        if not fields or not fields.keys() <= {"status", "summary"}:
            raise ValueError("Only status and summary are mutable through update_ticket")
        assignments = ", ".join(f"{key}=?" for key in fields)
        sql = f"UPDATE tickets SET {assignments}, version=version+1 WHERE id=?"
        params = (*fields.values(), ticket_id)
        if expected_version is not None:
            sql += " AND version=?"
            params += (expected_version,)
        with self.transaction() if db is None else nullcontext(db) as conn:
            if not conn.execute(sql, params).rowcount:
                return None
            ticket = self.ticket(ticket_id, db=conn)
            self._index_ticket(conn, ticket)
            return ticket

    def advance_attempt(self, ticket_id, *, status="queued", expected_version=None, db=None):
        with self.transaction() if db is None else nullcontext(db) as conn:
            ticket = self.ticket(ticket_id, db=conn)
            if ticket is None or (expected_version is not None and expected_version != ticket["version"]):
                return None
            attempt_no = ticket["attempt_no"] + 1
            cut = conn.execute("SELECT coalesce(max(seq),0) FROM inputs WHERE ticket_id=?", (ticket_id,)).fetchone()[0]
            conn.execute("""INSERT INTO cycles(ticket_id,attempt_no,cut,base_run_id,plan,progress,status)
                            VALUES (?,?,?,?,'{}','{}',?)""",
                         (ticket_id, attempt_no, cut, ticket["champion_run_id"], status))
            conn.execute("""UPDATE tickets SET attempt_no=?, status=?, version=version+1, queued_at=?
                            WHERE id=?""", (attempt_no, status, now(), ticket_id))
            advanced = self.ticket(ticket_id, db=conn)
            self._index_ticket(conn, advanced)
            return advanced

    def add_input(self, ticket_id, action_id, kind, body, *, db=None):
        with self.transaction() if db is None else nullcontext(db) as conn:
            seq = conn.execute("INSERT INTO inputs(ticket_id,action_id,kind,body) VALUES (?,?,?,?)",
                               (ticket_id, action_id, kind, encode(body))).lastrowid
            return {"seq": seq, "ticket_id": ticket_id, "action_id": action_id, "kind": kind, "body": body}

    @staticmethod
    def _runs_select(ticket_id, limit):
        sql = "SELECT * FROM runs WHERE ticket_id=?"
        if limit is None:
            return sql, (ticket_id,)
        if type(limit) is not int or limit < 0:
            raise ValueError("Run limit must be a nonnegative integer")
        # Sort identifiers rather than putting large run records in the sort buffer.
        return """SELECT run.* FROM (
            SELECT id FROM runs WHERE ticket_id=? ORDER BY created_at DESC,id DESC LIMIT ?
        ) recent JOIN runs run USING (id)""", (ticket_id, limit)

    def runs(self, ticket_id, *, limit=None):
        sql, args = self._runs_select(ticket_id, limit)
        return [_run(row) for row in self.query(f"SELECT * FROM ({sql}) ORDER BY created_at,id", args)]

    def run_summaries(self, ticket_id, *, limit=None, include_comparisons=False, comparison_run_id=None):
        """Read list and assessment fields without loading logs or full source manifests."""
        sql, args = self._runs_select(ticket_id, limit)
        comparisons = "NULL"
        if include_comparisons:
            # Callers can bind the selection to a ticket header already read.
            comparisons = """CASE WHEN source_hash=(
                SELECT champion.source_hash FROM runs champion WHERE champion.ticket_id=selected.ticket_id AND
                champion.id=coalesce(?, (SELECT champion_run_id FROM tickets WHERE id=selected.ticket_id))
            ) AND json_type(result, evidence_path || '.paired.samples')='array' THEN (
                SELECT json_group_array(json_extract(sample.value,
                    '$.a.metrics', '$.a.comparison_context', '$.b.metrics', '$.b.comparison_context'))
                FROM json_each(result, evidence_path || '.paired.samples') sample
            ) END"""
            args = (*args, comparison_run_id)
        rows = self.query(f"""WITH selected AS (
            SELECT *, CASE WHEN json_type(result,'$.evidence')='object'
                           THEN '$.evidence' ELSE '$' END AS evidence_path FROM ({sql})
        )
        SELECT id,ticket_id,attempt_no,parent_run_id,ref_run_id,source_hash,eval_key,status,units,created_at,
               json_remove(manifest,'$.observation','$.source','$.source_dir','$.diff') AS manifest,
               EXISTS (SELECT 1 FROM json_each(manifest,'$.source')) AS has_source,
               CASE WHEN evidence_path='$' THEN json_remove(result,'$.stages','$.paired.samples','$.diff')
                    ELSE json_extract(json_remove(result,'$.evidence.stages','$.evidence.paired.samples'),
                                      '$.evidence') END AS evidence,
               json_type(result,evidence_path || '.stages') AS stage_type,
               (SELECT json_group_array(json_array(stage.key,json_remove(stage.value,'$.stdout','$.stderr')))
                FROM json_each(result,evidence_path || '.stages') stage WHERE stage.type='object') AS stages,
               {comparisons} AS samples
        FROM selected ORDER BY created_at,id""", args)
        for row in rows:
            decode(row, ("manifest", "evidence", "stages"))
            evidence = row["evidence"]
            stages, stage_type = row.pop("stages"), row.pop("stage_type")
            if stage_type == "object":
                evidence["stages"] = dict(stages)
            elif stage_type == "array":
                evidence["stages"] = [stage for _, stage in stages]
            if (samples := row.pop("samples")) is not None:
                evidence["paired"]["samples"] = [
                    {"a": {"metrics": a, "comparison_context": a_context},
                     "b": {"metrics": b, "comparison_context": b_context}}
                    for a, a_context, b, b_context in json.loads(samples)
                ]
            row["source_available"] = bool(row.pop("has_source") and row["units"]
                                           and row["status"] != "running" and not evidence.get("probe"))
        return rows

    def run(self, run_id):
        return _run(self.one("SELECT * FROM runs WHERE id=?", (run_id,)))

    @staticmethod
    def _ticket_text(ticket):
        return "\n".join((ticket["goal"], ticket["summary"], ticket["status"]))

    @staticmethod
    def _run_text(run):
        evidence = run["evidence"]
        return encode({key: evidence[key] for key in ("status", "metrics", "verified", "error", "probe") if key in evidence})

    def _index_ticket(self, db, ticket):
        self.search_index.replace("ticket", ticket["project_id"], ticket["id"], ticket["version"],
                                  self._ticket_text(ticket), title=ticket["goal"],
                                  locator={"ticket_id": ticket["id"]}, updated_at=ticket.get("updated_at"), db=db)

    def index_run(self, run):
        with self.transaction() as db:
            ticket = self.ticket(run["ticket_id"], db=db)
            self._index_ticket(db, ticket)
            self.search_index.replace("ticket", ticket["project_id"], run["id"], run["attempt_no"], self._run_text(run),
                                      locator={"ticket_id": ticket["id"], "run_id": run["id"],
                                               "source_hash": run["source_hash"], "eval_key": run["eval_key"]},
                                      updated_at=run["created_at"], db=db)

    def _resolve_ticket_fragment(self, ref):
        locator = ref["locator"]
        if "run_id" in locator:
            run = self.run(locator["run_id"])
            ticket = self.ticket(locator["ticket_id"])
            if run and ticket and run["ticket_id"] == ticket["id"] and ticket["project_id"] == ref["scope"]:
                return {"text": self._run_text(run), "revision": run["attempt_no"]}
        else:
            ticket = self.ticket(locator["ticket_id"])
            if ticket and ticket["project_id"] == ref["scope"]:
                return {"text": self._ticket_text(ticket), "revision": ticket["version"]}
        raise KeyError(ref["owner"])

    def _index_message(self, db, scope, epoch, seq, role, content, stamp, meta, origin=None):
        if scope != "router" and not (role == "tool" and scope.startswith("ticket:") and
                                      self.ticket(scope.removeprefix("ticket:"), db=db)):
            return
        kind = None if scope == "router" and meta.get("intake") is not None else source_kind(role, meta)
        if kind is None:
            if role in {"tool", "assistant"}:
                self.search_index.remove("tool" if role == "tool" else "history", scope, str(seq), db=db)
            return
        text = content.get("content", "") if isinstance(content, dict) else content
        if isinstance(text, str) and text.strip():
            self.search_index.replace(kind, scope, str(seq), epoch, text,
                                      locator=f"{scope}/messages/{seq}", updated_at=stamp, origin=origin, db=db)

    def index_existing_history(self):
        """Rebuild source-only postings in restartable batches, including pre-policy workspaces."""
        key = "search.source_history_v2_through"
        while True:
            with self.transaction() as db:
                after = self.get_setting(key, 0, db=db)
                rows = db.execute("""SELECT m.seq,m.role,m.body,m.meta,m.turn_id,m.group_no,m.created_at,t.epoch,
                                            json_extract(t.context,'$.scope') AS scope,
                                            json_extract(t.context,'$.origin') AS origin
                                     FROM messages m JOIN turns t ON t.id=m.turn_id
                                     WHERE m.seq>? ORDER BY m.seq LIMIT 64""", (after,)).fetchall()
                if not rows:
                    break
                for row in rows:
                    if not isinstance(row["scope"], str) or row["role"] not in {"user", "assistant", "tool"}:
                        continue
                    try:
                        content = json.loads(row["body"])
                        meta = json.loads(row["meta"])
                    except ValueError:
                        continue
                    if row["role"] == "tool" and not (meta.get("tool_name") or meta.get("legacy_role")):
                        # A group can straddle two backfill batches. Look up its actual call, never
                        # classify arbitrary result text as a memory or a business observation.
                        head = db.execute("""SELECT body FROM messages WHERE turn_id=? AND group_no=?
                                             AND role='assistant' AND seq<? ORDER BY seq DESC LIMIT 1""",
                                          (row["turn_id"], row["group_no"], row["seq"])).fetchone()
                        body = json.loads(head["body"]) if head else None
                        calls = body.get("tool_calls") if isinstance(body, dict) else None
                        if isinstance(calls, list) and isinstance(content, dict):
                            names = [c.get("name") for c in calls if isinstance(c, dict) and c.get("id")
                                     and c["id"] == content.get("tool_call_id")]
                            if len(names) == 1 and isinstance(names[0], str):
                                meta.update(tool_name=names[0], legacy_tool=True)
                                db.execute("UPDATE messages SET meta=? WHERE seq=?", (encode(meta), row["seq"]))
                    self._index_message(db, row["scope"], row["epoch"], row["seq"], row["role"], content,
                                        row["created_at"], meta, row["origin"])
                self.set_setting(key, rows[-1]["seq"], db=db)
        rows = self.query("""SELECT id,project_id,goal,summary,status,version FROM tickets t WHERE NOT EXISTS
                            (SELECT 1 FROM fragments f WHERE f.kind='ticket' AND f.scope=t.project_id
                             AND f.owner=t.id AND f.rev=t.version)""")
        for ticket in rows:
            with self.transaction() as db:
                current = self.ticket(ticket["id"], db=db)
                if current and current["version"] == ticket["version"]:
                    self._index_ticket(db, current)
        rows = self.query("""SELECT r.* FROM runs r JOIN tickets t ON t.id=r.ticket_id WHERE NOT EXISTS
                            (SELECT 1 FROM fragments f WHERE f.kind='ticket' AND f.scope=t.project_id
                             AND f.owner=r.id AND f.rev=r.attempt_no)""")
        for row in rows:
            try:
                run = _run(row)
                self.index_run(run)
            except (KeyError, TypeError, ValueError):
                continue

    def add_message(self, scope, role, content, *, turn_id=None, group_no=0, meta=None, db=None):
        body, stamp = encode(content), now()
        with self.transaction() if db is None else nullcontext(db) as conn:
            epoch = self.get_setting(f"history.epoch:{scope}", 0, db=conn)
            turn = None
            if turn_id is not None:
                turn = conn.execute("""SELECT id,epoch,context FROM turns WHERE id=?
                                    AND json_extract(context,'$.scope')=?""", (turn_id, scope)).fetchone()
                if turn is None:
                    raise KeyError(turn_id)
                epoch = turn["epoch"]
            elif role != "user":
                turn = conn.execute("""SELECT id FROM turns WHERE json_extract(context,'$.scope')=? AND epoch=?
                                       AND status<>'pending'
                                       ORDER BY id DESC LIMIT 1""", (scope, epoch)).fetchone()
            if turn is None:
                turn_id = self._next_history_id(conn, "turns", "id")
                turn_id = conn.execute(
                    """INSERT INTO turns(id,client_key,digest,status,epoch,model_rev,context,created_at)
                       VALUES (?,?,?,'completed',?,0,?,?)""",
                    (turn_id, new_id(), hashlib.sha256(body.encode()).hexdigest(), epoch, encode({"scope": scope}), stamp)
                ).lastrowid
            else:
                turn_id = turn["id"]
            stored_role = "tool" if role == "approval" else role
            metadata = dict(meta or {})
            if role == "approval":
                metadata["legacy_role"] = role
            seq = self._next_history_id(conn, "messages", "seq")
            conn.execute("""INSERT INTO messages(seq,turn_id,group_no,role,body,wire,meta,created_at)
                                  VALUES (?,?,?,?,?,?,?,?)""",
                         (seq, turn_id, group_no, stored_role, body, body if isinstance(content, dict) else None,
                          encode(metadata), stamp))
            self._index_message(conn, scope, epoch, seq, role, content, stamp, metadata, metadata.get("origin"))
            return {"id": seq, "scope": scope, "role": role, "content": content, "created_at": stamp,
                    "turn_id": turn_id, "meta": metadata}

    def _next_history_id(self, db, table, column):
        maximum = db.execute(f"SELECT coalesce(max({column}),0) FROM {table}").fetchone()[0]
        return 1 + max(maximum, self.get_setting(f"history.floor:{table}", 0, db=db))

    def submit_turn(self, client_key, message, model_id, project_id, *, origin="user", model_revision=None,
                    continue_on_approval=False):
        with self.transaction() as db:
            old = decode(_row(db.execute("SELECT * FROM turns WHERE client_key=?", (client_key,))), ("context",))
            epoch = self.get_setting("history.epoch:router", 0, db=db)
            workspace = None
            if old and project_id is INHERIT_PROJECT:
                # Retry the original selection, even after a switch or disconnect.
                project_id = old["context"].get("project_id")
            elif not old and origin == "user":
                workspace = self._chat_selection(db, epoch, project_id)
                project_id = workspace.get("active_project_id")
            digest = hashlib.sha256(encode([message, model_id, project_id, origin]).encode()).hexdigest()
            if old:
                if old["digest"] != digest:
                    raise TurnConflict("Client turn ID already belongs to a different submission")
                return old, False
            context = {"scope": "router", "origin": origin, "message": message, "model_id": model_id,
                       "project_id": project_id, "model_revision": model_revision}
            if continue_on_approval:
                context["continue_on_approval"] = True
            if workspace:
                context["workspace"] = workspace
            revision = int(model_revision[:15], 16) if model_revision else 0
            turn_id = self._next_history_id(db, "turns", "id")
            db.execute("""INSERT INTO turns(id,client_key,digest,status,epoch,model_rev,context,created_at)
                       VALUES (?,?,?,'pending',?,?,?,?)""",
                       (turn_id, client_key, digest, epoch, revision, encode(context), now()))
            return decode(_row(db.execute("SELECT * FROM turns WHERE id=?", (turn_id,))), ("context",)), True

    def track_chat_approval(self, action_id, digest, resume):
        """Persist the delivery request before the side effect can settle."""
        with self.transaction() as db:
            action = db.execute("""SELECT origin,json_extract(bindings,'$._authority.role') AS role,
                                    json_extract(bindings,'$._authority.scope.turn_id') AS turn_id
                                    FROM actions WHERE id=? AND status='pending' AND (? IS NULL OR digest=?)""",
                                (action_id, digest, digest)).fetchone()
            if action is None:
                return
            intent = resume
            if action["turn_id"] is None:
                if (action["origin"], action["role"]) != ("main", "main_chat"):
                    return
                # Direct callers can approve without a chat turn. Keep their receipt in
                # the conversation open at decision time, without restarting that turn.
                epoch = self.get_setting("history.epoch:router", 0, db=db)
                turn = db.execute("""SELECT id FROM turns WHERE epoch=? AND status<>'pending'
                                    AND json_extract(context,'$.scope')='router' ORDER BY id DESC LIMIT 1""",
                                  (epoch,)).fetchone()
                intent = {"epoch": epoch, "turn_id": turn["id"] if turn else None}
            db.execute("INSERT OR IGNORE INTO settings(key,version,value) VALUES (?,1,?)",
                       (f"chat.approval:{action_id}", encode(intent)))

    def chat_approval_ids(self, turn_id=None):
        sql = """SELECT a.id FROM settings s JOIN actions a ON s.key='chat.approval:'||a.id
                 WHERE s.key LIKE 'chat.approval:%' AND a.status NOT IN ('pending','running')"""
        params = ()
        if turn_id is not None:
            sql += " AND coalesce(json_extract(a.bindings,'$._authority.scope.turn_id'),json_extract(s.value,'$.turn_id'))=?"
            params = (turn_id,)
        return [row["id"] for row in self.query(sql + " ORDER BY a.updated_at,a.rowid", params)]

    def record_approval(self, action, *, active_turn=None, allow_resume=True):
        """Project the settled action once, after the active tool group has closed."""
        action_id = action["id"]
        origin = action.get("bindings", {}).get("_authority", {}).get("scope", {}).get("turn_id")
        with self.transaction() as db:
            key = f"chat.approval:{action_id}"
            intent = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if intent is None or action["status"] in {"pending", "running"}:
                return None
            db.execute("DELETE FROM settings WHERE key=?", (key,))
            epoch = self.get_setting("history.epoch:router", 0, db=db)
            intent = json.loads(intent["value"])
            if isinstance(intent, dict):
                if intent["epoch"] != epoch:
                    return None
                origin = intent["turn_id"]
                if origin is None:
                    started = db.execute("""SELECT 1 FROM turns WHERE epoch=? AND status<>'pending'
                                            AND json_extract(context,'$.scope')='router' LIMIT 1""", (epoch,)).fetchone()
                    if started is None:
                        self.add_message("router", "approval", {"approval": action, "result": action["receipt"]}, db=db)
                    return None
                intent = False
            turn = db.execute("""SELECT status,json_extract(context,'$.effective_project_id') AS project_id
                              FROM turns WHERE id=? AND epoch=?
                              AND json_extract(context,'$.scope')='router'
                              AND json_extract(context,'$.user_stopped') IS NULL""", (origin, epoch)).fetchone()
            if turn is None:
                return None
            latest = db.execute("""SELECT id FROM turns WHERE epoch=? AND json_extract(context,'$.scope')='router'
                                ORDER BY id DESC LIMIT 1""", (epoch,)).fetchone()
            current = (origin == active_turn or active_turn is None and origin == latest["id"]) and turn["status"] in (
                "running", "completed", "pending")
            tool = db.execute(
                """SELECT json_extract(meta,'$.intake') AS intake, json_extract(meta,'$.deferred') AS deferred
                   FROM messages WHERE turn_id=? AND role='tool' AND json_extract(meta,'$.pending_action')=?
                   ORDER BY seq DESC LIMIT 1""", (origin, action_id)).fetchone()
            resume = (allow_resume and current and tool is not None and intent
                      and action["status"] in {"succeeded", "failed", "rejected"})
            params = action.get("params", {})
            if (action["status"] == "succeeded" and action["kind"] == "workspace"
                    and params.get("operation") == "archive_project" and turn["project_id"] is not None
                    and params.get("params", {}).get("project_id") == turn["project_id"]):
                resume = False
            accepted = handoff(action)
            meta = {} if current else {"display_only": True}
            if accepted:
                meta["handoff"] = accepted
                if resume and active_turn == origin and turn["status"] == "running" and tool["intake"]:
                    meta["follow_chat"] = True
            elif resume:
                meta.update({"append_output": True} if tool["deferred"] else {"resolves_action": action_id})
            if tool and tool["intake"]:
                meta["intake"] = True
            resolved = {"approval": action, "result": action["receipt"]} if current else {
                "approval": {field: action[field] for field in ("id", "kind", "status", "digest")}}
            self.add_message("router", "approval", resolved, turn_id=origin, db=db, meta=meta)
            if resume and turn["status"] != "running":
                db.execute("UPDATE turns SET status='pending' WHERE id=?", (origin,))
                return origin

    def follow_chat_handoff(self, turn_id):
        with self.transaction() as db:
            follow = db.execute("""UPDATE messages SET meta=json_remove(meta,'$.follow_chat')
                                  WHERE turn_id=? AND json_extract(meta,'$.follow_chat')=1""", (turn_id,)).rowcount
            if not follow:
                return False
            return bool(db.execute("""UPDATE turns SET status='pending' WHERE id=? AND status='completed'
                                  AND json_extract(context,'$.user_stopped') IS NULL""", (turn_id,)).rowcount)

    @staticmethod
    def _chat_selection(db, epoch, requested):
        """Resolve selection at submission, including earlier queued messages."""
        project_id = requested
        if requested is None or requested is INHERIT_PROJECT:
            # Fetch the last selection first. Filtering out archived projects or
            # nulls before LIMIT could silently select an older project.
            row = db.execute("""SELECT coalesce(json_extract(context,'$.effective_project_id'),
                                               json_extract(context,'$.project_id')) FROM turns
                                WHERE epoch=? AND json_extract(context,'$.scope')='router'
                                AND json_extract(context,'$.origin')='user'
                                ORDER BY id DESC LIMIT 1""", (epoch,)).fetchone()
            if not row or not row[0]:
                return {}
            if requested is None:
                return {"active_project_id": None}
            project_id = row[0]
        project = db.execute("SELECT name FROM projects WHERE id=? AND archived=0", (project_id,)).fetchone()
        if project is None:
            if requested is INHERIT_PROJECT:
                return {"active_project_id": None}
            raise KeyError(project_id)
        selection = {"active_project_id": project_id}
        name = project[0]
        if (isinstance(name, str) and name.isprintable() and len(name) <= 96
                and "/" not in name and "\\" not in name):
            selection["active_project_name"] = name
        return selection

    def claim_turn(self):
        with self.transaction() as db:
            turn = decode(_row(db.execute("""SELECT * FROM turns WHERE status='pending'
                          AND json_extract(context,'$.scope')='router' ORDER BY id LIMIT 1""")), ("context",))
            if turn is None:
                return None
            context = turn["context"]
            if not db.execute("SELECT 1 FROM messages WHERE turn_id=? AND role='user'", (turn["id"],)).fetchone():
                meta = {"origin": context["origin"]}
                if context["origin"] == "user":
                    context["effective_project_id"] = context["project_id"]
                    if context["project_id"] is None:
                        meta["default_workspace"] = True
                    if "workspace" in context:
                        meta["workspace"] = context.pop("workspace")
                self.add_message("router", "user", context["message"], turn_id=turn["id"], db=db, meta=meta)
            db.execute("UPDATE turns SET status='running',context=? WHERE id=?", (encode(context), turn["id"]))
            return {**turn, "status": "running"}

    def intake_request(self, turn_id):
        row = self.one("""SELECT json_extract(meta,'$.intake_request') AS request FROM messages
                          WHERE turn_id=? AND json_type(meta,'$.intake_request')='object'
                          AND NOT EXISTS (SELECT 1 FROM messages done WHERE done.turn_id=messages.turn_id
                                          AND json_type(done.meta,'$.handoff')='object') LIMIT 1""", (turn_id,))
        return json.loads(row["request"]) if row else None

    def chat_context(self, turn_id, *, intake=False):
        if intake:
            return self._chat_rows("t.id=? AND json_extract(m.meta,'$.intake')=1", (turn_id,))
        rows = self._chat_rows("""t.epoch=(SELECT epoch FROM turns WHERE id=?) AND t.id<=?
                                AND t.status<>'pending' AND json_extract(m.meta,'$.display_only') IS NULL
                                AND (json_extract(m.meta,'$.intake') IS NULL
                               OR json_type(m.meta,'$.handoff')='object')""", (turn_id, turn_id))
        return [view for row in rows if (view := public_chat_row(row)) is not None]

    def handoff_messages(self, project_id, *, turn_id=None, ids=None, before=None, limit=None, db=None):
        with self._lock if db is None else nullcontext():
            epoch = self.get_setting("history.epoch:router", 0, db=db)
            sql = """SELECT m.seq AS id,m.turn_id,t.epoch,m.body AS content FROM messages m JOIN turns t ON t.id=m.turn_id
                     WHERE t.epoch=? AND t.status<>'pending' AND m.role='user'
                     AND json_extract(t.context,'$.scope')='router' AND json_extract(t.context,'$.origin')='user'
                     AND json_extract(m.meta,'$.origin')='user'
                     AND (json_type(t.context,'$.effective_project_id')='null'
                          OR coalesce(json_extract(t.context,'$.effective_project_id'),
                                      json_extract(t.context,'$.project_id'))=?)"""
            values = [epoch, project_id]
            if turn_id is not None:
                sql += " AND t.id<=?"
                values.append(turn_id)
            if ids is not None:
                sql += " AND m.seq IN (SELECT value FROM json_each(?))"
                values.append(encode(ids))
            if before is not None:
                sql += " AND m.seq<?"
                values.append(before)
            if limit is None:
                sql += " ORDER BY m.seq"
            else:
                sql += " ORDER BY m.seq DESC LIMIT ?"
                values.append(limit)
            records = self.query(sql, values) if db is None else db.execute(sql, values)
            return [decode(dict(row), ("content",)) for row in records]

    def _chat_rows(self, filters, params, order="ASC", limit=None):
        rows = self.query(f"""SELECT m.seq AS id,m.turn_id,m.group_no,m.body AS content,m.meta,m.created_at,
                                 coalesce(json_extract(m.meta,'$.legacy_role'),m.role) AS role
                              FROM messages m JOIN turns t ON t.id=m.turn_id
                              WHERE json_extract(t.context,'$.scope')='router' AND ({filters})
                              ORDER BY m.seq {order}"""+ (" LIMIT ?" if limit is not None else ""),
                          (*params, limit) if limit is not None else params)
        return [{**decode(row, ("content", "meta")), "scope": "router"} for row in rows]

    def chat_page(self, *, before=None, after=None, limit=50):
        with self._lock:
            epoch = self.get_setting("history.epoch:router", 0)
            filters, params = ["t.epoch=?", """(m.role<>'assistant' OR json_extract(m.meta,'$.intake') IS NULL)""",
                               """(m.role<>'tool' OR json_extract(m.meta,'$.legacy_role')='approval'
                                                OR json_type(m.meta,'$.handoff')='object')""",
                               """(m.role<>'assistant' OR CASE WHEN json_type(m.body)='object'
                                   THEN coalesce(json_extract(m.body,'$.content'),'')<>''
                                   ELSE json_extract(m.body,'$')<>'' END)"""], [epoch]
            if before is not None or after is not None:
                filters.append("m.seq<?" if before is not None else "m.seq>?")
                params.append(before if before is not None else after)
            rows = self._chat_rows(" AND ".join(filters), params, "ASC" if after is not None else "DESC", limit+1)
            page = rows[:limit] if after is not None else list(reversed(rows[:limit]))
            latest = self.one("""SELECT id,status,epoch,client_key,created_at FROM turns WHERE epoch=?
                              AND json_extract(context,'$.scope')='router' ORDER BY id DESC LIMIT 1""", (epoch,))
            return {"messages": page, "epoch": epoch, "has_more": len(rows) > limit, "turn": latest}

    def chat_activity(self, epoch, turn_ids, tool_names, *, after=None, through=None):
        """Project tool outcomes without adding internal rows to the visible message cursor."""
        with self._lock:
            ids = set(turn_ids)
            if after is not None:
                changed = self.query("""SELECT DISTINCT t.id FROM messages m JOIN turns t ON t.id=m.turn_id
                    WHERE m.seq>? AND (? IS NULL OR m.seq<=?) AND m.role='tool'
                      AND t.epoch=? AND json_extract(t.context,'$.scope')='router'
                      AND json_extract(m.meta,'$.tool_name') IN (SELECT value FROM json_each(?))""",
                    (after, through, through, epoch, encode(tool_names)))
                ids.update(row["id"] for row in changed)
            summaries = self.query("""WITH results AS (
                SELECT m.turn_id, json_extract(m.meta,'$.tool_name') AS name,
                       json_extract(m.body,'$.tool_status') AS status,
                       CASE WHEN json_valid(json_extract(m.body,'$.content'))
                            THEN json_extract(m.body,'$.content') END AS result
                FROM turns t JOIN messages m ON m.turn_id=t.id
                WHERE t.id IN (SELECT value FROM json_each(?)) AND t.epoch=?
                  AND json_extract(t.context,'$.scope')='router' AND m.role='tool'
                  AND EXISTS (SELECT 1 FROM messages u WHERE u.turn_id=t.id AND u.role='user')
                  AND json_extract(m.meta,'$.intake') IS NULL
                  AND json_extract(m.meta,'$.legacy_role') IS NULL
                  AND json_extract(m.meta,'$.handoff') IS NULL
                  AND json_extract(m.meta,'$.pending_action') IS NULL
                  AND json_extract(m.meta,'$.tool_name') IN (SELECT value FROM json_each(?))
            ), outcomes AS (
                SELECT turn_id, name, coalesce(json_extract(result,'$.approval.status'),status) AS status
                FROM results WHERE status IN ('succeeded','failed')
                  AND coalesce(json_extract(result,'$.code'),'') <> 'invalid_tool_call'
            )
            SELECT turn_id, name, sum(status='succeeded') AS succeeded, sum(status='failed') AS failed
            FROM outcomes WHERE status IN ('succeeded','failed') GROUP BY turn_id,name ORDER BY turn_id,name""",
                (encode(sorted(ids)), epoch, encode(tool_names))) if ids else []
            pending = self.query("""SELECT a.id, t.id AS turn_id FROM actions a JOIN turns t
                ON t.id=json_extract(a.bindings,'$._authority.scope.turn_id')
                WHERE a.status='pending' AND a.origin='main' AND t.epoch=?
                  AND json_extract(t.context,'$.scope')='router'
                  AND EXISTS (SELECT 1 FROM messages u WHERE u.turn_id=t.id AND u.role='user')
                  AND (json_extract(a.bindings,'$._authority.role')='main_chat'
                       OR (json_extract(a.bindings,'$._authority.role')='general_coder'
                           AND json_extract(a.bindings,'$._authority.caller_role')='main_chat'))
                ORDER BY t.id,a.id""", (epoch,))
        return summaries, pending

    def delete_chat_history(self):
        with self.transaction() as db:
            for table, column in (("messages", "seq"), ("turns", "id")):
                self.set_setting(f"history.floor:{table}", self._next_history_id(db, table, column) - 1, db=db)
            for row in db.execute("SELECT DISTINCT kind,owner FROM fragments WHERE scope='router'").fetchall():
                self.search_index.remove(row["kind"], "router", row["owner"], db=db)
            db.execute("""DELETE FROM messages WHERE turn_id IN
                        (SELECT id FROM turns WHERE json_extract(context,'$.scope')='router')""")
            db.execute("DELETE FROM turns WHERE json_extract(context,'$.scope')='router'")
            self.set_setting("search.l0_indexed_through", 0, db=db)
            epoch = self.get_setting("history.epoch:router", 0, db=db) + 1
            self.set_setting("history.epoch:router", epoch, db=db)
            return epoch

    def messages(self, scope):
        with self._lock:
            epoch = self.get_setting(f"history.epoch:{scope}", 0)
            rows = self.query("""SELECT m.seq AS id, coalesce(json_extract(m.meta,'$.legacy_role'),m.role) AS role,
                                        m.body AS content, m.meta, m.created_at
                                 FROM messages m JOIN turns t ON t.id=m.turn_id
                                 WHERE json_extract(t.context,'$.scope')=? AND t.epoch=? ORDER BY m.seq""", (scope, epoch))
            return [{**decode(row, ("content", "meta")), "scope": scope} for row in rows]

    def recent_dialogue(self, scope, *, replay_window=None, byte_limit=256 * 1024):
        """Resume the last model page. Only bound raw storage bytes on a cold start."""
        prefix = f"{scope}/messages/"

        def message_id(locator):
            if isinstance(locator, str) and locator.startswith(prefix) and locator[len(prefix):].isdecimal():
                return int(locator[len(prefix):])

        anchor, extra = replay_window or (None, ())
        start = message_id(anchor)
        earlier = [seq for locator in extra if (seq := message_id(locator)) is not None]
        rows = []
        with self._lock:
            epoch = self.get_setting(f"history.epoch:{scope}", 0)
            cursor = self._db.execute("""SELECT m.seq AS id,m.turn_id,m.group_no,m.role,m.body AS content,m.meta
                FROM turns t JOIN messages m ON m.turn_id=t.id
                WHERE json_extract(t.context,'$.scope')=? AND t.epoch=?
                  AND (m.seq>=? OR m.seq IN (SELECT value FROM json_each(?)))
                ORDER BY t.id DESC,m.seq DESC""", (scope, epoch, start or 0, encode(earlier)))
            for row in cursor:
                rows.append({**decode(dict(row), ("content", "meta")), "scope": scope})
                if start is None:
                    byte_limit -= len(row["content"].encode())
                    # Never slice through an assistant's group of tool results.
                    if byte_limit <= 0 and row["role"] != "tool":
                        break
            if rows and rows[-1]["role"] != "user":
                # A cold start can cut into a turn. Always retain its opening.
                opening = self._db.execute("""SELECT seq AS id,turn_id,group_no,role,body AS content,meta
                    FROM messages WHERE turn_id=? AND role='user' AND seq<? ORDER BY seq LIMIT 1""",
                    (rows[-1]["turn_id"], rows[-1]["id"])).fetchone()
                if opening is not None:
                    rows.append({**decode(dict(opening), ("content", "meta")), "scope": scope})
        return rows[::-1]

    def clear_messages(self, scope):
        with self.transaction() as db:
            key = f"history.epoch:{scope}"
            self.set_setting(key, self.get_setting(key, 0, db=db) + 1, db=db)

    def object_path(self, digest):
        if not isinstance(digest, str) or _HASH.fullmatch(digest) is None:
            raise ValueError("Object hash must be a lowercase SHA-256 digest")
        return self.objects_dir / digest

    @staticmethod
    def _hash_stream(source, destination=None):
        digest = hashlib.sha256()
        size = 0
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
            if destination is not None:
                destination.write(chunk)
        return digest.hexdigest(), size

    def put_object(self, data, *, expected_hash=None):
        if not isinstance(data, (bytes, Path)):
            raise TypeError("Object data must be bytes or a Path")
        if isinstance(data, bytes):
            digest = hashlib.sha256(data).hexdigest()
            if expected_hash is not None and digest != expected_hash:
                raise StoreError("Object source no longer matches its expected hash")
            expected_hash = digest

        def reuse(digest, size):
            if not self.verify_object(digest, size):
                raise StoreError("Stored object failed integrity verification")
            return {"hash": digest, "size": size}

        if expected_hash is not None:
            target = self.object_path(expected_hash)
            if target.exists() or target.is_symlink():
                # Confirm both sides. A frozen manifest is a lookup key, not a
                # substitute for checking the current source and existing object.
                if isinstance(data, bytes):
                    size = len(data)
                else:
                    with data.open("rb") as source:
                        digest, size = self._hash_stream(source)
                    if digest != expected_hash:
                        raise StoreError("Object source no longer matches its expected hash")
                return reuse(expected_hash, size)

        self.objects_dir.mkdir(parents=True, exist_ok=True)
        source = nullcontext() if isinstance(data, bytes) else data.open("rb")
        with source as stream, NamedTemporaryFile(dir=self.objects_dir, delete=False) as pending:
            temporary = Path(pending.name)
            try:
                if stream is None:
                    pending.write(data)
                    object_hash, size = expected_hash, len(data)
                else:
                    object_hash, size = self._hash_stream(stream, pending)
                if expected_hash is not None and object_hash != expected_hash:
                    raise StoreError("Object source no longer matches its expected hash")
                pending.flush()
                os.fsync(pending.fileno())
                pending.close()
                target = self.object_path(object_hash)
                if target.exists() or target.is_symlink():
                    return reuse(object_hash, size)
                try:
                    temporary.replace(target)
                except PermissionError:
                    if self.verify_object(object_hash, size):
                        return {"hash": object_hash, "size": size}
                    raise
                return {"hash": object_hash, "size": size}
            finally:
                pending.close()
                temporary.unlink(missing_ok=True)

    def read_object(self, digest):
        path = self.object_path(digest)
        if path.is_symlink():
            raise StoreError("Stored object is a symbolic link")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise StoreError("Stored object failed integrity verification")
        return data

    def verify_object(self, digest, size=None):
        path = self.object_path(digest)
        if not path.is_file() or path.is_symlink():
            return False
        try:
            with path.open("rb") as source:
                actual, length = self._hash_stream(source)
        except OSError:
            return False
        return (size is None or size == length) and actual == digest

    def orphan_objects(self):
        """List unpublished object names. Objects can be in flight during this snapshot."""
        if not self.objects_dir.is_dir():
            return []
        published = {row["hash"] for row in self.query("""
            SELECT hash FROM artifacts
            UNION SELECT digest FROM deliveries
            UNION SELECT json_extract(file.value,'$.hash') FROM runs, json_each(runs.manifest,'$.source') file
                WHERE file.type='object'
        """)}
        return sorted(path.name for path in self.objects_dir.iterdir()
                      if _HASH.fullmatch(path.name) and path.is_file() and path.name not in published)
