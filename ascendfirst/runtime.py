"""Workspace services, approval dispatch, and the ticket scheduler."""

import hashlib
import json
import math
import os
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path

from .actions import ActionConflict, ActionOutcome, ActionService, ExecutionGrant, file_write_binding
from .budget import ORDINARY_LIMITS, PER_CYCLE, TOTALS, budget_ceiling, execution_budget, fits, physical_limit, timed
from .agent import ROUTER_SCOPE, MainChatAgent, SideSession, atomic_text, edit_content, file_list, file_read, file_search, ticket_scope
from .context import ContextLimits
from .eval import Evaluator, ProjectContract, copy_snapshot, relative_path, run_command, safe_path, validate_draft_files
from .stages import validate_inline_checks
from .environments import Environments, project_execution
from .feedback import ToolProblem
from .knowledge import Knowledge
from .memory import ExperienceMemory, MemoryConflict
from .objectives import unattributed_targets, validate_objectives
from .providers import ProviderError, ProviderRegistry, merge_usage_totals, usage_totals
from .store import INHERIT_PROJECT, Store, decode, encode, new_id, now
from .tickets import TICKET_MODEL_CYCLE, CycleLimit, Tickets


ADVANCED_DEFAULTS = {
    "model_context_window": None, "max_output_tokens": None, "history_hot_cap": 65536,
    "thinking_mode": "auto", "model_timeout": 120, "max_chat_calls": None, **ORDINARY_LIMITS,
    "max_repairs_per_cycle": PER_CYCLE["max_repairs_per_cycle"], "auto_distill": True, "protocol_compatibility": "auto",
}

_CHAT_ACTIVITY_TOOLS = (
    "list_projects", "list_files", "read_file", "search_files", "list_tickets", "read_ticket",
    "probe_environment", "run_command", "save_file", "save_contract", "list_knowledge", "search_materials",
    "knowledge_search", "read_knowledge", "search_official_docs", "read_official_doc", "list_official_docs",
    "check_sdk_declaration",
)


class EventHub:
    _FIELDS = {
        "chat.updated": {"turn_id", "status", "epoch"},
        "approval.requested": {"id", "status"}, "approval.updated": {"id", "status"},
        "ticket.updated": {"id", "status", "version", "attempt_no"},
        "run.recorded": {"id", "status", "attempt_no"}, "delivery.created": {"id", "digest", "attempt_no"},
        "memory.updated": {"id", "version", "status"}, "settings.updated": {"section", "version"},
    }

    def __init__(self, capacity=2048):
        self._condition = threading.Condition()
        self._events = deque(maxlen=capacity)
        self.epoch = new_id()
        self._last_id = 0

    def cursor(self):
        with self._condition:
            return self._last_id

    def emit(self, type, payload=None, ticket_id=None):
        if type not in self._FIELDS:
            return None
        payload = {key: value for key, value in (payload or {}).items() if key in self._FIELDS[type]
                   and isinstance(value, (int, str, bool))}
        with self._condition:
            self._last_id += 1
            event = {"id": self._last_id, "type": type, "timestamp": now(),
                     "ticket_id": ticket_id, "payload": payload}
            self._events.append(event)
            self._condition.notify_all()
            return event

    def read(self, after=0, timeout=0, epoch=None):
        with self._condition:
            if timeout and epoch in (None, self.epoch) and after == self._last_id:
                self._condition.wait_for(lambda: self._last_id > after, timeout=timeout)
            oldest = self._events[0]["id"] if self._events else self._last_id + 1
            if epoch not in (None, self.epoch) or after < oldest - 1 or after > self._last_id:
                return [{"id": self._last_id, "type": "resync.required", "timestamp": now(),
                         "payload": {"event_epoch": self.epoch}}]
            return [event for event in self._events if event["id"] > after]


class CopyUnavailable(ValueError):
    """The working copy failed validation before a command could start."""


class CommandCopy:
    def __init__(self, directory):
        self.directory = directory
        self.name = str(Path(directory.name).resolve(strict=True))
        self.lock = threading.Lock()
        self.users = 0
        self.retired = False

    def cleanup(self):
        self.directory.cleanup()


