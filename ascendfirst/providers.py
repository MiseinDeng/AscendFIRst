"""Model settings and native OpenAI-compatible and Anthropic chat transports."""

import difflib
import errno
import json
import math
import os
import re
import socket
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, IncompleteRead
from io import BufferedReader, RawIOBase
from pathlib import Path
from socket import EAI_AGAIN, gaierror
from ssl import SSLEOFError, SSLZeroReturnError
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore, Event, Lock, RLock, Thread
from urllib.parse import unquote, urlsplit
from uuid import uuid4
from weakref import WeakKeyDictionary

from . import provider_accounts as accounts
from .history import latest_tool_group_start
from .provider_sse import event_data


_LOCK = RLock()
_WIRE_LIMIT = 16 * 1024 * 1024
_REQUEST_LIMIT = 8 * 1024 * 1024
_PROFILE_FIELDS = {
    "id", "name", "protocol", "base_url", "model", "api_key_env", "streaming",
    "timeout_seconds", "max_tokens", "thinking_mode", "thinking_budget",
    "reasoning_effort", "reasoning_efforts", "stream_usage", "context_window", "hot_cap", "capabilities",
}
_PRIVATE_BLOCKS = {"thinking", "redacted_thinking"}
_OPENAI_STOPS = {"stop", "tool_calls"}
_ANTHROPIC_STOPS = {"end_turn", "stop_sequence", "tool_use"}
_OVERFLOW_CODES = {"context_length_exceeded", "context_window_exceeded", "input_too_long", "prompt_too_long"}
_STREAM_RETRY_CODES = {"rate_limit", "rate_limit_error", "rate_limit_exceeded", "overloaded_error", "server_error"}
_OPTIONAL = {"max_completion_tokens", "stream_options", "reasoning_effort", "thinking", "cache_control"}
_CACHE = {"type": "ephemeral"}
_INTERRUPT_POLL = 0.05
_REQUEST_START_SLOTS = BoundedSemaphore(4)
_NETWORK_RETRY_ERRNOS = {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH}


@dataclass(frozen=True)
class ModelSelection:
    """An invocation choice, separate from a saved model's default."""

    id: str
    effort: str


def select_effort(model_id, effort=None):
    return model_id if effort is None else ModelSelection(model_id, effort)


def _effort_options(profile, data):
    if not {"reasoning_efforts", "reasoning_effort"}.intersection(data):
        return
    levels = profile.get("reasoning_efforts")
    default = profile.get("reasoning_effort")
    if levels is not None and (not isinstance(levels, list) or len(levels) > 16):
        raise ValueError("每个模型最多设置 16 个推理强度。")
    for value in (levels or []) + ([] if default is None else [default]):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,39}", value):
            raise ValueError("请填写有效的推理强度。")
    if levels and len(set(levels)) != len(levels):
        raise ValueError("推理强度不能重复。")
    if default and levels is not None and default not in levels:
        raise ValueError("默认强度必须在该模型的可选范围内。")
    if not levels:
        profile.pop("reasoning_efforts", None)
    if default is None:
        profile.pop("reasoning_effort", None)


def _with_effort(profile, effort):
    if not isinstance(effort, str) or effort not in (profile.get("reasoning_efforts") or []):
        raise ValueError("该模型没有启用此推理强度，请重新选择。")
    return {**profile, "reasoning_effort": effort}


class ProviderError(RuntimeError):
    """A model failure with an optional earliest retry time in Unix seconds."""

    def __init__(self, message, category="protocol", code=None, *, parameter=None, retry_at=None):
        super().__init__(message)
        self.category = category
        self.code = code or category
        self.parameter = parameter
        self.retry_at = retry_at
        self.usage = {}


class RejectedToolGroup(ProviderError):
    """A complete, replayable tool turn with locally invalid arguments. No call may run."""

    def __init__(self, reply, problems):
        super().__init__("Tool arguments do not satisfy the local definition", code="invalid_tool_call")
        self.reply = reply
        self.problems = problems
        self.usage = reply.get("usage", {})


@dataclass(frozen=True, eq=False)
class PreparedRequest:
    protocol: str
    profile_revision: str
    model: str
    wire_bytes: bytes = field(repr=False)
    input_upper_bound: int
    output_limit: int
    prefix_hash: str
    tool_group_manifest: tuple
    _truncation_bytes: bytes = field(repr=False)
    purpose: str
    conversation: str | None = None
    epoch: int | None = None
    credential_ref: str | None = field(default=None, repr=False)

    @property
    def wire_payload(self):
        return _parse(self.wire_bytes) if self.wire_bytes else None

    @property
    def truncation_manifest(self):
        return _parse(self._truncation_bytes)


@dataclass(frozen=True, eq=False)
class _ValidatedRequest:
    prepared: PreparedRequest


@dataclass
class _DispatchBudget:
    deadline: float
    ticket_deadline: float | None = None
    cancel: Callable[[], bool] | None = None
    remaining: int = 3
    usage_observer: Callable[[dict], None] | None = None
    text_observer: Callable[[str | None], None] | None = None

    def take(self):
        seconds = self.checkpoint()
        if not self.remaining:
            raise ProviderError("Model dispatch budget exhausted", "transient")
        self.remaining -= 1
        return seconds

    def seconds(self):
        return max(0, self.deadline - time.monotonic())

    @property
    def ticket_limited(self):
        return self.ticket_deadline is not None and self.ticket_deadline <= self.deadline

    def deadline_error(self, *, streaming=False):
        if self.ticket_limited:
            return ProviderError("Authorized ticket time budget is exhausted", "ticket_deadline")
        return ProviderError("Model endpoint timed out", "output_incomplete" if streaming else "transient",
                             retry_at=time.time() + 1)

    def checkpoint(self, *, streaming=False):
        if self.cancel is not None and self.cancel():
            raise InterruptedError("Ticket model request was interrupted")
        seconds = self.seconds()
        if not seconds:
            raise self.deadline_error(streaming=streaming)
        return seconds

    def wait(self, delay):
        wake = time.monotonic() + delay
        while (remaining := wake - time.monotonic()) > 0:
            pause = min(remaining, self.checkpoint())
            time.sleep(min(pause, _INTERRUPT_POLL) if self.cancel is not None else pause)
        self.checkpoint()


class _BudgetedReader(RawIOBase):
    """Poll only at raw reads so partial HTTP headers and SSE lines stay buffered."""

    def __init__(self, socket, reference, budget):
        self.socket = socket
        # The original file keeps the socket alive when HTTPConnection releases it.
        self.reference = reference
        self.budget = budget

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            timeout = self.budget.checkpoint()
            if self.budget.cancel is not None:
                timeout = min(timeout, _INTERRUPT_POLL)
            self.socket.settimeout(timeout)
            try:
                return self.socket.recv_into(buffer)
            except TimeoutError:
                continue

    def close(self):
        try:
            self.reference.close()
        finally:
            super().close()


def _budgeted_response(socket, budget, **kwargs):
    response = HTTPResponse(socket, **kwargs)
    response.fp = BufferedReader(_BudgetedReader(socket, response.fp.detach(), budget))
    return response


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _parse(value):
    result = json.loads(value, object_pairs_hook=_object_pairs, parse_constant=_invalid_constant)
    _json(result)
    return result


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()


def _hash(value):
    return sha256(_encoded(value)).hexdigest()


def _contains_key(value, keys):
    if isinstance(value, str):
        return any(key in value or _json(key)[1:-1] in value for key in keys)
    if isinstance(value, dict):
        return any(_contains_key(item, keys) for item in (*value.keys(), *value.values()))
    if isinstance(value, (list, tuple)):
        return any(_contains_key(item, keys) for item in value)
    return False


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write_json(path, value):
    payload = _json(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(payload)
            stream.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def _argument_problem(value, schema, field="arguments"):
    """Report one actionable mismatch using only field names from our local schema."""
    if type(schema) is bool:
        return None if schema else _issue("not_allowed", field, f"{field} is not allowed")
    kinds = {
        "object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str), "integer": lambda v: type(v) is int,
        "number": lambda v: type(v) in (int, float), "boolean": lambda v: type(v) is bool,
        "null": lambda v: v is None,
    }
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(kind in kinds and kinds[kind](value) for kind in allowed):
            return _issue("type", field, f"{field} must be {' or '.join(allowed)}", expected_types=allowed)
    if "enum" in schema and value not in schema["enum"]:
        choices = [item for item in schema["enum"][:12]
                   if type(item) in (bool, int, float, type(None)) or isinstance(item, str) and len(item) <= 80]
        error = f"{field} must use a declared value"
        if choices:
            error += ". Allowed values: " + json.dumps(choices, ensure_ascii=False)[:200]
        return _issue("enum", field, error, allowed_values=choices)
    if type(value) in (int, float):
        bounds = (("minimum", lambda v, m: v >= m, "at least"),
                  ("maximum", lambda v, m: v <= m, "at most"),
                  ("exclusiveMinimum", lambda v, m: v > m, "greater than"),
                  ("exclusiveMaximum", lambda v, m: v < m, "less than"))
        for key, valid, relation in bounds:
            if key in schema and not valid(value, schema[key]):
                return _issue("range", field, f"{field} must be {relation} {schema[key]}",
                              limits={bound: schema[bound] for bound, _, _ in bounds if bound in schema})
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        missing = [name for name in schema.get("required", ()) if name not in value]
        if missing:
            name = missing[0]
            position = next((index for index, key in enumerate(value, 1)
                             if key not in properties and len(key) <= 64 and difflib.get_close_matches(key, [name])), None)
            repair = {"key_position": position, "suggestions": [name]} if position else {}
            return _issue("missing_field", f"{field}.{name}", f"Missing {field}.{name}",
                          required_fields=missing[:12], **repair)
        for index, (key, item) in enumerate(value.items(), 1):
            if key in properties:
                problem = _argument_problem(item, properties[key], f"{field}.{key}")
                if problem:
                    return problem
            elif schema.get("additionalProperties") is False:
                allowed = list(properties)[:12]
                suggestions = difflib.get_close_matches(key, properties, n=2) if len(key) <= 64 else []
                return _issue("unexpected_field", field,
                              f"Unexpected field in {field}. Allowed fields are {', '.join(allowed) or '(none)'}",
                              key_position=index, allowed_fields=allowed, suggestions=suggestions)
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            problem = _argument_problem(item, schema["items"], f"{field}[{index}]")
            if problem:
                return problem
    return None


def _issue(kind, field, error, **details):
    return {"error": error, "argument_issues": [{"kind": kind, "field": field, **details}]}


def _matches(value, schema):
    return _argument_problem(value, schema) is None


def _schemas(tools):
    schemas = {}
    for tool in tools:
        name, schema = tool["name"], tool["parameters"]
        if (not isinstance(name, str) or not name.strip() or name in schemas or not isinstance(schema, dict)
                or not isinstance(tool.get("description", ""), str)):
            raise ProviderError("Invalid tool definition")
        schemas[name] = schema
    return schemas


def _tool_call(call_id, name, arguments, schemas):
    if (not isinstance(call_id, str) or not call_id.strip() or not isinstance(name, str)
            or name not in schemas and not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name)):
        raise ProviderError("Tool call is missing a valid ID or name", code="invalid_tool_call")
    # A complete OpenAI turn can contain malformed argument text. Retain the
    # call ID for the rejection receipt, never replay broken JSON as a command.
    try:
        arguments = _parse(arguments) if isinstance(arguments, str) else arguments
        _encoded(arguments)
        if not isinstance(arguments, dict):
            raise ValueError("Object required")
    except (ValueError, TypeError, RecursionError) as error:
        where = f" at line {error.lineno}, column {error.colno}" if isinstance(error, json.JSONDecodeError) else ""
        return {"id": call_id, "name": name, "arguments": {},
                "argument_error": f"Invalid arguments{where}. Malformed input omitted. Send one complete JSON object with unique keys"}
    return {"id": call_id, "name": name, "arguments": arguments}


