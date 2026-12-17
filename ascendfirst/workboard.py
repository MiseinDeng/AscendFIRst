"""Durable delegations. A scheduler slice can own many independent conversations."""

import json
import tempfile
import threading
import time
from hashlib import sha256
from pathlib import Path

from .actions import ExecutionGrant, _root_identity
from .budget import limit_reached
from .continuation import FairYield, WorkYield
from .eval import EvaluationBlocked, copy_snapshot, manifest, publish_snapshot, source_identity
from .feedback import ToolProblem, brief
from .source_versions import SourceHistory
from .store import decode, encode, new_id, now


def _digest(value):
    return sha256(encode(value).encode()).hexdigest()


def _work(row):
    return decode(dict(row), ("context", "result")) if row else None


def ready_model_retries(runtime, ticket, db):
    """A transient failure belongs to the affected assignment and model revision."""
    delayed = db.execute("""SELECT id,role,json_extract(result,'$.model_retry') AS retry FROM work_items
        WHERE ticket_id=? AND status='suspended' AND json_type(result,'$.model_retry')='object'""",
                         (ticket["id"],)).fetchall()
    profiles = {}
    ready = []
    stamp = time.time()
    for row in delayed:
        retry = json.loads(row["retry"])
        role = row["role"]
        if retry["at"] > stamp:
            if role not in profiles:
                selected = runtime.role_model(role, ticket["spec"])
                profiles[role] = runtime._model_revision(selected)
            if not profiles[role] or profiles[role] == retry["profile"]:
                continue
        ready.append(row["id"])
    return ready


def work_returned(status, result):
    """A returned assignment can hand off its files and findings, even without a run."""
    return status in {"finished", "blocked", "failed", "waiting"} and not result.get("pending")


def _returned_version(item):
    result = item["result"]
    if work_returned(item["status"], result) and result.get("source_hash") and not result.get("version_unavailable"):
        return item["context"].get("version_id")


def _handoff_receipt(work_id, event_id, status, context, *, reused):
    return {"work_id": work_id, "event_id": event_id, "status": status, "reused": reused,
            "origin_version_id": context.get("origin_version_id"),
            "accepted": True, "draft_hash": context["origin_hash"], "resumed": context.get("resume", False),
            "reply_to": context.get("reply_to") or "ticket"}


def instruction_cut(store, ticket_id, cut, *, db=None):
    """Return the last input that changed the instructions at this scheduler cut."""
    sql = """SELECT coalesce(max(seq),0) AS cut FROM inputs WHERE ticket_id=? AND seq<=?
             AND kind NOT IN ('pause_ticket','resume_ticket')"""
    args = (ticket_id, cut)
    return (store.one(sql, args) if db is None else db.execute(sql, args).fetchone())["cut"]


def dependencies(store, *, ticket_id=None, input_cut=None, dependency_id=None, db=None):
    """One current state per report, with an append-only decision and answer trail."""
    filters, params = [], []
    for field, value in (("ticket_id", ticket_id), ("id", dependency_id)):
        if value is not None:
            filters.append(f"report.{field}=?")
            params.append(value)
    if input_cut is not None:
        if ticket_id is None:
            filters.append("json_extract(report.payload,'$.input_cut')=?")
            params.append(input_cut)
        else:
            start = instruction_cut(store, ticket_id, input_cut, db=db)
            filters.append("json_extract(report.payload,'$.input_cut') BETWEEN ? AND ?")
            params.extend((start, input_cut))
    where = "".join(" AND " + clause for clause in filters)
    sql = f"""SELECT report.id,report.ticket_id,report.source_id,report.payload,
                     change.source_id AS decision_owner,change.payload AS decision,
                     change.recipient_id AS response_recipient
              FROM work_events report LEFT JOIN work_events change ON change.rowid=(
                  SELECT max(e.rowid) FROM work_events e WHERE e.ticket_id=report.ticket_id
                  AND e.kind IN ('dependency_decision','dependency_answer')
                  AND json_extract(e.payload,'$.dependency_id')=report.id)
              WHERE report.kind='dependency_report'{where} ORDER BY report.rowid"""
    rows = store.query(sql, params) if db is None else db.execute(sql, params)
    result = []
    for row in rows:
        report = json.loads(row["payload"])
        decision = json.loads(row["decision"]) if row["decision"] else {}
        result.append({**report, **decision, "id": row["id"], "ticket_id": row["ticket_id"],
                       "source_id": row["source_id"], "decision_owner": row["decision_owner"],
                       "response_recipient": row["response_recipient"],
                       "status": decision.get("status", "reported")})
    return result


def unassigned_answers(store, ticket_id, input_cut, *, db=None):
    sql = """SELECT json_extract(e.payload,'$.dependency_id') AS dependency_id FROM work_events e
             WHERE e.ticket_id=? AND e.kind='dependency_answer' AND e.recipient_id IS NULL
               AND json_extract(e.payload,'$.input_cut') BETWEEN ? AND ?
               AND NOT EXISTS(SELECT 1 FROM work_events f WHERE f.ticket_id=e.ticket_id AND
                 (f.operation_key='review-answer:' || json_extract(e.payload,'$.dependency_id') OR
                  (f.rowid>e.rowid AND f.kind='dependency_decision'
                   AND json_extract(f.payload,'$.dependency_id')=json_extract(e.payload,'$.dependency_id'))))
             ORDER BY e.rowid"""
    params = (ticket_id, instruction_cut(store, ticket_id, input_cut, db=db), input_cut)
    return store.query(sql, params) if db is None else list(db.execute(sql, params))