class Runtime:
    def __init__(self, state_dir, *, web_dir=None, clock=time.monotonic, side_timeout=90):
        self.store = Store(state_dir)
        self.state_dir = self.store.state_dir
        self.web_dir = Path(web_dir) if web_dir is not None else None
        self.providers = ProviderRegistry(self.state_dir)
        self.search = self.store.search_index
        self.search.redact = self.providers.redact
        self.knowledge = Knowledge(self.state_dir, self.store, index=self.search)
        self.memory = ExperienceMemory(self.store, index=self.search)
        self.evaluator = Evaluator(self.store, self.state_dir, redact=self._redact)
        self.events = EventHub()
        self.environments = Environments(self.store)
        self.router = MainChatAgent(self)
        self._chat_condition = threading.Condition()
        self._chat_active = None
        self._chat_active_tool = None
        self._approval_inflight = 0
        self._chat_cancel_requested = None
        self._chat_waiting = None
        self._chat_waiters = {}
        self._copies = {}
        self.default_workspace = self.state_dir / "workspaces" / "default"
        self._default_lock = threading.RLock()
        self._copy_lock = threading.Lock()
        self._side_lock = threading.RLock()
        self._sides = {}
        self._clock = clock
        if not isinstance(side_timeout, (int, float)) or not math.isfinite(side_timeout) or side_timeout <= 0:
            raise ValueError("Side chat expiry must be positive")
        self._side_timeout = side_timeout
        self._side_stop = threading.Event()
        self._condition = threading.Condition()
        self._closed = False
        self._active = None
        self.actions = ActionService(self.store, on_expire=self._approval_expired)
        self._register_actions()
        self.actions.recover_inflight_actions()
        self.tickets_service = Tickets(self)
        self.store.write("""UPDATE turns SET status='interrupted' WHERE status='running'
                         AND json_extract(context,'$.scope')='router'""")
        self.store.index_existing_history()
        self._append_chat_receipts(recover=True)
        self._chat_thread = threading.Thread(target=self._chat_loop, name="ascendfirst-chat", daemon=True)
        self._chat_thread.start()
        self._side_thread = threading.Thread(target=self._reap_sides, name="ascendfirst-side-expiry", daemon=True)
        self._side_thread.start()
        self.tickets_service.start()

    def ticket(self, ticket_id):
        ticket = self.store.ticket(ticket_id)
        if ticket is None:
            raise KeyError(ticket_id)
        return ticket

    def wait_for_ticket(self, ticket_id, cancelled):
        """Sleep on the scheduler condition without occupying a model or the evaluator."""
        def ready():
            if self._closed or (cancelled and cancelled()) or self.store.one(
                    "SELECT 1 FROM turns WHERE status='pending' AND json_extract(context,'$.scope')='router' LIMIT 1"):
                return "interrupted"
            ticket = self.ticket(ticket_id)
            if ticket["status"] not in {"queued", "running"}:
                return "settled"
            if ticket["status"] == "queued" and self.store.one(
                    """SELECT 1 FROM cycles WHERE ticket_id=? AND attempt_no=?
                    AND json_extract(progress,'$.wait_reason') IN ('no_new_evidence','waiting_storage','environment_unavailable')""",
                    (ticket_id, ticket["attempt_no"])):
                return "waiting"

        with self._condition:
            if outcome := ready():
                return outcome
            turn = self._chat_active
            self._chat_waiting = (turn, ticket_id)
            self.events.emit("chat.updated", {"turn_id": turn, "status": "running"})
            try:
                return self._condition.wait_for(ready)
            finally:
                self._chat_waiting = None
                self.events.emit("chat.updated", {"turn_id": turn, "status": "running"})

    def _project(self, project_id):
        project = self.store.project(project_id)
        if project is None or project["archived"]:
            raise KeyError(project_id)
        return project

    def _turn_status(self, turn):
        if turn is None:
            return None
        value = {key: turn[key] for key in ("id", "status", "epoch", "client_key", "created_at")}
        if value["status"] == "pending":
            value["status"] = "queued"
        waiting = self._chat_waiting
        if waiting and waiting[0] == value["id"] and value["status"] == "running":
            value["waiting_ticket_id"] = waiting[1]
        if value["status"] == "running" and value["id"] == self._chat_cancel_requested:
            value["stopping"] = True
        return value

    @staticmethod
    def _identifier(value, field):
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError(f"Invalid {field}")
        return value

    def _model_revision(self, model_id):
        try:
            return self.providers.profile_revision(model_id)
        except (ProviderError, KeyError):
            return None

    def _submit(self, message, model_id, project_id, client_turn_id, *, origin, waiter=None):
        if not isinstance(message, str) or not message.strip():
            raise ValueError("A chat message is required")
        if project_id is not None and project_id is not INHERIT_PROJECT:
            self._identifier(project_id, "project ID")
        if model_id is not None:
            self._identifier(model_id, "model ID")
        if client_turn_id is None:
            client_turn_id = new_id()
        client_turn_id = self._identifier(client_turn_id, "client turn ID")
        with self._chat_condition:
            if self._closed:
                raise RuntimeError("Workspace is shutting down")
            turn, created = self.store.submit_turn(client_turn_id, message, model_id, project_id,
                                                  origin=origin, model_revision=self._model_revision(model_id),
                                                  continue_on_approval=waiter is None and origin == "user")
            if waiter is not None:
                self._chat_waiters[turn["id"]] = waiter
            public = self._turn_status(turn)
            result = {"turn_id": turn["id"], "status": public["status"], "turn": public}
            if created:
                self.events.emit("chat.updated", {"turn_id": turn["id"], "status": public["status"],
                                                  "epoch": turn["epoch"]})
                self._chat_condition.notify()
        if created:
            with self._condition:
                self._condition.notify_all()
        return result

    def submit_chat(self, message, model_id=None, project_id=INHERIT_PROJECT, client_turn_id=None):
        return self._submit(message, model_id, project_id, client_turn_id, origin="user")

    def chat_cancelled(self, turn_id):
        return self._closed or (turn_id is not None and self._chat_cancel_requested == turn_id)

    def stop_chat(self, turn_id):
        if type(turn_id) is not int or turn_id <= 0:
            raise ValueError("A positive chat turn ID is required")
        with self._chat_condition:
            if self._closed or self._chat_active != turn_id:
                return {"turn_id": turn_id, "stopping": False}
            if self._chat_cancel_requested != turn_id:
                self.store.write("UPDATE turns SET context=json_set(context,'$.user_stopped',1) WHERE id=?",
                                 (turn_id,))
                self._chat_cancel_requested = turn_id
                self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running"})
        with self._condition:
            self._condition.notify_all()
        return {"turn_id": turn_id, "stopping": True}

    def route(self, message, model_id=None, project_id=INHERIT_PROJECT):
        ready, result = threading.Event(), []
        self._submit(message, model_id, project_id, None, origin="user", waiter=(ready, result))
        ready.wait()
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0]

    def _append_chat_receipts(self, *, recover=False):
        """Project durable decisions at a closed group boundary, or on startup."""
        active = self._chat_active
        queued = False
        for action_id in self.store.chat_approval_ids(active):
            if self.store.record_approval(self.actions.get(action_id), active_turn=active,
                                          allow_resume=not recover and not self.chat_cancelled(active)) is not None:
                queued = True
        return queued

    def chat_context(self, turn_id, *, intake=False):
        with self._chat_condition:
            if self._chat_active == turn_id:
                self._append_chat_receipts()
        return self.store.chat_context(turn_id, intake=intake)

    def observe_chat_tool(self, turn_id, name, *, recorded=False):
        if name not in _CHAT_ACTIVITY_TOOLS:
            return
        with self._chat_condition:
            if self._chat_active != turn_id:
                return
            self._chat_active_tool = None if recorded else (turn_id, name)
            self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running"})

    def _chat_loop(self):
        while True:
            with self._chat_condition:
                if self._closed:
                    return
                turn = self.store.claim_turn()
                if turn is None:
                    self._chat_condition.wait()
                else:
                    self._chat_active = turn["id"]
            if turn is None:
                continue
            turn_id, context = turn["id"], turn["context"]
            status, result = "completed", {"status": "completed"}
            self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running", "epoch": turn["epoch"]})
            try:
                self._release_copies(keep=turn_id)
                with self._chat_condition:
                    if self.chat_cancelled(turn_id) or turn["epoch"] != self.store.get_setting(
                            f"history.epoch:{ROUTER_SCOPE}", 0):
                        status, result = "interrupted", {"status": "interrupted"}
                        continue
                    if context["origin"] == "forwarded":
                        continue
                    revision = context["model_revision"]
                    if revision is not None and revision != self._model_revision(context["model_id"]):
                        raise ActionConflict("The selected model changed before the turn started")
                    project_id = context.get("effective_project_id", context["project_id"])
                    if project_id is not None:
                        self._project(project_id)
                result = self.router.run(model_id=context["model_id"], turn_id=turn_id,
                                         project_id=project_id, epoch=turn["epoch"],
                                         continue_on_approval=context.get("continue_on_approval", False))
                if result.get("status") == "interrupted":
                    status = "interrupted"
                elif result.get("status") == "paused":
                    status = "interrupted"
                    reason = self._redact(result.get("content") or "主聊已中断。")
                    self.store.add_message(ROUTER_SCOPE, "assistant", {"content": reason},
                                           turn_id=turn_id, meta={"kind": "error"})
            except Exception as error:
                if not self.chat_cancelled(turn_id):
                    status, result = "failed", error
                    self.store.add_message(ROUTER_SCOPE, "assistant", {"content": self._redact(str(error))},
                                           turn_id=turn_id, meta={"kind": "error"})
            finally:
                with self._chat_condition:
                    stopped = self._chat_cancel_requested == turn_id
                    if self.chat_cancelled(turn_id):
                        status, result = "interrupted", {"status": "interrupted"}
                    self.store.write("UPDATE turns SET status=? WHERE id=? AND status='running'", (status, turn_id))
                    queued = self._append_chat_receipts()
                    follow = not self.chat_cancelled(turn_id) and self.store.follow_chat_handoff(turn_id)
                    if queued or follow:
                        status = "queued"
                    if status != "queued" and not ((status == "completed" or stopped) and self._pending_chat_approval(turn_id)):
                        self._release_copies(turn=turn_id)
                    self._chat_active_tool = None
                    self._chat_active = None
                    self._chat_cancel_requested = None
                    self._chat_condition.notify_all()
                    if waiter := self._chat_waiters.pop(turn_id, None):
                        waiter[1].append(result)
                        waiter[0].set()
                self.events.emit("chat.updated", {"turn_id": turn_id, "status": status, "epoch": turn["epoch"]})

    def chat_messages(self, before=None, after=None, limit=50, *, include_activity=False):
        if (before is not None and after is not None or type(limit) is not int or not 1 <= limit <= 200
                or any(value is not None and (type(value) is not int or value < 0) for value in (before, after))):
            raise ValueError("Invalid conversation page")
        page = self.store.chat_page(before=before, after=after, limit=limit)
        rows = []
        for row in page["messages"]:
            role, content = row["role"], row["content"]
            if accepted := row["meta"].get("handoff"):
                rows.append({**row, "role": "assistant", "meta": {}, "content": accepted["content"],
                             "ticket_id": accepted["ticket_id"]})
                continue
            if role == "tool":
                continue
            if role == "user" and row.get("meta", {}).get("default_workspace"):
                row["meta"]["workspace"] = {**row["meta"].get("workspace", {}), "default_workspace": True}
            if role == "approval" and isinstance(content, dict):
                approval = content.get("approval", {})
                content = {key: approval[key] for key in ("id", "kind", "status", "digest") if key in approval}
                if (approval.get("bindings") or {}).get("default_workspace"):
                    content["default_workspace"] = True
                receipt = approval.get("receipt") or {}
                if (approval.get("kind") == "run_command" and isinstance(receipt, dict)
                        and receipt.get("error") == "The command copy is no longer available."):
                    content["command_not_started"] = True
            elif isinstance(content, dict):
                content = content.get("content", "")
            if not content:
                continue
            rows.append({**row, "content": self._redact(content) if isinstance(content, str) else content})
        with self._chat_condition:
            active = (self.store.one("SELECT id,status,epoch,client_key,created_at FROM turns WHERE id=?",
                                     (self._chat_active,)) if self._chat_active is not None else None)
            active = self._turn_status(active) if active and active["epoch"] == page["epoch"] else None
            if include_activity:
                page.update(self._chat_activity(page, rows, active, before, after))
            return {**page, "messages": rows, "turn": self._turn_status(page["turn"]), "active_turn": active}

    def _chat_activity(self, page, rows, active, before, after):
        turn_ids = {row["turn_id"] for row in rows}
        if active is not None and before is None:
            turn_ids.add(active["id"])
        through = page["messages"][-1]["id"] if after is not None and page["has_more"] else None
        summaries, pending = self.store.chat_activity(page["epoch"], turn_ids, _CHAT_ACTIVITY_TOOLS,
                                                      after=after, through=through)
        activity = {}
        for summary in summaries:
            turn_id = summary.pop("turn_id")
            activity.setdefault(turn_id, []).append(summary)
        tool = self._chat_active_tool
        active_tool = ({"turn_id": tool[0], "name": tool[1]}
                       if tool and active is not None and tool[0] == active["id"] else None)
        return {"activity": [{"turn_id": turn_id, "tools": tools} for turn_id, tools in activity.items()],
                "pending_approvals": pending, "active_tool": active_tool}

    def material_scopes(self, project_id=None, ticket_id=None):
        if ticket_id is not None:
            project_id = self.ticket(ticket_id)["project_id"]
        projects = {row["id"] for row in self.store.projects()}
        if project_id is not None:
            projects &= {project_id}
        scopes = {"workspace", *projects, *(f"project:{item}" for item in projects)}
        if ticket_id is not None:
            if projects:
                scopes.add(ticket_scope(ticket_id))
        else:
            scopes.add(ROUTER_SCOPE)
            scopes.update(ticket_scope(ticket["id"]) for ticket in self.store.tickets() if ticket["project_id"] in projects)
        return scopes

    def reset_chat(self):
        with self._chat_condition:
            self.store.clear_messages(ROUTER_SCOPE)
            self.providers.forget_context(ROUTER_SCOPE)
            epoch = self.store.get_setting("history.epoch:router", 0)
        self.events.emit("chat.updated", {"epoch": epoch})
        with self._condition:
            self._condition.notify_all()
        self._release_copies()
        return {"reset": True, "epoch": epoch}

    def delete_chat_history(self):
        with self._chat_condition:
            if self._chat_active is not None:
                raise ActionConflict("Main chat is still processing a turn")
            epoch = self.store.delete_chat_history()
            self.providers.forget_context(ROUTER_SCOPE)
        self.events.emit("chat.updated", {"epoch": epoch})
        return {"deleted": True, "epoch": epoch}

    def create_side(self, owner_client, model_id=None, project_id=None):
        self._identifier(owner_client, "owner client")
        if model_id is not None:
            self._identifier(model_id, "model ID")
        project = self._project(project_id) if project_id is not None else None
        snapshot = self.knowledge.capture(project["root"] if project else None)
        side = SideSession(new_id(), owner_client, self._model_revision(model_id), project_id, self._clock(),
                           model_id=model_id, material_snapshot=snapshot)
        with self._side_lock:
            if self._closed:
                raise RuntimeError("Workspace is shutting down")
            self._sides[side.id] = side
        return {"id": side.id, "owner_client": owner_client, "model_revision": side.model_revision,
                "project_id": project_id}

    def _side(self, side_id, owner_client):
        with self._side_lock:
            side = self._sides.get(side_id)
            if side is None or side.owner_client != owner_client:
                raise KeyError(side_id)
            if self._clock() - side.last_seen >= self._side_timeout:
                self._drop_side(side_id)
                raise KeyError(side_id)
            side.last_seen = self._clock()
            return side

    def _drop_side(self, side_id):
        side = self._sides.pop(side_id)
        side.close(self)
        self.actions.expire_side(side_id)

    def _reap_sides(self):
        while not self._side_stop.wait(min(1, self._side_timeout)):
            self.reap_side_chats()

    def reap_side_chats(self):
        with self._side_lock:
            stale = [key for key, side in self._sides.items() if self._clock() - side.last_seen >= self._side_timeout]
            for key in stale:
                self._drop_side(key)
        return stale

    def side_messages(self, side_id, owner_client):
        side = self._side(side_id, owner_client)
        with side.lock:
            if side.cancellation.is_set():
                raise KeyError(side_id)
            messages = [{"role": row["role"], "content": self._redact(row["content"])}
                        for row in side.messages if row.get("role") in {"user", "assistant"}
                        and not row.get("side_summary") and isinstance(row.get("content"), str) and row["content"]]
        return {"id": side.id, "messages": messages}

    def post_side(self, side_id, owner_client, message):
        side = self._side(side_id, owner_client)
        if side.model_revision is not None and side.model_revision != self._model_revision(side.model_id):
            raise ActionConflict("The model revision changed. Open a new side chat to use it.")
        reply = side.run(self, message)
        self._side(side_id, owner_client)
        return {key: reply[key] for key in ("role", "content", "status", "notice") if key in reply}

    def forward_side(self, side_id, owner_client, message):
        with self._side_lock:
            self._side(side_id, owner_client)
            return self._submit(message, None, None, None, origin="forwarded")

    def heartbeat_side(self, side_id, owner_client):
        side = self._side(side_id, owner_client)
        return {"id": side.id, "alive": True}

    def close_side(self, side_id, owner_client):
        with self._side_lock:
            self._side(side_id, owner_client)
            self._drop_side(side_id)
        return {"closed": True}

    def advanced_settings(self):
        record = self.store.get_setting_record("advanced_settings")
        return {"version": 0 if record is None else record["version"],
                **ADVANCED_DEFAULTS, **(record["value"] if record else {})}

    def set_advanced_settings(self, changes, expected_version=None):
        if not isinstance(changes, dict) or not changes.keys() <= ADVANCED_DEFAULTS.keys():
            raise ValueError("Unknown advanced setting")
        for key, value in changes.items():
            if value is None and (key in ("model_context_window", "max_output_tokens", "max_chat_calls")
                                  or key in ORDINARY_LIMITS):
                continue
            if key == "thinking_mode":
                valid = value in ("auto", "off", "on", "adaptive")
            elif key == "protocol_compatibility":
                valid = value in ("auto", "modern", "legacy")
            elif key == "auto_distill":
                valid = type(value) is bool
            else:
                valid = type(value) is int and value >= (0 if key == "max_repairs_per_cycle" else 1)
            if not valid:
                raise ValueError(f"Invalid value for {key}")
        with self.store.transaction() as db:
            record = self.store.get_setting_record("advanced_settings", db=db)
            version = record["version"] if record else 0
            if expected_version is not None and (type(expected_version) is not int or version != expected_version):
                raise ActionConflict("Advanced settings version changed")
            self.store.set_setting("advanced_settings", {**(record["value"] if record else {}), **changes}, db=db)
        self.events.emit("settings.updated", {"section": "advanced", "version": version + 1})
        profile_changes = {}
        if "model_timeout" in changes:
            profile_changes["timeout_seconds"] = changes["model_timeout"]
        if profile_changes or "protocol_compatibility" in changes:
            for profile in self.providers.list():
                data = {"id": profile["id"], **profile_changes}
                if "protocol_compatibility" in changes:
                    data["capabilities"] = self._compatibility(profile.get("capabilities"), changes["protocol_compatibility"])
                self.providers.save(data)
        return self.advanced_settings()

    @staticmethod
    def _compatibility(capabilities, mode):
        features = dict(capabilities or {})
        if mode == "auto":
            features.pop("max_completion_tokens", None)
        else:
            features["max_completion_tokens"] = mode == "modern"
        return features

    def save_model(self, data):
        settings = self.advanced_settings()
        is_new = not any(profile["id"] == data.get("id") for profile in self.providers.list())
        if is_new:
            data = {"timeout_seconds": settings["model_timeout"], **data}
            if settings["protocol_compatibility"] != "auto":
                data["capabilities"] = self._compatibility(data.get("capabilities"), settings["protocol_compatibility"])
        return self.providers.save(data)

    def complete(self, messages, tools=(), model_id=None, *, deadline_at=None, cancel=None, **kwargs):
        role = kwargs.get("purpose")
        owner = TICKET_MODEL_CYCLE.get()
        metered = owner is not None and owner[0] is self and role in {"ticket_planner", "ticket_coder"}
        attempts = [] if metered else None
        if attempts is not None:
            kwargs["usage_observer"] = attempts.append
        try:
            settings = self.advanced_settings()
            profiles = self.providers.list()
            profile = next((item for item in profiles if item["id"] == model_id
                            or (model_id is None and item["default"])), {})
            if "limits" not in kwargs:
                kwargs["limits"] = ContextLimits.configured(profile, settings)
            if settings["thinking_mode"] != "auto":
                overrides = dict(kwargs.get("profile_overrides") or {})
                overrides.setdefault("thinking_mode", settings["thinking_mode"])
                kwargs["profile_overrides"] = overrides
            return self.providers.complete(messages, tools=tools, model_id=model_id, deadline_at=deadline_at,
                                           cancel=cancel, **kwargs)
        except ProviderError as error:
            if error.category == "ticket_deadline":
                raise CycleLimit(str(error)) from None
            raise
        finally:
            if attempts is not None:
                self._record_model_usage(owner[1:], role, attempts)

    def _record_model_usage(self, cycle, role, attempts):
        # A request already dispatched can consume budget after that cycle is paused.
        with self.store.transaction() as db:
            row = db.execute("SELECT progress FROM cycles WHERE ticket_id=? AND attempt_no=?", cycle).fetchone()
            if row is None:
                return
            progress = decode(dict(row), ("progress",))["progress"]
            roles = progress.setdefault("model_usage", {})
            totals = {**usage_totals(attempts), "logical_calls": 1, "http_attempts": len(attempts)}
            roles[role] = merge_usage_totals([roles.get(role, {}), totals])
            db.execute("UPDATE cycles SET progress=? WHERE ticket_id=? AND attempt_no=?", (encode(progress), *cycle))

    def _register_actions(self):
        from .workspace_tools import register_workspace
        register_workspace(self)
        self.actions.register("run_command", lambda args: self._command_binding(**args),
                              self._execute_command)
        self.actions.register("save_contract", lambda args: self._contract_binding(**args),
                              self._execute_save_contract, recovery=self._recover_saved_contract)
        self.actions.register("create_ticket", lambda args: self._ticket_binding(**args), self._create_ticket)
        self.actions.register("steer_ticket", lambda args: self._steer_binding(**args), self._steer_ticket)
        for kind in ("pause_ticket", "resume_ticket", "stop_ticket", "restart_ticket"):
            self.actions.register(kind, lambda args, kind=kind: self._control_binding(kind, **args),
                                  self._control_ticket, recovery=self._recover_input)
        for kind, method in {"list_files": self._list_files, "read_file": file_read, "search_files": file_search}.items():
            self.actions.register(kind, lambda args, kind=kind: self._read_binding(kind, args),
                                  lambda args, _, method=method: self._read_project_file(method, **args))
        for kind in ("write_file", "edit_file"):
            self.actions.register(kind, lambda args, kind=kind: self._file_change(kind, args)[0],
                                  self._execute_file_change)
        for kind in ("create_memory", "update_memory", "overwrite_user_memory", "pin_memory", "delete_memory"):
            self.actions.register(kind, lambda args, kind=kind: self._memory_binding(kind, args), self._execute_memory)

    def _file_change(self, kind, args):
        root = args.get("root")
        if root is None:
            raise ValueError("A file action needs a project root")
        root = Path(root).resolve(strict=True)
        file = self._working_path(root, args["path"])
        if kind == "edit_file":
            text = edit_content(file.read_bytes().decode("utf-8"), args["replacement"],
                                args.get("anchor"), args.get("start_line"), args.get("end_line"))
        else:
            text = args["content"]
        contract_path = root / "ascendfirst.json"
        protected = file == contract_path or (contract_path.is_file() and not ProjectContract.load(root).allows(
            file.relative_to(root).as_posix()))
        return {**self._working_binding(root), "path": str(file), "protected": protected,
                "file_change": file_write_binding(file, text.encode("utf-8"))}, text

    def _execute_file_change(self, args, action):
        if action["bindings"].get("default_workspace"):
            with self._default_lock:
                return self._apply_file_change(args, action)
        return self._apply_file_change(args, action)

    def _apply_file_change(self, args, action):
        binding, text = self._file_change(action["kind"], args)
        self._assert_bound(action, binding)
        path = Path(binding["path"])
        changed = binding["file_change"]["before"] != binding["file_change"]["after"]
        if changed:
            atomic_text(path, text, create_only=binding["file_change"]["before"] is None)
        return {"path": str(path), "changed": changed}

    def _memory_binding(self, kind, args):
        if kind == "create_memory":
            scope = args.get("scope", "workspace")
            if scope not in self.material_scopes():
                raise PermissionError("Memory is outside the authorized scope")
            return {"scope": scope}
        card = self.memory.get(args["card_id"])
        if card is None or card["scope"] not in self.material_scopes():
            raise KeyError(args["card_id"])
        if args["expected_version"] != card["version"]:
            raise MemoryConflict(card["version"], "Memory version changed")
        if "scope" in args and args["scope"] != card["scope"]:
            raise PermissionError("A memory action cannot change scope")
        return {"scope": card["scope"], "card_id": card["id"], "version": card["version"],
                "version_checked": True, "user_owned": card["source"] == "user" or card["confirmed"] or card["pinned"]}

    def _execute_memory(self, args, action):
        kind = action["kind"]
        self._assert_bound(action, self._memory_binding(kind, args))
        if kind == "create_memory":
            result = self.memory.save(args, source="assistant")
        elif kind == "delete_memory":
            result = self.memory.delete(args["card_id"], expected_version=args["expected_version"])
            self.events.emit("memory.updated", {"id": args["card_id"], "status": "deleted"})
            return {"deleted": result}
        else:
            fields = {key: value for key, value in args.items() if key not in {"card_id", "expected_version"}}
            if kind == "pin_memory" and fields.get("pinned"):
                fields["confirmed"] = True
            result = self.memory.save(fields, args["card_id"], expected_version=args["expected_version"])
        self.events.emit("memory.updated", result)
        return result

    def _root_binding(self, root):
        root = Path(root).resolve(strict=True)
        if not root.is_dir() or root.is_relative_to(self.state_dir):
            raise ValueError("An existing project directory outside private workspace state is required")
        stat = root.stat()
        return {"root": str(root), "root_identity": [stat.st_dev, stat.st_ino]}

    def _workspace_path(self, root, path):
        file = safe_path(root, path)
        if file.is_relative_to(self.state_dir):
            raise ValueError("Private workspace state is outside the model's file scope")
        return file

    def _working_binding(self, root):
        if Path(root) != self.default_workspace:
            return self._root_binding(root)
        directory = self._default_directory()
        stat = directory.stat()
        return {"root": str(directory), "root_identity": [stat.st_dev, stat.st_ino], "default_workspace": True}

    def _working_path(self, root, path):
        if Path(root) == self.default_workspace:
            return safe_path(self._default_directory(), path)
        return self._workspace_path(root, path)

    def _command_binding(self, root, command, timeout=60, runner_path=None, runner_content=None, workspace="copy"):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("A command is required")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Command timeout must be positive and finite")
        binding = self._working_binding(root)
        if binding.get("default_workspace") and workspace != "copy":
            raise ValueError("Only the default working directory is available without a project.")
        binding["workspace"] = workspace
        if (runner_path is None) != (runner_content is None):
            raise ValueError("Supply both runner_path and runner_content")
        if runner_path is not None:
            if not relative_path(runner_path) or not isinstance(runner_content, str):
                raise ValueError("Supply a relative runner path and source text")
            path = self._working_path(root, runner_path)
            binding["file_change"] = file_write_binding(path, runner_content.encode("utf-8"))
            change = binding["file_change"]
            if binding.get("default_workspace") and change["before"] not in (None, change["after"]):
                raise ValueError("Runner path is in use. Choose another path or use save_file to request replacement.")
        return binding

    def _contract_binding(self, root, contract, name=None):
        if not isinstance(contract, dict) or (name is not None and not isinstance(name, str)):
            raise ValueError("A project contract object is required")
        binding = self._root_binding(root)
        definition = ProjectContract.from_dict(contract, root=root)
        path = self._workspace_path(root, "ascendfirst.json")
        change = file_write_binding(path, (encode(definition.as_dict()) + "\n").encode("utf-8"))
        return {**binding, "file_change": change, "protected": True, "path": str(path)}

    def _bind_originals(self, project_id, text, originals, *, db=None):
        if originals is None:
            return {}
        rows = self.store.handoff_messages(project_id, ids=[item["id"] for item in originals], db=db)
        current = [{"id": row["id"], "content": row["content"]} for row in rows]
        if current != originals or text != "\n\n".join(row["content"] for row in rows):
            raise ActionConflict("Original user messages changed or are no longer authorized for this project")
        return {"originals_epoch": rows[0]["epoch"], "original_turns": [row["turn_id"] for row in rows],
                "originals_digest": hashlib.sha256(encode(originals).encode()).hexdigest()}

    def _inline_root(self, root, *, db=None, basis=None):
        path = Path(root).expanduser()
        if not path.is_absolute():
            raise ValueError("The directory for an inline contract must be an absolute path")
        binding = self._root_binding(path)
        if basis in (None, "policy") and any(Path(binding["root"]).is_relative_to(Path(allowed))
                                              for allowed in self.actions.policy(db)["roots"]):
            return {**binding, "read_basis": "policy"}
        # Registration already allows reading this exact project. Do not turn a registration
        # created by this approval into a substitute for a subsequently revoked path grant.
        if basis in (None, "registered"):
            args = ("SELECT id FROM projects WHERE root=? AND archived=0", (binding["root"],))
            existing = self.store.one(*args) if db is None else db.execute(*args).fetchone()
            if existing:
                return {**binding, "read_basis": "registered"}
        raise PermissionError("Authorize reading this project directory before preparing its ticket")

    def _new_contract_root(self, root, *, db=None):
        binding = self._inline_root(root, db=db)
        if os.path.lexists(Path(binding["root"]) / "ascendfirst.json"):
            raise ToolProblem("saved_contract", "This directory has a saved contract.",
                              "Omit contract to use its existing checks. Select the registered project by ID "
                              "or use the active project. Ticket-specific settings belong in options.")
        return binding

    def _inline_contract(self, root, data, *, db=None):
        binding = self._new_contract_root(root, db=db)
        directory = Path(binding["root"])
        declared_root = data.get("root")
        if declared_root is not None and (not isinstance(declared_root, str) or not declared_root.strip()
                                          or (directory / declared_root).resolve() != directory):
            raise ValueError("Contract root must match the approved project directory")
        contract = ProjectContract.from_dict(data, root=directory)
        validate_inline_checks(data, contract)
        unknown = set(contract.acceptance) - {"require_verify", "require_comparison_context", "primary_metric",
                  "max_metric", "max_regression_percent", "min_improvement_percent", "comparison_anchor", "paired_pairs"}
        if unknown:
            raise ValueError("Unknown acceptance rules: " + ", ".join(sorted(unknown)) +
                             ". Put user targets in options.criteria and use the stage reports for evidence.")
        return binding, contract

    def _ticket_contract(self, ticket, project):
        if ticket["spec"].get("contract_source") == "inline":
            contract = self.evaluator.contract(ticket["id"])
            if contract.root != Path(project["root"]):
                raise ActionConflict("Registered project no longer matches the frozen ticket directory")
            self._inline_root(project["root"], basis=ticket["spec"].get("read_basis", "policy"))
            return contract
        contract = ProjectContract.load(project["root"])
        if ticket["spec"].get("environment"):
            contract.target = self.evaluator.contract(ticket["id"]).target
        return contract

    def _ticket_binding(self, project_id=None, goal=None, options=None, originals=None, *, root=None, contract=None):
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("A natural-language goal is required")
        if options is not None and not isinstance(options, dict):
            raise ValueError("Ticket options must be an object")
        options = options or {}
        if "originals" in options:
            raise ValueError("Ticket originals must come from recorded user messages")
        inline = project_id is None
        if inline:
            binding, contract = self._inline_contract(root, contract)
            binding["contract_source"] = "inline"
            project = self.store.one("SELECT id,version,archived FROM projects WHERE root=?", (binding["root"],))
            if project is not None and project["archived"]:
                raise ValueError("Reactivate the archived project before creating a ticket")
            project_id = project["id"] if project is not None else None
        else:
            project = self._project(project_id)
            binding = self._root_binding(project["root"])
            contract = ProjectContract.load(project["root"])
        saved_contract = None if inline else contract
        contract = self.environments.bind(contract, options.get("environment"))
        validate_objectives(contract, options)
        if "initial_draft" in options:
            validate_draft_files(contract, options["initial_draft"])
        handoff = self._bind_originals(project_id, goal, originals)
        if missing := unattributed_targets(options, originals or (), contract.metrics):
            handoff["unattributed_targets"] = missing
        settings = self.advanced_settings()
        declared = contract.as_dict().get("budget", {})
        supplied = options.get("budget_grant", {})
        if not isinstance(supplied, dict) or not isinstance(declared, dict):
            raise ValueError("A ticket budget must be an object")
        pairs = contract.acceptance.get("paired_pairs", 0)
        continuous = options.get("continue_research", False)
        policy = self.actions.policy()["budget_grant"]
        ceiling = budget_ceiling(declared, policy, pairs=pairs)
        requested = {**declared, **ceiling, **supplied}
        if "max_evals" in supplied and "max_physical_runs" not in (declared.keys() | policy.keys() | supplied.keys()):
            # A narrower logical request derives its own matching physical request.
            requested.pop("max_physical_runs", None)
        extended = continuous or timed(requested)
        budget = execution_budget(requested, pairs=pairs, defaults=settings, continuous=continuous)
        if budget.get("max_cycles", 1) < 1 or budget["max_model_calls_per_cycle"] < 1:
            raise ValueError("A ticket needs a positive cycle and model budget")
        project_budget = execution_budget({}, pairs=0 if inline else pairs, defaults=settings)
        if extended:
            project_budget = {k: project_budget[k] for k in PER_CYCLE}
        project_budget.update(ceiling)
        grant = ExecutionGrant.freeze(contract, budget, exclude=self.state_dir).as_dict()
        fingerprint = {key: value for key, value in grant.items() if key != "budget_grant"}
        selected_options = encode({key: value for key, value in options.items() if key != "budget_grant"})
        if selected_options != "{}":
            binding["ticket_options_digest"] = hashlib.sha256(selected_options.encode()).hexdigest()
        valid_grant = False
        for ticket in (() if inline else self.store.tickets()):
            if ticket["project_id"] != project_id or ticket["goal"] != goal or not ticket.get("grant_id"):
                continue
            approved = self.actions.get(ticket["grant_id"])
            if not approved or approved["status"] != "succeeded":
                continue
            params = approved["params"]
            if params.get("originals") != originals or encode({key: value for key, value in
                    (params.get("options") or {}).items() if key != "budget_grant"}) != selected_options:
                continue
            previous = approved["bindings"].get("execution_grant", {})
            previous_budget = previous.get("budget_grant", {})
            if all(previous.get(key) == value for key, value in fingerprint.items()) and fits(
                    grant["budget_grant"], previous_budget, extended=extended):
                if missing and not (approved["origin"] == "control_plane" or set(missing) <= set(
                        approved["bindings"].get("unattributed_targets", ()))):
                    continue
                handoff.pop("unattributed_targets", None)
                valid_grant = True
                break
        return {**binding, **handoff, "project_id": project_id,
                "model_id": options.get("model_id"), "extended": extended,
                "project_budget": project_budget, "budget_ceiling": ceiling,
                "project_execution": project_execution(saved_contract, contract),
                "project_version": project["version"] if project is not None else None,
                "execution_grant": grant, "budget_grant": grant["budget_grant"], "valid_grant": valid_grant}

    def _steer_binding(self, ticket_id, message, originals=None, changes=None):
        if not isinstance(message, str) or not message.strip():
            raise ValueError("A steering message is required")
        ticket = self.ticket(ticket_id)
        project = self._project(ticket["project_id"])
        root = self._root_binding(project["root"])
        root.update(self._bind_originals(project["id"], message, originals))
        grant = ticket["options"].get("execution_grant")
        if grant is not None or changes:
            contract = self._ticket_contract(ticket, project)
        if grant is not None:
            ExecutionGrant.from_dict(grant).revalidate(contract, exclude=self.state_dir, check_baseline=False)
        if changes:
            validate_objectives(contract, changes, previous=self.tickets_service.detail(ticket_id)["assessment"])
            root["goal_changes_digest"] = hashlib.sha256(encode(changes).encode()).hexdigest()
            if changes.get("criteria") or "continue_research" in changes:
                root["handoff_review"] = True
        return {**root, "version": ticket["version"], "attempt_no": ticket["attempt_no"], "valid_grant": bool(grant)}

    def _control_binding(self, kind, ticket_id):
        if kind in {"resume_ticket", "restart_ticket"}:
            return self._steer_binding(ticket_id, kind)
        ticket = self.ticket(ticket_id)
        return {"attempt_no": ticket["attempt_no"]}

    def _read_binding(self, kind, params):
        optional = {"list_files": {"limit", "offset"}, "read_file": {"start_line", "end_line"}, "search_files": {"query", "limit"}}
        if not params.keys() <= optional[kind] | {"root", "path"} or not all(
                isinstance(params.get(key), str) for key in ("root", "path")):
            raise ValueError("Invalid file read arguments")
        for key in ("limit", "start_line", "end_line"):
            if params.get(key) is not None and (type(params[key]) is not int or params[key] < 1):
                raise ValueError(f"{key} must be a positive integer")
        if kind == "search_files" and (not isinstance(params.get("query"), str) or not params["query"]):
            raise ValueError("A nonempty search string is required")
        root = params["root"]
        file = self._workspace_path(root, params.get("path", "."))
        if kind == "search_files" and self.state_dir.is_relative_to(file):
            raise ValueError("Choose a search folder outside private workspace state")
        return {**self._root_binding(root), "path": str(file)}

    def _list_files(self, root, path=".", limit=100, offset=0):
        return [entry for entry in file_list(root, path, limit, offset)
                if not (root / entry["path"]).resolve().is_relative_to(self.state_dir)]

    def _read_project_file(self, method, root, path, **args):
        return method(Path(root), path=path, **args)

    def _new_copy(self, root):
        session = CommandCopy(tempfile.TemporaryDirectory(prefix="cmd-", dir=self.state_dir, ignore_cleanup_errors=True))
        try:
            copy_snapshot(Path(root), Path(session.name) / "source", exclude=self.state_dir)
        except BaseException:
            session.cleanup()
            raise
        return session

    @staticmethod
    def _copy_source(session):
        source = Path(session.name) / "source"
        if source.resolve() != source or not source.is_dir():
            raise CopyUnavailable("The command copy is no longer available.")
        return source

    def _default_directory(self, *, create=False):
        # Check the parent before creating or traversing its child.
        for path in (self.default_workspace.parent, self.default_workspace):
            if create:
                path.mkdir(mode=0o700, exist_ok=True)
            if path.resolve(strict=True) != path or not path.is_dir():
                raise ValueError("The default workspace directory is unavailable.")
        return self.default_workspace

    def default_root(self):
        if threading.current_thread() is not self._chat_thread or not self._chat_active:
            raise PermissionError("The default workspace requires an active main chat turn.")
        with self._default_lock:
            return self._default_directory(create=True)

    @contextmanager
    def _use_copy(self, session):
        """A caller pins under the registry lock before waiting for the copy."""
        try:
            with session.lock:
                yield self._copy_source(session)
        finally:
            with self._copy_lock:
                session.users -= 1
                cleanup = session.retired and not session.users
            if cleanup:
                session.cleanup()

    @contextmanager
    def _command_copy(self, root, *, create=False, allow_default=False):
        if threading.current_thread() is not self._chat_thread or not self._chat_active:
            raise PermissionError("Only an active main chat turn can read its command copy.")
        root = str(Path(root).resolve())
        key = self._chat_active, root
        if Path(root) == self.default_workspace or allow_default and key not in self._copies:
            with self._default_lock:
                yield self.default_root()
            return
        with self._copy_lock:
            session = self._copies.get(key)
            if not session and create:
                if not self.store.one("SELECT 1 FROM projects WHERE root=? AND archived=0", (root,)):
                    raise PermissionError("Select a registered project before starting an experiment.")
                session = self._copies[key] = self._new_copy(root)
            if not session:
                raise ValueError("This project has no command copy in the current turn.")
            session.users += 1
        with self._use_copy(session) as source:
            yield source

    def edit_copy(self, root, path, *, content=None, **edit):
        if not relative_path(path):
            raise ValueError("An experiment edit requires a relative path")
        with self._command_copy(root, create=True) as source:
            file = safe_path(source, path)
            previous = file.read_bytes() if file.is_file() else None
            if edit:
                if previous is None:
                    raise FileNotFoundError(path)
                content = edit_content(previous.decode("utf-8"), **edit)
            changed = previous != content.encode("utf-8")
            if changed and source == self.default_workspace:
                action = self.request_approval("write_file", {"root": str(source), "path": path, "content": content},
                                               role="general_coder", caller_role="main_chat")
                if action["status"] != "succeeded":
                    return {"approval": action}
                return {"workspace": "default", "path": path, "changed": action["receipt"]["changed"]}
            if changed:
                atomic_text(file, content)
            return {"workspace": "copy", "path": path, "changed": changed}

    def draft_from_copy(self, root, paths, *, allow_default=False):
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and relative_path(p) for p in paths):
            raise ValueError("Command copy references require relative file paths")
        with self._command_copy(root, allow_default=allow_default) as source:
            return {p: safe_path(source, p).read_bytes().decode("utf-8") for p in paths}

    def read_project(self, kind, root, path, *, strict=False, workspace="project", **args):
        root = Path(root).resolve()
        if workspace == "copy" or root == self.default_workspace and workspace == "project":
            with self._command_copy(root, create=strict) as source:
                method = {"list_files": file_list, "read_file": file_read, "search_files": file_search}[kind]
                return method(source, path=path, **args)
        if workspace != "project":
            raise ValueError("Choose project or an active command copy within this main chat turn.")
        allowed = [Path(row["root"]) for row in self.store.projects()]
        if strict:
            policy = self.actions.policy()
            allowed.extend(Path(p) for p in (*policy["roots"], *policy["mounts"]))
        project = any(root.is_relative_to(item) for item in allowed)
        method = {"list_files": self._list_files, "read_file": file_read, "search_files": file_search}[kind]
        arguments = {"root": str(root), "path": path, **args}
        if project:
            self._read_binding(kind, arguments)
            return self._read_project_file(method, **arguments)
        if strict:
            raise PermissionError("Project root is outside the caller's authorized scope")
        approval = self.request_approval(kind, arguments)
        return {"approval": approval} if approval["status"] == "pending" else approval["receipt"]

    def request_approval(self, action, arguments, *, request_key=None, role="main_chat", caller_role=None,
                         scope=None, origin="main", subject=""):
        if origin == "main" and threading.current_thread() is self._chat_thread:
            scope = {**(scope or {}), "turn_id": self._chat_active}
            if (action in {"run_command", "write_file"} and arguments.get("root") == str(self.default_workspace)
                    and self.router.material_project is None):
                scope["default_workspace"] = True
            if action == "run_command" and arguments.get("workspace", "copy") == "copy":
                with self._copy_lock:
                    if previous := self._copies.get((self._chat_active, str(Path(arguments["root"]).resolve()))):
                        scope["copy_id"] = Path(previous.name).name
        new_project = action == "save_contract" and not any(
            Path(row["root"]) == Path(arguments["root"]).resolve() for row in self.store.projects())
        if action == "write_file" and (role == "main_chat" or (scope or {}).get("default_workspace")):
            scope = {**(scope or {}), "confirm_overwrite": True}
        approval = self.actions.propose(action, arguments, request_key=request_key,
                                        require_confirmation=new_project, role=role, caller_role=caller_role,
                                        scope=scope, origin=origin, subject=subject)
        if not origin.startswith("side:"):
            self.events.emit("approval.requested" if approval["status"] == "pending" else "approval.updated", approval)
        return approval

    def request_command(self, root, command, timeout=60, runner_path=None, runner_content=None, workspace="copy",
                        *, approval_reason=""):
        return self.request_approval("run_command", {"root": str(root), "command": command, "timeout": timeout,
                                                     "runner_path": runner_path, "runner_content": runner_content,
                                                     "workspace": workspace}, subject=approval_reason)

    def _release_copies(self, *, turn=None, keep=None):
        cleanup = []
        with self._copy_lock:
            for key in list(self._copies):
                if key[0] != keep and (turn is None or key[0] == turn):
                    session = self._copies.pop(key)
                    session.retired = True
                    if not session.users:
                        cleanup.append(session)
        for session in cleanup:
            session.cleanup()

    def _pending_chat_approval(self, turn_id):
        return self.store.one("""SELECT 1 FROM actions WHERE status IN ('pending','running')
             AND json_extract(bindings,'$._authority.scope.turn_id')=? LIMIT 1""", (turn_id,))

    def _approved_command(self, root, args, *, reused=False):
        runner_path, runner_content = args.get("runner_path"), args.get("runner_content")
        if runner_path is not None:
            path = safe_path(root, runner_path)
            persistent = args["workspace"] == "project" or Path(root) == self.default_workspace
            if persistent and path.exists():
                if path.read_bytes() != runner_content.encode("utf-8"):
                    return ActionOutcome("failed", {"error": f"Runner path is in use: {runner_path}"})
            else:
                atomic_text(path, runner_content, create_only=persistent)
        result = run_command(args["command"], str(root), args.get("timeout", 60))
        for stream in ("stdout", "stderr", "cleanup_error"):
            if stream in result:
                result[stream] = self._redact(result[stream])
        return {**result, "workspace": args["workspace"], "working_directory": str(root), "reused_copy": reused}

    @staticmethod
    def _assert_bound(action, actual):
        if actual != {key: value for key, value in action["bindings"].items() if key != "_authority"}:
            raise ActionConflict("Resource binding changed before execution")

    def _execute_command(self, args, action):
        try:
            if action["bindings"].get("default_workspace"):
                with self._default_lock:
                    self._assert_bound(action, self._command_binding(**args))
                    return self._approved_command(self._default_directory(), args, reused=True)
            return self._run_bound_command(args, action)
        except CopyUnavailable as error:
            return ActionOutcome("failed", {"started": False, "error": str(error)})

    def _run_bound_command(self, args, action):
        try:
            self._assert_bound(action, self._command_binding(**args))
        except (OSError, TypeError, ValueError) as error:
            return ActionOutcome("failed", {"error": self._redact(str(error))})
        if args["workspace"] == "project":
            return self._approved_command(args["root"], args)
        scope = action["bindings"]["_authority"].get("scope", {})
        key = scope.get("turn_id"), action["bindings"]["root"]
        if args["workspace"] == "fresh" or key[0] is None:
            session = self._new_copy(key[1])
            try:
                return self._approved_command(self._copy_source(session), args)
            finally:
                session.cleanup()
        with self._copy_lock:
            session = self._copies.get(key)
            if scope.get("copy_id") != (Path(session.name).name if session else None):
                return ActionOutcome("failed", {"error": "The previously approved working copy is no longer available."})
            reused = session is not None
            if session is None:
                session = self._copies[key] = self._new_copy(key[1])
            session.users += 1
        with self._use_copy(session) as source:
            return self._approved_command(source, args, reused=reused)

    def _execute_save_contract(self, args, action):
        self._assert_bound(action, self._contract_binding(**args))
        return self.save_contract(**args)

    def _recover_saved_contract(self, action):
        args, binding = action["params"], action["bindings"]
        try:
            actual = self._contract_binding(**args)
            previous, current = binding["file_change"], actual["file_change"]
            if (binding["root_identity"], previous["path"]) != (actual["root_identity"], current["path"]):
                return ActionOutcome("unknown", {"error": "The approved contract path changed during restart"})
            if current["before"] == previous["after"]:
                spec = ProjectContract.from_dict(args["contract"], root=args["root"])
                project = next((row for row in self.store.projects() if row["root"] == str(spec.root)), None)
                name = args.get("name") or spec.name
                if not project or project["name"] != name:
                    project = self.store.save_project({"root": str(spec.root), "name": name})
                return ActionOutcome("succeeded", {"project": project, "path": current["path"], "contract": spec.as_dict()})
            if current["before"] == previous["before"]:
                return ActionOutcome("failed", {"error": "No approved contract write was committed"})
        except (OSError, TypeError, ValueError) as error:
            return ActionOutcome("unknown", {"error": self._redact(str(error))})
        return ActionOutcome("unknown", {"error": "The contract file differs from both authorized versions"})

    def _redact(self, text):
        redact = getattr(self.providers, "redact", None)
        return redact(text) if redact else text

    def _approval_expired(self, action_id, origin):
        if not origin.startswith("side:"):
            self.events.emit("approval.updated", {"id": action_id, "status": "expired"})

    def confirm_approval(self, approval_id, approve=True, expected_digest=None, *, continue_turn=False):
        if type(approve) is not bool:
            raise ValueError("Approval decision must be boolean")
        if type(continue_turn) is not bool:
            raise ValueError("continue_turn must be a boolean")
        with self._chat_condition:
            if self._closed:
                raise RuntimeError("Workspace is shutting down")
            self._approval_inflight += 1
        try:
            self.store.track_chat_approval(approval_id, expected_digest, continue_turn)
            try:
                approval = self.actions.confirm(approval_id, approve, request_digest=expected_digest)
            except ActionConflict:
                if (approval := self.actions.get(approval_id)) and approval["status"] == "expired":
                    self._receive_chat_approval(approval)
                raise
            return self._receive_chat_approval(approval)
        finally:
            with self._chat_condition:
                self._approval_inflight -= 1
                self._chat_condition.notify_all()

    def _receive_chat_approval(self, approval):
        resolved = {"approval": approval, "result": approval["receipt"]}
        origin = approval["bindings"].get("_authority", {}).get("scope", {}).get("turn_id")
        with self._chat_condition:
            intent = self.store.get_setting(f"chat.approval:{approval['id']}", None)
            receipt_turn = intent["turn_id"] if origin is None and isinstance(intent, dict) else origin
            active = receipt_turn is not None and self._chat_active == receipt_turn
            if intent is not None and not active:
                # Active groups will consume the persisted decision before the next model call.
                turn = self.store.record_approval(approval, active_turn=self._chat_active, allow_resume=not self._closed)
                if turn is not None:
                    resolved["continued_turn_id"] = turn
                    self._chat_condition.notify()
                elif origin is not None and not self._pending_chat_approval(origin) and not self.store.one(
                        "SELECT 1 FROM turns WHERE id=? AND status='pending'", (origin,)):
                    self._release_copies(turn=origin)
        # Actions._claim already notifies once on expiration, even across retries.
        if approval["status"] != "expired":
            self.events.emit("approval.updated", approval)
        if intent is not None and not active:
            self.events.emit("chat.updated", {"turn_id": receipt_turn})
        return resolved

    def register_project(self, data):
        root = Path(data["root"]).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Project directory does not exist: {root}")
        self._root_binding(root)
        return self.store.save_project({**data, "root": str(root)})

    def save_contract(self, root, contract, name=None):
        project_contract = ProjectContract.from_dict(contract, root=root)
        if not project_contract.root.is_dir():
            raise ValueError(f"Project directory does not exist: {project_contract.root}")
        self._root_binding(project_contract.root)
        path = project_contract.save()
        project = self.store.save_project({"root": str(project_contract.root), "name": name or project_contract.name})
        self.events.emit("project.contract", {"project": project, "contract": project_contract.as_dict()})
        return {"project": project, "path": str(path), "contract": project_contract.as_dict()}

    def create_ticket(self, project_id, goal, options=None):
        return self._trusted("create_ticket", {"project_id": project_id, "goal": goal, "options": options})

    def _trusted(self, kind, arguments):
        action = self.actions.propose_trusted(kind, arguments)
        if action["status"] != "succeeded":
            raise ValueError((action["receipt"] or {}).get("error", f"Action ended as {action['status']}"))
        return action["receipt"]

    def _create_ticket(self, args, action):
        bound = action["bindings"]
        project_id, goal, options = bound["project_id"], args["goal"], args.get("options")
        inline = bound.get("contract_source") == "inline"
        if inline:
            _, contract = self._inline_contract(args["root"], args["contract"])
        else:
            contract = ProjectContract.load(self._project(project_id)["root"])
        grant = ExecutionGrant.from_dict(bound["execution_grant"])
        if (options or {}).get("environment"):
            contract.target = grant.contract["target"]
        grant.revalidate(contract, exclude=self.state_dir)
        # A new project has no registered skill scope before the atomic registration and insert.
        knowledge = self.knowledge.capture(contract.root if project_id is not None else None)
        spec = {**(options or {}), "contract": contract.as_dict(), "execution_grant": grant.as_dict(),
                "approved_at": action["updated_at"],
                "knowledge_snapshot": knowledge, "contract_source": "inline" if inline else "file"}
        if inline:
            spec["read_basis"] = bound["read_basis"]
        if args.get("originals") is not None:
            spec["originals"] = args["originals"]
        with self._condition:
            with self.store.transaction() as db:
                self._bind_originals(project_id, goal, args.get("originals"), db=db)
                if inline:
                    current_root, _ = self._inline_contract(args["root"], args["contract"], db=db)
                    if (current_root["root_identity"] != bound["root_identity"]
                            or current_root["read_basis"] != bound["read_basis"]):
                        raise ActionConflict("Project directory changed before ticket creation")
                    registered = db.execute("SELECT id,version,archived FROM projects WHERE root=?",
                                            (str(contract.root),)).fetchone()
                    if project_id is None and registered is None:
                        project = self.store.save_project({"root": str(contract.root), "name": contract.name}, db=db)
                        project_id = project["id"]
                    elif (not registered or registered["archived"] or
                          (registered["id"], registered["version"]) != (project_id, bound["project_version"])):
                        raise ActionConflict("Project identity changed before ticket creation")
                else:
                    registered = db.execute("SELECT version,root FROM projects WHERE id=? AND archived=0",
                                            (project_id,)).fetchone()
                    if not registered or (registered["version"], registered["root"]) != (
                            bound["project_version"], str(contract.root)):
                        raise ActionConflict("Project identity changed before ticket creation")
                ticket = self.store.create_ticket(project_id, goal, spec, grant_id=action["id"], db=db)
            return self.tickets_service.publish(ticket)

    def _control_ticket(self, args, action):
        return self.tickets_service.control(args, action)

    def _recover_input(self, action):
        entry = self.store.one("SELECT ticket_id FROM inputs WHERE action_id=?", (action["id"],))
        if entry:
            return ActionOutcome("succeeded", self.ticket(entry["ticket_id"]))
        return ActionOutcome("failed", {"error": "No ticket control action was committed"})

    def pause_ticket(self, ticket_id):
        return self._trusted("pause_ticket", {"ticket_id": ticket_id})

    def resume_ticket(self, ticket_id):
        return self._trusted("resume_ticket", {"ticket_id": ticket_id})

    def stop_ticket(self, ticket_id):
        return self._trusted("stop_ticket", {"ticket_id": ticket_id})

    def restart_ticket(self, ticket_id):
        return self._trusted("restart_ticket", {"ticket_id": ticket_id})

    def steer_ticket(self, ticket_id, message, changes=None):
        return self._trusted("steer_ticket", {"ticket_id": ticket_id, "message": message, "changes": changes})

    def _steer_ticket(self, args, action):
        with self._chat_condition:
            ticket = self.ticket(args["ticket_id"])
            self._bind_originals(ticket["project_id"], args["message"], args.get("originals"))
            return self.tickets_service.steer(args, action)

    def replan_ticket(self, ticket_id, reason="", *, expected_version=None):
        return self.tickets_service.replan(ticket_id, reason, expected_version=expected_version)

    def extend_ticket_budget(self, ticket_id, changes, *, expected_version):
        allowed = TOTALS | PER_CYCLE.keys() | {"deadline_at"}
        if not isinstance(changes, dict) or not changes or not changes.keys() <= allowed or any(
                type(value) is not int or value < 0 for value in changes.values()):
            raise ValueError("A budget extension requires nonnegative integer limits")
        ticket = self.ticket(ticket_id)
        if type(expected_version) is not int or ticket["version"] != expected_version:
            raise ActionConflict("Ticket version changed")
        if ticket["status"] in {"queued", "running"}:
            raise ActionConflict("Pause the ticket before extending its budget")
        project = self._project(ticket["project_id"])
        contract = self._ticket_contract(ticket, project)
        grant = ExecutionGrant.from_dict(ticket["spec"]["execution_grant"])
        grant.revalidate(contract, exclude=self.state_dir, check_baseline=False)
        previous = self.tickets_service.budget(ticket)
        if not changes.keys() <= previous.keys():
            raise ValueError("Only existing limits can be extended")
        if any(value < previous[key] for key, value in changes.items()):
            raise ValueError("An extension cannot reduce an existing budget")
        budget = {**previous, **changes}
        if "max_evals" in changes and "max_physical_runs" not in changes:
            pairs = int(contract.acceptance.get("paired_pairs", 0))
            if previous["max_physical_runs"] == physical_limit(previous["max_evals"], pairs):
                budget["max_physical_runs"] = max(budget["max_physical_runs"],
                                                  physical_limit(budget["max_evals"], pairs))
        budget = execution_budget(budget, pairs=contract.acceptance.get("paired_pairs", 0),
                                  continuous=ticket["spec"].get("continue_research", False))
        spec = {**ticket["spec"], "execution_grant": {**grant.as_dict(), "budget_grant": budget}}
        if timed(changes) and self.store.ticket_deadline({**ticket, "spec": spec}) <= time.time():
            raise ValueError("The extended deadline must be in the future, counted from the original approval")
        action_id, stamp = new_id(), now()
        params = encode({"ticket_id": ticket_id, "budget": budget})
        bindings = encode({"version": expected_version, "contract_digest": grant.contract_digest, "budget": previous})
        digest = hashlib.sha256(encode([params, bindings]).encode()).hexdigest()
        with self._condition, self.store.transaction() as db:
            if ticket["spec"].get("contract_source") == "inline":
                self._inline_root(project["root"], db=db, basis=ticket["spec"].get("read_basis", "policy"))
            if db.execute("""UPDATE tickets SET spec=?,version=version+1 WHERE id=? AND version=?
                          AND status NOT IN ('queued','running') AND EXISTS
                          (SELECT 1 FROM projects WHERE id=? AND version=? AND archived=0)""",
                          (encode(spec), ticket_id, expected_version, project["id"], project["version"])).rowcount != 1:
                raise ActionConflict("Ticket or project changed")
            policy = self.actions.policy(db)["revision"]
            db.execute("""INSERT INTO actions(id,request_key,digest,origin,kind,subject,params,bindings,policy_rev,
                          status,receipt,created_at,updated_at)
                          VALUES (?,?,?,'control_plane','extend_ticket_budget',?,?,?,?,'succeeded',?,?,?)""",
                       (action_id, action_id, digest, ticket_id, params, bindings, policy, params, stamp, stamp))
            self.store.add_input(ticket_id, action_id, "budget_extension", budget, db=db)
            updated = self.store.ticket(ticket_id, db=db)
            self.store._index_ticket(db, updated)
        self.events.emit("ticket.updated", updated, ticket_id)
        return self.ticket_details(ticket_id)

    def ticket_details(self, ticket_id):
        return self.tickets_service.detail(ticket_id)

    def distill_ticket(self, ticket_id, *, automatic=False):
        ticket = self.ticket(ticket_id)
        model_id = ticket["options"].get("model_id")
        authorized = True
        if automatic:
            grant = self.actions.get(ticket["grant_id"]) if ticket["grant_id"] else None
            authorized = bool(grant and grant["kind"] == "create_ticket" and grant["status"] in {"running", "succeeded"}
                              and grant["bindings"].get("execution_grant", {}).get("contract_digest")
                              == ticket["spec"]["execution_grant"]["contract_digest"]
                              and (grant["params"].get("options") or {}).get("distill") is True)
        cards = self.memory.distill_from_ticket(ticket_id, lambda messages: self.complete(
            messages, model_id=model_id, purpose="distill"), automatic=automatic,
            model_authorized=authorized, policy_version=self.actions.policy()["revision"])
        for card in cards:
            self.events.emit("memory.updated", card, ticket_id)
        return cards

    def _auto_distill(self, ticket):
        ticket_id = ticket["id"]
        if ticket["options"].get("distill") is not True or not self.advanced_settings()["auto_distill"]:
            return
        try:
            self.distill_ticket(ticket_id, automatic=True)
        except Exception as exc:
            self.events.emit("memory.updated", {"status": "distill_failed"}, ticket_id)

    def close(self):
        with self._chat_condition:
            if self._closed:
                return
            self._closed = True
            for ready, result in self._chat_waiters.values():
                result.append(RuntimeError("Workspace is shutting down"))
                ready.set()
            self._chat_waiters.clear()
            self._chat_condition.notify_all()
        with self._side_lock:
            for side in tuple(self._sides):
                self._drop_side(side)
        self._side_stop.set()
        self._side_thread.join()
        tickets_closed = self.tickets_service.close()
        self._chat_thread.join(timeout=2)
        if self._chat_thread.is_alive() or tickets_closed is False or self._approval_inflight:
            threading.Thread(target=self._close_after_threads, daemon=True).start()
        else:
            self._close_after_threads()

    def _close_after_threads(self):
        self._chat_thread.join()
        self.tickets_service.join()
        with self._chat_condition:
            self._chat_condition.wait_for(lambda: not self._approval_inflight)
        self._release_copies()
        self.store.close()