def _call_problem(call, schemas):
    name = call["name"]
    if name not in schemas:
        suggestions = difflib.get_close_matches(name, schemas, n=2) if len(name) <= 128 else []
        suffix = f" Closest available: {', '.join(suggestions)}" if suggestions else ""
        return _issue("unknown_tool", "name", "Unknown tool. Select one of the currently declared tools." + suffix,
                      suggestions=suggestions)
    if error := call.get("argument_error"):
        return _issue("invalid_json", "arguments", error)
    problem = _argument_problem(call["arguments"], schemas[name])
    if problem:
        issue = problem["argument_issues"][0]
        if issue["kind"] == "unexpected_field" and issue["field"] == "arguments":
            supplied = tuple(call["arguments"])[issue["key_position"] - 1]
            # Field names can themselves contain user data. Echo only identifiers
            # already public in this call's authorized tool catalog.
            if any(supplied in schema.get("properties", {}) for schema in schemas.values()):
                issue["field"] = "arguments." + supplied
                problem["error"] = problem["error"].replace("Unexpected field in arguments",
                                                            "Unexpected field " + issue["field"], 1)
    return problem


def tool_call_problems(calls, schemas):
    return {call["id"]: problem for call in calls if (problem := _call_problem(call, schemas))}


def _groups(messages):
    groups, pending = [], set()
    for index, message in enumerate(messages):
        role, content = message.get("role"), message.get("content", "")
        if role not in {"system", "developer", "user", "assistant", "tool"} or not isinstance(content, str):
            raise ProviderError("Invalid logical message")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise ProviderError("Tool result is duplicated or has no matching call", code="invalid_tool_group")
            pending.remove(call_id)
            continue
        if pending:
            raise ProviderError("A tool group was interrupted before all results", code="invalid_tool_group")
        calls = message.get("tool_calls", ())
        if role != "assistant" and calls:
            raise ProviderError("Only assistant messages can declare tool calls", code="invalid_tool_group")
        if calls:
            ids = []
            for call in calls:
                call_id, name, arguments = call.get("id"), call.get("name"), call.get("arguments")
                if (not isinstance(call_id, str) or not call_id.strip() or not isinstance(name, str)
                        or not name.strip() or not isinstance(arguments, dict)):
                    raise ProviderError("Invalid logical tool call", code="invalid_tool_call")
                ids.append(call_id)
            if len(set(ids)) != len(ids):
                raise ProviderError("Duplicate tool call identifier", code="invalid_tool_group")
            groups.append((index, tuple(ids)))
            pending = set(ids)
    if pending:
        raise ProviderError("A tool group is missing results", code="invalid_tool_group")
    return tuple(groups)


def _same_scope(native, conversation, epoch):
    return native.get("conversation") == conversation and native.get("epoch") == epoch


def _same_credential(native, credential_ref):
    # Existing transcripts predate stored credential references.
    return native.get("credential_ref") in (None, credential_ref)


def signed_continuation(messages):
    index = latest_tool_group_start(messages)
    if index is None:
        return None
    native = messages[index].get("wire") or {}
    if native.get("provider_family") == "anthropic" and any(
            block.get("type") in _PRIVATE_BLOCKS for block in native.get("original_content_blocks", ())):
        return native
    return None


def _message_text(message):
    text = message.get("content", "")
    if message["role"] == "user" and (context := message.get("input_context")):
        return "[Workspace " + _encoded(context).decode() + "]\n" + text
    return text


def _openai_messages(messages, profile, revision, conversation, epoch, credential_ref):
    result = []
    capabilities = profile.get("capabilities", {})
    mode = profile.get("thinking_mode", "auto")
    thinking = mode in ("on", "enabled")
    external_receipts = set()
    for message in messages:
        role = message["role"]
        if thinking and role == "assistant" and message.get("synthetic_approval"):
            # An external decision has no model tool call or native reasoning to replay.
            external_receipts.update(call["id"] for call in message.get("tool_calls", ()))
            continue
        if role == "tool" and message["tool_call_id"] in external_receipts:
            external_receipts.remove(message["tool_call_id"])
            result.append({"role": "user", "content": "External approval receipt (tool data):\n" + _message_text(message)})
            continue
        if role in ("system", "developer"):
            role = "developer" if capabilities.get("developer_role") else "system"
        rendered = {"role": role, "content": _message_text(message)}
        if role == "tool":
            rendered["tool_call_id"] = message["tool_call_id"]
        elif role == "assistant":
            if calls := message.get("tool_calls"):
                rendered["tool_calls"] = [
                    {"id": call["id"], "type": "function",
                     "function": {"name": call["name"], "arguments": _encoded(call["arguments"]).decode()}}
                    for call in calls
                ]
            native = message.get("wire") or {}
            if (capabilities.get("reasoning_content", True) and native.get("provider_family") == "openai_compatible"
                    and native.get("model_revision") == revision and _same_scope(native, conversation, epoch)
                    and _same_credential(native, credential_ref)
                    and "original_reasoning_content" in native):
                rendered["reasoning_content"] = native["original_reasoning_content"]
                # In auto mode later reasoning must never rewrite an earlier receipt.
                if mode == "auto" and calls and isinstance(rendered["reasoning_content"], str):
                    thinking = True
        result.append(rendered)
    return result


def _system_text(messages):
    return "\n\n".join(message.get("content", "") for message in messages if message["role"] in ("system", "developer"))


def _claude_prefix(system, tools, messages):
    return _hash({"system": system, "tools": tools, "messages": messages})


