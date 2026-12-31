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

from .actions import ActionConflict, ActionOutcome, ActionService, ExecutionGrant, command_argv, file_write_binding
from .budget import ORDINARY_LIMITS, PER_CYCLE, TOTALS, budget_ceiling, execution_budget, fits, pair_capacity, physical_limit, timed
from .agent import (ROUTER_SCOPE, MainChatAgent, SideSession, approval_instructions_active, atomic_text, edit_content,
                    file_list, file_read, file_search, ticket_scope)
from .chat_activity import ACTIVITY_TOOLS, valid_target
from . import chat_trace
from .chat_edits import MAX_BYTES as EDIT_LIMIT, edit_summaries, record_edit
from .chat_output import ANSWER_PREFIXES, split_answer_prefix
from .codex_cli import CODEX_ID, EFFORT as CODEX_EFFORT, MODEL as CODEX_MODEL, CodexConnection
from .context import ContextLimits
from .eval import (COMMAND_OUTPUT_LIMIT_BYTES, Evaluator, ProjectContract, WorkspacePreparationCancelled, copy_snapshot,
                   relative_path, run_command, safe_path, validate_draft_files)
from .stages import validate_inline_checks, validate_inline_fields
from .environments import Environments, project_execution
from .feedback import ToolProblem
from .knowledge import Knowledge
from .measurements import command_measurement
from .metric_track import validate_track
from .memory import ExperienceMemory, MemoryConflict
from .objectives import unattributed_targets, validate_objectives
from .official_handoff import reference_selection, register_documents, selected_documents
from .providers import ModelSelection, ProviderError, ProviderRegistry, merge_usage_totals, select_effort, usage_totals
from .questions import Questions
from .skill_drafts import SkillDrafts
from .store import INHERIT_PROJECT, Store, decode, encode, new_id, now
from .tickets import TICKET_MODEL_CYCLE, CycleLimit, Tickets, ticket_role_model


ADVANCED_DEFAULTS = {
    "model_context_window": None, "max_output_tokens": None, "history_hot_cap": ContextLimits.hot_cap,
    "thinking_mode": "auto", "model_timeout": 120, "max_chat_calls": None, **ORDINARY_LIMITS,
    "max_repairs_per_cycle": None, "auto_distill": True, "protocol_compatibility": "auto",
}

