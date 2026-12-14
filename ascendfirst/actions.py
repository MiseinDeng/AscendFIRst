"""Durable approvals, operation permissions, and frozen evaluation grants."""

import hashlib
import json
import math
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from .budget import TOTALS, allowance, fits, remaining_budget
from .feedback import ToolProblem
from .store import decode, encode, new_id, now


class ActionConflict(ValueError):
    status_code = 409


@dataclass(frozen=True)
class ActionOutcome:
    status: str
    receipt: object


def _digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _file_digest(path):
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f"File binding no longer resolves to the approved path: {path}")
    try:
        with path.open("rb") as source:
            digest = hashlib.sha256()
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
            return digest.hexdigest()
    except FileNotFoundError:
        return None


def file_write_binding(path, target_bytes):
    path = Path(path).absolute()
    return {"path": str(path), "before": _file_digest(path), "after": hashlib.sha256(target_bytes).hexdigest()}


def _root_identity(root):
    path = Path(root).resolve(strict=True)
    if not path.is_dir():
        raise ValueError(f"Invalid project root: {path}")
    info = path.stat()
    return {"path": str(path), "device": info.st_dev, "inode": info.st_ino}


def _budget(value):
    if not isinstance(value, dict) or any(not isinstance(key, str) or not key or
            type(amount) not in (int, float) or amount < 0 or
            (isinstance(amount, float) and not math.isfinite(amount)) for key, amount in value.items()):
        raise ValueError("A budget must map names to nonnegative finite quantities")
    return dict(value)


@dataclass(frozen=True)
class ExecutionGrant:
    project_root_identity: dict
    contract_digest: str
    ordered_stages_digest: str
    target_digest: str
    trusted_execution_manifest: dict
    baseline_source_hash: str
    writable_policy_digest: str
    evaluation_protocol_digest: str
    budget_grant: dict
    source_manifest: dict
    contract: dict

    @classmethod
    def freeze(cls, contract, budget_grant, exclude=None):
        from .eval import contract_document_digest, manifest, source_identity

        identity = _root_identity(contract.root)
        if exclude is not None and Path(identity["path"]).is_relative_to(Path(exclude).resolve()):
            raise ValueError("An execution grant cannot cover private workspace state")
        source = manifest(contract.root, exclude=exclude)
        trusted = {path: entry for path, entry in source.items() if not contract.allows(path)}
        specification = json.loads(encode(contract.as_dict()))
        target = specification["target"]
        protocol = {key: value for key, value in specification.items() if key not in {
            "root", "name", "target", "stages", "writable"}}
        budget = _budget(budget_grant)
        return cls(identity, contract_document_digest(contract), _digest(list(contract.stages.items())),
                   _digest(target), trusted, source_identity(source), _digest([specification["writable"], contract.trusted]),
                   _digest(protocol), budget, source, specification)

    def as_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        # Detach the reconstructed grant from database DTOs or other caller-owned objects.
        return cls(**json.loads(encode(data)))

    def revalidate(self, contract, exclude=None, *, check_baseline=True):
        actual = self.freeze(contract, self.budget_grant, exclude=exclude)
        for key in ("project_root_identity", "contract_digest", "ordered_stages_digest", "target_digest",
                    "writable_policy_digest", "evaluation_protocol_digest", "trusted_execution_manifest"):
            if getattr(self, key) != getattr(actual, key):
                raise ActionConflict(f"Execution grant binding changed: {key}")
        if check_baseline and actual.baseline_source_hash != self.baseline_source_hash:
            raise ActionConflict("Execution grant baseline source changed")

    def validate_overlay(self, candidate_manifest, contract):
        changed = {path for path in self.source_manifest.keys() | candidate_manifest.keys()
                   if self.source_manifest.get(path) != candidate_manifest.get(path)}
        if any(path in self.trusted_execution_manifest or not contract.allows(path) for path in changed):
            raise ActionConflict("Candidate changes protected execution material")


# Ordered by model operation type. User UI actions have a separate trusted entry point.
MODES = ("confirm", "project_turbo", "unrestricted_turbo")
READ = {"list_files", "read_file", "search_files", "read_skill", "read_knowledge", "read_ticket",
        "list_tickets", "read_memory", "search_memory", "read_history", "search_history", "list_projects"}