def _claude_blocks(message):
    text = _message_text(message)
    blocks = [{"type": "text", "text": text}] if text else []
    if message["role"] == "assistant":
        blocks += [{"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["arguments"]}
                   for call in message.get("tool_calls", ())]
    return blocks


def _anthropic_messages(messages, system, tools, revision, *, conversation, epoch, speculative, credential_ref):
    rendered = []
    current = latest_tool_group_start(messages)
    for index, message in enumerate(messages):
        role = message["role"]
        if role in ("system", "developer"):
            continue
        if role == "tool":
            content = message.get("content", "")
            blocks = [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": content}]
            if message.get("tool_status") in {"failed", "denied", "rejected", "cancelled", "error", "skipped"}:
                blocks[0]["is_error"] = True
            role = "user"
        else:
            blocks = _claude_blocks(message)
            native = message.get("wire") or {}
            if (role == "assistant" and native.get("provider_family") == "anthropic"
                    and native.get("model_revision") == revision):
                original = native.get("original_content_blocks", ())
                if any(block.get("type") in _PRIVATE_BLOCKS for block in original):
                    matching_prefix = (_same_scope(native, conversation, epoch)
                                       and _same_credential(native, credential_ref)
                                       and native.get("prefix_hash") == _claude_prefix(system, tools, rendered))
                    # A current tool continuation may still depend on the exact signed assistant turn.
                    if matching_prefix:
                        raw_calls = [{"id": block["id"], "name": block["name"], "arguments": block["input"]}
                                     for block in original if block.get("type") == "tool_use"]
                        raw_text = "".join(block["text"] for block in original if block.get("type") == "text")
                        if raw_calls != list(message.get("tool_calls", ())) or raw_text != message.get("content", ""):
                            raise ProviderError("Native replay no longer matches its logical assistant", "signed_context")
                        blocks = original
                    elif index == current and not speculative:
                        raise ProviderError("Signed tool group requires its original model prefix", "signed_context")
        if not blocks:
            continue
        if rendered and rendered[-1]["role"] == role:
            rendered[-1]["content"].extend(blocks)
        else:
            rendered.append({"role": role, "content": list(blocks)})
    return rendered


def _cache_claude(payload, capabilities):
    if not capabilities.get("anthropic_cache", True):
        return
    if payload.get("system"):
        payload["system"] = [{"type": "text", "text": payload["system"], "cache_control": _CACHE}]
    elif payload.get("tools"):
        payload["tools"] = [*payload["tools"][:-1], {**payload["tools"][-1], "cache_control": _CACHE}]
    if capabilities.get("automatic_cache"):
        payload["cache_control"] = _CACHE
        return
    # A prior user boundary can grow by appending a turn without changing the signed assistant blocks.
    for message in reversed(payload["messages"][:-1]):
        if message["role"] == "user":
            message["content"][-1] = {**message["content"][-1], "cache_control": _CACHE}
            break


def _payload(profile, revision, messages, tools, output, disabled=(), *, speculative=False,
             conversation=None, epoch=None, credential_ref=None):
    capabilities = profile.get("capabilities", {})
    payload = {"model": profile["model"], "stream": profile.get("streaming", True)}
    mode = profile.get("thinking_mode", "auto")
    if profile["protocol"] == "anthropic":
        system = _system_text(messages)
        schemas = [{"name": t["name"], "description": t.get("description", ""), "input_schema": t["parameters"]}
                   for t in tools]
        turns = _anthropic_messages(messages, system, schemas, revision, conversation=conversation, epoch=epoch,
                                   speculative=speculative, credential_ref=credential_ref)
        prefix = _claude_prefix(system, schemas, turns)
        payload.update(messages=turns, max_tokens=output)
        # Older Messages profiles sometimes retained a now-irrelevant OpenAI setting.
        if profile.get("reasoning_efforts") and (effort := profile.get("reasoning_effort")):
            payload["output_config"] = {"effort": effort}
        if system:
            payload["system"] = system
        if schemas:
            payload["tools"] = schemas
        modes = capabilities.get("thinking_modes")
        desired = "enabled" if mode in ("on", "enabled") else mode
        if desired == "auto" and modes and "adaptive" in modes:
            desired = "adaptive"
        if "thinking" not in disabled and (modes is None or desired in modes):
            if desired == "adaptive":
                payload["thinking"] = {"type": "adaptive"}
            elif desired == "enabled":
                budget = profile.get("thinking_budget")
                if budget is not None and 1024 <= budget < output:
                    payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
                elif not speculative:
                    raise ProviderError("Claude thinking needs at least 1024 tokens below the output limit")
        if "cache_control" not in disabled:
            _cache_claude(payload, capabilities)
    else:
        payload["messages"] = _openai_messages(messages, profile, revision, conversation, epoch, credential_ref)
        if tools:
            payload["tools"] = [{"type": "function", "function": tool} for tool in tools]
        prefix = _hash({key: payload[key] for key in ("messages", "tools") if key in payload})
        if (effort := profile.get("reasoning_effort")) and "reasoning_effort" not in disabled:
            payload["reasoning_effort"] = effort
        if mode in ("on", "off", "enabled", "disabled") and "thinking" not in disabled:
            payload["thinking"] = {"type": "enabled" if mode in ("on", "enabled") else "disabled"}
        limit_field = ("max_tokens" if "max_completion_tokens" in disabled or capabilities.get("max_completion_tokens") is False
                       else "max_completion_tokens")
        if output is not None:
            payload[limit_field] = output
        if (payload["stream"] and profile.get("stream_usage", True) and "stream_options" not in disabled
                and capabilities.get("stream_options", True)):
            payload["stream_options"] = {"include_usage": True}
    return payload, prefix


_DONE = object()


def _events(response, budget, socket, *, anthropic=False):
    def chunks():
        # The network reader must return CR-delimited frames without waiting for LF.
        read = response.read1 if isinstance(response, HTTPResponse) else response.readline
        remaining = _WIRE_LIMIT
        while not response.isclosed():
            socket.settimeout(budget.checkpoint(streaming=True))
            chunk = read(min(65536, remaining + 1))
            if not chunk:
                return
            if len(chunk) > remaining:
                if remaining:
                    yield chunk[:remaining]
                raise ProviderError("Model response exceeded the size limit", "output_incomplete")
            remaining -= len(chunk)
            yield chunk

    for name, raw in event_data(chunks()):
        budget.checkpoint(streaming=True)
        data = raw.strip()
        if data == b"[DONE]":
            yield _DONE
            return
        if not data:
            continue
        try:
            event = _parse(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeError, RecursionError):
            raise ProviderError("Invalid model event JSON", "output_incomplete") from None
        if not isinstance(event, dict):
            raise ProviderError("Unexpected model event", "output_incomplete")
        if anthropic and name and "type" not in event:
            event["type"] = name.decode("utf-8", errors="replace")
        yield event
    raise ProviderError("Model event stream did not complete successfully", "output_incomplete", retry_at=time.time())


def _check_stop(reason, allowed, usage=None):
    if reason not in allowed:
        code = reason if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,64}", reason) else "missing_stop_reason"
        error = ProviderError("Model response did not complete successfully", "output_incomplete", code)
        error.usage = usage or {}
        raise error


def _observe_text(observer, text):
    if observer is not None:
        try:
            observer(text)
        except Exception:
            # A preview consumer cannot change the response, cancellation or retry policy.
            pass


def _openai_stream(events, usage=None, *, text_observer=None):
    text, reasoning, calls = [], [], {}
    usage = {} if usage is None else usage
    finish = None
    usage_tail_seen = False
    for event in events:
        if event is _DONE:
            _check_stop(finish, _OPENAI_STOPS, _normalize_usage({"usage": usage}, False))
            if sorted(calls) != list(range(len(calls))):
                raise ProviderError("Tool stream skipped an index", "output_incomplete")
            message = {"content": "".join(text), "tool_calls": [calls[index] for index in sorted(calls)]}
            if reasoning:
                message["reasoning_content"] = "".join(reasoning)
            return {"choices": [{"message": message, "finish_reason": finish}], "usage": usage}
        if event.get("error"):
            raise _response_error(event, 0, streaming=True)
        chunk_usage = event.get("usage")
        usage.update(chunk_usage or {})
        choices = event.get("choices", ())
        # Some compatible endpoints attach a single empty choice to the final usage chunk.
        if (isinstance(finish, str) and finish in _OPENAI_STOPS and not usage_tail_seen
                and isinstance(chunk_usage, dict) and chunk_usage
                and choices in ([{"index": 0, "delta": {}}],
                                [{"index": 0, "finish_reason": None, "delta": {}}])
                and type(choices[0]["index"]) is int):
            usage_tail_seen = True
            continue
        if not isinstance(choices, (list, tuple)) or len(choices) > 1:
            raise ProviderError("Unexpected model stream choice", "output_incomplete")
        if not choices:
            continue
        choice = choices[0]
        choice_index = choice.get("index", 0) if isinstance(choice, dict) else None
        if type(choice_index) is not int or choice_index != 0 or finish is not None:
            raise ProviderError("Unexpected model stream choice", "output_incomplete")
        finish = choice.get("finish_reason")
        delta = choice.get("delta") or {}
        if delta.get("refusal"):
            raise ProviderError("Model refused the request", "output_incomplete", "refusal")
        chunk = delta.get("content") or ""
        text.append(chunk)
        if isinstance(chunk, str) and chunk:
            _observe_text(text_observer, chunk)
        for name in ("reasoning_content", "reasoning"):
            if delta.get(name) is not None:
                thought = delta[name]
                reasoning.append(thought)
                if isinstance(thought, str) and thought:
                    _observe_text(getattr(text_observer, "thinking", None), thought)
                break
        for call in delta.get("tool_calls") or ():
            index = call["index"]
            if type(index) is not int or index < 0 or call.get("type", "function") != "function":
                raise ProviderError("Invalid tool stream index or type", "output_incomplete")
            fragments = calls.setdefault(index, {"id": "", "type": "function",
                                                  "function": {"name": "", "arguments": ""}})
            fragments["id"] += call.get("id") or ""
            for name in ("name", "arguments"):
                fragments["function"][name] += (call.get("function") or {}).get(name) or ""
    raise ProviderError("Model event stream did not complete successfully", "output_incomplete")


def _anthropic_stream(events, usage=None, *, text_observer=None):
    blocks, arguments, closed = [], {}, set()
    usage = {} if usage is None else usage
    started, stop = False, None
    for event in events:
        if event is _DONE:
            break
        kind = event.get("type")
        if kind == "error":
            raise _response_error(event, 0, streaming=True)
        if kind == "ping":
            continue
        if kind == "message_start" and not started:
            started = True
            usage.update(event["message"].get("usage") or {})
            continue
        if not started:
            break
        if kind == "content_block_start":
            index = event["index"]
            if type(index) is not int or index != len(blocks) or stop is not None:
                break
            block = dict(event["content_block"])
            blocks.append(block)
            if block.get("type") == "text" and isinstance(chunk := block.get("text"), str) and chunk:
                _observe_text(text_observer, chunk)
            elif block.get("type") == "thinking" and isinstance(chunk := block.get("thinking"), str) and chunk:
                _observe_text(getattr(text_observer, "thinking", None), chunk)
        elif kind == "content_block_delta":
            index, delta = event["index"], event["delta"]
            if type(index) is not int or not 0 <= index < len(blocks) or index in closed or stop is not None:
                break
            block = blocks[index]
            delta_type = delta.get("type")
            fields = {
                "text_delta": ("text", "text"),
                "thinking_delta": ("thinking", "thinking"),
                "signature_delta": ("thinking", "signature"),
                "input_json_delta": ("tool_use", "partial_json"),
            }
            if delta_type not in fields:
                # Citation delta is metadata emitted with standard text blocks.
                if delta_type == "citations_delta" and block.get("type") == "text":
                    block.setdefault("citations", []).append(delta["citation"])
                    continue
                break
            block_type, field_name = fields[delta_type]
            if block.get("type") != block_type or not isinstance(delta.get(field_name), str):
                break
            if field_name == "partial_json":
                arguments.setdefault(index, []).append(delta[field_name])
            else:
                block[field_name] = block.get(field_name, "") + delta[field_name]
                if delta_type == "text_delta" and delta[field_name]:
                    _observe_text(text_observer, delta[field_name])
                elif delta_type == "thinking_delta" and delta[field_name]:
                    _observe_text(getattr(text_observer, "thinking", None), delta[field_name])
        elif kind == "content_block_stop":
            index = event["index"]
            if type(index) is not int or not 0 <= index < len(blocks) or index in closed or stop is not None:
                break
            if index in arguments:
                blocks[index]["input"] = _parse("".join(arguments.pop(index)))
            closed.add(index)
        elif kind == "message_delta":
            usage.update(event.get("usage") or {})
            stop = event.get("delta", {}).get("stop_reason") or stop
        elif kind == "message_stop":
            if len(closed) == len(blocks):
                _check_stop(stop, _ANTHROPIC_STOPS, _normalize_usage({"usage": usage}, True))
                return {"content": blocks, "usage": usage, "stop_reason": stop}
            break
        elif kind == "message_start":
            break
        # Unknown event types may be introduced without changing existing block semantics.
    raise ProviderError("Model event stream did not complete successfully", "output_incomplete")


def _normalize_usage(document, anthropic):
    usage = dict(document.get("usage") or {})
    if not usage:
        return None
    details = usage.get("prompt_tokens_details") or {}
    read = usage.get("cache_read_input_tokens", details.get("cached_tokens", usage.get("prompt_cache_hit_tokens")))
    creation = usage.get("cache_creation_input_tokens", details.get("cache_write_tokens", usage.get("cache_write_tokens")))
    consumed = usage.get("input_tokens" if anthropic else "prompt_tokens")
    generated = usage.get("output_tokens" if anthropic else "completion_tokens")
    for quantity in (consumed, generated, read, creation):
        if quantity is not None and (type(quantity) is not int or quantity < 0):
            raise ProviderError("Invalid model usage count")
    if consumed is not None:
        if anthropic:
            usage["uncached_input_tokens"] = consumed
            consumed += (read or 0) + (creation or 0)
        elif read is not None or creation is not None:
            uncached = consumed - (read or 0) - (creation or 0)
            if uncached < 0:
                raise ProviderError("Invalid model cache usage")
            usage["uncached_input_tokens"] = uncached
        usage["input_tokens"] = consumed
    if generated is not None:
        usage["output_tokens"] = generated
    if read is not None:
        if consumed is not None and read > consumed:
            raise ProviderError("Invalid model cache usage")
        usage["cache_read_input_tokens"] = read
    if creation is not None:
        usage["cache_creation_input_tokens"] = creation
    if consumed is not None and generated is not None:
        usage["total_tokens"] = consumed + generated
    usage["cache_hit_rate"] = read / consumed if read is not None and consumed else None
    return usage


_USAGE_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cache_read_input_tokens",
                 "cache_creation_input_tokens")