def _summary(row, redact):
    def clean(text, limit):
        return brief(text or "", redact=redact, limit=limit)
    return {**{key: row[key] for key in ("id", "role", "status", "created_at", "updated_at")},
            "kind": row["kind"], "version_id": row["version_id"],
            "read_only": bool(row["read_only"]), "brief": clean(row["brief"], 360),
            "summary": clean(row["summary"], 800)}


def work_status(store, ticket_id, redact, activities=None):
    """Ticket details contain short public descriptions, never raw agent messages or grant data."""
    rows = store.query("""SELECT status,count(*) AS n,sum(role='planner') AS planners,sum(role='coder') AS coders
                          FROM work_items WHERE ticket_id=? GROUP BY status""", (ticket_id,))
    counts = {r["status"]: r["n"] for r in rows}
    if not counts:
        return {}
    active = next((r for r in rows if r["status"] == "running"), {})
    items = store.query("""SELECT id,role,status,read_only,brief,created_at,updated_at,generation,
        json_extract(context,'$.kind') AS kind, json_extract(result,'$.summary') AS summary,
        json_extract(context,'$.version_id') AS version_id
        FROM work_items WHERE ticket_id=?
        ORDER BY status='running' DESC, updated_at DESC, rowid DESC LIMIT ?""",
                        (ticket_id, max(16, counts.get("running", 0))))
    summaries = [_summary(row, redact) for row in items]
    if activities:
        for row, summary in zip(items, summaries):
            if row["status"] == "running" and (live := activities.get(row["id"], row["generation"])):
                summary["activity"] = live
    return {"work_counts": {"running": counts.get("running", 0), "queued": counts.get("queued", 0),
                            "planning": active.get("planners", 0), "implementing": active.get("coders", 0),
                            "waiting": counts.get("waiting", 0) + counts.get("suspended", 0),
                            "total": sum(counts.values())},
            "work_items": summaries}


def command_offers(store, ticket_id, cut, offset=0, limit=-1):
    return store.query("""SELECT id,subject,status,origin,created_at FROM actions
        WHERE kind='run_command' AND status IN ('pending','running')
          AND json_extract(bindings,'$.work.ticket_id')=? AND json_extract(bindings,'$.work.input_cut')=?
        ORDER BY rowid DESC LIMIT ? OFFSET ?""", (ticket_id, cut, limit, offset))


def suspend(db, ticket_id, *, discard=False, settled_cut=None, preserve_waiting=False):
    if settled_cut is not None:
        # These delegations returned their findings and have no command work left.
        db.execute("""UPDATE work_items SET status='finished',updated_at=?
                      WHERE ticket_id=? AND input_cut=? AND status='waiting'
                        AND coalesce(json_array_length(result,'$.pending'),0)=0""",
                   (now(), ticket_id, settled_cut))
    status = "cancelled" if discard else "suspended"
    db.execute("""UPDATE work_items SET status=?,updated_at=? WHERE ticket_id=?
        AND status IN ('running','queued','suspended','waiting')
        AND (?=0 OR status<>'waiting' OR json_extract(result,'$.pending') IS NOT NULL)""",
        (status, now(), ticket_id, int(preserve_waiting)))


def authorized(runtime, ticket, db=None):
    """Check current read scope and directory identity without hashing the tree on every poll."""
    query = "SELECT root FROM projects WHERE id=? AND archived=0"
    args = (ticket["project_id"],)
    project = runtime.store.one(query, args) if db is None else db.execute(query, args).fetchone()
    if not project:
        return False
    try:
        spec = ticket["spec"]
        if spec.get("contract_source") == "inline":
            runtime._inline_root(project["root"], db=db, basis=spec.get("read_basis", "policy"))
        return _root_identity(project["root"]) == spec["execution_grant"]["project_root_identity"]
    except (KeyError, ValueError, OSError):
        return False