FILES = {"list_files", "read_file", "search_files", "write_file", "edit_file"}
WRITE = {"write_file", "edit_file"}
RESUME = {"resume_ticket", "restart_ticket", "steer_ticket"}
MEMORY_CONFIRM = {"pin_memory", "delete_memory", "overwrite_user_memory"}
CONTROL = {"set_policy", "set_approval_mode", "set_roots", "read_secrets", "write_secrets",
           "write_state", "select_champion", "write_approval"}
OTHER = {"save_contract", "create_ticket", "pause_ticket", "stop_ticket", "run_eval", "run_command",
         "create_memory", "update_memory", "workspace"}
KINDS = READ | WRITE | RESUME | MEMORY_CONFIRM | OTHER
ROLES = {"main_chat", "side_chat", "general_coder", "ticket_planner", "ticket_coder"}
_POLICY = "approval_policy"


def _within(path, root):
    return path is not None and root is not None and path.is_relative_to(root)


def _path(value):
    return None if value is None else Path(value).expanduser().resolve()


def _decision(kind, role, caller_role, scope, bindings, policy, state_dir, registered):
    if kind not in KINDS or kind in CONTROL:
        return "deny"
    if kind == "workspace" and role not in {"main_chat", "user"}:
        return "deny"
    if role == "general_coder":
        if caller_role not in ROLES - {"general_coder"}:
            return "deny"
        role = caller_role
    root, path = _path(bindings.get("root")), _path(bindings.get("path"))
    resource = path or root
    if ((kind in FILES and resource is None) or (kind in WRITE and path is None) or
            (kind in {"run_command", "save_contract"} and root is None)):
        return "deny"
    managed = (role == "main_chat" and scope.get("turn_id") and scope.get("default_workspace") is True
               and bindings.get("default_workspace") is True
               and root == state_dir / "workspaces" / "default"
               and (kind == "write_file" or kind == "run_command" and bindings.get("workspace") == "copy"))
    if _within(resource, state_dir) and role != "ticket_coder" and not managed:
        return "deny"
    if path and root and not _within(path, root):
        return "deny"
    project = managed or any(_within(resource, allowed) for allowed in registered | set(map(Path, policy["roots"])))
    mounted = any(_within(resource, Path(allowed)) for allowed in policy["mounts"])
    if role in {"side_chat", "ticket_planner"}:
        return "allow" if kind in READ and (kind not in FILES or project or mounted) else "deny"
    if role == "ticket_coder":
        draft = _path(scope.get("draft_root"))
        same_attempt = bool(scope.get("ticket_id") and type(scope.get("attempt_no")) is int
                            and scope["attempt_no"] > 0 and all(scope.get(key) == bindings.get(key)
                                for key in ("ticket_id", "attempt_no")))
        if kind == "run_eval":
            return "allow" if bindings.get("valid_grant") is True and same_attempt else "deny"
        if kind in FILES:
            if not _within(resource, draft):
                return "deny"
            if kind in WRITE:
                if ("attempt_no" in bindings or "ticket_id" in bindings) and not same_attempt:
                    return "deny"
                if bindings.get("draft_writable") is not True or bindings.get("protected"):
                    return "deny"
            return "allow"
        return "allow" if kind in READ - {"list_projects", "list_tickets"} else "deny"
    if role not in {"main_chat", "user"}:
        return "deny"
    if role == "user":
        return "allow"
    mode = policy["mode"]
    turbo = mode == "unrestricted_turbo"
    if kind in READ:
        return "allow" if kind not in FILES or project or mounted or turbo else "confirm"
    if kind == "run_eval":
        return "allow" if bindings.get("valid_grant") is True else "deny"
    if kind in {"pause_ticket", "stop_ticket"}:
        return "allow"
    if kind == "workspace":
        op = bindings.get("operation")
        within_grant = op == "replan" and bindings.get("valid_grant") is True
        return "allow" if mode != "confirm" and (within_grant or op == "freeze_delivery") else "confirm"
    if kind in MEMORY_CONFIRM or (kind == "update_memory" and bindings.get("user_owned")):
        return "confirm"
    if kind == "update_memory" and bindings.get("version_checked") is not True:
        return "deny"
    if kind == "steer_ticket" and bindings.get("handoff_review"):
        return "confirm"
    if kind in RESUME:
        return "allow" if turbo or mode == "project_turbo" and bindings.get("valid_grant") is True else "confirm"
    if kind == "create_ticket":
        if bindings.get("contract_source") == "inline":
            return "confirm"
        allowed = bindings.get("valid_grant") is True
        request = bindings.get("budget_grant", {})
        if turbo and fits(request, allowance({}, policy["budget_grant"], request)):
            allowed = True
        return "allow" if mode != "confirm" and allowed else "confirm"
    if kind in {"run_command", "save_contract"}:
        return "allow" if turbo else "confirm"
    ordinary = kind in {"create_memory", "update_memory"} or project and not bindings.get("protected")
    return "allow" if turbo or mode == "project_turbo" and ordinary else "confirm"


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _string(value):
    return isinstance(value, str)