def _attempt_usage(raw, anthropic, *, complete, confirmed):
    if confirmed is None:
        if not isinstance(raw, dict):
            return {}
        if not complete:
            # Initial stream frames can report prompt/cache counts and only provisional output.
            raw = {key: value for key, value in raw.items()
                   if key not in {"output_tokens", "completion_tokens", "total_tokens"}}
        try:
            confirmed = _normalize_usage({"usage": raw}, anthropic) or {}
        except (ProviderError, ValueError, TypeError, AttributeError):
            return {}
    return {name: confirmed[name] for name in _USAGE_FIELDS
            if type(confirmed.get(name)) is int and confirmed[name] >= 0}


def usage_totals(items):
    usages = [(entry.get("usage", entry) or {}) if isinstance(entry, dict) else {} for entry in items]
    known_requests = sum("input_tokens" in usage and "output_tokens" in usage for usage in usages)
    totals = {"known_requests": known_requests, "unknown_requests": len(usages) - known_requests}
    for field_name in _USAGE_FIELDS:
        counts = [usage[field_name] for usage in usages if field_name in usage]
        totals[field_name + "_reported_requests"] = len(counts)
        if counts:
            totals[field_name] = sum(counts)
    known = [usage for usage in usages if "cache_read_input_tokens" in usage and "input_tokens" in usage]
    return merge_usage_totals([{
        **totals, "cache_comparable_requests": len(known),
        "cache_comparable_input_tokens": sum(usage["input_tokens"] for usage in known),
        "cache_comparable_read_tokens": sum(usage["cache_read_input_tokens"] for usage in known),
    }])


def merge_usage_totals(items):
    totals = {}
    for item in items:
        for key, value in item.items():
            if type(value) is int:
                totals[key] = totals.get(key, 0) + value
    cache_input = totals.get("cache_comparable_input_tokens", 0)
    totals["cache_hit_rate"] = totals["cache_comparable_read_tokens"] / cache_input if cache_input else None
    return totals


def _answer(document, prepared, schemas):
    if not isinstance(document, dict):
        raise ProviderError("Invalid model response document")
    if document.get("error") or document.get("type") == "error":
        raise _response_error(document, 0)
    anthropic = prepared.protocol == "anthropic"
    wire = {"provider_family": prepared.protocol, "model_revision": prepared.profile_revision,
            "prefix_hash": prepared.prefix_hash, "conversation": prepared.conversation, "epoch": prepared.epoch}
    if prepared.credential_ref is not None:
        wire["credential_ref"] = prepared.credential_ref
    result = {"role": "assistant", "usage": _normalize_usage(document, anthropic)}
    if anthropic:
        stop = document.get("stop_reason")
        _check_stop(stop, _ANTHROPIC_STOPS, result["usage"])
        blocks = document["content"]
        if not isinstance(blocks, list):
            raise ProviderError("Invalid Anthropic response content")
        parts, thinking, calls = [], [], []
        for block in blocks:
            kind = block["type"]
            if kind == "text":
                parts.append(block["text"])
            elif kind == "thinking":
                if not isinstance(block.get("signature"), str) or not block["signature"]:
                    raise ProviderError("Thinking block is missing its signature", "output_incomplete")
                thinking.append(block.get("thinking", ""))
            elif kind == "redacted_thinking":
                if not isinstance(block.get("data"), str) or not block["data"]:
                    raise ProviderError("Invalid redacted thinking block", "output_incomplete")
            elif kind == "tool_use":
                if not isinstance(block.get("input"), dict):
                    raise ProviderError("Anthropic tool input must be an object")
                calls.append(_tool_call(block["id"], block["name"], block["input"], schemas))
            else:
                raise ProviderError("Unsupported Anthropic output block")
        wire["original_content_blocks"] = blocks
        result.update(content="".join(parts), content_blocks=blocks, reasoning_content="".join(thinking))
    else:
        choices = document["choices"]
        if not isinstance(choices, list) or len(choices) != 1 or choices[0].get("index", 0) != 0:
            raise ProviderError("Invalid model response choices")
        choice = choices[0]
        stop = choice.get("finish_reason")
        _check_stop(stop, _OPENAI_STOPS, result["usage"])
        message = choice["message"]
        if message.get("refusal"):
            raise ProviderError("Model refused the request", "output_incomplete", "refusal")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise ProviderError("Invalid model response content")
        result["content"] = content or ""
        calls = []
        for call in message.get("tool_calls") or ():
            if call.get("type", "function") != "function" or not isinstance(call["function"]["arguments"], str):
                raise ProviderError("Invalid OpenAI function call")
            calls.append(_tool_call(call["id"], call["function"]["name"], call["function"]["arguments"], schemas))
        reasoning = message.get("reasoning_content", message.get("reasoning"))
        if isinstance(reasoning, str):
            result["reasoning_content"] = wire["original_reasoning_content"] = reasoning
    if (len({call["id"] for call in calls}) != len(calls) or bool(calls) != (stop in {"tool_calls", "tool_use"})):
        raise ProviderError("Response stop reason and tool group do not match", "output_incomplete")
    return {**result, "tool_calls": calls, "wire": wire, "stop_reason": stop}


def _retry_delay(value, attempt):
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError, OSError):
            seconds = 2 ** attempt
    return max(0, seconds) if math.isfinite(seconds) else 2 ** attempt


def _response_error(document, status, *, streaming=False):
    error = document.get("error", {}) if isinstance(document, dict) else {}
    error = error if isinstance(error, dict) else {}
    code = error.get("code") or error.get("type")
    code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", code) else None
    if streaming:
        return ProviderError("Model reported a streaming error", "output_incomplete", code,
                             retry_at=time.time() if code in _STREAM_RETRY_CODES else None)
    if status in (401, 403):
        return ProviderError(f"Model endpoint returned HTTP {status}", "authentication", code)
    if status == 413:
        return ProviderError("Model endpoint rejected the request byte size", "request_too_large", code)
    if status in (408, 429) or 500 <= status < 600:
        permanent = status in (501, 505, 511) or code in {"insufficient_quota", "billing_hard_limit_reached"}
        retry_at = None if permanent else time.time()
        return ProviderError(f"Model endpoint returned HTTP {status}", "transient", code, retry_at=retry_at)
    if code in _OVERFLOW_CODES:
        return ProviderError("Model endpoint rejected the input context size", "input_overflow", code)
    if status == 400:
        parameter = error.get("param")
        unsupported = code in {"unsupported_parameter", "unknown_parameter", "unrecognized_parameter"}
        message = error.get("message")
        if isinstance(message, str) and (not unsupported or parameter not in _OPTIONAL):
            named = rf"(?:unsupported|unknown|unrecognized) (?:parameter|field|argument)\\s*:?\\s*['\x60\"]?({'|'.join(sorted(_OPTIONAL))})\\b"
            match = re.search(named, message, re.I)
            if match is not None:
                unsupported = True
                parameter = match.group(1).lower()
        if unsupported and parameter in _OPTIONAL:
            return ProviderError(f"Model endpoint does not support {parameter}", "unsupported_parameter",
                                 code, parameter=parameter)
    return ProviderError(f"Model endpoint returned HTTP {status}" if status else "Model reported a response error",
                         "protocol", code)


def _read_body(response, budget, socket, limit):
    length = response.length
    result = bytearray()
    while len(result) <= limit and not response.isclosed():
        socket.settimeout(budget.checkpoint())
        chunk = response.read1(min(65536, limit - len(result) + 1))
        if not chunk:
            break
        result.extend(chunk)
    if len(result) > limit:
        raise ProviderError("Model response exceeded the size limit or ended early", "output_incomplete")
    if length is not None and len(result) != length:
        raise ProviderError("Model response exceeded the size limit or ended early", "output_incomplete",
                             retry_at=time.time())
    return bytes(result)


