"""Host commands, terminal pipes and bound environment commands for work sessions."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
import time

from .actions import ActionOutcome, _root_identity
from .agent import private_work_file, project_text, tool
from .codex_cli import connection_binding
from .eval import digest, manifest, run_command, safe_path
from .feedback import ToolProblem
from .history import bounded_wire_text, model_log
from .measurements import command_measurement, command_preview
from .store import new_id
from .terminal_sessions import WorkTerminalSessions
from . import work_environment


WORK_TOOL_INVOCATION = ContextVar("work_tool_invocation", default=None)

_WORK_KEYS = {"ticket_id", "work_id", "session_id", "role", "attempt_no", "input_cut", "generation", "deadline_at"}
_LIVE = {"queued", "running", "waiting", "suspended"}
_ID = re.compile(r"[0-9a-f]{32}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_STREAMS = ("stdout", "stderr")
_PREVIEW_BYTES = 1024
_PAGE_BYTES = 2048
_COMMAND_INLINE_WAIT = 0.15
_TERMINAL_PARAMETERS = {"start": ("command",), "write": ("session_id", "text"), "read": ("session_id",),
                        "close": ("session_id",), "list": ()}


def _argument_problem(tool, error, next_step, **details):
    return ToolProblem(f"invalid_{tool}_arguments", error, next_step, execution_state="not_run", **details)


def _grant_identity(row, grant):
    fields = ("project_root_identity", "contract_digest", "ordered_stages_digest", "target_digest",
              "writable_policy_digest", "evaluation_protocol_digest", "budget_grant", "baseline_source_hash")
    return digest([row["grant_id"], {key: grant.get(key) for key in fields}])


def _read_work(store, work, policy, *, db=None, active=False, terminal_generation=None, handoff=False,
               fingerprint=None):
    grant_identity = work.get("grant_identity")
    optional = {"grant_identity", "command_call", "codex_connection"}
    if (not _WORK_KEYS <= work.keys() <= _WORK_KEYS | optional
            or any(not isinstance(work[key], str) or not _SHA256.fullmatch(work[key])
                   for key in optional & work.keys())
            or any(not isinstance(work[key], str) or not _ID.fullmatch(work[key])
                                        for key in ("ticket_id", "work_id", "session_id"))
            or any(type(work[key]) is not int or work[key] < 0 for key in ("attempt_no", "input_cut", "generation"))
            or work["role"] not in ("planner", "coder")
            or (work["deadline_at"] is not None and
                (type(work["deadline_at"]) not in (int, float) or not math.isfinite(work["deadline_at"])))):
        raise ValueError("Invalid work command scope.")
    if "codex_connection" in work and connection_binding(store.state_dir) != work["codex_connection"]:
        raise PermissionError("The issuing Codex CLI connection changed.")
    sql = """SELECT w.id AS work_id,w.ticket_id,w.role,w.session_id,w.attempt_no,w.input_cut,w.generation,
                    w.status AS work_status,w.read_only,w.result AS work_result,
                    t.status AS ticket_status,t.attempt_no AS ticket_attempt,
                    t.grant_id,t.spec,t.project_id,t.queued_at,p.root AS project_root,p.version AS project_version,
                    c.cut AS cycle_cut
             FROM work_items w JOIN tickets t ON t.id=w.ticket_id
             JOIN actions a ON a.id=t.grant_id AND a.kind='create_ticket' AND a.status IN ('running','succeeded')
             JOIN projects p ON p.id=t.project_id AND p.archived=0
             JOIN cycles c ON c.ticket_id=t.id AND c.attempt_no=t.attempt_no
             WHERE w.id=? AND NOT EXISTS (
                SELECT 1 FROM inputs i WHERE i.ticket_id=t.id AND i.seq>w.input_cut
             )"""
    args = (work["work_id"],)
    row = store.one(sql, args) if db is None else db.execute(sql, args).fetchone()
    if (row is None or row["read_only"] or row["work_status"] not in _LIVE
            or row["ticket_status"] not in ("queued", "running")
            or any(row[key] != work[key] for key in ("ticket_id", "session_id", "role", "input_cut"))
            or row["cycle_cut"] != work["input_cut"] or row["generation"] < work["generation"]):
        raise PermissionError("This work can no longer execute commands.")
    spec = json.loads(row["spec"])
    grant = spec.get("execution_grant", {})
    if grant_identity is not None and grant_identity != _grant_identity(row, grant):
        raise PermissionError("The work's project or budget authorization changed.")
    same_attempt = row["attempt_no"] == row["ticket_attempt"] == work["attempt_no"]
    waiting_across_slice = (grant_identity is not None and terminal_generation is None and row["work_status"] == "waiting"
                            and row["attempt_no"] == work["attempt_no"] < row["ticket_attempt"]
                            and row["generation"] == work["generation"])
    retained = False
    if not (same_attempt or waiting_across_slice) and grant_identity and fingerprint and not active:
        # A partial receipt can reclaim its worker before sibling decisions
        # arrive. Only keep commands explicitly carried by that worker across the slice.
        pending = json.loads(row["work_result"]).get("pending", [])
        query = """SELECT a.bindings FROM json_each(?) p JOIN actions a ON a.id=p.value
                   WHERE a.kind='run_command' AND a.status IN ('pending','running') AND a.origin=?
                   AND json_extract(a.bindings,'$.command_fingerprint')=?"""
        parameters = (json.dumps(pending), "work:" + work["work_id"], fingerprint)
        retained_actions = store.query(query, parameters) if db is None else db.execute(query, parameters)
        retained = any(json.loads(action["bindings"])["work"] == work for action in retained_actions)
    live_terminal = (grant_identity is not None and terminal_generation is not None
                     and work["attempt_no"] <= row["attempt_no"] <= row["ticket_attempt"]
                     and (row["generation"] == terminal_generation
                          or handoff and row["generation"] == terminal_generation + 1)
                     and (row["attempt_no"] == row["ticket_attempt"]
                          or handoff and row["work_status"] in {"waiting", "queued"}))
    if (active and (not same_attempt or row["generation"] != work["generation"] or row["work_status"] != "running"
                    or row["ticket_status"] != "running")
            or not (same_attempt or waiting_across_slice or live_terminal or retained)):
        raise PermissionError("This work can no longer execute commands.")
    root = Path(row["project_root"])
    project_identity = _root_identity(root)
    if not row["grant_id"] or project_identity != grant.get("project_root_identity") or str(root) != project_identity["path"]:
        raise PermissionError("This work no longer has its original project authorization.")
    if spec.get("contract_source") == "inline" and spec.get("read_basis", "policy") == "policy" and not any(
            root.is_relative_to(Path(allowed)) for allowed in policy["roots"]):
        raise PermissionError("The ticket's project access was revoked.")
    ticket = {"id": work["ticket_id"], "spec": spec, "grant_id": row["grant_id"], "queued_at": row["queued_at"]}
    deadlines = [deadline for deadline in (work["deadline_at"], store.ticket_deadline(ticket, db=db))
                 if deadline is not None]
    deadline = min(deadlines) if deadlines else None
    if deadline is not None and time.time() >= deadline:
        raise PermissionError("The work execution deadline expired.")
    return row, grant, deadline


def _pending_is_current(store, action, policy, *, db=None):
    if action["policy_rev"] != policy["revision"]:
        return False
    try:
        bindings = json.loads(action["bindings"])
        row, grant, deadline = _read_work(store, bindings["work"], policy, db=db,
                                         fingerprint=bindings.get("command_fingerprint"))
        return (row["project_id"] == bindings["project_id"] and row["project_version"] == bindings["project_version"]
                and grant["target_digest"] == bindings["ticket_target_digest"] and deadline == bindings["deadline_at"])
    except (KeyError, TypeError, OSError, ValueError):
        return False


def _request_bucket(work, operation, session_id, command):
    command = command if operation == "write" else command.strip()
    return "work-command:" + digest(["work:" + work["work_id"], operation, session_id, None, command])


def _fingerprint(args):
    if "environment_argv" in args:
        return digest(["ticket_environment", args["environment_argv"]])
    return digest(args["command"].strip())


def _matching_requests(store, bucket, key, *, db=None):
    sql = """SELECT id,status,policy_rev,bindings,receipt FROM actions
             WHERE (request_key=? OR request_key GLOB ?) AND request_key<>?
             ORDER BY created_at DESC,rowid DESC"""
    params = (bucket, bucket + ":*", key)
    return store.query(sql, params) if db is None else db.execute(sql, params)


def _blocks_repeat(store, row, policy, *, db=None):
    status = row["status"]
    if status == "pending":
        return _pending_is_current(store, row, policy, db=db)
    if status == "failed":
        receipt = json.loads(row["receipt"] or "{}")
        return receipt.get("started") is not False and type(receipt.get("exit_code")) is not int
    if status == "unknown":
        cleanup = json.loads(row["receipt"] or "{}").get("cleanup") or {}
        return not (isinstance(cleanup, dict) and cleanup.get("status") == "released"
                    and cleanup.get("terminal_status") in {"failed", "cancelled", "not_submitted"})
    return status in {"running", "rejected"}


def _blocked_peer(store, work, fingerprint, draft_hash, policy, *, db=None):
    sql = """SELECT id,status,policy_rev,bindings,receipt FROM actions WHERE kind='run_command'
             AND status IN ('pending','running','rejected','unknown','failed')
             AND json_extract(bindings,'$.work.ticket_id')=?
             AND json_extract(bindings,'$.work.work_id')<>?
             AND json_extract(bindings,'$.command_fingerprint')=?
             AND (status IN ('rejected','unknown','failed') OR ? IS NULL
                  OR json_extract(bindings,'$.draft_hash') IS NULL
                  OR json_extract(bindings,'$.draft_hash')=?)
             ORDER BY created_at"""
    params = (work["ticket_id"], work["work_id"], fingerprint, draft_hash, draft_hash)
    rows = store.query(sql, params) if db is None else db.execute(sql, params)
    return next((row for row in rows if _blocks_repeat(store, row, policy, db=db)), None)


def work_command_permission(store, db, authority, bindings, policy):
    work = bindings["work"]
    if (authority["role"] != "ticket_" + work["role"] or authority.get("caller_role")
            or authority.get("scope") != {"work": work}):
        return "deny"
    try:
        row, grant, deadline = _read_work(store, work, policy, db=db,
                                         fingerprint=bindings.get("command_fingerprint"))
    except (OSError, ValueError):
        return "deny"
    if (row["project_id"] != bindings["project_id"] or row["project_version"] != bindings["project_version"]
            or grant.get("target_digest") != bindings["ticket_target_digest"] or deadline != bindings["deadline_at"]):
        return "deny"
    if (fingerprint := bindings.get("command_fingerprint")) and _blocked_peer(
            store, work, fingerprint, bindings.get("draft_hash"), policy, db=db):
        return "deny"
    if (bucket := bindings.get("request_bucket")) and any(
            _blocks_repeat(store, request, policy, db=db) for request in _matching_requests(
                store, bucket, bucket + ":call:" + work["command_call"], db=db)):
        return "deny"
    if "input_revision" in bindings and policy["mode"] != "unrestricted_turbo":
        return "deny"
    if "environment_resource" in bindings and work_environment.needs_approval(policy, work, grant["contract"]["target"]):
        return "confirm"
    return "allow" if policy["mode"] == "unrestricted_turbo" else "confirm"


def _draft_root(store, work):
    return store.state_dir / "tickets" / work["ticket_id"] / "work" / work["work_id"] / "draft"


def _terminal_owner(work, policy_revision):
    return (work["ticket_id"], work["work_id"], work["session_id"], work["role"],
            work["input_cut"], work.get("grant_identity"), work["generation"], policy_revision)


def _work_scope(actor):
    work = {"ticket_id": actor.ticket_id, "work_id": actor.work_id, "session_id": actor.session_id,
            "role": actor.role, "attempt_no": actor.attempt_no, "input_cut": actor.input_cut,
            "generation": actor.generation, "deadline_at": actor.deadline_at}
    if identity := getattr(actor, "_execution_grant_identity", None):
        work["grant_identity"] = identity
    return work


class WorkExecution:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.terminals = WorkTerminalSessions()
        self._commands = ThreadPoolExecutor(max_workers=runtime.work_concurrency, thread_name_prefix="work-command")
        self._command_slots = BoundedSemaphore(2 * runtime.work_concurrency)

    def schedule_automatic(self, action, execute):
        """Keep the short-command receipt path and release the scheduler during a long command."""
        if ((WORK_TOOL_INVOCATION.get() is None and "environment_resource" not in action["bindings"])
                or "work" not in action["bindings"]
                or action["params"].get("terminal_op") is not None):
            return None
        slots = self._command_slots
        if not slots.acquire(blocking=False):
            return self.runtime.actions._settle(action["id"], ActionOutcome(
                "failed", {"started": False, "capacity_wait": True, "error": "All background command slots are occupied."}))
        accepted = Future()
        try:
            future = self._commands.submit(lambda: execute() if accepted.result() else None)
        except RuntimeError:
            accepted.set_result(False)
            slots.release()
            return self.runtime.actions._settle(action["id"], ActionOutcome(
                "failed", {"started": False, "error": "The workspace could not start a background command worker."}))
        future.add_done_callback(lambda _: slots.release())
        accepted.set_result(True)
        try:
            return future.result(timeout=_COMMAND_INLINE_WAIT)
        except TimeoutError:
            if future.done():
                return future.result()
            detached = self.store.write("""UPDATE actions SET receipt=json_set(
                                coalesce(receipt,'{}'),'$.background_work_command',json('true'))
                                WHERE id=? AND status='running'""", (action["id"],))
            if detached:
                future.add_done_callback(self._command_finished)
            return self.runtime.actions.get(action["id"])

    def _command_finished(self, future):
        action = future.result()
        with self.runtime._chat_condition:
            if not self.runtime._closed:
                self.runtime._wake_work(action)
                self.runtime.events.emit("approval.updated", action)

    def receipt_facts(self, item):
        """Route each returning receipt to its tool without replaying logs or command text."""
        result = item["result"]
        ready = result.get("command_receipts", ())
        pending = result.get("pending", ())
        ids = [*ready, *pending]
        if not ids:
            return {}
        rows = self.store.query("""SELECT id AS receipt_id,status,json_extract(receipt,'$.exit_code') AS exit_code
            FROM actions WHERE id IN (SELECT value FROM json_each(?)) AND origin=? AND kind='run_command'
            AND json_type(bindings,'$.environment_resource')='object'""", (json.dumps(ids), "work:" + item["id"]))
        facts = {}
        if rows:
            facts["environment_commands"] = {"tool": "run_in_environment", "receipts": [
                {k: v for k, v in dict(row).items() if v is not None} for row in rows]}
            bound = {row["receipt_id"] for row in rows}
            ready = [key for key in ready if key not in bound]
            pending = [key for key in pending if key not in bound]
        if ready or pending:
            facts["command_receipts"] = ready or pending
            if ready and pending:
                facts["pending_command_receipts"] = pending
        return facts

    def _identity(self, args, *, terminal_generation=None, handoff=False):
        work = args["work"]
        policy = self.runtime.actions.policy()
        fingerprint = args.get("command_fingerprint")
        if args.get("terminal_op") is None and isinstance(args.get("command"), str):
            fingerprint = _fingerprint(args)
        row, grant, deadline = _read_work(self.store, work, policy, terminal_generation=terminal_generation,
                                         handoff=handoff, fingerprint=fingerprint)
        root = _draft_root(self.store, work)
        if root != Path(args["root"]) or root.resolve(strict=True) != root or not root.is_dir():
            raise PermissionError("The isolated work draft is unavailable.")
        return row, grant, deadline, root, policy["revision"]

    def binding(self, args):
        if (self.runtime._closed or args["workspace"] != "fresh"
                or any(args.get(key) is not None for key in ("runner_path", "runner_content", "terminal_project"))):
            raise PermissionError("Commands require a fresh isolated work copy.")
        timeout = args.get("timeout")
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Command timeout must be positive and finite.")
        row, grant, deadline, root, revision = self._identity(args)
        operation, session_id, wait_ms = (args.get(key) for key in ("terminal_op", "session_id", "wait_ms"))
        if operation is not None:
            if (self.runtime.terminals is None or operation not in ("start", "write")
                    or type(wait_ms) is not int or not 0 <= wait_ms <= 5000
                    or (operation == "start") != (session_id is None)
                    or operation == "write" and (row["generation"] != args["work"]["generation"]
                                                  or row["work_status"] != "running")):
                raise ValueError("Invalid operation or the terminal is disabled.")
        elif session_id is not None or wait_ms is not None:
            raise ValueError("Terminal parameters require a terminal operation.")
        result = {"work": args["work"], "root": str(root), "root_identity": _root_identity(root),
                  "workspace": "fresh", "project_id": row["project_id"], "project_version": row["project_version"],
                  "ticket_target_digest": grant["target_digest"], "deadline_at": deadline,
                  "draft_hash": digest(manifest(root, exclude=self.store.state_dir))}
        if operation == "write":
            result["input_revision"] = self.terminals.revision(session_id, _terminal_owner(args["work"], revision))
        elif operation is None:
            result["command_fingerprint"] = _fingerprint(args)
        if "environment_argv" in args:
            if operation or args["command"] != work_environment.display_command(args["environment_argv"]):
                raise PermissionError("The approved command does not match the environment arguments.")
            result.update(work_environment.environment_binding(self.runtime, grant["contract"]["target"], grant["target_digest"]))
            operation = "environment"
        if "command_call" in args["work"]:
            result["request_bucket"] = _request_bucket(args["work"], operation or "command", session_id, args["command"])
        return result

    def _allowed(self, bindings, policy_revision, *, generation=None, handoff=False):
        try:
            if self.runtime._closed:
                return False
            row, grant, deadline, root, revision = self._identity(bindings, terminal_generation=generation,
                                                                 handoff=handoff)
            return (revision == policy_revision and row["project_id"] == bindings["project_id"]
                    and row["project_version"] == bindings["project_version"]
                    and grant.get("target_digest") == bindings["ticket_target_digest"]
                    and (generation is None or row["generation"] == generation
                         or handoff and row["generation"] == generation + 1)
                    and deadline == bindings["deadline_at"] and _root_identity(root) == bindings["root_identity"])
        except (OSError, ValueError):
            return False

    def _copy(self, bindings):
        _, grant, _, root, _ = self._identity(bindings)
        source = manifest(root, exclude=self.store.state_dir)
        if digest(source) != bindings["draft_hash"]:
            raise PermissionError("The approved draft changed before copying.")
        contract = grant["contract"]
        trusted = [Path(os.path.normcase(name)).parts
                   for field in ("trusted_execution", "trusted_execution_paths") for name in contract.get(field, [])]
        temporary = TemporaryDirectory(prefix="work-command-", dir=self.store.state_dir, ignore_cleanup_errors=True)
        cwd = Path(temporary.name) / "source"
        cwd.mkdir()
        try:
            included = {}
            for name, signature in source.items():
                if "execution_target" in bindings and private_work_file(name):
                    continue
                approved_file = safe_path(root, name)
                parts = Path(os.path.normcase(name)).parts
                if any(parts[:len(prefix)] == prefix for prefix in trusted):
                    try:
                        text, projected = project_text(approved_file)
                    except UnicodeDecodeError:
                        continue
                    if projected or self.runtime._redact(text) != text:
                        continue
                destination = cwd / name
                destination.parent.mkdir(exist_ok=True, parents=True)
                shutil.copy2(approved_file, destination)
                included[name] = signature
            if manifest(cwd) != included:
                raise PermissionError("The approved draft changed while copying.")
            return temporary, cwd
        except BaseException:
            temporary.cleanup()
            raise

    def _model_receipt(self, receipt, root):
        result = {key: value for key, value in receipt.items() if key not in {"working_directory", "environment_dispatch"}}
        if record := receipt.get("measurement"):
            result["measurement"] = command_preview(record, lambda s: model_log(
                self.runtime._redact(s), root, cwd=receipt.get("working_directory")), conditions=True)
        for name in ("stdout", "stderr", "error", "cleanup_error"):
            if isinstance(result.get(name), str):
                result[name] = model_log(self.runtime._redact(result[name]), root, cwd=receipt.get("working_directory"))
        return result

    def measurements(self, actor, work_id, offset):
        """List command reports within the same receipt scope as run_command."""
        if not isinstance(work_id, str) or not work_id.strip():
            raise ToolProblem("work_id", "Invalid work ID.", "Use a returned work ID or omit it for this work.")
        if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
            raise ToolProblem("work_offset", "Invalid page offset.", "Start at 0 and follow next_offset.")
        work, root, revision = self._active(actor)
        rows = self.store.query("""SELECT id,created_at,policy_rev,status,
              json_extract(bindings,'$.work') AS issued, json_extract(receipt,'$.measurement') AS measurement,
              json_extract(receipt,'$.working_directory') AS working_directory FROM actions
            WHERE origin=? AND kind='run_command' AND status='succeeded'
              AND json_extract(bindings,'$.work.ticket_id')=? AND json_extract(bindings,'$.work.session_id')=?
              AND json_type(receipt,'$.measurement')='object'
            ORDER BY rowid DESC LIMIT 9 OFFSET ?""",
            ("work:" + work_id, work["ticket_id"], work["session_id"], offset))
        entries = []
        for row in rows[:8]:
            issued = json.loads(row["issued"])
            historical = self._receipt_scope(work, issued, row, revision)
            directory = _draft_root(self.store, issued) if historical else root
            preview = self._model_receipt({"measurement": json.loads(row["measurement"]),
                                           "working_directory": row["working_directory"]}, directory)
            entries.append({"receipt_id": row["id"], "status": row["status"], "created_at": row["created_at"], **preview})
        page = {"work_id": work_id, "field": "measurements", "measurements": entries,
                "next_offset": offset + 8 if len(rows) > 8 else None}
        if work_id == work["work_id"]:
            # Reading the completed report consumes the same notification as
            # reading its command receipt. Other pages and other work stay untouched.
            pending = getattr(actor, "pending", [])
            handed_back = getattr(actor, "item", {}).get("result", {}).get("command_receipts", ())
            for entry in entries:
                identifier = entry["receipt_id"]
                if identifier in pending or identifier in handed_back:
                    self._observe_receipt(work, identifier, pending)
            if pending:
                page["unread_commands"] = self.store.query("""SELECT id AS receipt_id,status FROM actions
                    WHERE origin=? AND id IN (SELECT value FROM json_each(?)) ORDER BY rowid DESC LIMIT 8""",
                    ("work:" + work_id, json.dumps(pending)))
                page["next_step"] = "Use run_command(receipt_id=...) for command status and output."
        return page

    def execute(self, args, action):
        bindings, policy_revision = action["bindings"], action["policy_rev"]
        operation = args.get("terminal_op")

        def terminal_allowed(owner, handoff=False):
            return self._allowed(bindings, policy_revision, generation=owner[-2], handoff=handoff)

        owner = _terminal_owner(args["work"], policy_revision)
        try:
            self.runtime._assert_bound(action, self.binding(args))
            if not self._allowed(bindings, policy_revision):
                raise PermissionError("Command authorization changed before execution.")
            if operation == "start":
                row, *_ = self._identity(args)
                owner = _terminal_owner({**args["work"], "generation": row["generation"]}, policy_revision)
            if operation != "write":
                temporary, cwd = self._copy(bindings)
        except (OSError, ValueError) as error:
            return ActionOutcome("failed", {"started": False, "error": self.runtime._redact(str(error))})

        if operation == "start":
            handoff = self.runtime.actions.policy()["mode"] != "unrestricted_turbo"
            try:
                self.terminals.start(action["id"], owner, args["command"], cwd, temporary, allowed=terminal_allowed,
                                     handoff_hash=bindings["draft_hash"] if handoff else None)
            except BaseException:
                temporary.cleanup()
                raise
            try:
                receipt = self.terminals.exchange(action["id"], owner, args["wait_ms"],
                                                  allowed=lambda: terminal_allowed(owner, handoff))
            except BaseException:
                self.terminals.discard(action["id"], owner)
                raise
        elif operation == "write":
            try:
                receipt = self.terminals.exchange(args["session_id"], owner, args["wait_ms"], text=args["command"],
                                                  revision=bindings["input_revision"],
                                                  allowed=lambda: terminal_allowed(owner))
            except BaseException:
                self.terminals.discard(args["session_id"], owner)
                raise
        else:
            try:
                timeout = args.get("timeout")
                if bindings["deadline_at"] is not None:
                    remaining = bindings["deadline_at"] - time.time()
                    timeout = remaining if timeout is None else min(timeout, remaining)
                if (timeout is not None and timeout <= 0) or not self._allowed(bindings, policy_revision):
                    return ActionOutcome("failed", {"started": False, "error": "Command authorization expired."})
                if "execution_target" in bindings:
                    return work_environment.run_bound(self.runtime, action, cwd.parent, timeout,
                                                      lambda: not self._allowed(bindings, policy_revision))
                receipt = run_command(args["command"], str(cwd), timeout,
                                      cancel=lambda: not self._allowed(bindings, policy_revision))
                receipt["working_directory"] = str(cwd)
            finally:
                temporary.cleanup()
        receipt.update(workspace="fresh", execution_location="workspace_host")
        for stream in ("stdout", "stderr", "cleanup_error"):
            if stream in receipt:
                receipt[stream] = self.runtime._redact(receipt[stream])
        if operation is not None:
            return ActionOutcome("succeeded" if receipt["running"] or receipt["exit_code"] == 0 else "failed", receipt)
        command_measurement(receipt, self.runtime._redact)
        return receipt

    def _active(self, actor):
        if self.runtime._closed:
            raise PermissionError("The workspace is shutting down.")
        actor._active()
        work = _work_scope(actor)
        policy = self.runtime.actions.policy()
        row, grant, _ = _read_work(self.store, work, policy, active=True)
        work["grant_identity"] = _grant_identity(row, grant)
        actor._execution_grant_identity = work["grant_identity"]
        root = _draft_root(self.store, work)
        if (getattr(actor, "read_only", False) or root != Path(actor.root)
                or root.resolve(strict=True) != root or not root.is_dir()):
            raise PermissionError("There is no active writable work draft.")
        return work, root, policy["revision"]

    @staticmethod
    def _receipt_scope(work, issued, action, policy_revision):
        same_session = issued and all(issued[key] == work[key] for key in ("ticket_id", "session_id"))
        historical = same_session and issued["work_id"] != work["work_id"]
        historical_allowed = (historical and policy_revision == action["policy_rev"]
                              and issued.get("grant_identity") == work["grant_identity"]
                              and all(issued[key] == work[key] for key in ("input_cut", "role"))
                              and action["status"] not in {"pending", "running"})
        if not same_session or (historical and not historical_allowed):
            raise ToolProblem("receipt_unavailable", "No command receipt in this work session.",
                              "Use the receipt ID returned for this work.", execution_state="not_run")
        return historical

    def _receipt(self, work, root, action_id, *, stream=None, offset=0, policy_revision=None, environment=None):
        action = self.runtime.actions.get(action_id)
        issued = action["bindings"].get("work") if action and action["kind"] == "run_command" else None
        bound = bool(issued and "execution_target" in action["bindings"])
        if environment is not None and bound != environment:
            issued = None
        historical = self._receipt_scope(work, issued, action, policy_revision)
        status = action["status"]
        if historical:
            root = _draft_root(self.store, issued)
        result = {"receipt_id": action["id"], "status": status, **self._model_receipt(action["receipt"] or {}, root)}
        if bound:
            target = action["bindings"]["execution_target"]
            result.update(execution_location="ticket_environment",
                          execution_target={key: target[key] for key in ("type", "launcher")})
        if status == "pending":
            state, step = "not_run", "Continue independent work. Query the same receipt_id after the approval decision."
        elif status == "running" and result.get("background_work_command"):
            state, step = "unknown", "The command was accepted. Continue independent work and check this same receipt for its outcome."
        elif result.get("capacity_wait"):
            state, step = "not_run", "Continue independent work and retry the command once a background slot becomes free."
        elif status in ("rejected", "expired") or result.get("started") is False:
            state, step = "not_run", "Check the recorded decision or launch error before planning another action."
        elif status == "succeeded":
            state, step = "applied", ""
        elif status == "failed" and type(result.get("exit_code")) is int:
            state, step = "applied", "Use the saved stdout or stderr to diagnose the failure before deciding whether to retry."
            result.setdefault("error", f"Command exited with code {result['exit_code']}.")
        else:
            state, step = "unknown", "Check the same receipt or external job before submitting another command."
        result["execution_state"] = state
        if step:
            result.setdefault("next_step", step)
        if stream is not None:
            result = self._output_page(result, stream, offset)
            if historical:
                result["issuing_work_id"] = issued["work_id"]
            return result
        if historical:
            result["issuing_work_id"] = issued["work_id"]
            result.pop("session_id", None)
        for name in _STREAMS:
            if not isinstance(output := result.get(name), str):
                continue
            shown = bounded_wire_text(output, _PREVIEW_BYTES)
            result.update({name: shown, f"{name}_chars": len(output)})
            if len(shown) < len(output):
                result[f"{name}_next_offset"] = len(shown)
                tool_name = "run_in_environment" if bound else "run_command"
                result["output_next_step"] = (f"Call {tool_name} with this receipt_id, stream=stdout or stderr, "
                                              "and its next offset. Use offset=0 to read from the start.")
        return result

    @staticmethod
    def _output_page(receipt, stream, offset):
        result = {key: receipt[key] for key in ("receipt_id", "status", "execution_state")}
        result.update(stream=stream, offset=offset)
        output = receipt.get(stream)
        if not isinstance(output, str):
            return {**result, "error": "This receipt has no saved output for that stream.",
                    "next_step": receipt.get("next_step") or "Query the receipt alone to see which streams are available."}
        if offset > len(output):
            raise _argument_problem("command", "Offset is past the saved output.",
                                    "Use offset=0 or the next_offset returned for this stream.", chars=len(output))
        shown = bounded_wire_text(output[offset:offset + _PAGE_BYTES], _PAGE_BYTES)
        end = offset + len(shown)
        return {**result, "content": shown, "chars": len(output), "next_offset": end if end < len(output) else None}

    def _observe_receipt(self, work, receipt_id, pending=None):
        path = "$.observed_command_receipts." + receipt_id
        self.store.write("""UPDATE work_items SET context=json_insert(context,?,1)
                            WHERE id=? AND json_extract(context,?) IS NULL""", (path, work["work_id"], path))
        if pending is not None and receipt_id in pending:
            pending.remove(receipt_id)

    def _live_start(self, request, work):
        if request["status"] != "succeeded" or not json.loads(request["receipt"] or "{}").get("running"):
            return False
        issued = json.loads(request["bindings"])["work"]
        for generation in {issued["generation"], work["generation"], work["generation"] - 1}:
            owner = _terminal_owner({**issued, "generation": generation}, request["policy_rev"])
            if any(item["session_id"] == request["id"] and item["running"] for item in self.terminals.list(owner)):
                return True
        return False

    def _propose(self, work, root, command, *, approval_reason="", pending=(), **options):
        invocation = WORK_TOOL_INVOCATION.get()
        session_key = "work:" + work["work_id"]
        environment = "environment_argv" in options
        operation = "environment" if environment else options.get("terminal_op", "command")
        bucket = _request_bucket(work, operation, options.get("session_id"), command)
        call = digest([work["session_id"], invocation if invocation is not None else new_id()])
        request_key = bucket + ":call:" + call
        alias_path = "$.command_call_receipts." + call
        args = {"root": str(root), "workspace": "fresh", "work": {**work, "command_call": call},
                "command": command, **options}
        policy = self.runtime.actions.policy()
        row = self.store.one("""SELECT json_extract(context,?) AS alias,
                            json_extract(context,'$.observed_command_receipts') AS observed,
                            json_extract(result,'$.command_receipts') AS received FROM work_items WHERE id=?""",
                             (alias_path, work["work_id"]))
        if row["alias"]:
            return self._receipt(work, root, row["alias"])
        # The same tool call keeps its receipt. A different tool call may rerun a finished command.
        if prior := self.store.one("SELECT id FROM actions WHERE request_key=?", (request_key,)):
            return self._receipt(work, root, prior["id"])
        handoff = set(pending or ()) | set(json.loads(row["received"] or "[]"))
        handoff.difference_update(json.loads(row["observed"] or "{}"))

        def previous_receipt():
            for request in _matching_requests(self.store, bucket, request_key):
                identifier = request["id"]
                received = identifier in handoff and request["status"] not in {"pending", "running"}
                if (received or _blocks_repeat(self.store, request, policy)
                        or operation == "start" and self._live_start(request, work)):
                    receipt = self._receipt(work, root, identifier)
                    if invocation is not None:
                        self.store.write("UPDATE work_items SET context=json_insert(context,?,?) WHERE id=?",
                                         (alias_path, identifier, work["work_id"]))
                    if received:
                        self._observe_receipt(work, identifier)
                    return receipt

        if previous := previous_receipt():
            return previous
        one_shot = operation in ("command", "environment")
        draft = digest(manifest(root, exclude=self.store.state_dir)) if one_shot else None

        def blocked_peer():
            if one_shot and (peer := _blocked_peer(self.store, work, _fingerprint(args), draft, policy)):
                issued = json.loads(peer["bindings"])["work"]
                previous = {"previous_status": peer["status"]}
                if (peer["policy_rev"] == policy["revision"] and issued["input_cut"] == work["input_cut"]
                        and issued.get("grant_identity") == work["grant_identity"]):
                    previous.update(previous_work_id=issued["work_id"], previous_receipt_id=peer["id"])
                if peer["status"] == "rejected":
                    return {"status": "previous_request_rejected", "execution_state": "not_run",
                            **previous, "next_step": "Respect the earlier decision and continue independent work."}
                return {"status": "previous_execution_unresolved", "execution_state": "not_run",
                        **previous, "next_step": "Ask the issuing assignment to check the receipt or use authorized job evidence."}

        if previous := blocked_peer():
            return previous
        if not isinstance(approval_reason, str):
            raise _argument_problem("command", "Invalid approval reason.", "Omit approval_reason or provide text.")
        requestable = policy["mode"] == "project_turbo"
        if environment:
            work_environment.check_input(self.runtime, options["environment_argv"], approval_reason)
            target = self.runtime.evaluator.contract(work["ticket_id"]).target
            requestable = work_environment.needs_approval(policy, work, target)
        if requestable and not approval_reason.strip():
            explanation = "This host command is outside the automatic project grant."
            if environment:
                explanation = ("This launcher may run on the workbench host outside the Codex draft sandbox."
                               if "codex_connection" in work and target["type"] != "ssh" else
                               "Additional commands in the ticket environment require separate authorization.")
            return {"status": "outside_grant", "code": "outside_grant",
                    "execution_state": "not_run", "requestable": True,
                    "error": explanation,
                    "next_step": "Use authorized draft operations, evaluation, or recorded evidence. "
                                 "If the original objective requires this exact command and no authorized "
                                 "alternative works, retry it with approval_reason explaining the impact."}
        try:
            action = self.runtime.request_approval(
                "run_command", args, request_key=request_key, role="ticket_" + work["role"],
                scope={"work": args["work"]}, origin=session_key,
                subject=(("在工单绑定环境中执行命令" if environment else "Run with host permissions in an isolated work copy")
                         + (f" · {approval_reason}" if approval_reason else "")))
        except (ValueError, PermissionError):
            prior = self.store.one("SELECT id FROM actions WHERE request_key=?", (request_key,))
            if prior:
                return self._receipt(work, root, prior["id"])
            if previous := previous_receipt() or blocked_peer():
                return previous
            raise
        return self._receipt(work, root, action["id"])

    def tools(self, actor):
        def adopt(work, root, revision, identifier=None):
            owner = _terminal_owner(work, revision)
            self.terminals.adopt(owner, lambda: digest(manifest(root, exclude=self.store.state_dir)),
                                 identifier=identifier)
            return owner

        def remember(receipt):
            pending = getattr(actor, "pending", None)
            if pending is not None and (identifier := receipt.get("receipt_id")):
                if receipt["status"] in {"pending", "running"} and identifier not in pending:
                    pending.append(identifier)
                elif receipt["status"] not in {"pending", "running"} and identifier in pending:
                    pending.remove(identifier)
            return receipt

        def submit(command, timeout, approval_reason, receipt_id, stream, offset, *, environment=False):
            if receipt_id is not None:
                if not isinstance(receipt_id, str) or not receipt_id.strip() or any(
                        option is not None for option in (command, timeout, approval_reason)):
                    raise _argument_problem("command", "Receipt lookup and command submission use different parameters.",
                                            "Pass receipt_id alone for status, or add stream and offset for saved output.")
                if (stream is not None and stream not in _STREAMS or offset is not None and
                        (stream is None or type(offset) is not int or offset < 0)):
                    raise _argument_problem("command", "Invalid command output page parameters.",
                                            "Set stream to stdout or stderr and use offset=0 or its returned next_offset.")
                work, root, revision = self._active(actor)
                receipt = self._receipt(work, root, receipt_id, stream=stream, offset=0 if offset is None else offset,
                                        policy_revision=revision, environment=environment)
                if "issuing_work_id" in receipt:
                    return receipt
                if receipt["status"] not in {"pending", "running"}:
                    self._observe_receipt(work, receipt_id, getattr(actor, "pending", None))
                if receipt.get("session_id") == receipt_id:
                    owner = adopt(work, root, revision, receipt_id)
                    receipt["terminal_available"] = any(item["session_id"] == receipt_id
                                                       for item in self.terminals.list(owner))
                return remember(receipt)
            options = {}
            if environment:
                options["environment_argv"] = command
                command = work_environment.display_command(command)
            if stream is not None or offset is not None or not isinstance(command, str) or not command.strip():
                raise _argument_problem("command", "Supply a nonempty command or one receipt_id.",
                                        "Submit with command, or query a previous receipt by receipt_id. Stream and offset are for queries.")
            if timeout is not None:
                try:
                    valid = type(timeout) in (int, float) and timeout > 0 and math.isfinite(timeout)
                except OverflowError:
                    valid = False
                if not valid:
                    raise _argument_problem("command", "Command timeout must be positive and finite.",
                                             "Use a positive number of seconds or omit timeout to use the ticket deadline.")
            work, root, _ = self._active(actor)
            if environment and getattr(actor, "codex_generation", None) is not None:
                work["codex_connection"] = connection_binding(self.store.state_dir)
                if actor.codex_generation != self.runtime.codex.generation:
                    raise PermissionError("The issuing Codex CLI connection changed.")
            if timeout is not None:
                options["timeout"] = timeout
            return remember(self._propose(work, root, command, **options, pending=getattr(actor, "pending", ()),
                                          approval_reason=approval_reason or ""))

        def run_command_tool(command=None, timeout=None, approval_reason=None, receipt_id=None, stream=None, offset=None):
            return submit(command, timeout, approval_reason, receipt_id, stream, offset)

        def run_in_environment(argv=None, timeout=None, approval_reason=None, receipt_id=None, stream=None, offset=None):
            if receipt_id is None and timeout is None:
                timeout = actor.contract.target.get("timeout", 300)
            return submit(argv, timeout, approval_reason, receipt_id, stream, offset, environment=True)

        def terminal(operation, command=None, session_id=None, text=None, wait_ms=800, approval_reason=""):
            if not isinstance(operation, str) or operation not in _TERMINAL_PARAMETERS:
                raise _argument_problem("terminal", "Unknown terminal operation.",
                                        "Use start, write, read, close or list.", allowed_operations=list(_TERMINAL_PARAMETERS))
            required = _TERMINAL_PARAMETERS[operation]
            supplied = {key: value for key, value in (("command", command), ("session_id", session_id), ("text", text))
                        if value is not None}
            if supplied.keys() != set(required) or any(not isinstance(value, str) or not value
                    or name != "text" and not value.strip() for name, value in supplied.items()):
                fields = " and ".join(required)
                step = f"Pass {fields} for {operation}. Omit the other terminal fields." if fields else (
                    "Call list without command, session_id or text.")
                raise _argument_problem("terminal", "Invalid arguments for this terminal operation.", step,
                                        required_fields=list(required))
            if type(wait_ms) is not int or not 0 <= wait_ms <= 5000:
                raise _argument_problem("terminal", "wait_ms must be an integer from 0 through 5000.",
                                        "Use a wait in milliseconds within that range, or omit wait_ms.")
            work, root, revision = self._active(actor)
            owner = _terminal_owner(work, revision)
            if operation == "write" and self.runtime.actions.policy()["mode"] != "unrestricted_turbo":
                return {"status": "terminal_input_needs_direct_authorization", "execution_state": "not_run",
                        "error": "This work can read the terminal. Interactive input needs direct host-command authorization.",
                        "next_step": "Use a separately approved one-time command for additional input."}
            if operation != "start":
                adopt(work, root, revision, session_id)
            if operation == "list":
                return {"sessions": self.terminals.list(owner)}
            if operation == "close":
                self.terminals.close(session_id, owner)
                return {"session_id": session_id, "closed": True}
            if operation == "read":
                receipt = self.terminals.exchange(session_id, owner, wait_ms,
                                                  allowed=lambda: self._active(actor)[2] == revision)
                return self._model_receipt(receipt, root)
            return remember(self._propose(work, root, command if operation == "start" else text,
                                          terminal_op=operation, session_id=session_id, wait_ms=wait_ms,
                                          approval_reason=approval_reason, pending=getattr(actor, "pending", ())))

        run_command_tool.__name__ = "run_command"
        result = [tool(run_command_tool,
                       "Run a one-time command on the workspace host from a private disposable copy. Host commands "
                       "use host permissions. Requires command authorization and cannot substitute for an evaluation. "
                       "The timeout is optional and the ticket deadline still applies. Projected private configuration "
                       "and unreadable sealed inputs are omitted. "
                       "If pending, continue independent work. Query the same receipt_id for the result. "
                       "For saved output pass receipt_id with stream=stdout or stderr and follow next_offset. "
                       "Do not supply command, timeout or approval_reason when querying a receipt. "
                       "If submission is uncertain, use the platform's job identifier to check it before resubmitting.",
                       command="string", timeout="number", approval_reason="string", receipt_id="string",
                       stream={"type": "string", "enum": list(_STREAMS)}, offset="integer")]
        if work_environment.available(getattr(getattr(actor, "contract", None), "target", {})):
            result.append(tool(run_in_environment,
                               "Run literal argv via this ticket's SSH or launcher on a disposable draft copy. "
                               "Returns output only, no package setup or evaluation credit. The target account or "
                               "configured launcher determines access. Never pass credentials. Optional timeout in seconds "
                               "(defaults to the target timeout or 300). "
                               "Query receipt_id alone for status, or add stream and offset for saved output.",
                               argv={"type": "array", "items": {"type": "string"}}, timeout="number",
                               approval_reason="string", receipt_id="string",
                               stream={"type": "string", "enum": list(_STREAMS)}, offset="integer"))
        if self.runtime.terminals is not None:
            result.append(tool(terminal,
                               "Use host pipes in an isolated work copy with start, write, read, close or list. "
                               "Start can wait for approval. Write requires direct command authorization in a live "
                               "session. Running describes the process. "
                               "Never send credentials. Use run_command with receipt_id to check an approval.",
                               ("operation",), operation="string", command="string", session_id="string",
                               text="string", wait_ms="integer", approval_reason="string"))
        return result

    def has_open_terminal(self, actor):
        if self.runtime.terminals is None or actor.read_only:
            return False
        owner = _terminal_owner(_work_scope(actor), None)
        # A new claim may not yet have loaded the execution grant of a pending handoff.
        return self.terminals.has_session(owner[:-3])

    def close_actor(self, actor):
        work = _work_scope(actor)
        self.terminals.cleanup(_terminal_owner(work, None)[:-1], preserve_handoff=True)

    def close(self):
        self.terminals.cleanup()
        # Let queued handlers record that authorization ended before they could start.
        self._commands.shutdown(wait=True, cancel_futures=False)


def execution_tools(actor):
    if getattr(actor, "read_only", False):
        return []
    return actor.runtime.work_execution.tools(actor)


def close_execution(actor):
    actor.runtime.work_execution.close_actor(actor)