class EventHub:
    _FIELDS = {
        "chat.updated": {"turn_id", "status", "epoch", "reason"},
        "approval.requested": {"id", "status"}, "approval.updated": {"id", "status"},
        "ticket.updated": {"id", "status", "version", "attempt_no"},
        "work.activity": {"work_id", "role", "active", "text", "since"},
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
    def __init__(self, state_dir, *, web_dir=None, clock=time.monotonic, side_timeout=90, enable_terminal=False,
                 work_protocol=2, work_concurrency=None):
        if type(work_protocol) is not int or work_protocol not in {1, 2}:
            raise ValueError("Unsupported ticket work protocol")
        self.work_protocol = work_protocol
        if work_concurrency is None:
            configured = os.environ.get("ASCENDFIRST_WORK_CONCURRENCY", "").strip()
            work_concurrency = int(configured) if configured.isdecimal() else 4 if not configured else None
        if type(work_concurrency) is not int or work_concurrency < 1:
            raise ValueError("ASCENDFIRST_WORK_CONCURRENCY must be a positive integer")
        self.work_concurrency = work_concurrency
        self.store = Store(state_dir)
        self.state_dir = self.store.state_dir
        self.web_dir = Path(web_dir) if web_dir is not None else None
        self.providers = ProviderRegistry(self.state_dir)
        self.search = self.store.search_index
        self.search.redact = self.providers.redact
        self.knowledge = Knowledge(self.state_dir, self.store, index=self.search)
        self.memory = ExperienceMemory(self.store, index=self.search)
        self.skill_drafts = SkillDrafts(self)
        self.evaluator = Evaluator(self.store, self.state_dir, redact=self._redact)
        self.events = EventHub()
        self.codex = CodexConnection(self.state_dir, on_change=self._codex_changed)
        self.environments = Environments(self.store, self.evaluator)
        self.questions = Questions(self)
        self.router = MainChatAgent(self)
        self._chat_condition = threading.Condition()
        self._chat_active = None
        self._chat_stop_event = None
        self._chat_active_tool = None
        self._chat_active_step = None
        self._chat_preview = None
        self._thinking_preview = None
        self._approval_inflight = 0
        self._chat_cancel_requested = None
        self._chat_steer_requested = None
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
        self.actions = ActionService(self.store, on_expire=self._approval_expired,
                                     validate_instructions=lambda snapshot: approval_instructions_active(self, snapshot))
        self.terminals = None
        self.extra_chat_tools = []
        if enable_terminal:
            from .terminal_sessions import TerminalSessions
            self.terminals = TerminalSessions(self)
            self.extra_chat_tools.append(self.terminals.schema())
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
        self.questions.thread.start()
        self.questions.wake.set()

    def ticket(self, ticket_id):
        ticket = self.store.ticket(ticket_id)
        if ticket is None:
            raise KeyError(ticket_id)
        return ticket

    def wait_for_ticket(self, ticket_id, cancelled):
        """Sleep on the scheduler condition without occupying a model or the evaluator."""
        def ready():
            if self.chat_cancelled(self._chat_active, current_tool=True) or (cancelled and cancelled()) or self.store.one(
                    """SELECT 1 FROM turns WHERE status='pending' AND json_extract(context,'$.scope')='router'
                       AND json_extract(context,'$.continue_on_approval') IS NULL LIMIT 1"""):
                return "interrupted"
            ticket = self.ticket(ticket_id)
            if ticket["status"] not in {"queued", "running"}:
                return "settled"
            # Finish a steered status read with the current ticket snapshot.
            # Only the wait ends. The independent worker is left running.
            if self._chat_active is not None and self._chat_steer_requested == self._chat_active:
                return "waiting"
            if ticket["status"] == "queued" and self.store.one(
                    """SELECT 1 FROM cycles c WHERE ticket_id=? AND attempt_no=?
                    AND json_extract(progress,'$.wait_reason') IN
                        ('no_new_evidence','waiting_storage','environment_unavailable','work_approval','work_dependency',
                         'work_command','model_unavailable')
                    AND NOT EXISTS(SELECT 1 FROM inputs i WHERE i.ticket_id=c.ticket_id
                                   AND i.seq>coalesce(json_extract(c.progress,'$.wait_cut'),c.cut))""",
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
        elif value["status"] == "running" and value["id"] == self._chat_steer_requested:
            value["steering"] = True
        return value

    @staticmethod
    def _identifier(value, field):
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError(f"Invalid {field}")
        return value

    def model_catalog(self):
        """The local worker is selectable, but never an API provider or chat default."""
        catalog = self.providers.list()
        if self.work_protocol == 2 and self.codex.enabled:
            if any(row["id"] == CODEX_ID for row in catalog):
                raise ActionConflict("已有同名模型编号 codex-cli。请断开 Codex CLI 或更改普通模型的编号。")
            catalog = [*catalog, {"id": CODEX_ID, "name": "Codex CLI", "model": CODEX_MODEL,
                        "executor": CODEX_ID, "protocol": CODEX_ID, "roles": ["planner", "coder"],
                        "default": False, "reasoning_efforts": [], "reasoning_effort": None}]
        return catalog

    def uses_codex(self, model_id):
        return (model_id == CODEX_ID and self.work_protocol == 2 and self.codex.enabled)

    def configure_codex(self, operation, options):
        if operation == "connect":
            if not options.keys() <= {"mode", "confirm_reuse"}:
                raise ValueError("不支持的 Codex CLI 连接参数。")
            mode = options.get("mode", "isolated")
            if mode not in ("isolated", "shared") or self.work_protocol != 2:
                raise ValueError("Codex CLI 连接方式或工单协议不支持。")
            if mode == "shared" and options.get("confirm_reuse") is not True and not self.codex.enabled:
                raise ValueError("请先确认复用本机 Codex 登录和个人配置的影响。")
            if any(row["id"] == CODEX_ID for row in self.providers.list()):
                raise ActionConflict("模型编号 codex-cli 已被占用，请先更改该模型编号。")
            return self.codex.connect(mode)
        if options:
            raise ValueError("Codex CLI 不接受额外配置或凭据。")
        return {"login": self.codex.login, "cancel": self.codex.cancel,
                "disconnect": self.codex.disconnect}[operation]()

    def _codex_changed(self, enabled):
        # A disconnected worker cannot become an implicit selection on reconnect.
        if self._closed:
            return
        event = {"section": "models"}
        if not enabled:
            with self.store.transaction() as db:
                saved = self.store.get_setting("model_selection", {}, db=db)
                remaining = {role: row for role, row in saved.items()
                             if role == "main" or row.get("id") != CODEX_ID}
                if saved != remaining:
                    event["version"] = self.store.set_setting("model_selection", remaining, db=db)
        self.events.emit("settings.updated", event)
        self.actions.expire_work()
        self.tickets_service.models_changed()

    def _model_revision(self, model_id):
        if self.uses_codex(getattr(model_id, "id", model_id)):
            if isinstance(model_id, ModelSelection):
                raise ValueError("Codex CLI 的推理强度已由工作台指定。")
            return hashlib.sha256(f"{CODEX_ID}/{CODEX_MODEL}/{CODEX_EFFORT}".encode()).hexdigest()
        try:
            return self.providers.profile_revision(model_id)
        except (ProviderError, KeyError):
            return None

    def model_selection(self, catalog=None, *, db=None):
        """Return explicit workspace overrides only. A missing role uses the catalog default."""
        saved = self.store.get_setting("model_selection", db=db)
        if not saved:
            return {}
        profiles = {item["id"]: item for item in (self.model_catalog() if catalog is None else catalog)}
        choices = {}
        for role, pick in saved.items():
            profile = profiles.get(pick["id"])
            if profile is None or role not in profile.get("roles", ("main", "planner", "coder")):
                continue
            if role == "main":
                choices["model_id"] = profile["id"]
            else:
                choices.setdefault("role_models", {})[role] = profile["id"]
            effort = pick.get("effort")
            if effort and effort in (profile.get("reasoning_efforts") or ()):
                choices.setdefault("model_efforts", {})[role] = effort
        return choices

    def role_model(self, role, initial=None):
        """Resolve at the start of an invocation, never from the model that woke it."""
        catalog = self.model_catalog()
        # Only an explicit, current API request can provide a compatibility
        # default. Historical ticket snapshots predate the workbench picker.
        if initial and initial.get("request_models") and self.store.get_setting("model_selection") is None:
            choices = initial
        else:
            choices = self.model_selection(catalog)
        # Keep an active tool group on the same model even if the default changes.
        return ticket_role_model(choices, role) or next((item["id"] for item in catalog if item["default"]), None)

    def set_model_selection(self, role, model_id, reasoning_effort=None):
        if role not in ("main", "planner", "coder"):
            raise ValueError("请选择主对话、规划器或编排器。")
        catalog = self.model_catalog()
        if model_id is not None:
            self._identifier(model_id, "model ID")
            if not any(item["id"] == model_id and role in item.get("roles", (role,)) for item in catalog):
                raise ValueError("该模型已不可用，请重新选择。")
            self._effort_revision(model_id, reasoning_effort)
        elif reasoning_effort is not None:
            raise ValueError("请先选择模型，再选择推理强度。")
        with self.store.transaction() as db:
            saved = self.store.get_setting("model_selection", {}, db=db)
            if model_id is None:
                saved.pop(role, None)
            else:
                saved[role] = {"id": model_id, "effort": reasoning_effort}
            version = self.store.set_setting("model_selection", saved, db=db)
            result = self.model_selection(catalog, db=db)
        self.events.emit("settings.updated", {"section": "models", "version": version})
        self.tickets_service.models_changed()
        return result

    def _resolve_models(self, model_id=None, role_models=None, model_efforts=None, *, submitted=False):
        """Resolve once at submission. Each explicit pick replaces only its own role's defaults."""
        if model_id is not None:
            self._identifier(model_id, "model ID")
            if self.uses_codex(model_id):
                raise ValueError("Codex CLI 仅适用于规划器和编排器。")
        if role_models is not None and (not isinstance(role_models, dict) or set(role_models) - {"planner", "coder"}):
            raise ValueError("模型选择只支持规划器和编排器。")
        efforts = self._model_efforts(model_id, role_models, model_efforts)
        catalog = [] if submitted else self.model_catalog()
        default = next((item["id"] for item in catalog if item["default"]), None)
        saved = {} if submitted else self.model_selection(catalog)
        roles = dict(role_models or {})
        if model_id is not None:
            roles["main"] = model_id
        for role, level in saved.get("model_efforts", {}).items():
            if role not in roles:
                efforts[role] = level
        main = roles.pop("main", saved.get("model_id", default))
        for role, pick in saved.get("role_models", {}).items():
            roles.setdefault(role, pick)
        result = {"model_id": main, "model_revision": self._effort_revision(main, efforts.get("main"))}
        if roles:
            result.update(role_models=roles, role_revisions=self._role_revisions(roles, efforts))
        if efforts:
            result["model_efforts"] = efforts
        return result

    def _model_efforts(self, model_id, role_models, efforts):
        if efforts is None:
            return {}
        if not isinstance(efforts, dict) or set(efforts) - {"main", "planner", "coder"}:
            raise ValueError("推理强度只支持主对话、规划器和编排器。")
        selected = {**(role_models if isinstance(role_models, dict) else {}), "main": model_id}
        for role, effort in efforts.items():
            self._identifier(effort, "reasoning effort")
            if not isinstance(selected.get(role), str) or not selected[role].strip():
                raise ValueError("请先为该用途明确选择模型，再设置推理强度。")
        return dict(efforts)

    def _effort_revision(self, model_id, effort=None):
        revision = self._model_revision(select_effort(model_id, effort))
        if effort is not None and revision is None:
            raise ValueError("所选模型已不可用，请重新选择推理强度。")
        return revision

    def _role_revisions(self, models, efforts=None):
        if models is None:
            return {}
        if not isinstance(models, dict) or set(models) - {"planner", "coder"}:
            raise ValueError("模型选择只支持规划器和编排器。")
        revisions = {}
        for role, model_id in models.items():
            self._identifier(model_id, "model ID")
            revisions[role] = self._effort_revision(model_id, (efforts or {}).get(role))
            if not revisions[role]:
                raise ValueError("所选的后台模型已不可用，请重新选择。")
        return revisions

    def _submit(self, message, model_id, project_id, client_turn_id, *, origin, waiter=None, question_id=None,
                role_models=None, model_efforts=None, quotes=None):
        if not isinstance(message, str) or not message.strip():
            raise ValueError("A chat message is required")
        if project_id is not None and project_id is not INHERIT_PROJECT:
            self._identifier(project_id, "project ID")
        if model_id is not None:
            self._identifier(model_id, "model ID")
        if client_turn_id is None:
            client_turn_id = new_id()
        client_turn_id = self._identifier(client_turn_id, "client turn ID")
        if question_id is not None:
            self._identifier(question_id, "question ID")
        with self._chat_condition:
            if self._closed:
                raise RuntimeError("Workspace is shutting down")
            turn, created = self.store.submit_turn(client_turn_id, message, model_id, project_id,
                                                  origin=origin, role_models=role_models, model_efforts=model_efforts,
                                                  resolve_models=self._resolve_models if origin == "user" else None,
                                                  continue_on_approval=waiter is None and origin == "user",
                                                  question_id=question_id, bind_input=self.questions.bind_input,
                                                  quotes=quotes, quote_redact=self._redact)
            if waiter is not None:
                self._chat_waiters[turn["id"]] = waiter
            public = self._turn_status(turn)
            result = {"turn_id": turn["id"], "status": public["status"], "turn": public}
            if created:
                self.events.emit("chat.updated", {"turn_id": turn["id"], "status": public["status"],
                                                  "epoch": turn["epoch"]})
                self._chat_condition.notify()
        if created:
            if reply := turn["context"].get("workspace", {}).get("answer_to"):
                self.questions.notify(reply, turn["id"])
            with self._condition:
                self._condition.notify_all()
        return result

    def submit_chat(self, message, model_id=None, project_id=INHERIT_PROJECT, client_turn_id=None, *, question_id=None,
                    role_models=None, model_efforts=None, quotes=None):
        return self._submit(message, model_id, project_id, client_turn_id, origin="user", question_id=question_id,
                            role_models=role_models, model_efforts=model_efforts, quotes=quotes)

    def chat_cancelled(self, turn_id, *, current_tool=False):
        # Steering retires the old generation and any unstarted calls. A tool
        # already in progress keeps its normal cancellation and timeout rules.
        return self._closed or (turn_id is not None and (self._chat_cancel_requested == turn_id
                                or not current_tool and self._chat_steer_requested == turn_id))

    def reorder_chat_queue(self, turn_ids, previous=None):
        with self._chat_condition:
            self.store.reorder_chat_queue(turn_ids, previous)
            self.events.emit("chat.updated", {"reason": "queue"})
        return {"turn_ids": turn_ids}

    def change_chat_queue(self, turn_id, action, *, active_turn_id=None):
        if type(turn_id) is not int or turn_id <= 0 or action not in {"steer", "delete"}:
            raise ValueError("无效的排队消息或操作。")
        if action == "steer" and (type(active_turn_id) is not int or active_turn_id <= 0):
            raise ValueError("需要指定正在执行的对话。")
        with self._chat_condition:
            if self._closed:
                raise RuntimeError("Workspace is shutting down")
            if action == "steer" and (active_turn_id != self._chat_active or self.chat_cancelled(active_turn_id)):
                raise ActionConflict("刚才的对话已结束或正在停止，请查看最新队列。")
            self.store.change_queued_chat(turn_id, steer_from=active_turn_id if action == "steer" else None)
            if action == "steer":
                self._chat_steer_requested = active_turn_id
                self._clear_chat_preview()
            self.events.emit("chat.updated", {"turn_id": turn_id, "reason": "queue"})
            self._chat_condition.notify_all()
        with self._condition:
            self._condition.notify_all()
        return {"turn_id": turn_id}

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
                self._chat_stop_event.set()
                self._clear_chat_preview()
                self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running"})
        with self._condition:
            self._condition.notify_all()
        if self.terminals:
            self.terminals.cleanup(turn=turn_id)
        return {"turn_id": turn_id, "stopping": True}

    def route(self, message, model_id=None, project_id=INHERIT_PROJECT, *, role_models=None, model_efforts=None, quotes=None):
        ready, result = threading.Event(), []
        self._submit(message, model_id, project_id, None, origin="user", waiter=(ready, result),
                     role_models=role_models, model_efforts=model_efforts, quotes=quotes)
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

    def observe_chat_tool(self, turn_id, name, *, step=None, target=None):
        """Claim the operation under the same lock as stop and steer."""
        with self._chat_condition:
            if self.chat_cancelled(turn_id):
                return False
            if self._chat_active != turn_id or not (name in ACTIVITY_TOOLS or step):
                return
            self._chat_active_tool = (turn_id, name) if name in ACTIVITY_TOOLS else None
            self._chat_active_step = {"turn_id": turn_id, "name": step} if step else None
            if self._chat_active_step and target and valid_target(step, target) and self._redact(target) == target:
                self._chat_active_step["target"] = target
            self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running"})

    def record_chat_message(self, turn_id, group_no, role, message, meta=None):
        """Publish one durable row and retire its live representation together."""
        with self._chat_condition:
            if role == "assistant" and self.chat_cancelled(turn_id):
                return False
            self.store.add_message(ROUTER_SCOPE, role, message, turn_id=turn_id, group_no=group_no, meta=meta)
            if self._chat_active != turn_id:
                return
            if role == "assistant":
                if self._chat_preview is not None or self._thinking_preview is not None:
                    self._clear_chat_preview()
                elif message.get("tool_calls") and (message.get("content") or message.get("reasoning_content")):
                    self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running"})
                return
            notify = meta["tool_name"] in ACTIVITY_TOOLS or self._chat_active_step or meta["chat_step"]
            self._chat_active_tool = self._chat_active_step = None
            if notify:
                self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running"})

    def _clear_chat_preview(self):
        # Caller holds _chat_condition. No provisional text enters the event
        # log, SQLite history or model context, even on an aborted response.
        if self._chat_preview is not None or self._thinking_preview is not None:
            self._chat_preview = self._thinking_preview = None
            self._chat_condition.notify_all()
            self.events.emit("chat.updated", {"turn_id": self._chat_active, "reason": "preview"})

    @contextmanager
    def chat_preview(self, turn_id, epoch, *, answer_header=False):
        """One transient, append-only stream per main-chat dispatch attempt."""
        keys = self.providers._keys()
        redactors = {}
        closed = False
        pending = "" if answer_header else None
        final = False

        def publish(chunk, *, thinking=False):
            # The two provider channels never share bytes, a key-redaction
            # buffer, or the answer prefix parser.
            if closed or self.chat_cancelled(turn_id):
                return
            if thinking not in redactors:
                redactors[thinking] = self.providers.stream_redactor(keys)
            text = redactors[thinking](chunk)
            if not text:
                return
            with self._chat_condition:
                if self._chat_active != turn_id or self.chat_cancelled(turn_id):
                    return
                draft = self._thinking_preview if thinking else self._chat_preview
                if draft is None:
                    if epoch != self.store.get_setting(f"history.epoch:{ROUTER_SCOPE}", 0):
                        return
                    draft = {"id": new_id(), "chunks": [], "final": final}
                    if thinking:
                        self._thinking_preview = draft
                    else:
                        self._chat_preview = draft
                    self.events.emit("chat.updated", {"turn_id": turn_id, "epoch": epoch, "reason": "preview"})
                draft["chunks"].append(text)
                self._chat_condition.notify_all()

        def observe(chunk):
            nonlocal pending, final
            if closed or self.chat_cancelled(turn_id):
                return
            if chunk is None:
                with self._chat_condition:
                    self._clear_chat_preview()
                redactors.clear()
                pending = "" if answer_header else None
                final = False
                return
            # Hold only a possible first-line cue, including split CRLF.
            # A provider retry starts a fresh stream with its own phase.
            if pending is not None:
                pending += chunk
                if any(prefix.startswith(pending) for prefix in ANSWER_PREFIXES):
                    return
                prefix, chunk = split_answer_prefix(pending)
                final = bool(prefix)
                pending = None
            publish(chunk)

        observe.thinking = lambda chunk: publish(chunk, thinking=True)
        try:
            yield observe
        finally:
            closed = True
            with self._chat_condition:
                self._clear_chat_preview()

    def chat_chunks(self, stream_id):
        """A reconnect can read the current response from its beginning."""
        offset = 0
        while True:
            with self._chat_condition:
                draft = self._chat_preview
                if not draft or draft["id"] != stream_id:
                    draft = self._thinking_preview
                if self._closed or not draft or draft["id"] != stream_id:
                    return
                chunks = draft["chunks"]
                if offset == len(chunks):
                    self._chat_condition.wait(timeout=1)
                    continue
                text = "".join(chunks[offset:])
                offset = len(chunks)
            yield text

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
                    self._chat_stop_event = threading.Event()
            if turn is None:
                continue
            turn_id, context = turn["id"], turn["context"]
            status, result = "completed", {"status": "completed"}
            self.events.emit("chat.updated", {"turn_id": turn_id, "status": "running", "epoch": turn["epoch"]})
            try:
                if self.terminals:
                    self.terminals.begin(turn_id)
                self._release_copies(keep=turn_id)
                with self._chat_condition:
                    if self.chat_cancelled(turn_id) or turn["epoch"] != self.store.get_setting(
                            f"history.epoch:{ROUTER_SCOPE}", 0):
                        status, result = "interrupted", {"status": "interrupted"}
                        continue
                    if context["origin"] == "forwarded":
                        continue
                    if context.pop("pending_model_selection", False):
                        # Bind only on first dispatch. Resuming a signed tool
                        # group or retrying a receipt must not change this turn.
                        context.update(self._resolve_models())
                        self.store.write("UPDATE turns SET context=?,model_rev=? WHERE id=? AND status='running'",
                                         (encode(context), int((context["model_revision"] or "0")[:15], 16), turn_id))
                    revision = context["model_revision"]
                    efforts = context.get("model_efforts") or {}
                    if revision is not None and revision != self._effort_revision(context["model_id"], efforts.get("main")):
                        raise ActionConflict("The selected model changed before the turn started")
                    roles = context.get("role_models")
                    if roles:
                        # A managed role is resolved again when it is invoked. Its old
                        # profile must not block replay of an unrelated main-chat receipt.
                        replay = self.store.get_setting("model_selection") is not None and self.store.one(
                            "SELECT 1 FROM messages WHERE turn_id=? AND role IN ('assistant','tool') LIMIT 1", (turn_id,))
                        if not replay and self._role_revisions(roles, efforts) != context["role_revisions"]:
                            raise ActionConflict("后台模型配置已变更，请重新确认模型选择。")
                    project_id = context.get("effective_project_id", context["project_id"])
                    if project_id is not None:
                        self._project(project_id)
                result = self.router.run(model_id=context["model_id"], turn_id=turn_id,
                                         **({"role_models": roles} if roles else {}),
                                         **({"model_efforts": efforts} if efforts else {}),
                                         project_id=project_id, epoch=turn["epoch"],
                                         continue_on_approval=context.get("continue_on_approval", False))
                if result.get("status") == "interrupted":
                    status = "interrupted"
                elif result.get("status") == "paused":
                    status = "interrupted"
                    reason = self._redact(result.get("content") or "主对话已中断。")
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
                    # Approval can suspend and resume one turn. A final answer,
                    # cancellation or error ends every interactive child it owns.
                    if self.terminals and status != "queued" and not (
                            status == "completed" and result.get("status") == "approval_required"
                            and self._pending_chat_approval(turn_id)):
                        self.terminals.cleanup(turn=turn_id)
                    if status != "queued" and not ((status == "completed" or stopped) and self._pending_chat_approval(turn_id)):
                        self._release_copies(turn=turn_id)
                    self._chat_active_tool = None
                    self._chat_active_step = None
                    self._chat_active = None
                    self._chat_stop_event = None
                    self._chat_cancel_requested = None
                    self._chat_steer_requested = None
                    self._chat_condition.notify_all()
                    if waiter := self._chat_waiters.pop(turn_id, None):
                        waiter[1].append(result)
                        waiter[0].set()
                self.events.emit("chat.updated", {"turn_id": turn_id, "status": status, "epoch": turn["epoch"]})

    def _public_quotes(self, quotes):
        return [{**quote, "text": self._redact(quote["text"])} for quote in quotes]

    def chat_messages(self, before=None, after=None, limit=50, *, include_activity=False, include_thinking=False,
                      compact_trace=False):
        if (before is not None and after is not None or type(limit) is not int or not 1 <= limit <= 200
                or any(value is not None and (type(value) is not int or value < 0) for value in (before, after))):
            raise ValueError("Invalid conversation page")
        # Read the cursor and the ephemeral state at one point in the
        # transition. Expensive per-row redaction stays outside this lock.
        with self._chat_condition:
            page = self.store.chat_page(before=before, after=after, limit=limit)
            page["turn"] = self._turn_status(page["turn"])
            active = (self.store.one("""SELECT id,status,epoch,client_key,created_at,
                                     json_extract(context,'$.effective_project_id') AS project_id,
                                     json_extract(context,'$.origin') AS origin FROM turns WHERE id=?""",
                                     (self._chat_active,)) if self._chat_active is not None else None)
            if include_activity and before is None:
                queue = self.store.chat_queue(page["epoch"])
                for item in queue:
                    item["steering"] = bool(item["steering"])
                    item["can_steer"] = bool(active and active["epoch"] == page["epoch"] and active["origin"] == "user"
                                             and active["project_id"] == item["project_id"]
                                             and not self.chat_cancelled(active["id"]))
                page["queue"] = queue
            active = self._turn_status(active) if active and active["epoch"] == page["epoch"] else None
            if include_activity:
                page.update(self._chat_activity(page, active, before, after, compact_trace=compact_trace))
                if active and self._chat_preview and before is None:
                    active["stream_id"] = self._chat_preview["id"]
                    if self._chat_preview["final"]:
                        active["stream_phase"] = "final"
                if include_thinking:
                    turns = {row["turn_id"] for row in page["messages"]}
                    turns.update(item["turn_id"] for item in page["timeline"])
                    if active and before is None:
                        turns.add(active["id"])
                        if self._thinking_preview:
                            active["thinking_stream_id"] = self._thinking_preview["id"]
                    if not compact_trace:
                        through = page["messages"][-1]["id"] if after is not None and page["has_more"] else None
                        page["thinking"] = self.store.chat_thinking(page["epoch"], turns, after=after, through=through)
        if page.get("thinking"):
            # Apply the same credential filter as the answer, once per page.
            keys = sorted(self.providers._keys(), key=len, reverse=True)
            for turn in page["thinking"]:
                for item in turn["items"]:
                    if item.pop("truncated"):
                        item["text"] = self.providers.stream_redactor(keys)(item["text"]) + "…"
                    else:
                        for key in keys:
                            item["text"] = item["text"].replace(key, "[redacted]")
        for item in page.get("queue", ()):
            item["message"] = self._redact(item["message"])
            if item.get("quotes"):
                item["quotes"] = self._public_quotes(item["quotes"])
            if item["project_name"]:
                item["project_name"] = self._redact(item["project_name"])
        rows = []
        for row in page["messages"]:
            role, content = row["role"], row["content"]
            if accepted := row["meta"].get("handoff"):
                rows.append({**row, "role": "assistant", "meta": {}, "content": accepted["content"],
                             "ticket_id": accepted["ticket_id"]})
                continue
            if role == "tool":
                continue
            if role == "user" and (quotes := row["meta"].get("workspace", {}).pop("quotes", None)):
                row["quotes"] = self._public_quotes(quotes)
            if role == "user" and row.get("meta", {}).get("default_workspace"):
                row["meta"]["workspace"] = {**row["meta"].get("workspace", {}), "default_workspace": True}
            if (include_activity and role == "assistant" and row["group_no"] > 0 and isinstance(content, dict)
                    and not row["meta"].get("kind") and not row["meta"].get("display_only")):
                row["phase"] = "commentary" if content.get("tool_calls") else "final"
            if role == "approval" and isinstance(content, dict):
                approval = content.get("approval", {})
                content = {key: approval[key] for key in ("id", "kind", "status", "digest") if key in approval}
                if (approval.get("bindings") or {}).get("default_workspace"):
                    content["default_workspace"] = True
                receipt = approval.get("receipt") or {}
                # The Web timeline only needs a verb and a known invalidation
                # reason. Keep subjects, paths and the raw receipt on demand.
                if compact_trace and approval.get("kind") == "workspace":
                    from .workspace_tools import OPERATIONS

                    operation = (approval.get("params") or {}).get("operation")
                    if isinstance(operation, str) and operation in OPERATIONS:
                        content["workspace_op"] = operation
                if (compact_trace and approval.get("status") == "expired" and isinstance(receipt, dict)
                        and receipt.get("error") == "Approval policy changed"):
                    content["policy_changed"] = True
                if operation := (approval.get("params") or {}).get("terminal_op"):
                    content.update(terminal_op=operation, running=receipt.get("running"), exit_code=receipt.get("exit_code"))
                if approval.get("kind") == "run_command" and isinstance(receipt, dict):
                    not_started = (receipt.get("started") is False
                                   or receipt.get("error") == "The command copy is no longer available.")
                    if not receipt and row["meta"].get("display_only") and approval.get("status") == "failed":
                        # A late approval stores only its summary in the chat history.
                        not_started = self.store.one("""SELECT 1 FROM actions WHERE id=?
                            AND json_type(receipt, '$.started')='false'""", (approval["id"],)) is not None
                    if not_started:
                        content["command_not_started"] = True
                    elif receipt.get("cancelled") and not receipt.get("cleanup_error"):
                        content["command_cancelled"] = True
                    elif receipt.get("timed_out"):
                        content["command_timed_out"] = True
            elif isinstance(content, dict):
                content = content.get("content", "")
            if not content:
                continue
            rows.append({**row, "content": self._redact(content) if isinstance(content, str) else content})
        return {**page, "messages": rows, "active_turn": active}

    def chat_trace_page(self, epoch, turn_id, after=0, through=None, before=None, since=None):
        if (type(epoch) is not int or not 0 <= epoch < 2**63 or type(turn_id) is not int or not 0 < turn_id < 2**63
                or type(after) is not int or not 0 <= after < 2**63
                or before is not None and since is not None
                or any(v is not None and (type(v) is not int or not after < v < 2**63) for v in (through, before, since))):
            raise ValueError("Invalid operation page")
        if epoch != self.store.get_setting("history.epoch:router", 0):
            return None
        page = chat_trace.details(self.store, epoch, turn_id, after, through, before=before, since=since)
        if page is None:
            return None
        keys = self.providers._keys()
        for item in page["items"]:
            if item.get("kind") == "thought":
                if item.pop("truncated", False):
                    item["text"] = self.providers.stream_redactor(keys)(item["text"]) + "…"
                else:
                    for key in keys:
                        item["text"] = item["text"].replace(key, "[redacted]")
            elif target := item.get("target"):
                if not valid_target(item["name"], target) or any(key in target for key in keys):
                    item.pop("target")
        return {**page, "epoch": epoch} if epoch == self.store.get_setting("history.epoch:router", 0) else None

    def _chat_activity(self, page, active, before, after, *, compact_trace=False):
        turn_ids = {row["turn_id"] for row in page["messages"]}
        if active is not None and before is None:
            turn_ids.add(active["id"])
        through = page["messages"][-1]["id"] if after is not None and page["has_more"] else None
        if compact_trace:
            if before is None and page.get("turn"):
                turn_ids.add(page["turn"]["id"])
            traces = chat_trace.summaries(self.store, page["epoch"], turn_ids, after=after, through=through)
            turn_ids.update(item["turn_id"] for item in traces)
            summaries, pending = self.store.chat_activity(page["epoch"], (), ())
            timeline = []
            groups = (group for trace in traces for group in trace["groups"])
        else:
            summaries, pending = self.store.chat_activity(page["epoch"], turn_ids, ACTIVITY_TOOLS,
                                                          after=after, through=through)
            timeline = self.store.chat_timeline(page["epoch"], turn_ids, after=after, through=through)
            turn_ids.update(item["turn_id"] for item in timeline)
            groups = timeline
        edits = edit_summaries(self.store, turn_ids, page["epoch"], redact=self._redact)
        keys = None
        for item in groups:
            for step in item["steps"]:
                if not (target := step.get("target")):
                    continue
                if keys is None:
                    keys = self.providers._keys()
                if not valid_target(step["name"], target) or any(key in target for key in keys):
                    step.pop("target")
        activity = {}
        for summary in summaries:
            turn_id = summary.pop("turn_id")
            activity.setdefault(turn_id, []).append(summary)
        tool = self._chat_active_tool
        active_tool = ({"turn_id": tool[0], "name": tool[1]}
                       if tool and active is not None and tool[0] == active["id"] else None)
        step = self._chat_active_step
        active_step = (step.copy() if before is None and step and active is not None
                       and step["turn_id"] == active["id"] else None)
        return {**({"traces": traces} if compact_trace else {}),
                "activity": [{"turn_id": turn_id, "tools": tools} for turn_id, tools in activity.items()],
                "pending_approvals": pending, "active_tool": active_tool, "timeline": timeline,
                "active_step": active_step, "file_edits": edits}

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
            self._clear_chat_preview()
            self.providers.forget_context(ROUTER_SCOPE)
            epoch = self.store.get_setting("history.epoch:router", 0)
        self.events.emit("chat.updated", {"epoch": epoch})
        with self._condition:
            self._condition.notify_all()
        self._release_copies()
        if self.terminals:
            self.terminals.cleanup()
        return {"reset": True, "epoch": epoch}

    def delete_chat_history(self):
        with self._chat_condition:
            if self._chat_active is not None:
                raise ActionConflict("Main chat is still processing a turn")
            epoch = self.store.delete_chat_history()
            self.providers.forget_context(ROUTER_SCOPE)
        self.events.emit("chat.updated", {"epoch": epoch})
        if self.terminals:
            self.terminals.cleanup()
        return {"deleted": True, "epoch": epoch}

    def create_side(self, owner_client, model_id=None, project_id=None, *, reasoning_effort=None):
        self._identifier(owner_client, "owner client")
        choices = self._resolve_models()
        revision = choices["model_revision"]
        selection = ticket_role_model(choices, "main")
        # Older clients send the current composer selection. It can confirm
        # the active model but cannot establish a separate side-chat model.
        if model_id is not None:
            self._identifier(model_id, "model ID")
        if reasoning_effort is not None:
            self._model_efforts(model_id, None, {"main": reasoning_effort})
        if model_id is not None and (self._effort_revision(model_id, reasoning_effort) != revision
                                     or model_id != choices["model_id"]):
            raise ActionConflict("临时对话跟随主对话。请刷新模型选择后重试。")
        project = self._project(project_id) if project_id is not None else None
        snapshot = self.knowledge.capture(project["root"] if project else None)
        side = SideSession(new_id(), owner_client, revision, project_id, self._clock(),
                           model_id=selection, material_snapshot=snapshot)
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
            if self._side_expired(side):
                self._drop_side(side_id)
                raise KeyError(side_id)
            side.last_seen = self._clock()
            return side

    def _drop_side(self, side_id):
        side = self._sides.pop(side_id)
        side.close(self)
        self.actions.expire_side(side_id)

    def _side_expired(self, side):
        return not side.active_posts and self._clock() - side.last_seen >= self._side_timeout

    def _reap_sides(self):
        while not self._side_stop.wait(min(1, self._side_timeout)):
            self.reap_side_chats()
            if self.terminals and self.terminals.sessions:
                self.terminals.cleanup()

    def reap_side_chats(self):
        with self._side_lock:
            stale = [key for key, side in self._sides.items() if self._side_expired(side)]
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
        with self._side_lock:
            side = self._side(side_id, owner_client)
            side.active_posts += 1
        try:
            with side.lock:
                choices = self._resolve_models()
                selected = ticket_role_model(choices, "main")
                # Use a different model only between complete messages. Editing
                # the active provider in place still requires a fresh side chat.
                if side.model_revision is not None:
                    previous_id = getattr(side.model_id, "id", side.model_id)
                    if previous_id == choices["model_id"]:
                        try:
                            current = self._model_revision(side.model_id)
                        except ValueError:
                            current = None
                        if side.model_revision != current:
                            raise ActionConflict("模型配置已变更，请重新打开临时对话。")
                if selected != side.model_id:
                    side._forget(self)
                side.model_id = selected
                side.model_revision = choices["model_revision"]
                reply = side.run(self, message)
        finally:
            with self._side_lock:
                side.active_posts -= 1
                if self._sides.get(side_id) is side:
                    side.last_seen = self._clock()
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
            if value is None and (key in ("model_context_window", "max_output_tokens", "max_chat_calls", "max_repairs_per_cycle")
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

    def _model_defaults(self, capabilities=None):
        settings = self.advanced_settings()
        result = {"timeout_seconds": settings["model_timeout"]}
        if settings["protocol_compatibility"] != "auto":
            result["capabilities"] = self._compatibility(capabilities, settings["protocol_compatibility"])
        return result

    def save_provider(self, data):
        if (any(isinstance(row, dict) and row.get("id") == CODEX_ID for row in data.get("models") or ())
                and not any(profile["id"] == CODEX_ID for profile in self.providers.list())):
            raise ValueError("模型编号 codex-cli 已为本地 Codex CLI 保留。")
        return self.update_models(self.providers.save_provider, data, defaults=self._model_defaults())

    def update_models(self, operation, *args, **kwargs):
        result = operation(*args, **kwargs)
        self.tickets_service.models_changed()
        return result

    def save_model(self, data):
        if not any(profile["id"] == data.get("id") for profile in self.providers.list()):
            if data.get("id") == CODEX_ID:
                raise ValueError("模型编号 codex-cli 已为本地 Codex CLI 保留。")
            defaults = self._model_defaults(data.get("capabilities"))
            data = {**defaults, **data}
            if "capabilities" in defaults:
                data["capabilities"] = defaults["capabilities"]
        return self.update_models(self.providers.save, data)

    def complete(self, messages, tools=(), model_id=None, *, deadline_at=None, cancel=None, **kwargs):
        role = kwargs.get("purpose")
        # Old ticket loops call a text provider directly and cannot enforce
        # the CLI draft contract. Never forward their input to another model.
        if self.uses_codex(getattr(model_id, "id", model_id)):
            raise ProviderError("当前调用需要普通模型。旧版工单请为相应角色选择普通模型后继续。",
                                code="codex_executor_required")
        owner = TICKET_MODEL_CYCLE.get()
        metered = owner is not None and owner[0] is self and role in {"ticket_planner", "ticket_coder", "main_chat", "compact"}
        attempts = [] if metered else None
        if attempts is not None:
            kwargs["usage_observer"] = attempts.append
        try:
            settings = self.advanced_settings()
            profiles = self.providers.list()
            profile_id = model_id.id if isinstance(model_id, ModelSelection) else model_id
            profile = next((item for item in profiles if item["id"] == profile_id
                            or (profile_id is None and item["default"])), {})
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
        from .work_execution import WorkExecution
        from .workspace_tools import register_workspace

        self.work_execution = WorkExecution(self)
        register_workspace(self)
        self.actions.register("run_command", lambda args: self.work_execution.binding(args)
                              if "work" in args else self._command_binding(**args),
                              self._execute_command, schedule_automatic=self.work_execution.schedule_automatic)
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
        self.actions.register("create_private_skill", self.skill_drafts.binding, self.skill_drafts.publish)

    def _file_change(self, kind, args, *, capture=None):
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
                "file_change": file_write_binding(file, text.encode("utf-8"),
                                                  capture=capture, limit=EDIT_LIMIT + 1)}, text

    def _execute_file_change(self, args, action):
        if action["bindings"].get("default_workspace"):
            with self._default_lock:
                return self._apply_file_change(args, action)
        return self._apply_file_change(args, action)

    def _apply_file_change(self, args, action):
        capture = bytearray() if action["kind"] == "write_file" and action["origin"] == "main" else None
        binding, text = self._file_change(action["kind"], args, capture=capture)
        self._assert_bound(action, binding)
        path = Path(binding["path"])
        changed = binding["file_change"]["before"] != binding["file_change"]["after"]
        if changed:
            atomic_text(path, text, create_only=binding["file_change"]["before"] is None)
            if capture is not None:
                record_edit(self, action, capture, text)
        return {"path": str(path), "changed": changed}

    def _preference_binding(self, args, scope):
        preference_fields = {"preference_phase", "environment_id", "source_quote", "source_turn_id", "source_project_id"}
        if not preference_fields.intersection(args):
            return {}
        phase, quote = args.get("preference_phase"), args.get("source_quote")
        if not phase or not quote or not args.get("source_turn_id") or args.get("body") != quote["text"]:
            raise ToolProblem("invalid_preference_source", "Invalid preference source.",
                              "Supply the original user message ID and a verbatim quote in source_quote.",
                              execution_state="not_run")
        if args.get("conditions") or args.get("evidence_refs"):
            raise ToolProblem("invalid_preference_fields", "Preferences cannot have conditions or evidence_refs.",
                              "Use preference_phase and optional environment_id.", execution_state="not_run")
        project_id = args.get("source_project_id")
        if scope not in ("workspace", project_id, f"project:{project_id}") or scope != "workspace" and not project_id:
            raise ToolProblem("invalid_preference_scope", "Preference scope is outside this conversation.",
                              "Use workspace or the current project ID.", execution_state="not_run").as_exception(PermissionError)
        environment_id = args.get("environment_id")
        if phase == "usage" and not environment_id or phase == "task" and environment_id:
            raise ToolProblem("invalid_preference_environment", "Environment and phase do not match.",
                              "Supply environment_id for usage, omit it for task.", execution_state="not_run")
        if environment_id and not self.environments.configured_target(environment_id):
            raise ToolProblem("unknown_preference_environment", "No active environment with that ID.",
                              "Use local or an active saved environment ID.", execution_state="not_run")
        rows = self.store.handoff_messages(project_id, turn_id=args["source_turn_id"], ids=[quote["message_id"]])
        if not rows or quote["text"] not in rows[0]["content"]:
            raise ToolProblem("invalid_source_quote", "The quote does not match an accessible user message.",
                              "Use list_user_messages and copy its message ID and a contiguous verbatim passage.",
                              execution_state="not_run").as_exception(PermissionError)
        row = rows[0]
        preference = {"phase": phase}
        if environment_id:
            preference["environment_id"] = environment_id
        return {"preference": preference, "provenance": {"kind": "user_quote", "message_id": row["id"],
                "turn_id": row["turn_id"], "epoch": row["epoch"],
                "source_turn_id": args["source_turn_id"], "source_project_id": project_id,
                "locator": f"{ROUTER_SCOPE}/messages/{row['id']}",
                "message_digest": hashlib.sha256(row["content"].encode()).hexdigest()}}

    def _memory_binding(self, kind, args):
        if kind == "create_memory":
            scope = args.get("scope", "workspace")
            if scope not in self.material_scopes():
                raise PermissionError("Memory is outside the authorized scope")
            return {"scope": scope, **self._preference_binding(args, scope)}
        card = self.memory.get(args["card_id"])
        if card is None or card["scope"] not in self.material_scopes():
            raise KeyError(args["card_id"])
        if args["expected_version"] != card["version"]:
            raise MemoryConflict(card["version"], "Memory version changed")
        if "scope" in args and args["scope"] != card["scope"]:
            raise PermissionError("A memory action cannot change scope")
        preference = self._preference_binding(args, card["scope"])
        if kind == "update_memory" and card["preference"] and not preference:
            raise ToolProblem("missing_source_quote", "Preference update has no source.",
                              "Supply the new user wording in source_quote.", execution_state="not_run")
        if preference and (not card["preference"] or preference["preference"] != card["preference"]):
            raise ValueError("A preference revision must keep its existing identity, phase, and environment")
        return {"scope": card["scope"], "card_id": card["id"], "version": card["version"], **preference,
                "version_checked": True, "user_owned": card["source"] == "user" or card["confirmed"] or card["pinned"]}

    def _execute_memory(self, args, action):
        kind = action["kind"]
        binding = self._memory_binding(kind, args)
        self._assert_bound(action, binding)
        if preference := binding.get("preference"):
            result = self.memory.save_preference({**args, "preference": preference},
                provenance=binding["provenance"], card_id=args.get("card_id"), expected_version=args.get("expected_version"))
        elif kind == "create_memory":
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

    def _command_binding(self, root, command, timeout=60, runner_path=None, runner_content=None, workspace="copy",
                         terminal_op=None, session_id=None, wait_ms=None, terminal_project=None):
        if isinstance(command, str):
            if not command.strip() or "\0" in command:
                raise ValueError("A command is required")
            if os.name == "nt" and terminal_op is None and any(c in command.strip() for c in "\r\n"):
                raise ToolProblem("multiline_shell_command", "Windows cmd.exe can silently stop at the first newline.",
                                  'Pass command as an argv array, e.g. ["python","-c","<multiline code>"], '
                                  'or use a single shell line. Use scratch for temporary files.',
                                  execution_state="not_run")
        elif terminal_op is not None or not command_argv(command):
            raise ValueError("Supply a shell command or a nonempty array of string arguments.")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Command timeout must be positive and finite")
        binding = self._working_binding(root)
        if binding.get("default_workspace") and workspace not in ("copy", "scratch"):
            raise ValueError("Without a project, use copy for persistent files or scratch for a temporary directory.")
        binding["workspace"] = workspace
        if terminal_op is not None:
            if self.terminals is None or workspace != "copy" or runner_path is not None or runner_content is not None:
                raise ValueError("This command cannot start a persistent terminal.")
            binding.update(self.terminals.binding(root, terminal_project, terminal_op, session_id, wait_ms))
        elif any(value is not None for value in (session_id, wait_ms, terminal_project)):
            raise ValueError("Terminal parameters require a terminal operation.")
        if (runner_path is None) != (runner_content is None):
            raise ValueError("Supply both runner_path and runner_content")
        if runner_path is not None:
            if not relative_path(runner_path) or not isinstance(runner_content, str):
                raise ValueError("Supply a relative runner path and source text")
            if workspace == "scratch":
                # No existing project file participates in a blank, single-command directory.
                return binding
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
        validate_inline_fields(data)
        contract = ProjectContract.from_dict(data, root=directory)
        validate_inline_checks(data, contract)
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
        elif grant := ticket["spec"].get("execution_grant"):
            # Legacy tickets can validate changes to their objectives without
            # resolving an execution route or inheriting a new project method.
            frozen = grant["contract"]["target"]
            contract = self.environments.bind(contract, None, frozen=frozen)
        return contract

    def _ticket_binding(self, project_id=None, goal=None, options=None, originals=None, *, root=None, contract=None,
                        official_document_refs=None):
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("A natural-language goal is required")
        if options is not None and not isinstance(options, dict):
            raise ValueError("Ticket options must be an object")
        options = options or {}
        if "originals" in options:
            raise ValueError("Ticket originals must come from recorded user messages")
        if "official_document_refs" in options:
            raise ValueError("Select official documents using delegate references")
        references = reference_selection(official_document_refs if official_document_refs is not None else ())
        # A chat handoff already carries its submitted choices. A later picker
        # change cannot retroactively alter the authority or receipt of that turn.
        choices = self._resolve_models(options.get("model_id"), options.get("role_models"),
                                       options.get("model_efforts"), submitted=originals is not None)
        efforts = choices.get("model_efforts", {})
        revisions = {**choices.get("role_revisions", {}), "main": choices["model_revision"]}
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
        contract = self.environments.bind(contract, options.get("environment"),
                                          project_id=None if inline else project_id)
        validate_objectives(contract, options)
        validate_track(options.get("track"), contract.metrics)
        if "initial_draft" in options:
            validate_draft_files(contract, options["initial_draft"])
        handoff = self._bind_originals(project_id, goal, originals)
        if references:
            selected_documents(self.knowledge, references)
            handoff["official_document_refs"] = references
        if missing := unattributed_targets(options, originals or (), contract.metrics):
            handoff["unattributed_targets"] = missing
        settings = self.advanced_settings()
        declared = contract.as_dict().get("budget", {})
        supplied = options.get("budget_grant", {})
        if not isinstance(supplied, dict) or not isinstance(declared, dict):
            raise ValueError("A ticket budget must be an object")
        pairs = pair_capacity(contract.acceptance.get("paired_pairs", 0), options.get("criteria", {}))
        continuous = options.get("continue_research", False)
        policy = self.actions.policy()["budget_grant"]
        explicit_physical = "max_physical_runs" in (declared.keys() | policy.keys() | supplied.keys())
        ceiling = budget_ceiling(declared, policy, pairs=pairs)
        requested = {**declared, **ceiling, **supplied}
        if "max_evals" in supplied and not explicit_physical:
            # A narrower logical request derives its own matching physical request.
            requested.pop("max_physical_runs", None)
        extended = continuous or timed(requested)
        budget = execution_budget(requested, pairs=pairs, defaults=settings, continuous=continuous)
        if budget.get("max_cycles") == 0 or budget.get("max_model_calls_per_cycle") == 0:
            raise ValueError("A ticket needs a positive cycle and model budget")
        project_budget = execution_budget({}, pairs=0 if inline else pairs, defaults=settings)
        if extended:
            project_budget = {key: value for key, value in project_budget.items() if key in PER_CYCLE}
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
            if (approved["bindings"].get("official_document_refs") or []) != references:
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
                "derived_physical_pairs": pairs if not explicit_physical and "max_evals" in budget else None,
                **choices, "extended": extended,
                **({"model_effort_revisions": {role: revisions[role] for role in efforts}} if efforts else {}),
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
        if method is file_search:
            args["cancel"] = self._foreground_stop()
        return method(Path(root), path=path, **args)

    def _foreground_stop(self):
        event = self._chat_stop_event
        return event.is_set if event and threading.current_thread() is self._chat_thread else None

    @contextmanager
    def _workspace_lease(self, lock, cancel=None):
        # A previously approved command may outlive its turn. A new turn can
        # abandon the wait without releasing or cancelling that command.
        cancel = cancel or self._foreground_stop()
        if cancel is None:
            with lock:
                yield
            return
        while not lock.acquire(timeout=.05):
            if cancel():
                raise WorkspacePreparationCancelled("Stopped before obtaining the working directory.")
        try:
            if cancel():
                raise WorkspacePreparationCancelled("Stopped before obtaining the working directory.")
            yield
        finally:
            lock.release()

    def _new_copy(self, root, cancel=None):
        session = CommandCopy(tempfile.TemporaryDirectory(prefix="cmd-", dir=self.state_dir, ignore_cleanup_errors=True))
        try:
            copy_snapshot(Path(root), Path(session.name) / "source", exclude=self.state_dir, project=True,
                          cancel=cancel or self._foreground_stop())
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
        with self._workspace_lease(self._default_lock):
            return self._default_directory(create=True)

    @contextmanager
    def _use_copy(self, session, cancel=None):
        """A caller pins under the registry lock before waiting for the copy."""
        try:
            with self._workspace_lease(session.lock, cancel):
                yield self._copy_source(session)
        finally:
            with self._copy_lock:
                session.users -= 1
                cleanup = session.retired and not session.users
            if cleanup:
                session.cleanup()

    @contextmanager
    def _command_copy(self, root, *, create=False, allow_default=False, missing_ok=False):
        if threading.current_thread() is not self._chat_thread or not self._chat_active:
            raise PermissionError("Only an active main chat turn can read its command copy.")
        root = str(Path(root).resolve())
        key = self._chat_active, root
        if Path(root) == self.default_workspace or allow_default and key not in self._copies:
            with self._workspace_lease(self._default_lock):
                yield self._default_directory(create=True)
            return
        with self._copy_lock:
            session = self._copies.get(key)
            if not session and create:
                if not self.store.one("SELECT 1 FROM projects WHERE root=? AND archived=0", (root,)):
                    raise PermissionError("Select a registered project before starting an experiment.")
                session = self._copies[key] = self._new_copy(root)
            if not session and not missing_ok:
                raise ToolProblem("missing_command_copy", "This project has no command copy in the current turn.",
                                  "Use the original for unchanged files. Omit draft_from_copy for an unmodified draft. "
                                  "For from_copy, create the file in this turn's copy or supply its content directly.",
                                  execution_state="not_run")
            if session:
                session.users += 1
        if session is None:
            yield None
            return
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

    def read_project(self, kind, root, path, *, strict=False, workspace="project", source_fallback=False, **args):
        root = Path(root).resolve()
        if workspace == "copy" or root == self.default_workspace and workspace == "project":
            with self._command_copy(root, create=strict and not source_fallback, missing_ok=source_fallback) as source:
                if source is not None:
                    method = {"list_files": file_list, "read_file": file_read, "search_files": file_search}[kind]
                    return self._read_project_file(method, source, path, **args)
            workspace, strict = "project", True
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
            raise ToolProblem("permission_denied", "This directory is outside the delegated read scope.",
                              "Return the missing access to the caller. This session cannot request it.",
                              execution_state="not_run", requestable=False).as_exception(PermissionError)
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
        scope = None
        if workspace == "default":
            if Path(root) != self.default_root():
                raise ValueError("The default workspace cannot override a project path.")
            # An explicit request can use the persistent directory without
            # changing the selected project or extending its automatic grant.
            scope = {"default_workspace": True}
            workspace = "copy"
        return self.request_approval("run_command", {"root": str(root), "command": command, "timeout": timeout,
                                                     "runner_path": runner_path, "runner_content": runner_content,
                                                     "workspace": workspace}, subject=approval_reason, scope=scope)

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

    def _approved_command(self, root, args, *, reused=False, cancel=None):
        if cancel is not None and cancel():
            return ActionOutcome("failed", {"cancelled": True, "started": False})
        runner_path, runner_content = args.get("runner_path"), args.get("runner_content")
        if runner_path is not None:
            path = safe_path(root, runner_path)
            persistent = args["workspace"] == "project" or Path(root) == self.default_workspace
            if persistent and path.exists():
                if path.read_bytes() != runner_content.encode("utf-8"):
                    return ActionOutcome("failed", {"error": f"Runner path is in use: {runner_path}"})
            else:
                atomic_text(path, runner_content, create_only=persistent)
        result = run_command(args["command"], str(root), args.get("timeout", 60),
                             cancel=cancel, output_limit=COMMAND_OUTPUT_LIMIT_BYTES)
        for stream in ("stdout", "stderr", "cleanup_error"):
            if stream in result:
                result[stream] = self._redact(result[stream])
        command_measurement(result, self._redact)
        return {**result, "workspace": args["workspace"], "working_directory": str(root), "reused_copy": reused}

    @staticmethod
    def _assert_bound(action, actual):
        if actual != {key: value for key, value in action["bindings"].items() if key != "_authority"}:
            raise ActionConflict("Resource binding changed before execution")

    def _execute_command(self, args, action):
        if "work" in args:
            return self.work_execution.execute(args, action)
        if args.get("terminal_op"):
            return self.terminals.execute(args, action)
        # Approval can arrive after the originating turn has ended. Only a
        # command executing for the active turn inherits its stop signal.
        turn_id = action["bindings"]["_authority"].get("scope", {}).get("turn_id")
        with self._chat_condition:
            stop = self._chat_stop_event if turn_id == self._chat_active else None
        cancel = None if stop is None else lambda: stop.is_set() or self._closed
        try:
            if args.get("workspace") == "scratch":
                self._assert_bound(action, self._command_binding(**args))
                with tempfile.TemporaryDirectory(prefix="ascendfirst-scratch-") as scratch:
                    return self._approved_command(scratch, args, cancel=cancel)
            if action["bindings"].get("default_workspace"):
                with self._workspace_lease(self._default_lock, cancel):
                    try:
                        self._assert_bound(action, self._command_binding(**args))
                        directory = self._default_directory()
                    except (OSError, TypeError, ValueError) as error:
                        return ActionOutcome("failed", {"started": False, "error": self._redact(str(error))})
                    return self._approved_command(directory, args, reused=True, cancel=cancel)
            return self._run_bound_command(args, action, cancel=cancel)
        except CopyUnavailable as error:
            return ActionOutcome("failed", {"started": False, "error": str(error)})
        except WorkspacePreparationCancelled:
            return ActionOutcome("failed", {"started": False, "cancelled": True})

    def _run_bound_command(self, args, action, *, cancel=None):
        try:
            self._assert_bound(action, self._command_binding(**args))
        except (OSError, TypeError, ValueError) as error:
            return ActionOutcome("failed", {"error": self._redact(str(error))})
        if args["workspace"] == "project":
            return self._approved_command(args["root"], args, cancel=cancel)
        scope = action["bindings"]["_authority"].get("scope", {})
        key = scope.get("turn_id"), action["bindings"]["root"]
        if args["workspace"] == "fresh" or key[0] is None:
            session = self._new_copy(key[1], cancel)
            try:
                return self._approved_command(self._copy_source(session), args, cancel=cancel)
            finally:
                session.cleanup()
        with self._copy_lock:
            session = self._copies.get(key)
            if scope.get("copy_id") != (Path(session.name).name if session else None):
                return ActionOutcome("failed", {"started": False,
                                                "error": "The previously approved working copy is no longer available."})
            reused = session is not None
            if session is None:
                session = self._copies[key] = self._new_copy(key[1], cancel)
            session.users += 1
        with self._use_copy(session, cancel) as source:
            return self._approved_command(source, args, reused=reused, cancel=cancel)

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
        if origin.startswith("work:") and (action := self.actions.get(action_id)):
            self._wake_work(action)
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

    def _wake_work(self, approval):
        if work := approval["bindings"].get("work"):
            with self._condition:
                self.store.write("""UPDATE cycles SET progress=json_set(progress,'$.retry_at',0)
                    WHERE ticket_id=? AND cut=? AND attempt_no=(
                        SELECT attempt_no FROM tickets WHERE tickets.id=cycles.ticket_id)
                      AND json_extract(progress,'$.wait_reason') IN ('work_approval','work_command','model_unavailable')""",
                    (work["ticket_id"], work["input_cut"]))
                self._condition.notify_all()

    def _receive_chat_approval(self, approval):
        if approval["kind"] == "create_private_skill" and approval["status"] != "pending":
            self.skill_drafts.discard(approval["params"]["draft_id"])
        resolved = {"approval": approval, "result": approval["receipt"]}
        self._wake_work(approval)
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
                    if self.terminals:
                        self.terminals.cleanup(turn=origin)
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
        approved_root = {key: bound[key] for key in ("root", "root_identity")}
        if inline:
            current_root, contract = self._inline_contract(args["root"], args["contract"])
            if current_root != {**approved_root, "read_basis": bound["read_basis"]}:
                raise ActionConflict("Project directory changed before ticket creation")
        else:
            contract = ProjectContract.load(self._project(project_id)["root"])
        if self._root_binding(contract.root) != approved_root:
            raise ActionConflict("Project directory changed before ticket creation")
        grant = ExecutionGrant.from_dict(bound["execution_grant"])
        if (options or {}).get("environment"):
            contract.target = grant.contract["target"]
        else:
            contract = self.environments.bind(contract, None, project_id=None if inline else project_id)
        grant.revalidate(contract, exclude=self.state_dir)
        knowledge, source = self.knowledge._prepare_ticket_snapshot(contract.root)
        spec = {**(options or {}), "contract": contract.as_dict(), "execution_grant": grant.as_dict(),
                "approved_at": action["updated_at"],
                "derived_physical_pairs": bound.get("derived_physical_pairs"),
                "contract_source": "inline" if inline else "file",
                "work_protocol": self.work_protocol}
        for key in ("model_id", "role_models", "model_efforts"):
            if bound.get(key):
                spec[key] = bound[key]
        spec.pop("request_models", None)
        if (options or {}).get("role_models") and self.store.get_setting("model_selection") is None:
            spec["request_models"] = True
        if inline:
            spec["read_basis"] = bound["read_basis"]
        if args.get("originals") is not None:
            spec["originals"] = args["originals"]
        references = bound.get("official_document_refs")
        if references:
            spec["official_document_refs"] = references
        with self._condition:
            with self.store.transaction() as db:
                self._bind_originals(project_id, goal, args.get("originals"), db=db)
                if inline:
                    current_root, _ = self._inline_contract(args["root"], args["contract"], db=db)
                    if current_root != {**approved_root, "read_basis": bound["read_basis"]}:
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
                if self._root_binding(contract.root) != approved_root:
                    raise ActionConflict("Project directory changed before ticket creation")
                spec["knowledge_snapshot"] = self.knowledge._available_ticket_snapshot(knowledge, source, db=db)
                documents = selected_documents(self.knowledge, references, db=db) if references else {}
                ticket = self.store.create_ticket(project_id, goal, spec, grant_id=action["id"], db=db)
                if documents:
                    register_documents(self.store, ticket["id"], documents, db=db)
            return self.tickets_service.publish(ticket)

    def ensure_ticket_materials(self, ticket_id):
        """Reuse recorded materials or recover a legacy ticket's current authorized selection."""
        ticket = self.ticket(ticket_id)
        if ticket["spec"].get("knowledge_snapshot") is not None:
            return ticket

        def authorized_ticket(*, db=None):
            current = self.store.ticket(ticket_id, db=db)
            if current is None:
                raise KeyError(ticket_id)
            spec = current["spec"]
            if spec.get("knowledge_snapshot") is not None:
                return current, None
            unavailable = ToolProblem("ticket_materials_unavailable", "This ticket has no verified project read authorization.",
                                      "Use the original active project and its approved directory to recover materials.")
            project = self.store.project(current["project_id"])
            action = self.store.one("""SELECT bindings FROM actions WHERE id=?
                                       AND kind='create_ticket' AND status='succeeded'""", (current["grant_id"],))
            if project is None or project["archived"] or action is None:
                raise unavailable
            grant, bindings = spec.get("execution_grant"), json.loads(action["bindings"])
            if not isinstance(grant, dict) or not isinstance(bindings, dict) or grant != bindings.get("execution_grant"):
                raise unavailable
            identity = grant.get("project_root_identity")
            if not isinstance(identity, dict) or identity.get("path") != project["root"]:
                raise unavailable
            inline = spec.get("contract_source") == "inline" or bindings.get("contract_source") == "inline"
            project_id = bindings.get("project_id")
            if project_id != current["project_id"] and not (inline and project_id is None):
                raise unavailable
            try:
                if inline:
                    basis = bindings.get("read_basis", spec.get("read_basis", "policy"))
                    binding = self._inline_root(project["root"], db=db, basis=basis)
                else:
                    binding = self._root_binding(project["root"])
            except (OSError, ValueError):
                raise unavailable from None
            if (binding["root"] != identity["path"]
                    or binding["root_identity"] != [identity.get("device"), identity.get("inode")]):
                raise unavailable
            return current, Path(binding["root"])

        return self.knowledge._backfill_ticket_snapshot(ticket_id, authorized_ticket)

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
        allowed = TOTALS | PER_CYCLE | {"deadline_at"}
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
        derived_pairs = ticket["spec"].get("derived_physical_pairs")
        if "max_physical_runs" in changes:
            derived_pairs = None
        elif derived_pairs is not None and "max_evals" in changes:
            budget["max_physical_runs"] = max(budget["max_physical_runs"],
                                              physical_limit(budget["max_evals"], derived_pairs))
        budget = execution_budget(budget, pairs=contract.acceptance.get("paired_pairs", 0),
                                  continuous=ticket["spec"].get("continue_research", False))
        spec = {**ticket["spec"], "derived_physical_pairs": derived_pairs,
                "execution_grant": {**grant.as_dict(), "budget_grant": budget}}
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

    def ticket_details(self, ticket_id, *, include_metric_track=False):
        details = self.tickets_service.detail(ticket_id, include_metric_track=include_metric_track,
                                              include_champion_history=True)
        return {**details, "environment": self.environments.ticket_summary(self.ticket(ticket_id))}

    def distill_ticket(self, ticket_id, *, automatic=False):
        ticket = self.ticket(ticket_id)
        model_id = self.role_model("main", ticket["options"])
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
        self.codex.close()
        self.questions.wake.set()
        self.questions.thread.join(timeout=2)
        self._side_thread.join()
        if self.terminals:
            self.terminals.cleanup(all_sessions=True)
        self.work_execution.close()
        tickets_closed = self.tickets_service.close()
        self._chat_thread.join(timeout=2)
        if (self._chat_thread.is_alive() or self.questions.thread.is_alive()
                or tickets_closed is False or self._approval_inflight):
            threading.Thread(target=self._close_after_threads, daemon=True).start()
        else:
            self._close_after_threads()

    def _close_after_threads(self):
        self._chat_thread.join()
        self.questions.thread.join()
        self.tickets_service.join()
        with self._chat_condition:
            self._chat_condition.wait_for(lambda: not self._approval_inflight)
        self._release_copies()
        self.skill_drafts.clear()
        self.store.close()
