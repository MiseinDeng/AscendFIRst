"""Bridge a single authorized work claim to a local Codex app-server turn."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from contextlib import ExitStack, suppress

from .codex_cli import EFFORT, MODEL, READ_PROFILE, WRITE_PROFILE, CodexError, CodexTransportError
from .codex_draft import CodexDraft, _owned_directory
from .feedback import ToolProblem, invalid_tool_receipt, tool_failure
from .providers import ProviderError, _call_problem, _tool_call


# Codex owns the shell, edits, web search and its context window. The host
# exposes only ticket operations and AscendFIRst's scoped evidence/materials.
_EXTENSIONS = frozenset({
    "assign_work", "read_work", "request_plan", "read_version", "save_version", "merge_versions",
    "run_eval", "run_probe", "run_in_environment", "remeasure_baseline", "read_run", "read_ticket_input", "probe_environment",
    "read_dependencies", "report_dependency", "resolve_dependency", "withdraw_approval",
    "continue_cycle", "finish", "deliver", "search_materials", "memory", "skill_read", "history_read",
    "search_official_docs", "read_official_doc", "list_official_docs", "check_sdk_declaration",
    "analyze_profile", "compare_outputs", "list_knowledge", "read_knowledge", "read_memory",
    "memory_search", "knowledge_search", "read_reference",
})
_REFRESH = {"save_version", "merge_versions", "run_eval", "run_probe", "remeasure_baseline",
            "assign_work", "request_plan", "deliver"}
_USAGE = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
          "cachedInputTokens": "cache_read_input_tokens", "totalTokens": "total_tokens"}


def _response(success, body):
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return {"success": success, "contentItems": [{"type": "inputText", "text": text}]}


def last_receipt(messages):
    """Identify a settled host operation without replaying the prior session."""
    if not messages or messages[-1]["role"] != "tool":
        return None
    row = messages[-1]
    source = next((m for m in reversed(messages) if m["role"] == "assistant"), {})
    name = next((call["name"] for call in source.get("tool_calls", ())
                 if call["id"] == row.get("tool_call_id")), None)
    if name not in _REFRESH and name != "run_in_environment":
        return None
    summary = {"tool": name, "tool_status": row.get("tool_status")}
    try:
        value = json.loads(row["content"])
    except (ValueError, TypeError):
        return summary
    if isinstance(value, dict):
        for key in ("id", "work_id", "version_id", "source_hash", "accepted", "reused", "execution_state", "code",
                    "receipt_id", "status", "exit_code"):
            if isinstance(value.get(key), (str, bool, int)):
                summary[key] = value[key]
    return summary


def _turn_error(error):
    info = (error or {}).get("codexErrorInfo")
    code = next(iter(info), "") if isinstance(info, dict) else info
    if code in {"unauthorized", "authError"}:
        return ProviderError("Codex 登录不可用，请在设置中重新检查接入。", category="authentication")
    if code in {"usageLimitExceeded", "usageNotIncluded"}:
        return ProviderError("Codex 当前账号额度不足，可在设置中更换执行模型。", category="quota", code="insufficient_quota")
    if code in {"responseStreamDisconnected", "responseTooManyFailedAttempts", "connectionFailed",
                "serverOverloaded", "httpConnectionFailed", "internalServerError"}:
        return ProviderError("Codex 连接在重试后仍未恢复。", category="transient", retry_at=time.time())
    return ProviderError("Codex 未完成本轮工作。已保存的工单回执和草稿仍可用。", code="codex_turn_failed")


class _Turn:
    """Yield host calls to AgentLoop so grants, receipts and settlement stay authoritative."""

    owns_model_loop = True

    def __init__(self, loop, stack, *, actor, live, coder):
        self.actor, self.loop, self.live, self.stack = actor, loop, live, stack
        self.runtime, self.coder = loop.runtime, coder
        self.generation = self.runtime.codex.generation
        # Unregistered roots and read-only consultations retain the existing
        # scoped file readers. They have no writable native workspace.
        self.scoped = actor is None and (coder is None or coder.source_fallback or coder.caller_role == "side_chat")
        self.read_only = actor.read_only if actor is not None else self.scoped
        allowed = _EXTENSIONS
        if self.scoped:
            allowed = allowed | {"list_files", "read_file", "search_files"}
        if loop.purpose == "project_intake":
            allowed = allowed | {"list_projects", "create_ticket", "list_user_messages"}
        self.client = self.thread = self.turn = self.pending = None
        self.receipts = {}
        self.usage = {}
        self.message = ""
        self.done = False
        self.schemas = {name: entry.schema for name, entry in loop.tools.items()
                        if entry.advertised and name in allowed}

    def check_connection(self):
        if not self.runtime.codex.enabled or self.runtime.codex.generation != self.generation:
            raise ProviderError("Codex CLI 已断开。", code="codex_disconnected")

    def _check(self):
        if self.runtime._closed or self.loop.cancel():
            raise InterruptedError("Work interrupted")
        if self.coder:
            self.coder._check_material_project()
        if self.actor and self.actor.deadline_at is not None and time.time() >= self.actor.deadline_at:
            raise InterruptedError("Ticket deadline reached")

    def _start(self, messages):
        if self.actor:
            self.draft = self.stack.enter_context(CodexDraft(self.actor))
        elif self.scoped:
            root, _ = self.stack.enter_context(_owned_directory(Path(tempfile.gettempdir()).resolve(), "ascendfirst-read"))
            self.draft = _ScopedReader(root)
        else:
            from .codex_assist_draft import AssistDraft
            self.draft = self.stack.enter_context(AssistDraft(self.coder, self.loop))
        self.client = self.stack.enter_context(self.runtime.codex.process(self.draft.root))
        self._check()
        tools = [{"type": "function", "name": name, "description": spec.get("description", name),
                  "inputSchema": spec["parameters"]} for name, spec in self.schemas.items()]
        config = {}
        if self.scoped:
            # A nested features table would replace the launch overrides.
            config = {"web_search": "disabled", "features.shell_tool": False, "features.unified_exec": False,
                      "features.view_image": False, "features.image_generation": False}
        elif self.actor:
            try:
                self.actor._authorize_public_web()
            except ToolProblem:
                config["web_search"] = "disabled"
        # Only the host supplies the role. The rest is ticket input/data, including
        # enabled skill descriptions and the decision appendix prepared by AgentLoop.
        instructions = messages[0]["content"]
        inputs = messages[1:]
        if self.loop.purpose == "project_intake":
            # The setup loop uses the main journal for atomic handoff. Only
            # the delegated goal and its binding belong in the new thread.
            inputs = [*self.loop.prefix, {"content": self.loop.original_goal},
                      {"content": self.loop.decision_appendix}]
        task = "\n\n".join(m["content"] for m in inputs if isinstance(m.get("content"), str))
        profile = READ_PROFILE if self.read_only else WRITE_PROFILE
        opened = self.client.call("thread/start", {
            "model": MODEL, "cwd": str(self.draft.root), "ephemeral": True,
            "allowProviderModelFallback": False, "approvalPolicy": "never", "permissions": profile,
            "runtimeWorkspaceRoots": [str(self.draft.root)],
            "developerInstructions": instructions, "dynamicTools": tools, "config": config,
        })
        self.thread = (opened.get("thread") or {}).get("id")
        sandbox = opened.get("sandbox") or {}
        if (not self.thread or opened.get("model") != MODEL or opened.get("reasoningEffort") != EFFORT
                or sandbox.get("type") != ("readOnly" if self.read_only else "workspaceWrite")
                or (opened.get("activePermissionProfile") or {}).get("id") != profile
                or [Path(root) for root in opened.get("runtimeWorkspaceRoots", ())] != [self.draft.root]
                or opened.get("modelProvider") != "openai"
                or sandbox.get("networkAccess") is not False or sandbox.get("writableRoots")
                or not self.read_only and (sandbox.get("excludeTmpdirEnvVar") is not True
                                           or sandbox.get("excludeSlashTmp") is not True)
                or opened.get("approvalPolicy") != "never"):
            raise ProviderError("Codex 未按指定模型、推理强度和工作区权限启动。", code="codex_thread_mismatch")
        self._check()
        result = self.client.call("turn/start", {
            "threadId": self.thread, "model": MODEL, "effort": EFFORT,
            "input": [{"type": "text", "text": task, "text_elements": []}],
        })
        self.turn = (result.get("turn") or {}).get("id")
        if not self.turn:
            raise ProviderError("Codex 未返回执行标识。", code="codex_turn_missing")

    def _sync(self):
        self._check()
        changes = self.draft.sync()
        approvals = changes.pop("approvals", [])
        if pending := [a for a in approvals if a.get("status") == "pending"]:
            raise _ApprovalPending(pending)
        if any(a.get("status") != "succeeded" for a in approvals):
            raise ToolProblem("codex_file_denied", "The workbench did not authorize a file change.",
                              "Check its approval receipt before trying again.", execution_state="not_run")
        return changes

    def _reply(self, messages):
        if not self.pending:
            # AgentLoop may discard a decision after revocation. Never feed a
            # different result into the outstanding call or replay the turn.
            raise ProviderError("工单指令已变化，请从当前草稿重新检查。", code="codex_stale_decision")
        request_id, call, changes = self.pending
        row = messages[-1]
        if row.get("role") != "tool" or row.get("tool_call_id") != call["id"]:
            raise ProviderError("Codex 工具回执已失效。", code="codex_receipt_changed")
        if call["name"] in _REFRESH:
            self.draft.refresh()
        body = row["content"]
        result = _response(row.get("tool_status") == "succeeded", body)
        if any(changes.values()):
            result["contentItems"].append({"type": "inputText", "text": json.dumps(
                {"draft_sync": changes}, ensure_ascii=False)})
        self.receipts[call["id"]] = (call, result)
        self.client.reply(request_id, result)
        self.pending = None

    def _request(self, request_id, params):
        call_id, name = params.get("callId"), params.get("tool")
        if (params.get("threadId") != self.thread or params.get("turnId") != self.turn
                or not isinstance(call_id, str) or not call_id or not isinstance(name, str)
                or name not in self.schemas or params.get("namespace")):
            self.client.reply(request_id, _response(False, invalid_tool_receipt(
                "Use a declared tool in the current assignment.")))
            return None
        schemas = {name: spec["parameters"] for name, spec in self.schemas.items()}
        call = _tool_call(call_id, name, params.get("arguments"), schemas)
        if issue := _call_problem(call, schemas):
            self.client.reply(request_id, _response(False, invalid_tool_receipt(issue)))
            return None
        if call_id in self.receipts:
            previous, result = self.receipts[call_id]
            if previous != call:
                result = _response(False, invalid_tool_receipt("This call ID was already used."))
            self.client.reply(request_id, result)
            return None
        try:
            changes = self._sync()
        except ToolProblem as error:
            self.client.reply(request_id, _response(False, tool_failure(error, redact=self.runtime._redact)))
            return None
        self.pending = request_id, call, changes
        content, self.message = self.message, ""
        return {"content": content, "tool_calls": [call]}

    def _decline(self, request_id, method):
        # No second approval channel and no elevation via CLI. The actor can
        # still report dependencies through the ticket's own decision tools.
        if method in ("item/fileChange/requestApproval", "item/commandExecution/requestApproval"):
            result = {"decision": "decline"}
        elif method == "item/permissions/requestApproval":
            result = {"permissions": {}, "scope": "turn"}
        elif method == "item/tool/requestUserInput":
            result = {"answers": {}}
        elif method == "mcpServer/elicitation/request":
            result = {"action": "decline", "content": None, "_meta": None}
        else:
            raise ProviderError("Codex 请求了不支持的交互操作。", code="codex_unsupported_request")
        self.client.reply(request_id, result)

    def __call__(self, messages, **_):
        self._check()
        if self.client is None:
            self._start(messages)
        else:
            self._reply(messages)
        while True:
            self._check()
            event = self.client.receive()
            if event is None:
                continue
            method, params = event.get("method"), event.get("params") or {}
            if "id" in event:
                if method != "item/tool/call":
                    self._decline(event["id"], method)
                elif reply := self._request(event["id"], params):
                    return reply
                continue
            if params.get("threadId") != self.thread or params.get("turnId", self.turn) != self.turn:
                continue
            if method == "thread/tokenUsage/updated":
                total = (params.get("tokenUsage") or {}).get("total") or {}
                self.usage = {key: total[name] for name, key in _USAGE.items()
                              if type(total.get(name)) is int and total[name] >= 0}
            elif self.live and method == "error" and params.get("willRetry"):
                self.live.observe({"content": "[status] 正在重连模型服务", "tool_calls": [{}]})
            elif method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                    self.message = self.runtime._redact(item["text"])
                    if self.live and self.message.lstrip().startswith("[status]"):
                        self.live.observe({"content": self.message, "tool_calls": [{}]})
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("id") != self.turn:
                    continue
                self.done = True
                if turn.get("status") != "completed":
                    raise _turn_error(turn.get("error"))
                self._check()
                self._sync()
                return {"content": self.message, "tool_calls": []}

    def close(self):
        if self.turn and not self.done:
            # A successful host finish/deliver, a revoked claim or a fair
            # yield ends this external turn, even while it awaits a tool.
            with suppress(CodexError):
                self.client.call("turn/interrupt", {"threadId": self.thread, "turnId": self.turn}, timeout=1)
        if self.turn and self.actor:
            self.runtime._record_model_usage((self.actor.ticket_id, self.actor.attempt_no),
                                             self.loop.purpose, [self.usage])


class _ScopedReader:
    """Consultations may read several authorized drafts, never the live tree by cwd."""

    def __init__(self, root):
        self.root = root

    def sync(self):
        return {}

    def refresh(self):
        pass


class _ApprovalPending(Exception):
    def __init__(self, approvals):
        self.approvals = approvals


def _run(loop, options, *, actor=None, live=None, coder=None):
    """One logical external turn; callbacks never start another model request."""
    loop.compactor = None
    with ExitStack() as stack:
        turn = _Turn(loop, stack, actor=actor, live=live, coder=coder)
        if actor is not None:
            actor.codex_generation = turn.generation
        cancel = loop.cancel

        def cancelled():
            if cancel():
                return True
            turn.check_connection()
            return False

        loop.cancel = cancelled
        try:
            return loop.run(complete=turn, **options)
        except _ApprovalPending as pending:
            return {"status": "approval_required", "action_id": pending.approvals[0]["id"],
                    "approvals": pending.approvals}
        except (InterruptedError, CodexError) as error:
            if loop.runtime._closed or cancel():
                return {"status": "interrupted", "approvals": []}
            if isinstance(error, InterruptedError):
                raise
            turn.check_connection()
            if isinstance(error, CodexTransportError):
                reason = ("Codex CLI 连接中断，已记录的工单草稿和回执仍可用。" if actor else
                          "Codex CLI 连接中断，临时协助未完成。请先核对已有结果。")
                raise ProviderError(reason,
                                    category="transient", code="codex_transport", retry_at=time.time()) from None
            raise ProviderError("Codex CLI 未能继续工作，请在设置中检查连接。",
                                code="codex_transport") from None
        finally:
            loop.cancel = cancel
            if actor is not None:
                actor.codex_generation = None
            turn.close()


def run_codex(actor, loop, live, options):
    return _run(loop, options, actor=actor, live=live)


def run_assist(coder, loop, model_id, chat_calls):
    return _run(loop, {"model_id": model_id, "chat_calls": chat_calls}, coder=coder)


def run_consult(loop, model_id):
    return _run(loop, {"model_id": model_id})
