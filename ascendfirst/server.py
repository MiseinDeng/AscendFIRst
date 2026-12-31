"""Loopback HTTP API and static asset server."""

import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__
from .actions import ActionConflict
from .chat_quotes import QuoteError
from .chat_files import linked_file
from .chat_activity import live_target, valid_target
from .chat_edits import edit_preview, edit_summaries
from .delivery import candidate_zip, champion_zip, source_available, was_champion
from .evidence import artifact_page, run_artifacts
from .eval import EvaluationBlocked, ProjectContract
from .launch import stage_command, validate_launcher
from .memory import MemoryConflict
from .source_versions import VersionReader
from .store import INHERIT_PROJECT, TurnConflict, encode, new_id
from .workspace_targets import change_target, target_approval_preview


ROOT = Path(__file__).resolve().parent.parent
TOKEN_HEADER = "X-Workspace-Token"
CSRF_HEADER = "X-CSRF-Token"
CLIENT_HEADER = "X-Client-ID"
DESKTOP_ORIGINS = {"http://tauri.localhost", "https://tauri.localhost", "tauri://localhost"}
ACTIVE_STATUSES = {"queued", "running"}
_CREDENTIAL_ARGUMENT = re.compile(r"(?:--?)?(?:[\w-]+[-_])?(?:authorization|api[-_]?key|token|password|secret)", re.I)
STATIC_SUFFIXES = {
    ".html", ".css", ".js", ".mjs", ".svg", ".ico", ".png", ".jpg", ".jpeg",
    ".gif", ".webp", ".avif", ".woff", ".woff2",
}
MAX_BODY_BYTES = 8 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
PUBLIC_EVENTS = {
    "chat.updated": {"turn_id", "status", "epoch", "seq", "last_seq", "reason"},
    "approval.requested": {"id", "approval_id", "status", "digest"},
    "approval.updated": {"id", "approval_id", "status", "digest"},
    "ticket.updated": {"id", "ticket_id", "status", "version", "attempt_no", "current_phase"},
    "work.activity": {"work_id", "role", "active", "text", "since"},
    "run.recorded": {"id", "run_id", "status", "attempt_no"},
    "delivery.created": {"id", "delivery_id", "run_id", "digest", "attempt_no"},
    "memory.updated": {"id", "card_id", "version", "state", "status"},
    "settings.updated": {"section", "version", "revision"},
    "resync.required": {"reason", "epoch", "event_epoch", "cursor", "event_cursor"},
}
LOG = logging.getLogger(__name__)


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def found(value):
    if value is None or value is False:
        raise RequestError(404, "Not found")
    return value


def _preview_stage_argv(argv, redact):
    preview = []
    hide_next = False
    for arg in argv:
        if hide_next:
            preview.append("[redacted]")
            hide_next = False
            continue
        option, *assignment = re.split(r"([=:])", arg, maxsplit=1)
        credential = _CREDENTIAL_ARGUMENT.fullmatch(option)
        if credential and assignment:
            preview.append(redact(option) + assignment[0] + "[redacted]")
        else:
            preview.append(redact(arg))
            hide_next = bool(credential and option.startswith("-"))
    return preview


def _launcher_approval_arguments(arguments):
    public = dict(arguments)
    for section, name in (("contract", "target"), ("options", "environment")):
        outer = public.get(section)
        if not isinstance(outer, dict):
            continue
        outer = dict(outer)
        if section == "contract":
            outer.pop("stages", None)  # The approval already includes the rendered stages.
        settings = outer.get(name)
        if isinstance(settings, dict):
            visible = {key: value for key, value in settings.items() if key not in {"stage_launcher", "command", "env"}}
            if isinstance(settings.get("env"), dict):
                visible["env"] = dict.fromkeys(settings["env"], "[redacted]")
            outer[name] = visible
        public[section] = outer
    return public


def side_origin(origin):
    if not isinstance(origin, str):
        return False
    return origin.casefold().split(":", 1)[0].split("/", 1)[0] in {"side", "side_chat", "side-chat", "sidechat"}


def public_event(event):
    fields = PUBLIC_EVENTS.get(event["type"])
    payload = event.get("payload") or {}
    if fields is None or not isinstance(payload, dict) or any(
        side_origin(value) for value in (event.get("origin"), payload.get("origin"), payload.get("scope"))
    ) or payload.get("side_id"):
        return None
    result = {key: event.get(key) for key in ("id", "type", "timestamp", "ticket_id")}
    result["payload"] = {key: value for key, value in payload.items()
                         if key in fields and type(value) in {str, int, bool, type(None)}}
    return result


def approval_policy(runtime):
    policy = runtime.actions.policy()
    return {**policy, "version": policy["revision"]}