def _integer(value):
    return type(value) is int and value > 0


def _originals(value):
    if not isinstance(value, list) or not value or not all(
            isinstance(row, dict) and row.keys() == {"id", "content"}
            and _integer(row["id"]) and _text(row["content"]) for row in value):
        return False
    ids = [row["id"] for row in value]
    return ids == sorted(set(ids))


_MEMORY_FIELDS = {"body": _string, "topic": _text, "scope": _text, "title": _text,
                  "anchors": lambda value: isinstance(value, list) and all(_text(item) for item in value),
                  "conditions": lambda value: isinstance(value, dict),
                  "evidence_refs": lambda value: isinstance(value, list)}
_MEMORY_VERSION = {"card_id": _text, "expected_version": _integer}
_FIELDS = {
    "workspace": ({"operation": _text, "params": lambda value: isinstance(value, dict)}, {}),
    "run_command": ({"root": _text, "command": _text}, {"workspace": lambda value: value in ("copy", "fresh", "project"),
                    "timeout": lambda value: type(value) in (int, float)
                    and value > 0, "runner_path": _text, "runner_content": lambda value: isinstance(value, str)}),
    "save_contract": ({"root": _text, "contract": lambda value: isinstance(value, dict)}, {"name": _text}),
    "create_ticket": ({"goal": _text}, {"project_id": _text, "root": _text,
                      "contract": lambda value: isinstance(value, dict),
                      "options": lambda value: isinstance(value, dict), "originals": _originals}),
    "steer_ticket": ({"ticket_id": _text, "message": _text},
                     {"originals": _originals, "changes": lambda value: isinstance(value, dict)}),
    "pause_ticket": ({"ticket_id": _text}, {}), "stop_ticket": ({"ticket_id": _text}, {}),
    "resume_ticket": ({"ticket_id": _text}, {}), "restart_ticket": ({"ticket_id": _text}, {}),
    "list_files": ({"root": _text}, {"path": _text, "limit": _integer,
                                   "offset": lambda value: type(value) is int and value >= 0}),
    "read_file": ({"root": _text, "path": _text}, {"start_line": _integer, "end_line": _integer}),
    "search_files": ({"root": _text, "query": _text}, {"path": _text, "limit": _integer}),
    "write_file": ({"path": _text, "content": _string}, {"root": _text}),
    "edit_file": ({"path": _text, "replacement": _string},
                  {"root": _text, "anchor": _text, "start_line": _integer, "end_line": _integer}),
    "run_eval": ({}, {"ticket_id": _text, "attempt_no": _integer,
                     "paired_with": lambda value: value in ("baseline", "champion")}),
    "create_memory": ({"body": _string, "topic": _text}, _MEMORY_FIELDS),
    "update_memory": (_MEMORY_VERSION, _MEMORY_FIELDS),
    "overwrite_user_memory": (_MEMORY_VERSION, _MEMORY_FIELDS),
    "pin_memory": ({**_MEMORY_VERSION, "pinned": lambda value: type(value) is bool}, {}),
    "delete_memory": (_MEMORY_VERSION, {}),
}


