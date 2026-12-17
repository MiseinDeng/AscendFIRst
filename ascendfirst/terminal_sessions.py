"""Process sessions. Live process handles never enter the durable store."""
from dataclasses import dataclass
import re
import threading
import time

from .actions import ActionOutcome
from .agent import tool
from .feedback import ToolProblem
from .history import model_log
from .store import now
from .terminal import TerminalProcess


@dataclass
class Session:
    owner: tuple
    process: TerminalProcess
    directory: str
    snapshot: object
    turn: int
    touched: float
    revision: int = 0
    handoff_hash: str | None = None

    def close(self):
        self.process.close()
        if self.snapshot:
            self.snapshot.cleanup()


class TerminalSessions:
    def __init__(self, runtime):
        self.runtime = runtime
        self.lock = threading.RLock()
        self.sessions = {}
        self._completed = {}
        self.turn = None

    def begin(self, turn):
        with self.lock:
            if turn != self.turn:
                self.cleanup(all_sessions=True)
                self.turn = turn

    def schema(self):
        return tool(self.terminal,
                    "Keep a process within this turn in the default workspace or its own project copy. "
                    "Final answer closes it. "
                    "start: command (pipes). ssh: configured host alias, batch login. "
                    "write: text verbatim, include newline. read: poll or drain has_more. Use session_id for write/read/close. "
                    "Running describes the process, not completion of input. Never send credentials.",
                    ("operation",), operation={"type": "string", "enum": ["start", "ssh", "write", "read", "close", "list"]},
                    command="string", host="string", session_id="string", text="string", wait_ms="integer",
                    approval_reason="string")

    def _epoch(self):
        return self.runtime.store.get_setting("history.epoch:router", 0)

    def _owner(self, root, project):
        binding = self.runtime._working_binding(root)
        return (self._epoch(), self.runtime.actions.policy()["revision"], project,
                binding["root"], tuple(binding["root_identity"]))

    def _get(self, identifier, owner):
        entry = self.sessions.get(identifier)
        if not entry or entry.turn != self.turn or entry.owner != owner or entry.process.expired:
            raise ToolProblem("session_unavailable", "No terminal with this ID in this turn and workspace.",
                              "Use list to see current sessions. Prior turns are closed. No input was replayed.")
        return entry

    def terminal(self, operation, command=None, host=None, session_id=None, text=None, wait_ms=800, approval_reason=""):
        runtime = self.runtime
        if (threading.current_thread() is not runtime._chat_thread or not self.turn
                or runtime._chat_active != self.turn or runtime._closed):
            raise PermissionError("An active main chat is required.")
        required = {"start": {"command"}, "ssh": {"host"}, "write": {"session_id", "text"},
                    "read": {"session_id"}, "close": {"session_id"}, "list": set()}
        supplied = {k for k, v in (("host", host), ("command", command), ("session_id", session_id),
                                    ("text", text)) if v is not None}
        if operation not in required or supplied != required[operation]:
            raise ValueError("Required terminal fields for this operation: " +
                             ", ".join(sorted(required.get(operation, ()))) + ". Omit other inputs.")
        if type(wait_ms) is not int or not 0 <= wait_ms <= 5000:
            raise ValueError("wait_ms must be between 0 and 5000. Use read to poll again.")
        if operation == "ssh":
            if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", host):
                raise ValueError("Supply one OpenSSH host alias. Use start for another command.")
            command = f"ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 {host}"
            operation = "start"
        if operation == "write":
            command = text
        project = runtime.router.material_project
        root = str(runtime.router.material_root or runtime.default_root())
        owner = self._owner(root, project)
        with self.lock:
            if operation == "list":
                return {"sessions": [{"session_id": sid, "running": s.process.running} for sid, s in self.sessions.items()
                                     if s.owner == owner and not s.process.expired]}
            if operation != "start":
                entry = self._get(session_id, owner)
                if operation == "close":
                    self.sessions.pop(session_id).close()
                    return {"session_id": session_id, "closed": True}
                if operation == "read":
                    receipt = self._exchange(session_id, entry, "", wait_ms, runtime._chat_active)
                    # A start receipt may only say "running". Keep the eventual
                    # completion for this turn, without retaining terminal text.
                    if not entry.revision and not receipt["running"] and receipt["exit_code"] == 0:
                        self._completed[session_id] = (entry.owner, now())
                    for key in ("stdout", "stderr"):
                        receipt[key] = model_log(receipt[key], root, cwd=entry.directory)
                    return receipt
        params = {"root": root, "workspace": "copy", "command": command, "terminal_op": operation,
                  "session_id": session_id, "wait_ms": wait_ms, "terminal_project": project}
        return {"approval": runtime.request_approval("run_command", params, subject=approval_reason,
                                                    scope={"terminal": True, "project_id": project})}

    def completed_at(self, identifier, turn, root, project):
        with self.lock:
            result = self._completed.get(identifier)
            if self.turn == turn and result and result[0] == self._owner(root, project):
                return result[1]
        return None

    def binding(self, root, project, operation, identifier, wait_ms):
        if type(wait_ms) is not int or not 0 <= wait_ms <= 5000:
            raise ValueError("Invalid terminal wait.")
        if project is None:
            if root != str(self.runtime.default_workspace):
                raise ValueError("Terminal workspace changed.")
        elif self.runtime._project(project)["root"] != root:
            raise ValueError("Terminal project changed.")
        owner = self._owner(root, project)
        result = {"terminal_epoch": owner[0], "terminal_op": operation, "terminal_project": project}
        with self.lock:
            if not self.turn:
                raise ValueError("The terminal turn has ended.")
            result["terminal_turn"] = self.turn
            if operation == "write":
                result["session_id"] = identifier
                result["input_revision"] = self._get(identifier, owner).revision
            elif operation != "start" or identifier is not None:
                raise ValueError("Start a new terminal or write to an existing session.")
        return result

    def _exchange(self, sid, entry, text, wait_ms, turn):
        entry.turn = turn
        entry.touched = time.monotonic()
        result = entry.process.exchange(text, wait_ms, page_bytes=2048)
        for key in ("stdout", "stderr"):
            result[key] = self.runtime._redact(result[key])
        if not result["running"] and not result.get("has_more"):
            self.sessions.pop(sid).close()
        return {**result, "session_id": sid}

    def execute(self, args, action):
        runtime = self.runtime
        auth = action["bindings"]["_authority"]
        scope = auth.get("scope", {})
        turn = scope.get("turn_id")
        root, project = args["root"], args["terminal_project"]
        with self.lock:
            try:
                if (auth["role"] != "main_chat" or not scope.get("terminal") or not turn or self.turn != turn
                        or scope.get("project_id") != project or runtime._closed):
                    raise ValueError("Missing foreground terminal grant.")
                runtime._assert_bound(action, runtime._command_binding(**args))
                owner = self._owner(root, project)
                # The last executed topic can have a lower ID after reordering.
                # A more recently submitted pending topic still revokes the grant.
                latest = runtime.store.one("""SELECT t.id, json_extract(t.context,'$.user_stopped') AS stopped,
                    EXISTS (SELECT 1 FROM turns pending WHERE pending.epoch=t.epoch AND pending.status='pending'
                        AND pending.id>t.id AND json_extract(pending.context,'$.scope')='router'
                        AND json_extract(pending.context,'$.origin')='user') AS newer_pending
                    FROM messages m JOIN turns t ON t.id=m.turn_id WHERE t.epoch=? AND m.role='user'
                    AND json_extract(t.context,'$.scope')='router' AND json_extract(t.context,'$.origin')='user'
                    ORDER BY m.seq DESC LIMIT 1""", (owner[0],))
                if (owner[1] != action["policy_rev"] or not latest or latest["id"] != turn or latest["stopped"]
                        or latest["newer_pending"]):
                    raise ValueError("The authorizing turn or policy changed. No input was sent.")
                if args["terminal_op"] == "start":
                    if len(self.sessions) >= 4:
                        raise ValueError("Four sessions are already open. Close an unused session first.")
                    sid = action["id"]
                    snapshot = runtime._new_copy(root) if project else None
                    try:
                        cwd = str(runtime._copy_source(snapshot) if snapshot else runtime._default_directory())
                        process = TerminalProcess(args["command"], cwd)
                    except BaseException:
                        if snapshot:
                            snapshot.cleanup()
                        raise
                    self.sessions[sid] = entry = Session(owner, process, cwd, snapshot, turn, time.monotonic())
                    text = ""
                else:
                    sid = args["session_id"]
                    entry = self._get(sid, owner)
                    entry.revision += 1
                    text = args["command"]
            except (KeyError, OSError, TypeError, ValueError) as exc:
                return ActionOutcome("failed", {"error": runtime._redact(str(exc)), "started": False})
            try:
                result = self._exchange(sid, entry, text, args["wait_ms"], turn)
            except (BufferError, ValueError, BrokenPipeError) as exc:
                return ActionOutcome("failed", {"session_id": sid, "error": runtime._redact(str(exc))})
            receipt = {**result, "workspace": "copy" if entry.snapshot else "default",
                       "working_directory": entry.directory}
            if args["terminal_op"] == "start":
                receipt.update(process_lifetime="main_chat_turn",
                               files="private_process_copy" if entry.snapshot else "persistent_default_workspace")
            return ActionOutcome("succeeded" if result["running"] or result["exit_code"] == 0 else "failed", receipt)

    def cleanup(self, *, all_sessions=False, turn=None):
        policy = self.runtime.actions.policy()["revision"]
        epoch = self._epoch()
        with self.lock:
            if all_sessions or self.turn == turn:
                self.turn = None
                self._completed.clear()
            for sid, entry in list(self.sessions.items()):
                if (all_sessions or turn == entry.turn or entry.owner[:2] != (epoch, policy)
                        or entry.process.expired or time.monotonic() - entry.touched >= 1800):
                    self.sessions.pop(sid).close()