class WorkBoard:
    """Only the active input cut can dispatch, claim or acknowledge work."""

    def __init__(self, service, ticket, cut, cancel, draft):
        self.service, self.ticket = service, ticket
        self.runtime, self.store = service.runtime, service.store
        self.ticket_id, self.attempt_no = ticket["id"], ticket["attempt_no"]
        self.cut, self.cancel, self.draft = cut, cancel, draft
        self.directory = self.store.state_dir / "tickets" / self.ticket_id / "work"
        self.contract = self.runtime.evaluator.contract(self.ticket_id)
        self.grant = ExecutionGrant.from_dict(ticket["spec"]["execution_grant"])
        self.versions = SourceHistory(self)
        self.changed = threading.Event()
        self.yield_requested = threading.Event()
        self.evaluation = threading.Lock()
        self._rotation_lock = threading.Lock()
        self._rotating = None

    def notify(self):
        self.changed.set()
        self.runtime.events.emit("ticket.updated", self.store.ticket(self.ticket_id), self.ticket_id)

    def yield_after_group(self, actor):
        if (self.has_running_command(actor.work_id, attached_only=True)
                or self.runtime.work_execution.has_open_terminal(actor)):
            return
        if not self.has_running_command(attached_only=True):
            try:
                if self.yield_requested.is_set():
                    raise FairYield
                self.service.yield_if_ready()
            except FairYield:
                self.yield_requested.set()
                self.changed.set()
                raise
        if self.yield_requested.is_set():
            return
        with self._rotation_lock:
            if self._rotating is not None:
                return
            with self.store.transaction() as db:
                running = db.execute("""SELECT count(*) FROM work_items WHERE ticket_id=? AND input_cut=?
                    AND attempt_no=? AND status='running'""", (self.ticket_id, self.cut, self.attempt_no)).fetchone()[0]
                if running < self.runtime.work_concurrency:
                    return
                ticket, cycle = self.active(db, actor.item)
                can_rotate = self._claimable(db, ticket, cycle)
            if can_rotate:
                self._rotating = actor.work_id
                raise WorkYield

    def release_rotation(self, work_id):
        with self._rotation_lock:
            if self._rotating == work_id:
                self._rotating = None

    def authorized(self, db=None):
        return authorized(self.runtime, self.ticket, db)

    def active(self, db, owner=None):
        ticket, cycle = self.service._active(db, self.ticket_id, self.attempt_no, self.cut, self.cancel)
        if not self.authorized(db):
            raise EvaluationBlocked("Project access has changed. Check the current working directory and permission.")
        if owner and not db.execute("""SELECT 1 FROM work_items WHERE ticket_id=? AND id=? AND generation=?
                AND session_id=? AND status='running' AND attempt_no=? AND input_cut=?""",
                (self.ticket_id, owner["id"], owner["generation"], owner["session_id"],
                 self.attempt_no, self.cut)).fetchone():
            raise InterruptedError("This delegation has been superseded")
        return ticket, cycle

    def root(self, work_id):
        path = self.directory / work_id / "draft"
        if not path.is_dir() or path.resolve() != path:
            raise EvaluationBlocked("The private working copy is unavailable")
        return path

    def get(self, work_id, *, current=True):
        item = _work(self.store.one("SELECT * FROM work_items WHERE ticket_id=? AND id=?", (self.ticket_id, work_id)))
        if item is None or current and item["input_cut"] != self.cut:
            raise ToolProblem("work_unavailable", "No matching delegation in this scope.",
                              "Call read_work without a work_id to list this ticket's assignments.")
        return item

    def accepts_files(self, input_cut):
        """Live and frozen drafts follow the same input boundary, including the original cut 0."""
        if input_cut == self.cut:
            return True
        return input_cut < self.cut and not self.store.one("""SELECT 1 FROM inputs
            WHERE ticket_id=? AND seq>? AND seq<=?
            AND kind NOT IN ('replan','pause_ticket','resume_ticket','budget_extension') LIMIT 1""",
            (self.ticket_id, input_cut, self.cut))

    def previous_drafts(self):
        """A replan can use returned files, never an earlier session's execution rights."""
        rows = self.store.query("""SELECT id,role,status,input_cut FROM work_items WHERE ticket_id=? AND input_cut=(
            SELECT max(input_cut) FROM work_items WHERE ticket_id=? AND input_cut<?)
            AND status IN ('finished','cancelled','blocked','waiting','failed')
            ORDER BY updated_at DESC,rowid DESC""", (self.ticket_id, self.ticket_id, self.cut))
        if rows and not self.accepts_files(rows[0]["input_cut"]):
            return []
        return [{k: row[k] for k in ("id", "role", "status")} for row in rows]

    def previous_source(self):
        drafts = self.previous_drafts()
        # Never choose a winner based on which concurrent writer finished last.
        if len(drafts) == 1:
            path = self.directory / drafts[0]["id"] / "draft"
            if path.is_dir() and path.resolve() == path:
                return drafts[0]["id"]

    def list(self, work_id=None, offset=0, field=None):
        if type(offset) is not int or offset < 0 or offset > 2**31 - 1:
            raise ToolProblem("work_offset", "Invalid page offset.", "Start at 0 and follow next_offset.")
        if work_id is None:
            if field is not None:
                raise ToolProblem("work_id_required", "A field belongs to a single assignment.",
                                  "Pass work_id together with field or omit both to list assignments.")
            rows = self.store.query("""SELECT id,role,status,read_only,brief,created_at,updated_at,
                 json_extract(context,'$.kind') AS kind, json_extract(result,'$.summary') AS summary,
                 json_extract(context,'$.version_id') AS version_id
                 FROM work_items WHERE ticket_id=?
                 ORDER BY rowid DESC LIMIT 9 OFFSET ?""", (self.ticket_id, offset))
            return {"work": [_summary(r, self.runtime._redact) for r in rows[:8]],
                    "next_offset": offset + 8 if len(rows) > 8 else None}
        item = self.get(work_id, current=False)
        key = field or ("summary" if item["result"].get("summary") else "brief")
        if key not in {"brief", "summary"}:
            raise ToolProblem("work_field", "No such work field.", "Use field=brief or field=summary.")
        content = self.runtime._redact(item["brief"] if key == "brief" else item["result"].get("summary", ""))
        if offset > len(content):
            raise ToolProblem("work_offset", "Offset is past this field.", "Restart at offset=0.", chars=len(content))
        current = item["input_cut"] == self.cut
        result = item["result"]
        scheduling = {"returned": work_returned(item["status"], result)}
        if result.get("version_unavailable"):
            scheduling["version_unavailable"] = True
        if len(result.get("runs", ())) > 16:
            scheduling["run_index"] = {"tool": "read_run", "work_id": work_id, "total": len(result["runs"])}
        if item["status"] == "waiting" and result.get("wait_for"):
            scheduling["wait_for"] = self.runtime._redact(result["wait_for"])[:1200]
        if key == "summary" and not content:
            scheduling["summary_available"] = False
            scheduling["available_fields"] = ["brief"]
        if current and item["status"] == "suspended":
            if reason := result.get("interruption"):
                scheduling["interruption"] = reason
            if result.get("outcome") == "continue":
                scheduling["resumption"] = "next_funded_slice"
        return {"work_id": work_id, "role": item["role"], "status": item["status"], "field": key,
                "origin_version_id": item["context"].get("origin_version_id"),
                "version_id": item["context"].get("version_id"),
                "returned_version_id": _returned_version(item),
                "current_inputs": current, "content": content[offset:offset + 2400],
                "previous_files_only": not current and any(r["id"] == work_id for r in self.previous_drafts()),
                "next_offset": offset + 2400 if offset + 2400 < len(content) else None,
                "source_hash": result.get("source_hash"), "runs": result.get("runs", [])[-16:],
                "reply_to": item["context"].get("reply_to") or "ticket", **scheduling}

    def _event(self, db, key, kind, source, recipient, payload):
        event_id = new_id()
        stamp = now()
        db.execute("""INSERT INTO work_events(id,ticket_id,source_id,recipient_id,operation_key,
            kind,payload,created_at,claimed_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (event_id, self.ticket_id, source, recipient, key, kind, encode(payload), stamp,
             None if recipient else stamp))
        return event_id

    def report_dependency(self, owner, question, missing, refs):
        refs = self.references(refs)
        subject = [" ".join(text.casefold().split()) for text in (question, missing)]
        with self.store.transaction() as db:
            self.active(db, owner)
            cut = instruction_cut(self.store, self.ticket_id, self.cut, db=db)
            key = "dependency:" + _digest([cut, subject, sorted(refs)])
            existing = db.execute("""SELECT id FROM work_events WHERE ticket_id=? AND operation_key=?""",
                                  (self.ticket_id, key)).fetchone()
            if not existing:
                previous_reports = db.execute("""SELECT id,payload FROM work_events WHERE ticket_id=?
                    AND kind='dependency_report' AND json_extract(payload,'$.input_cut') BETWEEN ? AND ?""",
                    (self.ticket_id, cut, self.cut))
                for previous in previous_reports:
                    original = json.loads(previous["payload"])
                    if ([" ".join(original[field].casefold().split()) for field in ("question", "missing")] == subject
                            and sorted(original["evidence_refs"]) == sorted(refs)):
                        existing = previous
                        break
            if existing:
                state = dependencies(self.store, dependency_id=existing["id"], db=db)[0]
                return {"dependency_id": existing["id"], "status": state["status"], "reused": True}
            report = {"input_cut": self.cut, "question": question, "missing": missing, "evidence_refs": refs}
            dep_id = self._event(db, key, "dependency_report", owner["id"], None, report)
        self.notify()
        return {"dependency_id": dep_id, "status": "reported", "reused": False}

    def decide_dependency(self, owner, dependency_id, status, reason, fields):
        if owner["role"] != "planner" or (status == "require_user" and not owner["context"].get("can_conclude")):
            raise ToolProblem("planner_decision_required", "This delegation lacks ticket-level decision authority.",
                              "Return the dependency and its impact to the ticket's Planner.")
        with self.store.transaction() as db:
            self.active(db, owner)
            states = dependencies(self.store, ticket_id=self.ticket_id, input_cut=self.cut,
                                  dependency_id=dependency_id, db=db)
            if not states:
                raise ToolProblem("dependency_unavailable", "This dependency does not belong to the current inputs.",
                                  "Use read_dependencies for current reports.")
            prior = states[0]
            if prior["status"] == status:
                return {"dependency_id": dependency_id, "status": status, "reused": True}
            if prior["status"] in {"resolved", "abandoned"} or (
                    prior["status"] == "answered" and status == "require_user"):
                raise ToolProblem("dependency_closed", "This dependency already has a final decision or a user answer.",
                                  "Use the recorded result. Report a distinct dependency only if required.")
            self._event(db, "dependency-decision:" + new_id(), "dependency_decision", owner["id"], None, {
                "dependency_id": dependency_id, "status": status, "reason": reason, **fields})
        self.notify()
        return {"dependency_id": dependency_id, "status": status, "reused": False}

    def discard_reported(self, reason):
        with self.store.transaction() as db:
            self.active(db)
            for report in dependencies(self.store, ticket_id=self.ticket_id, input_cut=self.cut, db=db):
                if report["status"] == "reported":
                    self._event(db, "dependency-decision:" + new_id(), "dependency_decision", None, None, {
                        "dependency_id": report["id"], "status": "abandoned", "reason": reason})

    def approval_offers(self, offset, limit):
        return command_offers(self.store, self.ticket_id, self.cut, offset, limit)

    def has_running_command(self, work_id=None, *, attached_only=False):
        # A detached copy can outlive a scheduling slice, but still prevents closure.
        return bool(self.store.one("""SELECT 1 FROM actions WHERE kind='run_command' AND status='running'
            AND json_extract(bindings,'$.work.ticket_id')=? AND json_extract(bindings,'$.work.input_cut')=?
            AND (? IS NULL OR origin=?) AND (?=0 OR coalesce(json_extract(receipt,'$.background_work_command'),0)=0)
            LIMIT 1""", (self.ticket_id, self.cut, work_id, f"work:{work_id}", int(attached_only))))

    def check_closure(self, owner, receipts):
        with self.store.transaction() as db:
            self.active(db, owner)
            outstanding = [dict(row) for row in db.execute("""SELECT w.id,w.status FROM work_items w
                WHERE w.ticket_id=? AND w.input_cut=? AND w.id<>? AND (
                    w.status IN ('queued','running','suspended','blocked') OR (w.status='waiting' AND EXISTS (
                        SELECT 1 FROM json_each(w.result,'$.pending') p LEFT JOIN actions a ON a.id=p.value
                        WHERE coalesce(json_extract(a.receipt,'$.withdrawn'),0)=0)))
                ORDER BY w.updated_at DESC LIMIT 4""", (self.ticket_id, self.cut, owner["id"]))]
            actions = [dict(row) for row in db.execute("""SELECT id,status FROM actions
                WHERE kind='run_command' AND json_extract(bindings,'$.work.ticket_id')=?
                  AND json_extract(bindings,'$.work.input_cut')=? AND (status IN ('pending','running') OR (
                     id IN (SELECT value FROM json_each(?)) AND coalesce(json_extract(receipt,'$.withdrawn'),0)=0))
                ORDER BY rowid DESC LIMIT 4""", (self.ticket_id, self.cut, encode(receipts)))]
            reports = dependencies(self.store, ticket_id=self.ticket_id, input_cut=self.cut, db=db)
            unresolved = [{"id": r["id"], "status": r["status"]} for r in reports
                          if r["status"] in {"reported", "require_user", "answered"}]
        if outstanding or actions or unresolved:
            methods = []
            if outstanding:
                methods.append("Check assignments with read_work(work_id).")
                if any(item["status"] in {"queued", "running", "suspended"} for item in outstanding):
                    methods.append("Use finish(close_ticket=false) to return your assignment while scheduled work continues.")
            if actions:
                methods.append("Query receipts with their owner or withdraw_approval(action_id) if unnecessary.")
            if unresolved:
                methods.append("Settle decisions with resolve_dependency(dependency_id).")
            raise ToolProblem("unfinished_work", "The ticket still has work, command receipts or dependencies to settle.",
                              " ".join(methods), execution_state="not_run", work=outstanding, pending=actions,
                              dependencies=unresolved[:4])

    def withdraw_approval(self, owner, action_id, reason):
        if owner["read_only"]:
            raise ToolProblem("read_only", "This delegation cannot withdraw a host command.",
                              "Return the action ID and impact to the ticket's Planner.")
        with self.store.transaction() as db:
            self.active(db, owner)
            action = db.execute("""SELECT status,receipt,origin FROM actions
                WHERE id=? AND kind='run_command' AND json_extract(bindings,'$.work.ticket_id')=?
                  AND json_extract(bindings,'$.work.input_cut')=?
                  AND (?='planner' OR origin=?)""",
                (action_id, self.ticket_id, self.cut, owner["role"], "work:" + owner["id"])).fetchone()
            if action is None:
                raise ToolProblem("approval_unavailable", "This command does not belong to this work scope.",
                                  "Use an original action ID listed by read_dependencies.")
            if action["status"] != "pending":
                return {"action_id": action_id, "status": action["status"], "withdrawn": False,
                        "next_step": "Use the existing receipt to verify the outcome before any retry."}
            db.execute("""UPDATE actions SET status='expired',receipt=?,updated_at=?
                          WHERE id=? AND status='pending'""",
                       (encode({"started": False, "withdrawn": True, "error": reason}), now(), action_id))
            self._event(db, "approval-withdrawn:" + action_id, "approval_withdrawn", owner["id"], None, {
                "action_id": action_id, "origin": action["origin"], "reason": reason})
        self.runtime.events.emit("approval.updated", {"id": action_id, "status": "expired"})
        self.notify()
        return {"action_id": action_id, "status": "expired", "withdrawn": True}

    def _receipt(self, db, key):
        previous = db.execute("""SELECT e.id,e.recipient_id,w.status,w.context FROM work_events e
            JOIN work_items w ON w.id=e.recipient_id AND w.ticket_id=e.ticket_id
            WHERE e.ticket_id=? AND e.operation_key=?""", (self.ticket_id, key)).fetchone()
        if previous:
            return _handoff_receipt(previous["recipient_id"], previous["id"], previous["status"],
                                    json.loads(previous["context"]), reused=True)

    def references(self, refs):
        if not isinstance(refs, (list, tuple)) or any(not isinstance(ref, str) for ref in refs):
            raise ToolProblem("invalid_evidence", "Evidence references must be run IDs.",
                              "Use read_run to list valid run IDs or omit evidence_refs.", execution_state="not_run")
        refs = list(dict.fromkeys(refs))
        for index, ref in enumerate(refs):
            if not self.store.one("SELECT 1 FROM runs WHERE ticket_id=? AND id=?", (self.ticket_id, ref)):
                ticket = self.store.ticket(self.ticket_id)
                raise ToolProblem("invalid_evidence", f"evidence_refs[{index}] is not a run ID in this ticket.",
                                  "Use the exact run ID from read_run or omit evidence_refs.",
                                  execution_state="not_run", baseline_run_id=ticket.get("baseline_run_id"),
                                  champion_run_id=ticket.get("champion_run_id"))
        return refs

    def _check_recipient(self, db, recipient):
        if not recipient:
            return
        row = db.execute("""SELECT status,result FROM work_items WHERE ticket_id=? AND id=? AND input_cut=?
            AND NOT EXISTS (SELECT 1 FROM work_items newer WHERE newer.session_id=work_items.session_id
                            AND newer.rowid>work_items.rowid)""", (self.ticket_id, recipient, self.cut)).fetchone()
        if (not row or row["status"] in ("cancelled", "failed", "blocked")
                or not json.loads(row["result"]).get("keep_context", True)):
            raise ToolProblem("recipient_unavailable", "The recipient no longer owns an active session.",
                              "Select a current work_id from read_work or use reply_to=ticket.")

    def dispatch(self, role, brief, *, owner=None, read_only=False, refs=(), from_work=None, from_version=None, resume=False,
                 kind="delegation", key=None, reply_to=None, dependency_reports=(), dependency_answers=()):
        if role not in ("planner", "coder") or not isinstance(brief, str) or not brief.strip():
            raise ToolProblem("invalid_assignment", "A delegation needs a role and a clear brief.",
                              "Set role to planner or coder and pass nonempty text in brief.")
        if type(read_only) is not bool or type(resume) is not bool:
            raise ToolProblem("invalid_assignment", "Invalid assignment options.", "Use true or false for read_only and resume.")
        refs = self.references(refs)
        if reply_to == "issuer" and owner:
            reply_to = owner["id"]
        if reply_to == "ticket":
            reply_to = None
        if reply_to is not None and (not isinstance(reply_to, str) or not reply_to):
            raise ToolProblem("invalid_recipient", "Missing delegation recipient.",
                              "Omit reply_to for ticket review or supply issuer or a current work_id.")
        if owner and owner["read_only"] and not read_only:
            raise ToolProblem("read_only", "A read-only assignment cannot grant write access.",
                              "Use read_only=true for a diagnostic or return the findings.")
        if from_version is not None and (from_work is not None or resume):
            raise ToolProblem("conflicting_sources", "A saved version starts a new draft and session.",
                              "Use from_version alone, or from_work to take the returned draft.")
        selected = self.versions.get(from_version) if from_version is not None else None
        prior = self.get(from_work, current=False) if from_work else None
        earlier = prior and prior["input_cut"] != self.cut
        if earlier and not any(r["id"] == from_work for r in self.previous_drafts()):
            raise ToolProblem("obsolete_assignment", "The prior assignment belongs to superseded instructions.",
                              "Start with the current draft. Omit from_work and resume.")
        if earlier and resume:
            raise ToolProblem("previous_files_only", "Only the returned files can cross a replan.",
                              "Keep from_work and omit resume to create a fresh session under the new instructions.")
        if prior and not earlier and not work_returned(prior["status"], prior["result"]):
            if prior["result"].get("pending"):
                raise ToolProblem("pending_assignment", "This assignment is still waiting for a command receipt.",
                                  "Continue independently or read_work again after the original owner receives the result.")
            raise ToolProblem("work_in_progress", "This working copy is still in use.",
                              "Use your own draft by omitting from_work or wait until the assignment has returned.")
        if resume and (not prior or role != prior["role"] or bool(prior["read_only"]) != read_only):
            raise ToolProblem("incompatible_session", "Resuming requires a returned assignment of the same role and access.",
                              "Use its from_work ID, role and read_only, or omit resume to start with fresh context.")
        if resume and not prior["result"].get("keep_context", True):
            raise ToolProblem("released_session", "The prior agent released its session.",
                              "Keep from_work and omit resume to use its files with fresh context.")
        # A directed reply may wake a returned author during this handoff.
        # Work from its published return, never roll a peer's live head back.
        if prior and (returned := _returned_version(prior)):
            selected = self.versions.get(returned)
            if selected["source_hash"] != prior["result"].get("source_hash"):
                raise ToolProblem("draft_changed", "The return does not match its saved files.",
                                  "Inspect read_work and choose an explicit saved version.")
        source = None if selected else prior or owner
        if selected:
            identity = selected["source_hash"]
        else:
            directory = self.root(source["id"]) if source else self.draft
            entries = manifest(directory)
            self.grant.validate_overlay(entries, self.contract)
            identity = source_identity(entries)
        source_id = owner["id"] if owner else None
        through = None
        if kind == "question":
            through = self.store.one("SELECT max(rowid) AS n FROM runs WHERE ticket_id=?", (self.ticket_id,))["n"]
        source_key = {"version": selected["id"]} if from_version is not None else from_work
        operation = key or _digest([self.cut, source_id, kind, role, brief.strip(), refs, read_only,
                                     source_key, resume, identity, reply_to, through])
        # Keep alternative approaches and siblings independent. An unchanged
        # delegation routed straight back to an ancestor adds no new work.
        intent = _digest([role, brief.strip(), refs, read_only, identity, resume, source_key])
        with self.store.transaction() as db:
            self.active(db, owner)
            if receipt := self._receipt(db, operation):
                return receipt
            self._check_recipient(db, reply_to)
            evidence = db.execute("SELECT max(rowid) FROM runs WHERE ticket_id=?", (self.ticket_id,)).fetchone()[0]
            if owner and (ancestor := db.execute("""WITH RECURSIVE chain AS (
                    SELECT id,parent_id,context FROM work_items WHERE id=? AND ticket_id=?
                    UNION ALL SELECT w.id,w.parent_id,w.context FROM work_items w JOIN chain ON w.id=chain.parent_id
                    WHERE w.ticket_id=? AND w.input_cut=?)
                SELECT id FROM chain WHERE json_extract(context,'$.intent')=?
                    AND json_extract(context,'$.evidence') IS ? LIMIT 1""",
                    (owner["id"], self.ticket_id, self.ticket_id, self.cut, intent, evidence)).fetchone()):
                raise ToolProblem("delegation_loop", "An identical assignment already exists in this handoff chain.",
                                  "Use read_work with the existing ID, return the result, or refine the delegation.",
                                  work_id=ancestor["id"])
        work_id = new_id()
        session = prior["session_id"] if resume else new_id()
        if selected:
            parent = self.versions.parent_run(selected)
        else:
            parent = self.get(source["id"], current=False)["context"].get("parent_run_id") if source else None
            parent = parent or self.ticket["champion_run_id"] or self.ticket["baseline_run_id"]
        context = {"kind": kind, "origin_hash": identity, "parent_run_id": parent, "refs": refs,
                   "intent": intent, "evidence": evidence,
                   "from_work": from_work, "resume": resume, "reply_to": reply_to,
                   "can_conclude": not read_only and kind in ("initial", "review"),
                   "dependency_tools": not resume or prior["context"].get("dependency_tools", False),
                   "dependency_reports": list(dependency_reports)}
        if dependency_answers:
            context["dependency_answers"] = list(dependency_answers)
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.directory.resolve() != self.directory:
            raise EvaluationBlocked("Work must remain in its ticket directory")
        with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
            staged = Path(tmp) / "job"
            if selected:
                self.versions.checkout(selected, staged / "draft")
            else:
                copy_snapshot(directory, staged / "draft")
                if manifest(staged / "draft") != entries:
                    raise ToolProblem("draft_changed", "The draft changed during handoff.",
                                      "Check the latest files and repeat the handoff only if still needed.")
                starting = (prior["context"].get("version_id") if prior else
                            self.versions.head(owner["id"]) if owner else self.versions.cycle_origin())
                captured = self.versions.capture(staged / "draft", entries, starting)
            with self.store.transaction() as db:
                self.active(db, owner)
                if receipt := self._receipt(db, operation):
                    return receipt
                self._check_recipient(db, reply_to)
                if prior and (resume or not selected) and not db.execute("""SELECT 1 FROM work_items
                        WHERE id=? AND generation=? AND status=? AND input_cut=?""",
                        (prior["id"], prior["generation"], prior["status"], prior["input_cut"])).fetchone():
                    raise ToolProblem("session_advanced", "The source assignment has resumed.",
                                      "Check read_work again or select a saved version.")
                if resume and db.execute("""SELECT id FROM work_items WHERE session_id=?
                        ORDER BY rowid DESC LIMIT 1""", (session,)).fetchone()["id"] != from_work:
                    raise ToolProblem("session_advanced", "This session has already moved on.",
                                      "Use the latest returned work_id or omit resume.")
                if selected:
                    self.versions.ensure_saved(db, selected)
                    version_id = selected["id"]
                else:
                    version_id = self.versions.commit(db, captured, starting, source and source["id"], "handoff")
                    if owner and not prior and version_id != starting:
                        self.versions.update_head(db, owner["id"], version_id)
                context.update(version_id=version_id, origin_version_id=version_id)
                stamp = now()
                publish_snapshot(staged, self.directory / work_id, cancel=self.cancel.is_set)
                db.execute("""INSERT INTO work_items(id,ticket_id,parent_id,role,read_only,status,input_cut,
                    attempt_no,session_id,brief,context,result,created_at,updated_at)
                    VALUES(?,?,?,?,?,'queued',?,?,?,?,?,'{}',?,?)""",
                    (work_id, self.ticket_id, source_id, role, int(read_only), self.cut, self.attempt_no,
                     session, brief, encode(context), stamp, stamp))
                event_id = self._event(db, operation, kind, source_id, work_id, {"run_ids": refs})
        self.notify()
        return _handoff_receipt(work_id, event_id, "queued", context, reused=False)

    def recover(self):
        """Retain context across time slices and pure pause/resume, never across a change of direction."""
        with self.store.transaction() as db:
            self.active(db)
            start = instruction_cut(self.store, self.ticket_id, self.cut, db=db)
            db.execute("""UPDATE work_items SET status='cancelled',updated_at=? WHERE ticket_id=?
                AND status IN ('queued','running','suspended','waiting') AND input_cut<?""",
                (now(), self.ticket_id, start))
            db.execute("""UPDATE work_items SET input_cut=?,
                updated_at=CASE WHEN status IN ('running','suspended') THEN ? ELSE updated_at END,
                status=CASE WHEN status='suspended' AND json_type(result,'$.model_retry')='object' THEN status
                            WHEN status IN ('running','suspended') THEN 'queued' ELSE status END
                WHERE ticket_id=? AND status<>'cancelled' AND input_cut BETWEEN ? AND ?
                  AND (input_cut<>? OR status IN ('running','suspended'))""",
                (self.cut, now(), self.ticket_id, start, self.cut, self.cut))

    def wake_models(self):
        with self.store.transaction() as db:
            ticket, _ = self.active(db)
            ready = ready_model_retries(self.runtime, ticket, db)
            if ready:
                db.execute("""UPDATE work_items SET status='queued',updated_at=?
                    WHERE ticket_id=? AND input_cut=? AND id IN (SELECT value FROM json_each(?))""",
                           (now(), self.ticket_id, self.cut, encode(ready)))

    def _claimable(self, db, ticket, cycle):
        if limit_reached(self.service.budget(ticket), "max_model_calls_per_cycle",
                         cycle["progress"].get("model_calls", 0)):
            return None
        return db.execute("""SELECT id FROM work_items WHERE ticket_id=? AND input_cut=? AND status='queued'
            AND NOT EXISTS (SELECT 1 FROM work_items owner WHERE owner.session_id=work_items.session_id
                            AND owner.status='running')
            ORDER BY updated_at, rowid LIMIT 1""", (self.ticket_id, self.cut)).fetchone()

    def claim(self):
        if self.yield_requested.is_set():
            return None
        with self.store.transaction() as db:
            ticket, cycle = self.active(db)
            row = self._claimable(db, ticket, cycle)
            if row is None:
                return None
            stamp = now()
            item = db.execute("""UPDATE work_items SET generation=generation+1,attempt_no=?,status='running',
                updated_at=? WHERE id=? AND status='queued' RETURNING *""", (self.attempt_no, stamp, row["id"])).fetchone()
            db.execute("""UPDATE work_events SET claimed_at=? WHERE ticket_id=? AND recipient_id=?
                AND claimed_at IS NULL""", (stamp, self.ticket_id, row["id"]))
        self.notify()
        return _work(item)

    def requeue(self, item, runs, pending):
        """Keep the same assignment and its receipts after a local scheduling turn."""
        result = {**item["result"], "outcome": "continue", "interruption": "work_rotation", "runs": runs}
        if pending:
            result["pending"] = pending
        else:
            result.pop("pending", None)
        with self.store.transaction() as db:
            self.active(db, item)
            db.execute("UPDATE work_items SET status='queued',result=?,updated_at=? WHERE id=?",
                       (encode(result), now(), item["id"]))
        self.notify()

    def return_claimed(self, item):
        """Did the intended recipient take this exact return before releasing its session?"""
        return self.store.one("""SELECT 1 FROM work_events WHERE ticket_id=? AND operation_key=?
            AND recipient_id=? AND claimed_at IS NOT NULL""",
            (self.ticket_id, f"return:{item['id']}:{item['generation']}", item["context"]["reply_to"])) is not None

    def settle(self, item, status, result):
        version_id = None
        saved = self.versions.prepare_return(item, result)
        with self.store.transaction() as db:
            self.active(db, item)
            if saved:
                head, captured = saved
                version_id = self.versions.commit(db, captured, head, item["id"], "return")
                self.versions.update_head(db, item["id"], version_id)
            recipient = item["context"].get("reply_to")
            returned = work_returned(status, result)
            if returned and recipient:
                try:
                    self._check_recipient(db, recipient)
                except ToolProblem:
                    recipient = None
            else:
                recipient = None
            db.execute("UPDATE work_items SET status=?,result=?,updated_at=? WHERE id=?",
                       (status, encode(result), now(), item["id"]))
            self._event(db, "return:" + item["id"] + ":" + str(item["generation"]), status, item["id"],
                         recipient, {"run_ids": result.get("runs", []), "outcome": result.get("outcome"),
                                     "version_id": version_id})
            # An explicitly addressed result can arrive on either side of the
            # recipient's final call. Queue the same owner once on both paths.
            for target in (recipient, item["id"]):
                if target:
                    db.execute("""UPDATE work_items SET status='queued',updated_at=?
                        WHERE id=? AND status IN ('finished','waiting')
                        AND coalesce(json_extract(result,'$.keep_context'),1)
                        AND EXISTS (SELECT 1 FROM work_events WHERE recipient_id=? AND claimed_at IS NULL
                            AND (kind='dependency_answer' OR operation_key GLOB 'return:*'))""",
                        (now(), target, target))
        self.notify()