def _validate_params(kind, arguments):
    if not isinstance(arguments, dict):
        raise ValueError("Action parameters must be an object")
    fields = _FIELDS.get(kind)
    if fields is not None:
        required, optional = fields
        if not required.keys() <= arguments.keys() <= required.keys() | optional.keys():
            raise ValueError(f"Unexpected or missing {kind} parameters")
        for key, check in (required | optional).items():
            if key in arguments and (arguments[key] is not None or key in required) and not check(arguments[key]):
                raise ValueError(f"Invalid {kind} parameter: {key}")
    if kind == "run_command":
        if (arguments.get("runner_path") is None) != (arguments.get("runner_content") is None):
            raise ValueError("A custom runner needs both a path and content")
        arguments = {**arguments, "workspace": arguments.get("workspace") or "copy"}
    if kind == "create_ticket":
        source = arguments.keys() & {"project_id", "root", "contract"}
        saved = source == {"project_id"} and _text(arguments["project_id"])
        inline = (source == {"root", "contract"} and _text(arguments["root"])
                  and isinstance(arguments["contract"], dict))
        if not (saved or inline):
            raise ValueError("Supply either project_id or root with contract")
    if kind == "edit_file":
        anchor, start, end = (arguments.get(key) for key in ("anchor", "start_line", "end_line"))
        if not (anchor is not None and start is None and end is None or
                anchor is None and start is not None and end is not None and start <= end):
            raise ValueError("An edit requires an exact anchor or an ordered line range")
    if kind in {"save_contract", "create_ticket"} and "contract" in arguments:
        from .stages import contract_stages

        contract = dict(arguments["contract"])
        contract["stages"] = contract_stages(contract)
        contract.pop("python_check", None)
        arguments = {**arguments, "contract": contract}
    # Validate JSON-serializability, disallow nonfinite numbers, and isolate caller mutation.
    return json.loads(encode(arguments))


def _row(row):
    if row is None:
        return None
    row = decode(dict(row), ("params", "bindings"))
    if row["receipt"] is not None:
        row["receipt"] = json.loads(row["receipt"])
    return row


def _same_request(action, digest):
    if action["digest"] != digest:
        raise ActionConflict("Request key already belongs to different action parameters")
    return action