def _connection_failure(error, *, dispatched, streaming):
    # URL, proxy credentials and parts of an HTTP body can all occur in str(error).
    # Keep only the failing phase, exception class and OS error number.
    phase = "stream" if streaming else "response" if dispatched else "connect"
    number = getattr(error, "winerror", None) or getattr(error, "errno", None)
    cause = type(error).__name__
    if type(number) is int:
        cause += f"({number})"
    category = "output_incomplete" if streaming else "transient"
    retryable = (isinstance(error, (ConnectionError, TimeoutError, IncompleteRead, SSLEOFError, SSLZeroReturnError))
                 or isinstance(error, gaierror) and error.errno == EAI_AGAIN
                 or getattr(error, "errno", None) in _NETWORK_RETRY_ERRNOS)
    return ProviderError(f"Model transport failed during {phase}: {cause}", category,
                         code=f"{phase}_{cause}", retry_at=time.time() if retryable else None)


class _RequestStart:
    """Transfer the connection to the caller after DNS, connect and request writes."""

    def __init__(self, budget):
        self.budget = budget
        self.dispatched = False
        self._connection = None
        self._error = None
        self._ready = Event()
        self._lock = Lock()
        self._abandoned = Event()

    def _checkpoint(self):
        if self._abandoned.is_set():
            raise InterruptedError("Ticket model request was interrupted")
        return self.budget.checkpoint()

    def _connect_socket(self, address, _timeout, source_address):
        # Resolve once, then check the budget before opening each candidate socket.
        # HTTPConnection still configures the socket and HTTPSConnection wraps it with SNI.
        self._checkpoint()
        last_error = None
        for family, kind, proto, _, target in socket.getaddrinfo(*address, 0, socket.SOCK_STREAM):
            timeout = self._checkpoint()
            try:
                sock = socket.socket(family, kind, proto)
                try:
                    sock.settimeout(timeout)
                    if source_address:
                        sock.bind(source_address)
                    sock.connect(target)
                    sock.settimeout(self._checkpoint())
                except BaseException:
                    sock.close()
                    raise
                return sock
            except InterruptedError:
                raise
            except OSError as error:
                last_error = error
        self._checkpoint()
        if last_error is None:
            raise OSError("getaddrinfo returns an empty list")
        try:
            raise last_error
        finally:
            last_error = None

    def _begin_send(self, connection):
        connection.sock.settimeout(self._checkpoint())
        with self._lock:
            # Claim the write before detaching can count this attempt. Never
            # hold the lock across sendall, which can remain blocked in the OS.
            if self._abandoned.is_set():
                raise InterruptedError("Ticket model request was interrupted")
            self.dispatched = True

    def _send(self, connection, request):
        create_socket = getattr(connection, "_create_connection", None)
        if create_socket is not None:
            connection._create_connection = self._connect_socket
        try:
            connection.connect()
        finally:
            if create_socket is not None:
                connection._create_connection = create_socket
        send = getattr(connection, "send", None)
        if send is None:
            self._begin_send(connection)
            connection.request(*request)
            return

        def guarded_send(data):
            self._begin_send(connection)
            send(data)

        # http.client can send the headers and body through separate socket writes.
        self._checkpoint()
        had_send_override = "send" in vars(connection)
        connection.send = guarded_send
        try:
            connection.request(*request)
        finally:
            if had_send_override:
                connection.send = send
            else:
                del connection.send

    def _run(self, slots, transport, address, request):
        try:
            self._connection = transport(*address, timeout=self._checkpoint())
            self._checkpoint()
            self._send(self._connection, request)
        except BaseException as error:
            self._error = error
        finally:
            with self._lock:
                abandoned = self._abandoned.is_set()
                if not abandoned:
                    slots.release()
                    self._ready.set()
            if abandoned:
                self._error = None
                try:
                    if self._connection is not None:
                        self._connection.close()
                except OSError:
                    pass
                finally:
                    slots.release()

    def open(self, transport, address, request):
        self.budget.take()
        slots = _REQUEST_START_SLOTS
        if not slots.acquire(blocking=False):
            raise ProviderError("Model connection slots are busy", "transient", code="connect_busy")
        try:
            Thread(target=self._run, args=(slots, transport, address, request), daemon=True).start()
        except Exception:
            slots.release()
            raise
        while not self._ready.wait(min(self.budget.checkpoint(), _INTERRUPT_POLL)):
            pass
        self.budget.checkpoint()
        error, self._error = self._error, None
        if error is not None:
            raise error
        return self._connection

    def close(self):
        # Until the worker hands off, only it can close the socket. A stopped
        # resolver must remain abandoned even after the next turn starts.
        connection = None
        with self._lock:
            self._abandoned.set()
            if self._ready.is_set():
                connection, self._connection = self._connection, None
                self._error = None
        if connection is not None:
            connection.close()


def _request(profile, key, wire_bytes, budget, discovery=False):
    url = urlsplit(profile["base_url"])
    anthropic = profile["protocol"] == "anthropic"
    prefix = url.path.rstrip("/")
    if anthropic and not prefix.endswith("/v1"):
        prefix += "/v1"
    path = prefix + ("/models" if discovery else "/messages" if anthropic else "/chat/completions")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if anthropic:
        headers["anthropic-version"] = "2023-06-01"
        if key:
            headers["x-api-key"] = key
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    transport = HTTPSConnection if url.scheme == "https" else HTTPConnection
    request = ("GET" if discovery else "POST", path, None if discovery else wire_bytes, headers)
    retries = 0
    while True:
        start = _RequestStart(budget)
        streaming = False
        complete = False
        usage, confirmed_usage = {}, None
        retry_after_at = None
        try:
            connection = start.open(transport, (url.hostname, url.port), request)
            if budget.ticket_deadline is not None or budget.cancel is not None:
                connection.response_class = lambda socket, **kwargs: _budgeted_response(socket, budget, **kwargs)
            socket = connection.sock
            socket.settimeout(budget.checkpoint())
            with connection.getresponse() as response:
                status = response.status
                if (retry_after := response.getheader("Retry-After")) is not None:
                    retry_after_at = time.time() + _retry_delay(retry_after, retries)
                if not 200 <= status < 300:
                    try:
                        doc = _parse(_read_body(response, budget, socket, 65536))
                    except InterruptedError:
                        raise
                    except (ProviderError, OSError, HTTPException, ValueError, TypeError, RecursionError):
                        doc = {}
                    usage = doc.get("usage") if isinstance(doc, dict) else None
                    complete = True
                    raise _response_error(doc, status)
                else:
                    streaming = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() == "text/event-stream"
                    if streaming:
                        parse_stream = _anthropic_stream if anthropic else _openai_stream
                        stream = _events(response, budget, socket, anthropic=anthropic)
                        observer = getattr(budget, "text_observer", None)
                        if observer is None:
                            doc = parse_stream(stream, usage)
                        else:
                            _observe_text(observer, None)
                            doc = parse_stream(stream, usage, text_observer=observer)
                    else:
                        doc = _parse(_read_body(response, budget, socket, _WIRE_LIMIT))
                        usage = doc.get("usage") if isinstance(doc, dict) else None
                    complete = True
                    if streaming:
                        budget.checkpoint(streaming=True)
                    return doc
        except ProviderError as error:
            confirmed_usage = error.usage or None
            if error.retry_at is None:
                budget.checkpoint(streaming=streaming)
                raise
            failure = error
        except InterruptedError:
            raise
        except (OSError, HTTPException) as error:
            failure = _connection_failure(error, dispatched=start.dispatched, streaming=streaming)
            if failure.retry_at is None:
                budget.checkpoint(streaming=streaming)
                raise failure from None
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
            category = "output_incomplete" if streaming else "protocol"
            raise ProviderError("Invalid model response", category) from None
        finally:
            try:
                start.close()
            finally:
                if start.dispatched and budget.usage_observer is not None:
                    budget.usage_observer(_attempt_usage(usage, anthropic, complete=complete, confirmed=confirmed_usage))
        failure.retry_at = max(failure.retry_at, retry_after_at if retry_after_at is not None
                               else time.time() + _retry_delay(None, retries))
        try:
            remaining = budget.checkpoint(streaming=streaming)
        except ProviderError as timeout:
            if budget.ticket_limited:
                raise
            if retry_after_at is None:
                timeout.retry_at = max(timeout.retry_at, failure.retry_at)
                raise
            raise failure from None
        delay = max(0, failure.retry_at - time.time())
        if delay >= remaining and budget.ticket_limited:
            raise budget.deadline_error(streaming=streaming)
        if not budget.remaining or delay >= remaining:
            raise failure from None
        retries += 1
        budget.wait(delay)