class WorkspaceServer(ThreadingHTTPServer):
    def __init__(self, runtime, port=8765, web_dir=None):
        self.runtime = runtime
        self.state_dir = runtime.store.state_dir
        self.web_dir = Path(web_dir or runtime.web_dir or ROOT / "web").resolve()
        self.token = secrets.token_hex(32)
        self.stopping = threading.Event()
        self.lifecycle = threading.Lock()
        self.active_writes = 0
        self.event_connections = threading.BoundedSemaphore(16)
        id_path = self.state_dir / "workspace-id"
        try:
            with id_path.open("x", encoding="utf-8") as handle:
                handle.write(new_id() + "\n")
        except FileExistsError:
            pass
        self.workspace_id = id_path.read_text(encoding="utf-8").strip()
        super().__init__(("127.0.0.1", port), WorkspaceHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"

    def session(self):
        models = self.runtime.model_catalog()
        return {"token": self.token, "csrf_token": self.token, "service": "AscendFIRst", "version": __version__,
                "workspace_id": self.workspace_id, "workspace_name": self.state_dir.name,
                "state_dir": str(self.state_dir), "pid": os.getpid(), "parent_pid": os.getppid(),
                "default_workspace": str(self.runtime.default_workspace),
                "event_cursor": self.runtime.events.cursor(), "event_epoch": self.runtime.events.epoch,
                "approval_policy": approval_policy(self.runtime),
                "advanced_settings": self.runtime.advanced_settings(), "models": models,
                "model_selection": self.runtime.model_selection(models)}

    def desktop_runtime(self):
        active = [ticket for ticket in self.runtime.store.tickets() if ticket["status"] in ACTIVE_STATUSES]
        return {"active_count": len(active), "active_tasks": active}

    def tray_activity(self):
        # Only counts leave the workspace. One snapshot also guards graceful exit.
        statuses = tuple(ACTIVE_STATUSES)
        positions = ",".join("?" for _ in statuses)
        return dict(self.runtime.store.one(f"""
            SELECT count(CASE WHEN status='running' THEN 1 END) AS chatting,
                   count(CASE WHEN status='pending' THEN 1 END) AS pending,
                   (SELECT count(*) FROM tickets WHERE status IN ({positions})) AS tasks
              FROM turns WHERE status IN ('pending','running')
               AND json_extract(context,'$.scope')='router'""", statuses))

    def begin_shutdown(self, *, request=False, stop_all=False):
        """Reserve shutdown under the same lock as new writes and tray exit."""
        with self.lifecycle:
            if self.stopping.is_set() or self.active_writes > int(request):
                raise RequestError(409, "Workspace requests are still running")
            if not stop_all and any(self.tray_activity().values()):
                raise RequestError(409, "Workspace tasks are still running")
            active = self.desktop_runtime()["active_tasks"] if stop_all else []
            self.stopping.set()
            return active

    def server_close(self):
        self.stopping.set()
        super().server_close()


class WorkspaceHandler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, format, *args):
        LOG.debug(format, *args)

    def _headers(self, status, content_type, size=None, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.headers.get("Origin") in DESKTOP_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Vary", "Origin")
        if size is not None:
            self.send_header("Content-Length", str(size))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def _send(self, body, content_type, status=200, extra=None):
        self._headers(status, content_type, len(body), extra)
        self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(encode(data).encode("utf-8"), "application/json; charset=utf-8", status)

    def _verify_origin(self):
        local_hosts = {f"{host}:{self.server.server_port}" for host in ("127.0.0.1", "localhost")}
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in local_hosts:
            raise RequestError(403, "Unrecognized workspace host")
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or origins[0] not in {
            *DESKTOP_ORIGINS, *(f"http://{host}" for host in local_hosts),
        }):
            raise RequestError(403, "Unrecognized workspace origin")

    def _require_token(self):
        headers = [self.headers.get_all(name, []) for name in (TOKEN_HEADER, CSRF_HEADER)]
        values = [value for entries in headers for value in entries]
        if (not values or any(len(entries) > 1 for entries in headers) or
                not all(hmac.compare_digest(value.encode(), self.server.token.encode()) for value in values)):
            raise RequestError(403, "Workspace token required")

    def _read_body(self):
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            raise RequestError(400, "Invalid request framing")
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0:
            raise RequestError(400, "Invalid content length")
        if length > MAX_BODY_BYTES:
            raise RequestError(413, "Request body too large")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise RequestError(400, "Incomplete request body")
        return raw

    def _read_json(self, raw):
        if not raw:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "Expected application/json")
        body = json.loads(raw.decode("utf-8"))
        if not isinstance(body, dict):
            raise RequestError(400, "Expected a JSON object")
        return body

    def _static(self, path):
        clean = path.lstrip("/").rstrip("/")
        parts = clean.split("/") if clean else []
        if any(not part or part.startswith(".") or ":" in part or "\\" in part for part in parts):
            raise RequestError(404, "Not found")
        file = self.server.web_dir.joinpath(*parts).resolve()
        if not file.is_relative_to(self.server.web_dir):
            raise RequestError(404, "Not found")
        if file.is_dir():
            if not path.endswith("/"):
                return self._send(b"", "text/plain", 308, {"Location": quote(path) + "/"})
            file = (file / "index.html").resolve()
        if (not file.is_relative_to(self.server.web_dir) or file.suffix.lower() not in STATIC_SUFFIXES
                or not file.is_file()):
            raise RequestError(404, "Not found")
        with file.open("rb") as handle:
            mime = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            self._headers(200, mime, os.fstat(handle.fileno()).st_size)
            shutil.copyfileobj(handle, self.wfile)

    def _events(self, query):
        events = self.server.runtime.events
        last = self.headers.get("Last-Event-ID") or query.get("after")
        latest = events.cursor()
        cursor = latest if last is None else int(last)
        if cursor < 0:
            raise RequestError(400, "Invalid event cursor")
        epoch = query.get("event_epoch", events.epoch)
        if not self.server.event_connections.acquire(blocking=False):
            raise RequestError(503, "Too many event streams")
        try:
            self._headers(200, "text/event-stream; charset=utf-8", extra={"X-Accel-Buffering": "no"})
            self.wfile.write(b": connected\n\n")
            while not self.server.stopping.is_set():
                batch = events.read(after=cursor, timeout=1, epoch=epoch)
                for event in batch:
                    cursor = event["id"]
                    if event["type"] == "resync.required":
                        epoch = events.epoch
                    safe = public_event(event)
                    if safe is not None:
                        message = f"id: {cursor}\ndata: {encode(safe)}\n\n"
                        self.wfile.write(message.encode("utf-8"))
                if not batch:
                    self.wfile.write(b": keepalive\n\n")
        finally:
            self.server.event_connections.release()

    def _chat_stream(self, query):
        self._require_token()
        stream_id = query.get("id")
        if not stream_id:
            raise RequestError(400, "Missing response stream ID")
        if not self.server.event_connections.acquire(blocking=False):
            raise RequestError(503, "Too many streams")
        try:
            self._headers(200, "text/plain; charset=utf-8", extra={"X-Accel-Buffering": "no"})
            for text in self.server.runtime.chat_chunks(stream_id):
                if self.server.stopping.is_set():
                    break
                self.wfile.write(text.encode("utf-8"))
        finally:
            self.server.event_connections.release()

    def _target_change(self, target_id, body=None):
        return change_target(self.server.runtime, target_id, body)

    def _side_owner(self, query, body, *, creating=False):
        values = self.headers.get_all(CLIENT_HEADER, [])
        values.extend(source["owner_client"] for source in (query, body) if "owner_client" in source)
        if (not values or any(not isinstance(value, str) or not value.strip() or len(value) > 256
                              or not value.isprintable() for value in values)
                or any(value != values[0] for value in values)):
            raise RequestError(400 if creating else 404, "Side chat owner required" if creating else "Side chat not found")
        return values[0]

    def _owned_side(self, operation, side_id, query, body, *args):
        owner = self._side_owner(query, body)
        try:
            return found(operation(side_id, owner, *args))
        except KeyError:
            raise RequestError(404, "Side chat not found") from None

    def _public_approval(self, action):
        authority = (action.get("bindings") or {}).get("_authority") or {}
        if side_origin(action.get("origin")) or side_origin(authority.get("role")):
            return None
        fields = ("id", "digest", "origin", "kind", "subject", "status", "receipt", "created_at", "updated_at")
        view = {**{field: action[field] for field in fields if field in action},
                "action": action["kind"], "arguments": action.get("arguments", action.get("params", {}))}
        if action["kind"] == "run_command" and (work := (action.get("bindings") or {}).get("work")):
            # The command and its digest remain reviewable. The execution grant,
            # internal session key and private draft path belong to the host.
            args = view["arguments"]
            view["arguments"] = {k: args[k] for k in ("command", "timeout", "workspace", "terminal_op", "wait_ms")
                                 if k in args}
            view["arguments"]["work"] = {k: work[k] for k in ("ticket_id", "work_id", "input_cut", "role")}
            if target := action["bindings"].get("execution_target"):
                view["execution_target"] = target
            if isinstance(view.get("receipt"), dict):
                view["receipt"] = {k: v for k, v in view["receipt"].items()
                                   if k not in {"working_directory", "environment_dispatch"}}
        if (action.get("bindings") or {}).get("default_workspace"):
            view["default_workspace"] = True
        if action["kind"] == "run_command" and not view.get("execution_target") and not view["arguments"].get("terminal_op"):
            target = live_target("run_command", view["arguments"])
            if target and valid_target("run_command", target) and self.server.runtime._redact(target) == target:
                view["command_target"] = target
        if action["kind"] == "write_file" and (change := (action.get("bindings") or {}).get("file_change")):
            view["overwrites"] = change["before"] is not None
        if action["kind"] == "workspace" and action["status"] == "pending":
            preview = target_approval_preview(self.server.runtime, action)
            if preview:
                view["target_preview"] = preview
        if action["kind"] == "create_ticket":
            grant = (action.get("bindings") or {}).get("execution_grant", {})
            view["execution_budget"] = grant.get("budget_grant", {})
            target = grant.get("contract", {}).get("target", {})
            stages = grant.get("contract", {}).get("stages", {})
            keys = ("command", "script", "verify", "timeout", "stdout_json")
            view["execution_stages"] = [
                {"name": name, **({k: stage[k] for k in keys if k in stage} if isinstance(stage, dict)
                                  else {"command": stage})}
                for name, stage in stages.items()]
            if isinstance(target, dict) and target:
                wrapper = target.get("command")
                if target.get("stage_launcher") or (target.get("type") == "custom"
                                                    and isinstance(wrapper, list) and "{argv}" in wrapper):
                    redact = self.server.runtime._redact
                    for stage in view["execution_stages"]:
                        stage["command"] = _preview_stage_argv(stage_command(target, stage["command"], {}), redact)
                        if "script" in stage:
                            stage["script"] = redact(stage["script"])
                    view["arguments"] = _launcher_approval_arguments(view["arguments"])
                keys = ("type", "host", "python", "product", "arch", "cann_version", "packages")
                view["execution_target"] = {**{k: target[k] for k in keys if k in target},
                                            "environment_keys": sorted(target.get("env", {}))}
        return view

    def _approval(self, approval_id):
        action = found(self.server.runtime.actions.get(approval_id))
        return found(self._public_approval(action))

    def _delivery(self, ticket_id, delivery_id=None):
        runtime = self.server.runtime
        found(runtime.store.ticket(ticket_id))
        sql = "SELECT id,digest FROM deliveries WHERE ticket_id=?"
        if delivery_id is None:
            delivery = runtime.store.one(sql + " ORDER BY attempt_no DESC, rowid DESC LIMIT 1", (ticket_id,))
        else:
            delivery = runtime.store.one(sql + " AND id=?", (ticket_id, delivery_id))
        found(delivery)
        payload = runtime.evaluator.export_delivery_zip(ticket_id, delivery["id"])
        return self._archive(payload, delivery["digest"], "delivery.zip")

    def _archive(self, payload, digest, name):
        return self._send(payload, "application/zip", extra={
            "ETag": f'"{digest}"',
            "Content-Disposition": f'attachment; filename="{name}"',
            "Access-Control-Expose-Headers": "ETag, Content-Disposition, Content-Range",
        })

    def _shutdown(self, body):
        mode = body.get("mode", "graceful")
        if mode not in ("graceful", "stop_all"):
            raise RequestError(400, "Unknown shutdown mode")
        active = self.server.begin_shutdown(request=True, stop_all=mode == "stop_all")
        try:
            if mode == "stop_all":
                for ticket in active:
                    try:
                        self.server.runtime.stop_ticket(ticket["id"])
                    except ValueError:
                        if self.server.runtime.store.ticket(ticket["id"])["status"] in ACTIVE_STATUSES:
                            raise
        except BaseException:
            self.server.stopping.clear()
            raise
        try:
            self._json({"shutting_down": True})
        finally:
            self.server.shutdown()

    def _api(self, path, query, body):
        runtime = self.server.runtime
        store = runtime.store
        memory = runtime.memory
        knowledge = runtime.knowledge
        providers = runtime.providers
        parts = path.removeprefix("/api/").split("/")
        match self.command, parts:
            case "GET", ["session"]:
                if self.server.stopping.is_set():
                    raise RequestError(503, "Workspace is shutting down")
                if self.headers.get("Origin") in DESKTOP_ORIGINS:
                    self._require_token()
                return self.server.session()
            case "GET", ["events"]:
                return self._events(query)
            case "GET", ["chat", "stream"]:
                return self._chat_stream(query)
            case "GET", ["chat", "trace"]:
                self._require_token()
                return found(runtime.chat_trace_page(
                    int(query.get("epoch", -1)), int(query.get("turn_id", 0)), int(query.get("after", 0)),
                    int(query["through"]) if "through" in query else None,
                    int(query["before"]) if "before" in query else None,
                    int(query["since"]) if "since" in query else None))
            case "GET", ["chat", "messages"]:
                before = int(query["before"]) if "before" in query else None
                after = int(query["after"]) if "after" in query else None
                return runtime.chat_messages(before=before, after=after, limit=int(query.get("limit", 50)),
                                             include_activity=query.get("activity") == "1",
                                             include_thinking=query.get("thinking") == "1",
                                             compact_trace=query.get("trace") == "summary")
            case "POST", ["chat", "messages"]:
                client_turn_id = body.get("client_turn_id")
                if not isinstance(client_turn_id, str) or not client_turn_id.strip():
                    raise RequestError(400, "A client_turn_id is required")
                result = runtime.submit_chat(body["message"], body.get("model_id"), body.get("project_id", INHERIT_PROJECT),
                                             role_models=body.get("role_models"), model_efforts=body.get("model_efforts"),
                                             quotes=body.get("quotes"),
                                             client_turn_id=client_turn_id, question_id=body.get("question_id"))
                return self._json(result, 202)
            case "GET", ["decisions"]:
                # Older clients still merge this array into the question queue.
                return {"questions": runtime.questions.pending(), "methods": []}
            case "POST", ["chat", "stop"]:
                return runtime.stop_chat(body.get("turn_id"))
            case "POST", ["chat", "file"]:
                preview = linked_file(runtime, body.get("message_id"), body.get("href"))
                if preview is None:
                    raise RequestError(404, "未找到可预览的文件或行号。")
                return preview
            case "POST", ["chat", "queue", "reorder"]:
                return runtime.reorder_chat_queue(body.get("turn_ids"), body.get("previous_turn_ids"))
            case "POST", ["chat", "queue", turn_id, ("delete" | "steer") as action]:
                return runtime.change_chat_queue(int(turn_id), action, active_turn_id=body.get("active_turn_id"))
            case "POST", ["chat", "reset"]:
                return runtime.reset_chat() or {"reset": True}
            case "DELETE", ["chat", "history"]:
                if body.get("confirm") is not True:
                    raise RequestError(400, "History deletion requires confirm=true")
                return runtime.delete_chat_history()
            case "POST", ["side-chats"]:
                owner = self._side_owner(query, body, creating=True)
                side = runtime.create_side(owner, model_id=body.get("model_id"), project_id=body.get("project_id"),
                                           reasoning_effort=body.get("reasoning_effort"))
                return self._json(side, 201)
            case "GET", ["side-chats", side_id, "messages"]:
                return self._owned_side(runtime.side_messages, side_id, query, body)
            case "POST", ["side-chats", side_id, "messages"]:
                return self._owned_side(runtime.post_side, side_id, query, body, body["message"])
            case "POST", ["side-chats", side_id, "forward"]:
                forwarded = self._owned_side(runtime.forward_side, side_id, query, body, body["message"])
                return self._json(forwarded, 202)
            case "POST", ["side-chats", side_id, "heartbeat"]:
                return self._owned_side(runtime.heartbeat_side, side_id, query, body)
            case "DELETE", ["side-chats", side_id]:
                return self._owned_side(runtime.close_side, side_id, query, body)
            case "GET", ["approvals"]:
                approvals = runtime.actions.list(query.get("status", "pending"))
                return {"approvals": [safe for item in approvals if (safe := self._public_approval(item)) is not None]}
            case "GET", ["approvals", approval_id]:
                return self._approval(approval_id)
            case "GET", ["approvals", approval_id, ("file-change" | "saved-file") as detail]:
                self._require_token()
                action = found(runtime.actions.get(approval_id))
                try:
                    return found(edit_preview(runtime, action, download=detail == "saved-file"))
                except (ValueError, OSError) as exc:
                    raise RequestError(409, "原文件已改变，无法核对这次写入。") from exc
            case "POST", ["approvals", approval_id, ("approve" | "reject") as decision]:
                self._approval(approval_id)
                digest = body.get("expected_digest")
                if (decision == "approve" or digest is not None) and (
                        not isinstance(digest, str) or not SHA256.fullmatch(digest)):
                    raise RequestError(400, "A SHA-256 expected_digest is required")
                resolved = runtime.confirm_approval(approval_id, approve=decision == "approve", expected_digest=digest,
                                                    continue_turn=body.get("continue_turn", False))
                public = self._public_approval(resolved["approval"])
                if (resolved["approval"].get("bindings") or {}).get("work"):
                    return {"approval": public, "result": public.get("receipt")}
                return {**resolved, "approval": public}
            case "GET", ["settings", "approval"]:
                return approval_policy(runtime)
            case "PUT", ["settings", "approval"]:
                current = runtime.actions.policy()
                try:
                    policy = runtime.actions.set_policy(
                        body["mode"], body.get("roots", current["roots"]), body.get("mounts", current["mounts"]),
                        body.get("budget_grant", current["budget_grant"]), expected_version=body["expected_version"],
                    )
                except ActionConflict as error:
                    return self._json({"error": str(error),
                                       "current_version": runtime.actions.policy()["revision"]}, 409)
                runtime.events.emit("settings.updated", {"section": "approval", "version": policy["revision"]})
                return {**policy, "version": policy["revision"]}
            case "GET", ["settings", "advanced"]:
                return runtime.advanced_settings()
            case "PUT", ["settings", "advanced"]:
                changes = {key: value for key, value in body.items() if key != "expected_version"}
                try:
                    return runtime.set_advanced_settings(changes, expected_version=body.get("expected_version"))
                except ActionConflict as error:
                    return self._json({"error": str(error),
                                       "current_version": runtime.advanced_settings()["version"]}, 409)
            case "GET", ["tickets"]:
                return {"tickets": store.ticket_briefs()}
            case "POST", ["tickets"]:
                found(store.project(body["project_id"]))
                return runtime.create_ticket(body["project_id"], body["goal"], body.get("options"))
            case "GET", ["tickets", ticket_id]:
                found(store.ticket(ticket_id))
                return runtime.ticket_details(ticket_id, include_metric_track=True)
            case "POST", ["tickets", ticket_id, ("pause" | "resume" | "stop" | "restart" | "distill") as action]:
                found(store.ticket(ticket_id))
                operations = {"pause": runtime.pause_ticket, "resume": runtime.resume_ticket,
                              "stop": runtime.stop_ticket, "restart": runtime.restart_ticket,
                              "distill": runtime.distill_ticket}
                return operations[action](ticket_id)
            case "POST", ["tickets", ticket_id, "steer"]:
                found(store.ticket(ticket_id))
                return runtime.steer_ticket(ticket_id, body["message"], body.get("changes"))
            case "POST", ["tickets", ticket_id, "replan"]:
                found(store.ticket(ticket_id))
                if "expected_version" in body and type(body["expected_version"]) is not int:
                    raise ValueError("Expected ticket version must be an integer")
                return runtime.replan_ticket(ticket_id, reason=body.get("reason", ""),
                                             expected_version=body.get("expected_version"))
            case "PUT", ["tickets", ticket_id, "budget"]:
                found(store.ticket(ticket_id))
                return runtime.extend_ticket_budget(ticket_id, body["budget"], expected_version=body.get("expected_version"))
            case "GET", ["tickets", ticket_id, "diff"]:
                found(store.ticket(ticket_id))
                return {"diff": runtime.evaluator.delivery_diff(ticket_id)}
            case "GET", ["tickets", ticket_id, "versions"]:
                self._require_token()
                found(store.ticket(ticket_id))
                if query.keys() - {"version_id", "compare_to", "path", "offset"}:
                    raise RequestError(400, "Unknown version query parameter")
                try:
                    reader = VersionReader.for_ticket(runtime, ticket_id)
                except PermissionError as error:
                    raise RequestError(403, str(error)) from error
                return reader.read(query.get("version_id"), compare_to=query.get("compare_to"),
                                   path=query.get("path"), offset=int(query.get("offset", 0)))
            case "GET", ["tickets", ticket_id, "chat-changes"]:
                self._require_token()
                found(store.ticket(ticket_id))
                return {"file_edits": edit_summaries(store, (), store.get_setting("history.epoch:router", 0),
                                                      ticket_id=ticket_id, redact=runtime._redact)}
            case "GET", ["tickets", ticket_id, "delivery"]:
                return self._delivery(ticket_id)
            case "GET" | "POST", ["tickets", ticket_id, "runs", run_id, "launcher-cleanup"]:
                if self.command == "GET":
                    self._require_token()
                return runtime.evaluator.launcher_cleanup(ticket_id, run_id, body if self.command == "POST" else None)
            case "GET" | "POST", ["tickets", ticket_id, "commands", command_id, "cleanup"]:
                self._require_token()
                result = runtime.evaluator.command_cleanup(ticket_id, command_id, body if self.command == "POST" else None)
                if self.command == "POST":
                    runtime.events.emit("approval.updated", runtime.actions.get(command_id))
                return result
            case "GET", ["tickets", ticket_id, "runs", run_id, "evidence"]:
                run = found(store.run(run_id))
                if run["ticket_id"] != ticket_id:
                    raise RequestError(404, "Run not found for this ticket")
                spec = found(store.ticket(ticket_id))["spec"]
                files = run_artifacts(run, spec)
                identity = {"run_id": run_id, "source_hash": run["source_hash"]}
                if "artifact" not in query:
                    diff = run["manifest"].get("diff") if (run["manifest"].get("source")
                                                            or run["manifest"].get("source_saved")) else None
                    return {**identity, "diff": runtime._redact(diff) if diff else diff, "artifacts": list(files)}
                if query["artifact"] not in files:
                    raise RequestError(404, "No such artifact for this run")
                page = artifact_page(store, files, query["artifact"], root=spec.get("contract", {}).get("root"),
                                     redact=runtime._redact, offset=int(query.get("offset", 0)))
                return {**identity, **page}
            case "GET", ["tickets", ticket_id, "runs", run_id, "champion.zip"]:
                self._require_token()
                ticket = found(store.ticket(ticket_id))
                run = found(store.run(run_id))
                if run["ticket_id"] != ticket_id or not was_champion(run, ticket["champion_run_id"]):
                    raise RequestError(404, "No such champion for this ticket")
                try:
                    payload = champion_zip(store, run)
                except (EvaluationBlocked, OSError, ValueError, KeyError, TypeError) as error:
                    raise RequestError(409, "该冠军的源码或评测记录缺失或校验失败，无法生成下载包。") from error
                return self._archive(payload, hashlib.sha256(payload).hexdigest(), "champion.zip")
            case "GET", ["tickets", ticket_id, "runs", run_id, "source.zip"]:
                run = found(store.run(run_id))
                if run["ticket_id"] != ticket_id or not source_available(run):
                    raise RequestError(404, "No source snapshot for this ticket and run")
                payload = candidate_zip(store, run)
                return self._archive(payload, hashlib.sha256(payload).hexdigest(), "candidate.zip")
            case "POST", ["tickets", ticket_id, "deliveries"]:
                return runtime.tickets_service.freeze_result(ticket_id, body.get("expected_version"))
            case "GET", ["tickets", ticket_id, "deliveries", delivery_id]:
                return self._delivery(ticket_id, delivery_id)
            case "GET", ["projects"]:
                return {"projects": store.projects()}
            case "POST", ["projects"]:
                return runtime.register_project(body)
            case "DELETE", ["projects", project_id]:
                with store.transaction() as db:
                    if any(t["project_id"] == project_id for t in self.server.desktop_runtime()["active_tasks"]):
                        raise RequestError(409, "Project tasks are still running")
                    deleted = store.archive_project(project_id, db=db)
                return {"deleted": found(deleted)}
            case ("GET" | "PUT"), ["projects", project_id, "contract"]:
                project = found(store.project(project_id))
                if project["archived"]:
                    raise RequestError(404, "Not found")
                root = Path(project["root"])
                if self.command == "PUT":
                    return runtime.save_contract(root, body, name=project["name"])["contract"]
                return ProjectContract.load(root).as_dict()
            case "GET", ["memory", "export"]:
                fmt = query.get("format", "json")
                content_type = "application/json" if fmt == "json" else "text/markdown"
                return self._send(memory.export(fmt).encode("utf-8"), f"{content_type}; charset=utf-8")
            case "GET", ["memory", ("index" | "project-rules") as view]:
                from .agent import ProjectReadTools
                from .instructions import INDEX_PATH, RULES_PATH

                materials = ProjectReadTools(runtime, query.get("project_id") or None)
                if view == "project-rules":
                    return materials.read_memory(RULES_PATH)
                reference = query.get("reference") or INDEX_PATH
                if reference != INDEX_PATH and not reference.startswith(INDEX_PATH + "#"):
                    raise ValueError("Use the private index reference")
                return materials.read_memory(reference)
            case "POST", ["memory", "import"]:
                return {"cards": memory.import_text(body["text"], body.get("format", "json"))}
            case "GET", ["memory"]:
                enabled = {"true": True, "false": False}.get(query.get("enabled"))
                tags = tuple(tag for tag in query.get("tags", "").split(",") if tag)
                return {"cards": memory.list(query.get("q", ""), tags, enabled)}
            case "POST", ["memory"]:
                return memory.save(body)
            case "GET", ["memory", card_id]:
                return found(memory.get(card_id))
            case "PUT", ["memory", card_id]:
                found(memory.get(card_id))
                return memory.save(body, card_id=card_id, expected_version=body.get("expected_version"))
            case "DELETE", ["memory", card_id]:
                version = body.get("expected_version")
                if version is None and "expected_version" in query:
                    version = int(query["expected_version"])
                return {"deleted": found(memory.delete(card_id, expected_version=version))}
            case "GET", ["memory", card_id, ("versions" | "revisions") as label]:
                found(memory.get(card_id))
                return {label: memory.versions(card_id)}
            case "POST", ["memory", card_id, "restore"]:
                found(memory.get(card_id))
                return memory.restore(card_id, body["target_version"], expected_version=body.get("expected_version"))
            case "GET", ["skills"]:
                return {"skills": knowledge.skills(self._knowledge_root(query)),
                        "operator_skills": knowledge.operator_skills()}
            case "GET", ["skills", "drafts", draft_id]:
                return runtime.skill_drafts.preview(draft_id)
            case "POST", ["skills"]:
                return knowledge.add_skill(body["path"])
            case "POST", ["skills", skill_id, "toggle"]:
                if not isinstance(body["enabled"], bool):
                    raise RequestError(400, "Enabled must be a boolean")
                return found(knowledge.toggle_skill(skill_id, body["enabled"], root=self._knowledge_root(query)))
            case "DELETE", ["skills", skill_id]:
                return {"deleted": found(knowledge.delete_skill(skill_id, root=self._knowledge_root(query)))}
            case "GET", ["knowledge", "mounts"]:
                return {"mounts": knowledge.mounts()}
            case "POST", ["knowledge", "mounts"]:
                return knowledge.mount(body["path"], body.get("name"))
            case "DELETE", ["knowledge", "mounts", mount_id]:
                return {"deleted": found(knowledge.unmount(mount_id))}
            case "POST", ["knowledge", "sync"]:
                return knowledge.sync_git_repo(body["name"], body["url"], body.get("ref"))
            case "POST", ["knowledge", "official", "search"]:
                return knowledge.search_official(body.get("query"), root=self._knowledge_root(body),
                    ticket_id=body.get("ticket_id"), cann_version=body.get("cann_version"), product=body.get("product"),
                    limit=body.get("limit", 3), source=body.get("source", "auto"),
                    path=body.get("path"), revision=body.get("revision"), offset=body.get("offset"))
            case "GET", ["knowledge", "official", "read"]:
                return knowledge.read_official(query["reference"], int(query.get("start_line", "1")),
                                               int(query.get("max_lines", "60")), ticket_id=query.get("ticket_id"))
            case "GET", ["knowledge", "official", "history"]:
                return knowledge.previous_official(query.get("ticket_id"), query.get("q", ""))
            case "GET", ["knowledge", "search"]:
                return {"results": knowledge.search(query.get("q", ""), root=self._knowledge_root(query),
                                                    limit=min(100, int(query.get("limit", "30"))))}
            case "GET", ["knowledge", "read"]:
                if "path" not in query:
                    raise RequestError(400, "Path is required")
                end = query.get("end_line")
                return knowledge.read(query["path"], int(query.get("start_line", "1")),
                                      None if end is None else int(end), root=self._knowledge_root(query))
            case "GET", ["model-providers"]:
                return {"providers": providers.list_providers()}
            case "POST", ["model-providers"]:
                return runtime.save_provider(body)
            case "POST", ["model-providers", "delete"]:
                return runtime.update_models(providers.delete_provider, body)
            case "GET", ["codex"]:
                self._require_token()
                return runtime.codex.status()
            case "POST", ["codex", operation] if operation in {"connect", "login", "cancel", "disconnect"}:
                return runtime.configure_codex(operation, body)
            case "GET", ["models"]:
                models = runtime.model_catalog()
                return {"models": models, "model_selection": runtime.model_selection(models)}
            case "POST", ["models", "selection"]:
                if not {"role", "model_id"} <= body.keys() <= {"role", "model_id", "reasoning_effort"}:
                    raise ValueError("请选择角色和模型，清除选择时请将 model_id 设为 null。")
                return {"model_selection": runtime.set_model_selection(**body)}
            case "POST", ["models"]:
                return runtime.save_model(body)
            case "POST", ["models", "test"]:
                return providers.test_connection(body)
            case "POST", ["models", "discover"]:
                return {"models": providers.list_models(body)}
            case "POST", ["models", "default"]:
                return runtime.update_models(providers.set_default, body["id"])
            case "DELETE", ["models", model_id]:
                return {"deleted": found(runtime.update_models(providers.delete, model_id))}
            case "GET", ["targets"]:
                return {"targets": store.get_setting("targets", [])}
            case "GET", ["environments"]:
                return {"targets": runtime.environments.list_configured()}
            case "GET", ["environments", target_id]:
                return runtime.environments.details(target_id)
            case "PUT", ["environments", target_id]:
                change_target(runtime, target_id, body, metadata=True)
                return runtime.environments.details(target_id)
            case "DELETE", ["environments", target_id]:
                return self._target_change(target_id)
            case "POST", ["environments", target_id, "refresh"]:
                detail = runtime.environments.details(target_id)
                if not detail["target"]["active"]:
                    raise ActionConflict("Activate this destination before refreshing it.")
                result = runtime.environments.probe(detail["target"]["target_id"])
                runtime.events.emit("settings.updated", {"section": "targets"})
                return {"target": runtime.environments.details(target_id)["target"],
                        "receipt_id": result.get("receipt_id"), "connection": result["connection"]}
            case "GET", ["environment-hints"]:
                return {"hints": runtime.environments.methods.hints()}
            case "DELETE", ["environment-hints", hint_id]:
                return runtime.environments.methods.forget_hint(hint_id)
            case "POST", ["targets"]:
                if body.get("type") == "custom":
                    validate_launcher(body.get("command"), custom=True)
                if "stage_launcher" in body:
                    if body.get("type") not in {"local", "ssh"}:
                        raise ValueError("Only local and SSH targets support a stage launcher.")
                    validate_launcher(body["stage_launcher"])
                target_id = body.get("id") if "id" in body else new_id()
                if not isinstance(target_id, str) or not target_id or "/" in target_id or "\x00" in target_id:
                    raise RequestError(400, "Invalid target ID")
                return self._target_change(target_id, body)
            case "DELETE", ["targets", target_id]:
                return self._target_change(target_id)
            case "GET", ["desktop", "runtime"]:
                return self.server.desktop_runtime()
            case "GET", ["tray", "activity"]:
                self._require_token()
                return self.server.tray_activity()
            case "POST", ["desktop", "shutdown"]:
                return self._shutdown(body)
            case _:
                raise RequestError(404, "Not found")

    def _knowledge_root(self, query):
        if not query.get("project_id"):
            return None
        return Path(found(self.server.runtime.store.project(query["project_id"]))["root"])

    def _handle(self):
        writing = False
        try:
            mutating = self.command in {"POST", "PUT", "DELETE"}
            raw = self._read_body() if mutating else b""
            self._verify_origin()
            route = urlsplit(self.path)
            if route.netloc or route.scheme:
                raise RequestError(400, "Expected a local path")
            path = unquote(route.path, errors="strict")
            if "\x00" in path:
                raise RequestError(400, "Invalid path")
            if self.command == "OPTIONS" and path.startswith("/api/"):
                return self._send(b"", "text/plain", 204, {
                    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                    "Access-Control-Allow-Headers": f"Content-Type, {TOKEN_HEADER}, {CSRF_HEADER}, {CLIENT_HEADER}",
                })
            if self.command == "GET" and not path.startswith("/api/"):
                return self._static(path)
            body = {}
            if mutating:
                self._require_token()
                body = self._read_json(raw)
                with self.server.lifecycle:
                    if self.server.stopping.is_set():
                        raise RequestError(503, "Workspace is shutting down")
                    self.server.active_writes += 1
                    writing = True
            parameters = parse_qs(route.query, max_num_fields=32, keep_blank_values=True)
            if any(len(values) != 1 for values in parameters.values()):
                raise RequestError(400, "Query parameters must occur once")
            query = {key: values[0] for key, values in parameters.items()}
            result = self._api(path, query, body)
            if result is not None:
                self._json(result)
        except RequestError as error:
            self._json({"error": str(error)}, error.status)
        except QuoteError as error:
            details = {"error": str(error), "code": error.code}
            if error.index is not None:
                details["quote_index"] = error.index
            self._json(details, 409 if error.code in {"quote_unavailable", "quote_mismatch"} else 400)
        except MemoryConflict as error:
            self._json({"error": str(error), "current_version": error.current_version}, 409)
        except (ActionConflict, TurnConflict) as error:
            self._json({"error": str(error)}, 409)
        except KeyError as error:
            self._json({"error": f"Missing or unknown value: {error}"}, 400)
        except (ValueError, TypeError) as error:
            self._json({"error": str(error)}, 400)
        except FileNotFoundError as error:
            self._json({"error": str(error)}, 404)
        except (RuntimeError, sqlite3.IntegrityError) as error:
            self._json({"error": str(error)}, 409)
        except (ConnectionError, socket.timeout):
            return
        except Exception:
            LOG.exception("Workspace request failed")
            self._json({"error": "Workspace request failed"}, 500)
        finally:
            if writing:
                with self.server.lifecycle:
                    self.server.active_writes -= 1

    do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = _handle