class ActionService:
    def __init__(self, store, *, on_expire=None):
        self.store = store
        self._on_expire = on_expire
        self._handlers = {}
        self._closed_sides = set()
        self._side_lock = threading.RLock()

    def register(self, kind, validator, handler, recovery=None):
        if kind not in KINDS or kind in self._handlers or not callable(validator) or not callable(handler):
            raise ValueError(f"Invalid action registration: {kind}")
        self._handlers[kind] = (validator, handler, recovery)

    def policy(self, db=None):
        saved = self.store.get_setting_record(_POLICY, db=db)
        if saved is None:
            return {"mode": "project_turbo", "roots": [], "mounts": [], "budget_grant": {}, "revision": 0}
        return {**saved["value"], "revision": saved["version"]}

    def set_policy(self, mode, roots=(), mounts=(), budget_grant=None, *, expected_version):
        if mode not in MODES:
            raise ValueError("Unknown approval mode")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("Approval policy requires a nonnegative expected_version")
        if not isinstance(roots, (tuple, list)) or not isinstance(mounts, (tuple, list)):
            raise ValueError("Approved roots and mounts must be arrays")
        if any(not isinstance(root, Path) and not _text(root) for root in (*roots, *mounts)):
            raise ValueError("An approved root or mount must be a path")
        policy = {"mode": mode, "roots": [str(_path(root)) for root in roots],
                  "mounts": [str(_path(root)) for root in mounts], "budget_grant": _budget(budget_grant or {})}
        revision = self.store.set_setting(_POLICY, policy, expected_version=expected_version)
        if revision is None:
            raise ActionConflict("Approval policy changed")
        return {**policy, "revision": revision}

    def _permission(self, db, kind, authority, bindings, policy, *, explain=False):
        roots = {Path(row["root"]).resolve() for row in db.execute("SELECT root FROM projects WHERE archived=0")}
        scope = authority.get("scope", {})
        decision = _decision(kind, authority["role"], authority.get("caller_role"), scope,
                             bindings, policy, self.store.state_dir, roots)
        if (decision == "confirm" and kind == "workspace" and authority["role"] == "main_chat"
                and policy["mode"] == "unrestricted_turbo" and bindings.get("operation") == "bind_target"):
            from .workspace_targets import reuses_saved_execution_target

            if reuses_saved_execution_target(self.store, bindings, db=db):
                return "allow"
        if (decision == "allow" and kind == "write_file" and scope.get("confirm_overwrite")
                and bindings["file_change"]["before"] is not None):
            return "confirm"
        if kind == "create_ticket" and authority["role"] == "main_chat" and decision != "deny":
            request = bindings.get("budget_grant", {})
            ceiling = bindings.get("budget_ceiling", {})
            if any(key not in request or request[key] > amount for key, amount in ceiling.items()):
                if explain and policy["mode"] != "confirm":
                    raise ToolProblem("outside_grant", "The requested ticket budget exceeds the current allowance.",
                                      "Use the configured budget, or supply approval_reason to request additional resources.",
                                      available={"budget": bindings["project_budget"]})
                return "confirm"
        if (kind == "create_ticket" and authority["role"] == "main_chat" and decision != "deny"
                and bindings.get("unattributed_targets")):
            if explain and policy["mode"] != "confirm":
                raise ToolProblem("outside_grant", "The added acceptance terms could not be tied to the selected user instruction.",
                                  "Continue within the original goal and project checks. Put proposed terms in the research "
                                  "brief, quote a complete clause naming the contract metric, or use approval_reason to confirm them.",
                                  criteria=bindings["unattributed_targets"])
            return "confirm"
        if (kind == "create_ticket" and policy["mode"] == "project_turbo"
                and authority["role"] == "main_chat" and scope.get("turn_id")):
            # A different set of options can change the request digest, but it
            # cannot renew the same turn's resources. Use the issued grants,
            # since a paused ticket may still consume its entire allocation.
            cap = bindings["project_budget"]
            issued = {}
            grants = []
            extended = bindings.get("extended", False)
            for row in db.execute("""SELECT coalesce(t.id,a.id) AS id,coalesce(t.status,a.status) AS status,
                    json_extract(a.bindings,'$.budget_grant') AS budget,json_extract(a.bindings,'$.extended') AS extended
                    FROM actions a LEFT JOIN tickets t ON t.grant_id=a.id WHERE a.kind='create_ticket'
                    AND (a.status='running' OR t.id IS NOT NULL)
                    AND coalesce(t.project_id,json_extract(a.bindings,'$.project_id'))=?
                    AND json_extract(a.bindings,'$._authority.scope.turn_id')=?""",
                    (bindings.get("project_id"), scope["turn_id"])):
                issued[row["id"]] = row["status"]
                grants.append(json.loads(row["budget"]))
                extended = extended or row["extended"]
            remaining = remaining_budget(cap, grants)
            # An open-ended mandate belongs to one ticket. A changed tool request
            # must not spawn an independent copy of that mandate.
            if issued and (extended or not TOTALS.intersection(remaining) or not fits(bindings["budget_grant"], remaining)):
                if explain:
                    raise ToolProblem("outside_grant", "This turn has already allocated its project budget.",
                                      "No new ticket was created. Continue on the existing ticket or request an "
                                      "additional allocation with approval_reason.",
                                      available={"tickets": issued, "budget": remaining})
                return "confirm"
        delegated = authority["role"] == "general_coder" and authority.get("caller_role") == "main_chat"
        if (decision != "confirm" or policy["mode"] == "confirm"
                or not (authority["role"] == "main_chat" or delegated and kind == "run_command")
                or kind not in {"run_command", "create_ticket"} or not scope.get("turn_id")):
            return decision
        # A project on the shelf does not authorize a different conversation.
        # Resolve the live selection again when claiming the action.
        epoch = self.store.get_setting("history.epoch:router", 0, db=db)
        active = db.execute("""SELECT t.id,t.status,p.id AS project_id,p.root,
            json_type(t.context,'$.effective_project_id')='null' AS unbound,
            json_extract(t.context,'$.model_id') AS model_id FROM turns t LEFT JOIN projects p
            ON p.id=json_extract(t.context,'$.effective_project_id') AND p.archived=0
            WHERE t.epoch=? AND json_extract(t.context,'$.scope')='router'
            ORDER BY t.id DESC LIMIT 1""", (epoch,)).fetchone()
        if (not active or active["status"] != "running" or active["id"] != scope["turn_id"]
                or not (active["root"] == bindings.get("root") or
                        active["unbound"] and bindings.get("default_workspace") is True)
                or delegated and active["project_id"] != scope.get("project_id")):
            return decision
        if kind == "run_command":
            if bindings.get("workspace") in {"copy", "fresh"}:
                return "allow"
            reason = "In-place execution can modify the user's original files."
            available = {"copy": "current experiment", "fresh": "disposable copy of the original project"}
        else:
            cap = bindings["project_budget"]
            available = {"budget": cap}
            if bindings.get("project_id") != active["project_id"] or active["id"] not in bindings.get("original_turns", ()):
                reason = "The proposed ticket does not include the active project and current user message."
            elif not bindings.get("project_execution"):
                reason = "The requested execution target or dependencies exceed this project's authorization."
            elif bindings.get("model_id") != active["model_id"]:
                reason = "The ticket would use a different model than the current conversation."
            elif not fits(bindings["budget_grant"], cap, extended=bindings.get("extended", False)):
                reason = "The requested ticket budget exceeds the current allowance."
            else:
                return "allow"
        if explain and policy["mode"] == "project_turbo":
            raise ToolProblem("outside_grant", reason,
                              "No action or approval was sent. Use the available scope, or supply approval_reason "
                              "to ask the user for the additional permission.", available=available)
        return decision

    def _validator(self, kind, arguments):
        validator = self._handlers[kind][0]
        bindings = validator(_validate_params(kind, arguments))
        if not isinstance(bindings, dict) or "_authority" in bindings:
            raise ValueError("Action validator must return resource bindings")
        return json.loads(encode(bindings))

    def get(self, action_id):
        return _row(self.store.one("SELECT * FROM actions WHERE id=?", (action_id,)))

    def list(self, status=None):
        if status is None:
            return [_row(row) for row in self.store.query("SELECT * FROM actions ORDER BY created_at,id")]
        return [_row(row) for row in self.store.query(
            "SELECT * FROM actions WHERE status=? ORDER BY created_at,id", (status,))]

    def propose(self, kind, arguments, *, request_key=None, origin="main", role="main_chat", subject="",
                require_confirmation=False, caller_role=None, scope=None):
        if role not in ROLES or not _text(origin) or origin == "control_plane":
            raise PermissionError("Invalid model action authority")
        if caller_role is not None and role != "general_coder":
            raise PermissionError("Only a delegated Coder takes a caller role")
        if (role == "side_chat" or caller_role == "side_chat") != origin.startswith("side:"):
            raise PermissionError("A side chat requires its own action scope")
        if origin.startswith("side:") and not _text(origin.removeprefix("side:")):
            raise ValueError("A side session ID is required")
        authority = {"role": role, "caller_role": caller_role, "scope": scope or {}}
        return self._propose(kind, arguments, request_key, origin, subject, require_confirmation, authority)

    def propose_trusted(self, kind, arguments, *, request_key=None, subject=""):
        return self._propose(kind, arguments, request_key, "control_plane", subject, False, {"role": "user"})

    def create_action(self, kind, arguments, **authority):
        return self.propose(kind, arguments, require_confirmation=True, **authority)

    def _propose(self, kind, arguments, request_key, origin, subject, require_confirmation, authority):
        if kind not in self._handlers:
            raise PermissionError(f"Action is unavailable: {kind}")
        if not isinstance(subject, str) or not _text(origin) or request_key is not None and not _text(request_key):
            raise ValueError("Invalid action identity")
        params = _validate_params(kind, arguments)
        canonical = dict(params)
        if kind in {"save_contract", "create_ticket"} and "contract" in params:
            canonical["contract"] = {**params["contract"], "stages": list(params["contract"]["stages"].items())}
        digest = _digest([kind, origin, subject, authority, canonical])
        coalesce_pending = request_key is None and authority.get("scope", {}).get("turn_id")
        # Polling the ticket or paging out the initial receipt must not reissue
        # the same funded job. The authority includes the originating chat turn.
        if not request_key and kind == "create_ticket" and authority.get("scope", {}).get("turn_id"):
            request_key = "handoff-" + digest
        request_key = request_key or new_id()
        existing = _row(self.store.one("SELECT * FROM actions WHERE request_key=?", (request_key,)))
        if existing is not None:
            return _same_request(existing, digest)
        bindings = self._validator(kind, params)
        action_id, stamp = new_id(), now()
        with self._side_lock, self.store.transaction() as db:
            existing = _row(db.execute("SELECT * FROM actions WHERE request_key=?", (request_key,)).fetchone())
            if existing is not None:
                return _same_request(existing, digest)
            if origin in self._closed_sides:
                raise ActionConflict("The side chat has closed")
            policy = self.policy(db)
            permission = self._permission(db, kind, authority, bindings, policy,
                                          explain=not require_confirmation and not subject.strip())
            if permission == "deny":
                raise PermissionError(f"Action is outside the {authority['role']} permission scope: {kind}")
            # A continuing chat may ask again before a decision. Only coalesce
            # an outstanding request after rechecking its policy and bindings.
            if coalesce_pending and (permission != "allow" or require_confirmation):
                for row in db.execute("""SELECT * FROM actions WHERE status='pending'
                                         AND digest=? AND policy_rev=?""", (digest, policy["revision"])):
                    pending = _row(row)
                    if pending["bindings"] == {**bindings, "_authority": authority}:
                        return pending
            db.execute("INSERT INTO actions (id,request_key,digest,origin,kind,subject,params,bindings,policy_rev,"
                       "status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
                       (action_id, request_key, digest, origin, kind, subject, encode(params),
                        encode({**bindings, "_authority": authority}), policy["revision"], stamp, stamp))
        if permission == "allow" and not require_confirmation:
            return self._confirm(action_id, True, automatic=True)
        return self.get(action_id)

    def confirm(self, action_id, approve=True, *, request_digest=None, policy_revision=None):
        return self._confirm(action_id, approve, request_digest=request_digest, policy_revision=policy_revision)

    def _confirm(self, action_id, approve, *, request_digest=None, policy_revision=None, automatic=False):
        action = self._claim(action_id, approve, request_digest=request_digest, policy_revision=policy_revision,
                             automatic=automatic)
        if not approve:
            return action
        handler = self._handlers[action["kind"]][1]
        try:
            result = handler(action["params"], action)
            outcome = self._outcome(action["kind"], result)
        except Exception as error:
            outcome = self._failed_execution(action, error)
        return self._settle(action_id, outcome)

    def claim_action(self, action_id, expected_digest, expected_policy_rev):
        if not _text(expected_digest) or type(expected_policy_rev) is not int:
            raise ValueError("Action claim requires its digest and policy revision")
        return self._claim(action_id, True, request_digest=expected_digest, policy_revision=expected_policy_rev)

    def _claim(self, action_id, approve, *, request_digest=None, policy_revision=None, automatic=False):
        if type(approve) is not bool:
            raise ValueError("Approval decision must be boolean")
        if policy_revision is not None and type(policy_revision) is not int:
            raise ValueError("Approval policy revision must be an integer")
        action = self.get(action_id)
        if action is None:
            raise KeyError(action_id)
        if action["status"] != "pending":
            raise ActionConflict("Action has already been resolved or claimed")
        if request_digest not in (None, action["digest"]) or policy_revision not in (None, action["policy_rev"]):
            raise ActionConflict("Approval targets a different action revision")
        expected = {key: value for key, value in action["bindings"].items() if key != "_authority"}
        bindings, problem = None, None
        if approve:
            try:
                bindings = self._validator(action["kind"], action["params"])
                if bindings != expected:
                    problem = "Approved action resource bindings changed"
            except (KeyError, OSError, TypeError, ValueError) as error:
                problem = f"Could not revalidate action bindings: {error}"

        with self._side_lock, self.store.transaction() as db:
            if approve:
                policy = self.policy(db)
                if action["policy_rev"] != policy["revision"]:
                    problem = "Approval policy changed"
                elif bindings is not None:
                    decision = self._permission(db, action["kind"], action["bindings"]["_authority"], bindings, policy)
                    if decision == "deny" or automatic and decision != "allow":
                        problem = "Action is no longer authorized"
                if action["origin"] in self._closed_sides:
                    problem = "The side chat has closed"
            status = "expired" if problem else "running" if approve else "rejected"
            claimed = db.execute("UPDATE actions SET status=?,receipt=?,updated_at=? WHERE id=? AND status='pending'"
                                 " AND digest=? AND policy_rev=?",
                                 (status, encode({"error": problem}) if problem else None, now(), action_id,
                                  action["digest"], action["policy_rev"])).rowcount
            if claimed != 1:
                raise ActionConflict("Action has already been resolved or claimed")
        if problem:
            if self._on_expire is not None:
                self._on_expire(action_id, action["origin"])
            raise ActionConflict(problem)
        return self.get(action_id)

    @staticmethod
    def _outcome(kind, result):
        if isinstance(result, ActionOutcome):
            return result
        if kind == "run_command" and isinstance(result, dict):
            if result.get("timed_out") or result.get("cancelled") or result.get("cleanup_error"):
                return ActionOutcome("unknown", result)
            if result.get("exit_code") != 0:
                return ActionOutcome("failed", result)
        return ActionOutcome("succeeded", result)

    def _failed_execution(self, action, error):
        if action["kind"] == "run_command":
            return ActionOutcome("unknown", {"error": str(error)})
        if action["kind"] in {"create_ticket", "steer_ticket"} or action["bindings"].get("file_change"):
            recovery = self._recover_one(action)
            if recovery.status != "failed":
                return recovery
        return ActionOutcome("failed", {"error": str(error)})

    def _settle(self, action_id, outcome):
        if outcome.status not in {"succeeded", "failed", "unknown"}:
            raise ValueError("Invalid action execution receipt state")
        self.store.write("UPDATE actions SET status=?,receipt=?,updated_at=? WHERE id=? AND status='running'",
                         (outcome.status, encode(outcome.receipt), now(), action_id))
        return self.get(action_id)

    def expire_side(self, side_id):
        if not _text(side_id):
            raise ValueError("A side session ID is required")
        origin = f"side:{side_id}"
        with self._side_lock:
            self._closed_sides.add(origin)
            return self.store.write("UPDATE actions SET status='expired',updated_at=? WHERE origin=? AND status='pending'",
                                    (now(), origin))

    def transfer_side(self, side_id, text):
        if not _text(side_id) or not _text(text):
            raise ValueError("A side session and message text are required")
        with self._side_lock, self.store.transaction() as db:
            if f"side:{side_id}" in self._closed_sides:
                raise ActionConflict("The side chat has closed")
            message = self.store.add_message("router", "user", text, db=db)
            db.execute("UPDATE messages SET meta=json_set(meta,'$.origin','forwarded') WHERE seq=?", (message["id"],))
            return {"origin": "forwarded", "role": "user", "content": text}

    def recover(self):
        self.store.write("UPDATE actions SET status='expired',updated_at=? WHERE status='pending' AND origin LIKE 'side:%'",
                         (now(),))
        return [self._settle(action["id"], self._recover_one(action)) for action in self.list("running")]

    recover_inflight_actions = recover

    def _recover_one(self, action):
        kind, action_id = action["kind"], action["id"]
        if kind == "run_command":
            return ActionOutcome("unknown", {"error": "External command outcome is unknown after restart"})
        handler = self._handlers.get(kind)
        if handler and handler[2] is not None:
            recovered = handler[2](action)
            return recovered if isinstance(recovered, ActionOutcome) else ActionOutcome(*recovered)
        if kind == "create_ticket":
            ticket = self.store.one("SELECT id FROM tickets WHERE grant_id=?", (action_id,))
            if ticket:
                return ActionOutcome("succeeded", self.store.ticket(ticket["id"]))
            return ActionOutcome("failed", {"error": "No ticket creation was committed"})
        if kind == "steer_ticket":
            ticket = self.store.one("SELECT ticket_id FROM inputs WHERE action_id=?", (action_id,))
            if ticket:
                return ActionOutcome("succeeded", self.store.ticket(ticket["ticket_id"]))
            return ActionOutcome("failed", {"error": "No steering input was committed"})
        file = action["bindings"].get("file_change")
        if file:
            try:
                root_identity = action["bindings"].get("root_identity")
                if root_identity is not None:
                    root = _root_identity(action["bindings"]["root"])
                    if [root["device"], root["inode"]] != root_identity:
                        raise ValueError("Approved file's project root changed")
                current = _file_digest(Path(file["path"]))
            except (OSError, ValueError):
                current = object()
            if current == file["after"]:
                return ActionOutcome("succeeded", {"path": file["path"], "recovered": True})
            if current == file["before"]:
                return ActionOutcome("failed", {"error": "No file change was committed"})
        return ActionOutcome("unknown", {"error": "Action outcome could not be recovered"})