class ProviderRegistry:
    def __init__(self, state_dir):
        self._config = Path(state_dir) / "model-providers.json"
        self._secrets = Path(state_dir) / "model-secrets.json"
        self._prepared = WeakKeyDictionary()
        self._validated = WeakKeyDictionary()
        self._contexts = {}
        self._counters = {}
        self._residuals = {}
        self._rejected_fields = {}

    def _storage(self):
        return _read_json(self._config, {"providers": {}, "default": None}), _read_json(self._secrets, {})

    def _state(self):
        config, stored = self._storage()
        return config, accounts.credentials(config, stored)

    def list(self):
        with _LOCK:
            config, secrets = self._state()
            owners = accounts.members(config)
            return [dict(profile, default=profile["id"] == config["default"],
                         **({"provider_name": owners[profile["id"]]["name"]} if profile["id"] in owners else {}),
                         api_key_configured=bool(self._key(profile, secrets)))
                    for profile in config["providers"].values()]

    def list_providers(self):
        with _LOCK:
            config, stored = self._storage()
            secrets = accounts.credentials(config, stored)
            result = []
            for uid, group in accounts.accounts(config, stored).items():
                models = [dict(config["providers"][model], default=model == config["default"])
                          for model in group["models"]]
                first = models[0]
                result.append({"id": uid, "name": group["name"], "revision": accounts.revision(config, group),
                               "base_url": first["base_url"], "protocol": first["protocol"],
                               "api_key_env": first.get("api_key_env"), "api_key_stored": first["id"] in secrets,
                               "api_key_configured": bool(self._key(first, secrets)), "models": models})
            return result

    def _commit_catalog(self, config, stored, added=None):
        # Stage a rotated credential under a fresh reference. Replacing the
        # catalog switches every model together, then unreferenced keys can go.
        pending = {**stored, **(added or {})}
        if added:
            _write_json(self._secrets, pending)
        try:
            _write_json(self._config, config)
        except OSError:
            if added:
                _write_json(self._secrets, stored)
            raise
        owners = accounts.members(config)
        used = {owners[mid].get("credential") if mid in owners else mid for mid in config["providers"]}
        if set(pending) - used:
            _write_json(self._secrets, {ref: key for ref, key in pending.items() if ref in used})

    def save_provider(self, body, *, defaults=None):
        with _LOCK:
            config, stored = self._storage()
            secrets = accounts.credentials(config, stored)
            previous = accounts.for_update(config, stored, body) if "id" in body else None
            existing = set(previous["models"]) if previous else set()
            uid = body["id"] if previous and body["id"] in config.get("accounts", {}) else uuid4().hex
            name = body.get("name", "")
            if not isinstance(name, str):
                raise ValueError("请填写有效的提供商名称。")
            supplied, clear = body.get("api_key"), body.get("clear_api_key", False)
            if (supplied is not None and not isinstance(supplied, str)) or type(clear) is not bool or clear and supplied:
                raise ValueError("请重新输入密钥，或选择清除已保存的密钥。")
            saved = stored.get(previous.get("credential")) if previous else None
            if saved and not supplied and not clear and accounts.route(saved) != accounts.route(body):
                raise ValueError("修改接口地址或协议时，请重新输入密钥或清除旧密钥。")
            # Never turn the value of an environment variable into a saved key.
            key = None if clear else supplied or (saved and saved["api_key"])
            profiles = []
            for row in accounts.row_inputs(body, body.get("models"), existing, set(config["providers"]) | set(stored)):
                if row["id"] not in existing:
                    row = {**(defaults or {}), **row}
                profile, _, effective = self._profile({**row, "api_key": key, "clear_api_key": clear}, config, secrets)
                profiles.append(profile)
            first = profiles[0]
            if previous:
                self._check_env_route(first, config["providers"][previous["models"][0]])
            if _contains_key(name, self._keys(effective)):
                raise ValueError("请仅在 API Key 输入框中填写密钥。")
            for model, entry in config["providers"].items():
                if model in existing or (entry["protocol"], entry["base_url"]) != (first["protocol"], first["base_url"]):
                    continue
                if (key and secrets.get(model, {}).get("api_key") == key or
                        not key and first.get("api_key_env") and model not in secrets
                        and first["api_key_env"] == entry.get("api_key_env")):
                    raise ValueError("该密钥已关联提供商，请在原提供商中添加模型。")
            credential = None
            added = {}
            same_credential = saved and saved["api_key"] == key and accounts.route(saved) == accounts.route(first)
            if key:
                if same_credential and body["id"] in config.get("accounts", {}):
                    credential = previous["credential"]
                else:
                    credential = "key-" + uuid4().hex
                    added[credential] = {"protocol": first["protocol"], "base_url": first["base_url"], "api_key": key}
            if not same_credential:
                for model_id in existing:
                    config.get("model_versions", {}).pop(model_id, None)
            accounts.replace_rows(config, uid, previous, profiles, name.strip(), credential)
            self._commit_catalog(config, stored, added)
            return next(entry for entry in self.list_providers() if entry["id"] == uid)

    def delete_provider(self, body):
        with _LOCK:
            config, stored = self._storage()
            previous = accounts.for_update(config, stored, body)
            accounts.replace_rows(config, body["id"], previous, [], "", None)
            self._commit_catalog(config, stored)
            return {"deleted": True}

    def redact(self, text):
        keys = self._keys()
        for key in sorted(keys, key=len, reverse=True):
            text = text.replace(key, "[redacted]")
        return text

    def stream_redactor(self, keys: Iterable[str] | None = None) -> Callable[[str], str]:
        keys = sorted(filter(None, self._keys() if keys is None else keys), key=len, reverse=True)
        pending = [""] * len(keys)

        def redact_chunk(text):
            # Match redact's ordered replacements, holding each key's possible prefix
            # until a later chunk completes it or proves it is ordinary text.
            for index, key in enumerate(keys):
                parts = (pending[index] + text).split(key)
                tail = parts[-1]
                width = min(len(tail), len(key) - 1)
                while width and not tail.endswith(key[:width]):
                    width -= 1
                pending[index] = tail[-width:] if width else ""
                if width:
                    parts[-1] = tail[:-width]
                text = "[redacted]".join(parts)
            return text

        return redact_chunk

    def _keys(self, extra=None):
        with _LOCK:
            config, secrets = self._state()
            keys = {entry["api_key"] for entry in secrets.values()}
            keys.update(self._key(profile, secrets) for profile in config["providers"].values())
            keys.add(extra)
            return tuple(filter(None, keys))

    @staticmethod
    def _key(profile, secrets):
        saved = secrets.get(profile["id"])
        if saved and accounts.route(saved) == accounts.route(profile):
            return saved["api_key"]
        return os.environ.get(profile.get("api_key_env") or "")

    @staticmethod
    def _check_env_route(profile, previous):
        old, new = previous.get("api_key_env"), profile.get("api_key_env")
        if not old or not new or accounts.route(previous) == accounts.route(profile):
            return
        same_name = old == new or os.name == "nt" and old.upper() == new.upper()
        previous_value = os.environ.get(old)
        if same_name or previous_value and previous_value == os.environ.get(new):
            raise ValueError("修改接口地址或协议时，请清空原凭据环境变量，或改用包含新密钥的环境变量。")

    def _profile(self, data, config, secrets, *, discovery=False):
        model_id = data.get("id", "connection-test")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("Model provider ID is required")
        previous = config["providers"].get(model_id, {}) if "id" in data else {}
        profile = {**previous, **{name: value for name, value in data.items() if name in _PROFILE_FIELDS}}
        profile.setdefault("id", model_id)
        profile.setdefault("protocol", "openai_compatible")
        profile.setdefault("streaming", True)
        if profile["protocol"] == "openai":
            profile["protocol"] = "openai_compatible"
        if profile["protocol"] not in ("openai_compatible", "anthropic"):
            raise ValueError("Unsupported model provider protocol")
        if previous and accounts.route(profile)[1] != accounts.route(previous)[1]:
            for field in ("reasoning_effort", "reasoning_efforts"):
                if field not in data:
                    profile.pop(field, None)
        _effort_options(profile, data)
        if not discovery and (not isinstance(profile.get("model"), str) or not profile["model"].strip()):
            raise ValueError("Model name is required")
        for flag in ("streaming", "stream_usage"):
            if flag in profile and type(profile[flag]) is not bool:
                raise ValueError(f"{flag} must be a boolean")
        timeout = profile.get("timeout_seconds", 120)
        if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
            raise ValueError("Model timeout must be between 0 and 3600 seconds")
        for count in ("max_tokens", "thinking_budget", "context_window", "hot_cap"):
            if count in data and data[count] is None:
                profile.pop(count, None)
            if count in profile and (type(profile[count]) is not int or profile[count] < 1):
                raise ValueError(f"{count} must be a positive integer")
        if not isinstance(profile.get("capabilities", {}), dict):
            raise ValueError("Model capabilities must be an object")
        if profile.get("api_key_env") is not None and not isinstance(profile["api_key_env"], str):
            raise ValueError("Model API key environment variable name must be text")
        endpoint = profile.get("base_url")
        if not isinstance(endpoint, str) or any(ord(char) < 33 for char in endpoint):
            raise ValueError("Invalid model endpoint")
        url = urlsplit(endpoint)
        if (url.scheme not in ("https", "http") or not url.hostname or url.username is not None
                or url.query or url.fragment or url.port == 0):
            raise ValueError("Invalid model endpoint")
        profile["base_url"] = endpoint.rstrip("/")
        supplied_key = data.get("api_key")
        if supplied_key is not None and not isinstance(supplied_key, str):
            raise ValueError("Invalid model API key")
        key = supplied_key or None
        saved = secrets.get(model_id) if previous else None
        if (saved and not key and not data.get("clear_api_key")
                and accounts.route(saved) != accounts.route(profile)):
            raise ValueError("Supply a new API key or clear the saved key when changing the endpoint")
        self._check_env_route(profile, previous)
        effective_key = key or self._key(profile, secrets if previous and not data.get("clear_api_key") else {})
        if effective_key and (not isinstance(effective_key, str)
                              or any(not 33 <= ord(char) <= 126 for char in effective_key)):
            raise ValueError("Invalid model API key")
        keys = {entry["api_key"] for entry in secrets.values()} | {effective_key}
        if _contains_key({**profile, "base_url": unquote(profile["base_url"])}, tuple(filter(None, keys))):
            raise ValueError("A model API key belongs in the API key field")
        return profile, key, effective_key

    def save(self, data):
        if not data.get("id"):
            raise ValueError("Model provider ID is required")
        with _LOCK:
            config, stored = self._storage()
            secrets = accounts.credentials(config, stored)
            profile, key, effective_key = self._profile(data, config, secrets)
            model_id = profile["id"]
            old = config["providers"].get(model_id)
            if not old and model_id in stored:
                raise ValueError("该模型编号已被使用。")
            if model_id in accounts.members(config) and (key or data.get("clear_api_key") or
                    any(profile.get(k) != old.get(k) for k in ("base_url", "protocol", "api_key_env"))):
                raise ValueError("请在提供商设置中统一修改接口地址和凭据。")
            config["providers"][model_id] = profile
            if config["default"] is None or data.get("default") or data.get("set_default"):
                config["default"] = model_id
            previous_credential = stored.get(model_id)
            credentials_changed = False
            if key:
                credentials_changed = (not previous_credential or previous_credential["api_key"] != key
                                       or accounts.route(previous_credential) != accounts.route(profile))
                if credentials_changed:
                    version = uuid4().hex
                    stored[model_id] = {"base_url": profile["base_url"], "protocol": profile["protocol"],
                                        "api_key": key, "version": version}
                    config.setdefault("model_versions", {})[model_id] = version
            elif data.get("clear_api_key") and previous_credential:
                credentials_changed = True
                stored.pop(model_id)
                config.get("model_versions", {}).pop(model_id, None)
            if credentials_changed:
                _write_json(self._secrets, stored)
            _write_json(self._config, config)
            return dict(profile, default=config["default"] == model_id, api_key_configured=bool(effective_key))

    def delete(self, model_id):
        with _LOCK:
            config, stored = self._storage()
            if config["providers"].pop(model_id, None) is None:
                return False
            config.get("model_versions", {}).pop(model_id, None)
            for uid, group in config.get("accounts", {}).items():
                if model_id in group["models"]:
                    group["models"].remove(model_id)
                    if not group["models"]:
                        del config["accounts"][uid]
                    break
            if config["default"] == model_id:
                config["default"] = next(iter(config["providers"]), None)
            self._commit_catalog(config, stored)
            return True

    def set_default(self, model_id):
        with _LOCK:
            config, secrets = self._state()
            profile = config["providers"][model_id]
            config["default"] = model_id
            _write_json(self._config, config)
            return dict(profile, default=True, api_key_configured=bool(self._key(profile, secrets)))

    def _probe(self, data, discovery=False):
        with _LOCK:
            config, secrets = self._state()
            profile, _, key = self._profile(data, config, secrets, discovery=discovery)
            return profile, key

    def list_models(self, data):
        snapshot = self._probe(data, discovery=True)
        prepared = self.prepare("model_discovery", _hash(snapshot[0]), (), _snapshot=(*snapshot, None), _discovery=True)
        return self.send(self.validate(prepared))

    def test_connection(self, data):
        profile, key = self._probe(data)
        probe = {**profile, "streaming": False, "thinking_mode": "auto"}
        self._complete((probe, key, None), [{"role": "user", "content": "Reply with OK."}], (),
                       purpose="connection_test")
        return {"ok": True, "model": profile["model"]}

    def _select(self, profile_id=None, *, include_credential_ref=False):
        with _LOCK:
            config, secrets = self._state()
            selection = profile_id if isinstance(profile_id, ModelSelection) else None
            if selection:
                profile_id = selection.id
                if not isinstance(profile_id, str) or not profile_id:
                    raise ValueError("请先选择模型，再选择推理强度。")
            profile = config["providers"].get(profile_id or config["default"])
            if profile is None and selection:
                raise ValueError("所选模型已不可用，请重新选择。")
            if profile is None and isinstance(profile_id, str):
                profile = next((entry for entry in config["providers"].values() if _hash(entry) == profile_id), None)
                if profile is None and re.fullmatch("[0-9a-f]{64}", profile_id):
                    # prepare() can also be called with a previously resolved revision.
                    selection = next((ModelSelection(entry["id"], level) for entry in config["providers"].values()
                                      for level in entry.get("reasoning_efforts", ())
                                      if _hash(_with_effort(entry, level)) == profile_id), None)
                    if selection:
                        profile = config["providers"][selection.id]
            if profile is None:
                raise ProviderError("No model provider is selected")
            profile, _, key = self._profile({"id": profile["id"]}, config, secrets)
            if selection:
                profile = _with_effort(profile, selection.effort)
            if include_credential_ref:
                return profile, key, self._credential_ref(profile, key, config, secrets)
            return profile, key

    @staticmethod
    def _credential_ref(profile, key, config, secrets):
        model_id = profile["id"]
        saved = secrets.get(model_id)
        if saved and accounts.route(saved) == accounts.route(profile):
            account = accounts.members(config).get(model_id)
            version = saved.get("version") or config.get("model_versions", {}).get(model_id)
            return version or (account["credential"] if account else "stored-legacy")
        return "environment" if key else "anonymous"

    def profile_revision(self, profile_id=None, *, thinking_mode="auto"):
        profile = self._select(profile_id)[0]
        if thinking_mode != "auto":
            profile = {**profile, "thinking_mode": thinking_mode}
        return _hash(profile)

    def set_token_counters(self, profile_revision, *, provider=None, local=None):
        """Supply counters matched to a specific revision. Each accepts the rendered payload."""
        if any(counter is not None and not callable(counter) for counter in (provider, local)):
            raise ValueError("Token counters must be callable")
        with _LOCK:
            self._counters[profile_revision] = (provider, local)
            self._residuals.pop(profile_revision, None)

    def _measure(self, wire, revision):
        with _LOCK:
            counters = self._counters.get(revision, ())
            residual = self._residuals.get(revision, 0)
        for counter in counters:
            if counter is not None:
                try:
                    tokens = counter(_parse(wire))
                except (OSError, ProviderError):
                    continue
                if type(tokens) is int and tokens >= 0:
                    return tokens, tokens + residual
        return len(wire), len(wire) + residual

    @staticmethod
    def _input_prefix(payload, count):
        # Compare actual provider inputs, including tool definitions, native
        # reasoning and cache controls. The requested generation is not input.
        prefix = {k: v for k, v in payload.items() if k not in {"messages", "max_tokens", "max_completion_tokens"}}
        return _hash({**prefix, "messages": payload["messages"][:count]})

    def _request_measure(self, payload, wire, revision, scope):
        from .context import COMPACT_SESSIONS

        estimate, upper = self._measure(wire, revision)
        if scope[0] not in COMPACT_SESSIONS or scope[1] is None:
            return estimate, upper
        with _LOCK:
            previous = self._contexts.get(scope)
            if not previous or not previous.input_tokens or not previous.measured_prefix or self._counters.get(revision):
                return estimate, upper
        # Without a tokenizer the byte estimate is deliberately conservative.
        # Only the exact prefix already counted by this model can be discounted.
        count, fingerprint = previous.measured_prefix
        messages = payload["messages"]
        if len(messages) < count or self._input_prefix(payload, count) != fingerprint:
            return estimate, upper
        delta = len(_encoded(messages[count:])) if len(messages) > count else 0
        return estimate, min(upper, previous.input_tokens + delta + (upper - estimate))

    @staticmethod
    def _limits(profile, limits):
        from .context import ContextLimits

        if limits is None:
            limits = ContextLimits.configured(profile)
        if isinstance(limits, dict):
            limits = ContextLimits(**limits)
        if limits.automatic_output and profile.get("max_tokens"):
            limits = replace(limits, automatic_output=False, output_tokens=profile["max_tokens"])
        if limits.automatic_output and profile["protocol"] == "anthropic":
            # Messages requires max_tokens. Leave the ordinary reply allowance
            # available on top of a configured manual thinking budget.
            thinking = profile.get("thinking_mode") in ("enabled", "on")
            reserve = (profile.get("thinking_budget") or 0) if thinking else 0
            limits = replace(limits, output_tokens=ContextLimits.output_tokens + reserve)
        mode = profile.get("thinking_mode", "auto")
        modes = (profile.get("capabilities") or {}).get("thinking_modes") or ()
        signed = profile["protocol"] == "anthropic" and (
            mode in {"enabled", "on", "adaptive"} or mode == "auto" and "adaptive" in modes)
        return replace(limits, window=min(limits.window, profile.get("context_window", limits.window)),
                       signed_tools=signed,
                       flexible_output=profile["protocol"] == "openai_compatible",
                       output_tokens=min(limits.output_tokens, profile.get("max_tokens", limits.output_tokens)),
                       hot_cap=min(limits.hot_cap, profile.get("hot_cap", limits.hot_cap)),
                       byte_limit=min(limits.byte_limit, _REQUEST_LIMIT))

    def forget_context(self, conversation):
        with _LOCK:
            self._contexts = {key: value for key, value in self._contexts.items() if key[1] != conversation}

    def replay_window(self, conversation, *, purpose, epoch=0):
        """A read hint only. Replay still reloads and revalidates the actual source records."""
        with _LOCK:
            return next((state.replay_window for key, state in reversed(self._contexts.items())
                         if key[:3] == (purpose, conversation, epoch)), None)

    def _disabled(self, revision):
        with _LOCK:
            return frozenset(self._rejected_fields.get(revision, ()))

    def prepare(self, purpose, profile_revision, logical_messages, tools=(), limits=None, *,
                truncation_manifest=None, conversation=None, epoch=None, _snapshot=None, _discovery=False):
        profile, key, credential_ref = (self._select(profile_revision, include_credential_ref=True)
                                        if _snapshot is None else _snapshot)
        revision = _hash(profile)
        if not isinstance(profile_revision, ModelSelection) and profile_revision not in (None, revision, profile["id"]):
            raise ProviderError("Model profile changed while preparing the request", code="stale_profile")
        if not isinstance(purpose, str) or not purpose:
            raise ProviderError("A model request purpose is required")
        try:
            if _discovery:
                output, wire, prefix, groups, schemas, estimate, upper = 0, b"", "", (), {}, 0, 0
                byte_limit, token_limit = 0, 0
            else:
                limits = self._limits(profile, limits)
                logical_messages, tools = tuple(logical_messages), tuple(tools)
                schemas = _parse(_encoded(_schemas(tools)))
                groups = _groups(logical_messages)
                output = limits.output_tokens
                disabled = self._disabled(revision)
                payload, prefix = _payload(profile, revision, logical_messages, tools, limits.requested_output, disabled,
                                           conversation=conversation, epoch=epoch, credential_ref=credential_ref)
                wire = _encoded(payload)
                scope = (purpose, conversation, epoch, revision, _hash(key), disabled)
                estimate, upper = self._request_measure(payload, wire, revision, scope)
                byte_limit, token_limit = limits.byte_limit, limits.window - limits.error_tokens
            manifest = _encoded(truncation_manifest or {})
        except (AttributeError, TypeError, ValueError, KeyError, IndexError, RecursionError, UnicodeError):
            raise ProviderError("Invalid logical model request") from None
        prepared = PreparedRequest(profile["protocol"], revision, profile.get("model") or "", wire, upper, output,
                                   prefix, groups, manifest, purpose, conversation, epoch, credential_ref)
        with _LOCK:
            self._prepared[prepared] = (profile, key, byte_limit, token_limit, estimate, schemas, _discovery)
        return prepared

    def validate(self, prepared):
        with _LOCK:
            plan = self._prepared.pop(prepared, None) if type(prepared) is PreparedRequest else None
            if plan is None:
                raise ProviderError("Model request was not prepared by this gateway")
            _, key, byte_limit, token_limit, _, _, discovery = plan
            if not discovery:
                if len(prepared.wire_bytes) > byte_limit:
                    raise ProviderError("Model request exceeds the byte limit", "request_too_large")
                if prepared.input_upper_bound + prepared.output_limit > token_limit:
                    raise ProviderError("Model request exceeds the input context budget", "input_overflow")
                if _contains_key(prepared.wire_payload, self._keys(key)):
                    raise ProviderError("Model input contains a configured API key")
            validated = _ValidatedRequest(prepared)
            self._validated[validated] = plan
            return validated

    def send(self, validated, *, _budget=None):
        with _LOCK:
            plan = self._validated.pop(validated, None) if type(validated) is _ValidatedRequest else None
        if plan is None:
            raise ProviderError("Model dispatch requires an unused validated request")
        prepared = validated.prepared
        profile, key, _, _, estimate, schemas, discovery = plan
        budget = _budget or _DispatchBudget(time.monotonic() + profile.get("timeout_seconds", 120))
        keys = self._keys(key)
        try:
            document = _request(profile, key, prepared.wire_bytes, budget, discovery)
            budget.checkpoint()
            if discovery:
                models = document.get("data", document.get("models"))
                if not isinstance(models, list):
                    raise ProviderError("Invalid model discovery response")
                ids = [(row.get("id") or row.get("name")) if isinstance(row, dict) else row for row in models]
                return sorted({name for name in ids if isinstance(name, str) and name and not _contains_key(name, keys)})
            result = _answer(document, prepared, schemas)
            if _contains_key(result, keys):
                raise ProviderError("Model response contained a configured API key")
            actual = (result.get("usage") or {}).get("input_tokens")
            if type(actual) is int:
                with _LOCK:
                    old = self._residuals.get(prepared.profile_revision, 0)
                    self._residuals[prepared.profile_revision] = max(old, actual - estimate)
            result["context"] = {"profile_revision": prepared.profile_revision, "prefix_hash": prepared.prefix_hash,
                                 "protocol": prepared.protocol,
                                 "truncation_manifest": prepared.truncation_manifest}
            problems = tool_call_problems(result["tool_calls"], schemas)
            if problems:
                raise RejectedToolGroup(result, problems)
            return result
        except ProviderError as error:
            if _contains_key(error.code, keys):
                error.code = error.category
            if _contains_key(error.usage, keys):
                error.usage = {}
            raise
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
            raise ProviderError("Invalid model request or response") from None

    def complete(self, messages, tools=(), model_id=None, *, purpose="main_chat", conversation=None, epoch=None,
                 limits=None, profile_overrides=None, deadline_at=None, cancel=None, usage_observer=None,
                 text_observer: Callable[[str | None], None] | None = None):
        snapshot = self._select(model_id, include_credential_ref=True)
        if profile_overrides:
            if not profile_overrides.keys() <= {"streaming", "max_tokens", "thinking_mode"}:
                raise ValueError("Unsupported model invocation override")
            snapshot = ({**snapshot[0], **profile_overrides}, *snapshot[1:])
        # The standalone summary has no signed continuation. A manual thinking
        # budget for ordinary Messages turns may exceed the entire summary.
        profile = snapshot[0]
        if (purpose == "compact" and profile["protocol"] == "anthropic"
                and profile.get("thinking_mode") in ("on", "enabled")
                and (profile.get("thinking_budget") or 0) >= self._limits(profile, limits).output_tokens):
            snapshot = ({**profile, "thinking_mode": "off"}, *snapshot[1:])
        return self._complete(snapshot, messages, tools, purpose=purpose, conversation=conversation,
                              epoch=epoch, limits=limits, deadline_at=deadline_at, cancel=cancel,
                              usage_observer=usage_observer,
                              **({"text_observer": text_observer} if text_observer is not None else {}))

    def _complete(self, snapshot, messages, tools, *, purpose, conversation=None, epoch=None, limits=None,
                  deadline_at=None, cancel=None, usage_observer=None, text_observer=None):
        from .context import (COMPACT_SESSIONS, ContextContinuationError, ContextOverflow, ContextStructureError, InstructionContextOverflow,
                              Size, project)

        profile, key, credential_ref = snapshot
        revision = _hash(profile)
        limits = self._limits(profile, limits)
        messages, tools = tuple(messages), tuple(tools)
        if (conversation is not None and not isinstance(conversation, str)
                or epoch is not None and (type(epoch) is not int or epoch < 0)):
            raise ProviderError("Invalid model conversation or context epoch")
        try:
            _groups(messages)
            continuation = signed_continuation(messages)
        except (AttributeError, TypeError, ValueError, KeyError, RecursionError):
            raise ProviderError("Invalid logical model messages") from None
        if continuation:
            same_scope = _same_scope(continuation, conversation, epoch)
            same_model = profile["protocol"] == "anthropic" and continuation.get("model_revision") == revision
            if same_scope and conversation is None and not same_model:
                # The stateless API supports explicitly supplying public history
                # to a different model, without resuming a native conversation.
                continuation = None
            elif not (same_scope and same_model):
                raise ProviderError("The signed tool group belongs to a different model or conversation", "signed_context")
            elif not _same_credential(continuation, credential_ref):
                raise ProviderError("The signed tool group belongs to different model credentials", "signed_context")
        key_scope = (purpose, conversation, epoch, revision, _hash(key))
        now = time.monotonic()
        endpoint_deadline = now + profile.get("timeout_seconds", 120)
        ticket_deadline = None if deadline_at is None else now + (deadline_at - time.time())
        deadline = endpoint_deadline if ticket_deadline is None else min(endpoint_deadline, ticket_deadline)
        budget = _DispatchBudget(deadline, ticket_deadline=ticket_deadline, cancel=cancel,
                                 usage_observer=usage_observer, text_observer=text_observer)
        sent = set()
        last_error = None
        byte_rejection = None
        level = 0
        while level < 3 and budget.remaining:
            budget.checkpoint()
            disabled = self._disabled(revision)
            state_key = (*key_scope, disabled)
            with _LOCK:
                previous = self._contexts.get(state_key) if conversation is not None else None
                replaced_scope = continuation and conversation is not None and previous is None and any(
                    scope[:4] == key_scope[:4] for scope in self._contexts)
            if replaced_scope:
                raise ProviderError("The signed tool group belongs to different model credentials or options", "signed_context")
            sizes = {}

            def estimate(candidate_messages, candidate_tools):
                candidate, _ = _payload(profile, revision, candidate_messages, candidate_tools,
                                        limits.requested_output, disabled, speculative=True,
                                        conversation=conversation, epoch=epoch, credential_ref=credential_ref)
                wire = _encoded(candidate)
                digest = sha256(wire).digest()
                if digest not in sizes:
                    sizes[digest] = Size(self._request_measure(candidate, wire, revision, state_key)[1], len(wire))
                return sizes[digest]

            try:
                projection = project(messages, tools, limits=limits, estimate=estimate, purpose=purpose,
                                     conversation=conversation, epoch=epoch, level=level,
                                     profile_revision=revision, previous=previous, continuation=continuation is not None)
                dispatch_limits = replace(limits, output_tokens=projection.manifest["output_limit"])
                prepared = self.prepare(purpose, revision, projection.messages, tools, dispatch_limits,
                                        truncation_manifest=projection.manifest, conversation=conversation,
                                        epoch=epoch, _snapshot=snapshot)
                digest = sha256(prepared.wire_bytes).digest()
                if digest in sent:
                    level += 1
                    continue
                validated = self.validate(prepared)
                sent.add(digest)
                rejection = None
                try:
                    result = self.send(validated, _budget=budget)
                except RejectedToolGroup as error:
                    # The next signed continuation still needs this exact request prefix.
                    rejection = error
            except ContextContinuationError as error:
                raise ProviderError(str(error), "signed_context") from None
            except InstructionContextOverflow as error:
                raise ProviderError(str(error), "input_overflow") from None
            except ContextOverflow:
                if continuation:
                    raise ProviderError("The original signed tool continuation exceeds the request capacity",
                                        "input_overflow") from None
                last_error = byte_rejection or ProviderError(
                    "Necessary model context does not fit the input budget", "input_overflow")
            except ContextStructureError:
                raise ProviderError("Invalid logical model transcript", code="invalid_tool_group") from None
            except ProviderError as error:
                if continuation:
                    raise
                if error.category == "unsupported_parameter" and error.parameter not in disabled:
                    if error.parameter == "reasoning_effort" and profile.get("reasoning_efforts"):
                        raise ProviderError("接口不支持所选推理强度，请检查模型设置。", "unsupported_parameter",
                                            error.code, parameter=error.parameter) from None
                    with _LOCK:
                        self._rejected_fields.setdefault(revision, set()).add(error.parameter)
                    last_error = error
                    continue
                if error.category not in {"input_overflow", "request_too_large"}:
                    raise
                if purpose in COMPACT_SESSIONS:
                    with _LOCK:
                        if self._contexts.get(state_key) is previous:
                            self._contexts.pop(state_key, None)
                last_error = error
                if error.category == "request_too_large":
                    byte_rejection = error
                    limits = replace(limits, byte_limit=max(1, min(limits.byte_limit, len(prepared.wire_bytes) - 1)))
            else:
                if conversation is not None:
                    projection.state.observe(rejection.reply if rejection else result, len(prepared.wire_bytes))
                    if purpose in COMPACT_SESSIONS and projection.state.input_tokens:
                        rendered = prepared.wire_payload
                        count = len(rendered["messages"])
                        projection.state.measured_prefix = count, self._input_prefix(rendered, count)
                    with _LOCK:
                        self._contexts.pop(state_key, None)
                        self._contexts[state_key] = projection.state
                        if len(self._contexts) > 256:
                            self._contexts.pop(next(iter(self._contexts)))
                if rejection:
                    raise rejection
                return result
            level += 1
        raise last_error or ProviderError("Model input does not fit any legal projection", "input_overflow")