class WorkTerminalSessions:
    """Pipes owned by one work session and closed when its authorization ends."""

    def __init__(self):
        self._lock = threading.RLock()
        self._sessions = {}

    def _entry(self, identifier, owner):
        entry = self._sessions.get(identifier)
        if entry is None or entry.owner != owner or entry.process.expired:
            raise ToolProblem("session_unavailable", "No live terminal in this work session.",
                              "Check the original receipt or job before starting a new process.")
        return entry

    def revision(self, identifier, owner):
        with self._lock:
            return self._entry(identifier, owner).revision

    def start(self, identifier, owner, command, cwd, snapshot, *, allowed, handoff_hash=None):
        with self._lock:
            if sum(entry.owner == owner for entry in self._sessions.values()) >= 4:
                raise ValueError("Four terminals are already open in this work session.")
            if not allowed(owner, handoff_hash is not None):
                raise PermissionError("Terminal authorization changed before launch.")
            process = TerminalProcess(command, str(cwd))
            entry = Session(owner, process, str(cwd), snapshot, None, time.monotonic(), handoff_hash=handoff_hash)
            self._sessions[identifier] = entry
        threading.Thread(target=self._watch, args=(identifier, entry, allowed),
                         name="ascendfirst-work-terminal", daemon=True).start()

    def _watch(self, identifier, entry, allowed):
        while True:
            with self._lock:
                if self._sessions.get(identifier) is not entry:
                    return
                if entry.process.expired or not allowed(entry.owner, entry.handoff_hash is not None):
                    self._sessions.pop(identifier)
                    break
            time.sleep(0.25)
        entry.close()

    def adopt(self, owner, draft_hash, *, identifier=None):
        with self._lock:
            candidates = [(sid, entry) for sid, entry in self._sessions.items()
                          if entry.handoff_hash is not None and entry.owner[:-2] == owner[:-2]
                          and entry.owner[-1] == owner[-1] and owner[-2] in (entry.owner[-2], entry.owner[-2] + 1)
                          and (identifier is None or sid == identifier)]
        if not candidates:
            return
        current = draft_hash()
        discarded = []
        with self._lock:
            for sid, entry in candidates:
                if self._sessions.get(sid) is not entry or entry.handoff_hash is None:
                    continue
                if entry.handoff_hash == current:
                    entry.owner = owner
                    entry.handoff_hash = None
                else:
                    discarded.append(self._sessions.pop(sid))
        for entry in discarded:
            entry.close()

    def exchange(self, identifier, owner, wait_ms, *, text="", revision=None, allowed):
        with self._lock:
            entry = self._entry(identifier, owner)
            if not allowed():
                raise PermissionError("Terminal authorization changed before exchange.")
            if text:
                if entry.revision != revision:
                    raise ValueError("Terminal input revision changed. No input was sent.")
                entry.revision += 1
            result = entry.process.exchange(text, wait_ms, page_bytes=2048)
            if not result["running"] and not result.get("has_more"):
                self._sessions.pop(identifier).close()
            return {**result, "session_id": identifier, "working_directory": entry.directory}

    def list(self, owner):
        with self._lock:
            return [{"session_id": identifier, "running": entry.process.running}
                    for identifier, entry in self._sessions.items() if entry.owner == owner and not entry.process.expired]

    def has_session(self, owner_prefix):
        with self._lock:
            return any(entry.owner[:len(owner_prefix)] == owner_prefix and not entry.process.expired
                       for entry in self._sessions.values())

    def close(self, identifier, owner):
        with self._lock:
            entry = self._entry(identifier, owner)
            self._sessions.pop(identifier)
        entry.close()

    def cleanup(self, owner_prefix=(), *, preserve_handoff=False):
        with self._lock:
            entries = [self._sessions.pop(identifier) for identifier, entry in list(self._sessions.items())
                       if entry.owner[:len(owner_prefix)] == owner_prefix
                       and (not preserve_handoff or entry.handoff_hash is None)]
        for entry in entries:
            entry.close()

    def discard(self, identifier, owner):
        with self._lock:
            entry = self._sessions.get(identifier)
            if entry is None or entry.owner != owner:
                return
            self._sessions.pop(identifier)
        entry.close()
