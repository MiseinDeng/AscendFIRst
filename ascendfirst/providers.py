"""Model settings and native OpenAI-compatible and Anthropic chat transports."""

import difflib
import errno
import json
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, IncompleteRead
from io import BufferedReader, RawIOBase
from pathlib import Path
from socket import EAI_AGAIN, gaierror
from ssl import SSLEOFError, SSLZeroReturnError
from tempfile import NamedTemporaryFile
from threading import RLock
from urllib.parse import unquote, urlsplit
from weakref import WeakKeyDictionary

from .history import latest_tool_group_start


_LOCK = RLock()
_WIRE_LIMIT = 16 * 1024 * 1024
_REQUEST_LIMIT = 8 * 1024 * 1024
_PROFILE_FIELDS = {
    "id", "name", "protocol", "base_url", "model", "api_key_env", "streaming",
    "timeout_seconds", "max_tokens", "thinking_mode", "thinking_budget",
    "reasoning_effort", "stream_usage", "context_window", "hot_cap", "capabilities",
}
_PRIVATE_BLOCKS = {"thinking", "redacted_thinking"}
_OPENAI_STOPS = {"stop", "tool_calls"}
_ANTHROPIC_STOPS = {"end_turn", "stop_sequence", "tool_use"}
_OVERFLOW_CODES = {"context_length_exceeded", "context_window_exceeded", "input_too_long", "prompt_too_long"}
_STREAM_RETRY_CODES = {"rate_limit", "rate_limit_error", "rate_limit_exceeded", "overloaded_error", "server_error"}
_OPTIONAL = {"max_completion_tokens", "stream_options", "reasoning_effort", "thinking", "cache_control"}
_CACHE = {"type": "ephemeral"}
_INTERRUPT_POLL = 0.05
_NETWORK_RETRY_ERRNOS = {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH}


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
        return None if schema else f"{field} is not allowed"
    kinds = {
        "object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str), "integer": lambda v: type(v) is int,
        "number": lambda v: type(v) in (int, float), "boolean": lambda v: type(v) is bool,
        "null": lambda v: v is None,
    }
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(kind in kinds and kinds[kind](value) for kind in allowed):
            return f"{field} must be {' or '.join(allowed)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{field} must be one of " + json.dumps(schema["enum"], ensure_ascii=False)[:280]
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", ()):
            if name not in value:
                return f"Missing {field}.{name}"
        for key, item in value.items():
            if key in properties:
                problem = _argument_problem(item, properties[key], f"{field}.{key}")
                if problem:
                    return problem
            elif schema.get("additionalProperties") is False:
                allowed = ", ".join(properties) or "(none)"
                unexpected = f".{key}" if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,63}", key) else ""
                return f"Unexpected field in {field}{unexpected}. Allowed fields are {allowed}"
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            problem = _argument_problem(item, schema["items"], f"{field}[{index}]")
            if problem:
                return problem
    return None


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
        suggestions = difflib.get_close_matches(name, schemas, n=2)
        suffix = f" Closest available: {', '.join(suggestions)}" if suggestions else ""
        return "Unknown tool. Select one of the currently declared tools." + suffix
    return call.get("argument_error") or _argument_problem(call["arguments"], schemas[name])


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


def _openai_messages(messages, profile, revision, conversation, epoch):
    result = []
    capabilities = profile.get("capabilities", {})
    for message in messages:
        role = message["role"]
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
                    and "original_reasoning_content" in native):
                rendered["reasoning_content"] = native["original_reasoning_content"]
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


def _anthropic_messages(messages, system, tools, revision, *, conversation, epoch, speculative):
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
             conversation=None, epoch=None):
    capabilities = profile.get("capabilities", {})
    payload = {"model": profile["model"], "stream": profile.get("streaming", True)}
    mode = profile.get("thinking_mode", "auto")
    if profile["protocol"] == "anthropic":
        system = _system_text(messages)
        schemas = [{"name": t["name"], "description": t.get("description", ""), "input_schema": t["parameters"]}
                   for t in tools]
        turns = _anthropic_messages(messages, system, schemas, revision, conversation=conversation, epoch=epoch,
                                   speculative=speculative)
        prefix = _claude_prefix(system, schemas, turns)
        payload.update(messages=turns, max_tokens=output)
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
        payload["messages"] = _openai_messages(messages, profile, revision, conversation, epoch)
        if tools:
            payload["tools"] = [{"type": "function", "function": tool} for tool in tools]
        prefix = _hash({key: payload[key] for key in ("messages", "tools") if key in payload})
        if (effort := profile.get("reasoning_effort")) and "reasoning_effort" not in disabled:
            payload["reasoning_effort"] = effort
        if mode in ("on", "off", "enabled", "disabled") and "thinking" not in disabled:
            payload["thinking"] = {"type": "enabled" if mode in ("on", "enabled") else "disabled"}
        limit_field = ("max_tokens" if "max_completion_tokens" in disabled or capabilities.get("max_completion_tokens") is False
                       else "max_completion_tokens")
        payload[limit_field] = output
        if (payload["stream"] and profile.get("stream_usage", True) and "stream_options" not in disabled
                and capabilities.get("stream_options", True)):
            payload["stream_options"] = {"include_usage": True}
    return payload, prefix


_DONE = object()


def _events(response, budget, socket):
    data, remaining = [], _WIRE_LIMIT
    while not response.isclosed():
        socket.settimeout(budget.checkpoint(streaming=True))
        line = response.readline(remaining + 1)
        if not line:
            break
        remaining -= len(line)
        if remaining < 0:
            raise ProviderError("Model response exceeded the size limit", "output_incomplete")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))
        elif not line and data:
            raw = b"\n".join(data)
            if raw == b"[DONE]":
                yield _DONE
                return
            try:
                event = _parse(raw)
            except (ValueError, UnicodeError, RecursionError):
                raise ProviderError("Invalid model event JSON", "output_incomplete") from None
            if not isinstance(event, dict):
                raise ProviderError("Unexpected model event", "output_incomplete")
            yield event
            data.clear()
    raise ProviderError("Model event stream did not complete successfully", "output_incomplete", retry_at=time.time())


def _check_stop(reason, allowed, usage=None):
    if reason not in allowed:
        code = reason if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,64}", reason) else "missing_stop_reason"
        error = ProviderError("Model response did not complete successfully", "output_incomplete", code)
        error.usage = usage or {}
        raise error


def _openai_stream(events, usage=None):
    text, reasoning, calls = [], [], {}
    usage = {} if usage is None else usage
    finish = None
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
        usage.update(event.get("usage") or {})
        for choice in event.get("choices", ()):
            if choice.get("index", 0) != 0 or finish is not None:
                raise ProviderError("Unexpected model stream choice", "output_incomplete")
            finish = choice.get("finish_reason")
            delta = choice.get("delta") or {}
            if delta.get("refusal"):
                raise ProviderError("Model refused the request", "output_incomplete", "refusal")
            text.append(delta.get("content") or "")
            for name in ("reasoning_content", "reasoning"):
                if delta.get(name) is not None:
                    reasoning.append(delta[name])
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


def _anthropic_stream(events, usage=None):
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
            blocks.append(dict(event["content_block"]))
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
    retries = 0
    while True:
        connection = transport(url.hostname, url.port, timeout=budget.take())
        streaming = False
        dispatched, complete = False, False
        usage, confirmed_usage = {}, None
        retry_after_at = None
        if budget.ticket_deadline is not None or budget.cancel is not None:
            connection.response_class = lambda socket, **kwargs: _budgeted_response(socket, budget, **kwargs)
        try:
            connection.connect()
            socket = connection.sock
            socket.settimeout(budget.checkpoint())
            dispatched = True
            connection.request("GET" if discovery else "POST", path, None if discovery else wire_bytes, headers)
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
                        doc = parse_stream(_events(response, budget, socket), usage)
                    else:
                        doc = _parse(_read_body(response, budget, socket, _WIRE_LIMIT))
                        usage = doc.get("usage") if isinstance(doc, dict) else None
                    complete = True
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
            failure = _connection_failure(error, dispatched=dispatched, streaming=streaming)
            if failure.retry_at is None:
                budget.checkpoint(streaming=streaming)
                raise failure from None
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
            category = "output_incomplete" if streaming else "protocol"
            raise ProviderError("Invalid model response", category) from None
        finally:
            connection.close()
            if dispatched and budget.usage_observer is not None:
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

    def _state(self):
        return _read_json(self._config, {"providers": {}, "default": None}), _read_json(self._secrets, {})

    def list(self):
        with _LOCK:
            config, secrets = self._state()
            return [dict(profile, default=profile["id"] == config["default"],
                         api_key_configured=bool(self._key(profile, secrets)))
                    for profile in config["providers"].values()]

    def redact(self, text):
        keys = self._keys()
        for key in sorted(keys, key=len, reverse=True):
            text = text.replace(key, "[redacted]")
        return text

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
        if saved and saved["base_url"] == profile["base_url"] and saved["protocol"] == profile["protocol"]:
            return saved["api_key"]
        return os.environ.get(profile.get("api_key_env") or "")

    def _profile(self, data, config, secrets, *, discovery=False):
        model_id = data.get("id", "connection-test")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("Model provider ID is required")
        previous = config["providers"].get(model_id, {})
        profile = {**previous, **{name: value for name, value in data.items() if name in _PROFILE_FIELDS}}
        profile.setdefault("id", model_id)
        profile.setdefault("protocol", "openai_compatible")
        profile.setdefault("streaming", True)
        if profile["protocol"] == "openai":
            profile["protocol"] = "openai_compatible"
        if profile["protocol"] not in ("openai_compatible", "anthropic"):
            raise ValueError("Unsupported model provider protocol")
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
        saved = secrets.get(model_id)
        route = ("base_url", "protocol")
        if (saved and not key and not data.get("clear_api_key")
                and any(saved[field] != profile[field] for field in route)):
            raise ValueError("Supply a new API key or clear the saved key when changing the endpoint")
        effective_key = key or self._key(profile, {} if data.get("clear_api_key") else secrets)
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
            config, secrets = self._state()
            profile, key, effective_key = self._profile(data, config, secrets)
            model_id = profile["id"]
            config["providers"][model_id] = profile
            if config["default"] is None or data.get("default") or data.get("set_default"):
                config["default"] = model_id
            if key:
                secrets[model_id] = {field: profile[field] for field in ("base_url", "protocol")}
                secrets[model_id]["api_key"] = key
            elif data.get("clear_api_key"):
                secrets.pop(model_id, None)
            if key or data.get("clear_api_key"):
                _write_json(self._secrets, secrets)
            _write_json(self._config, config)
            return dict(profile, default=config["default"] == model_id, api_key_configured=bool(effective_key))

    def delete(self, model_id):
        with _LOCK:
            config, secrets = self._state()
            if config["providers"].pop(model_id, None) is None:
                return False
            if config["default"] == model_id:
                config["default"] = next(iter(config["providers"]), None)
            if secrets.pop(model_id, None):
                _write_json(self._secrets, secrets)
            _write_json(self._config, config)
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
        prepared = self.prepare("model_discovery", _hash(snapshot[0]), (), _snapshot=snapshot, _discovery=True)
        return self.send(self.validate(prepared))

    def test_connection(self, data):
        profile, key = self._probe(data)
        probe = {**profile, "streaming": False, "thinking_mode": "auto"}
        self._complete((probe, key), [{"role": "user", "content": "Reply with OK."}], (),
                       purpose="connection_test")
        return {"ok": True, "model": profile["model"]}

    def _select(self, profile_id=None):
        with _LOCK:
            config, secrets = self._state()
            profile = config["providers"].get(profile_id or config["default"])
            if profile is None and isinstance(profile_id, str):
                profile = next((entry for entry in config["providers"].values() if _hash(entry) == profile_id), None)
            if profile is None:
                raise ProviderError("No model provider is selected")
            profile, _, key = self._profile({"id": profile["id"]}, config, secrets)
            return profile, key

    def profile_revision(self, profile_id=None):
        return _hash(self._select(profile_id)[0])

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
    def _limits(profile, limits):
        from .context import ContextLimits

        if limits is None:
            limits = ContextLimits.configured(profile)
        if isinstance(limits, dict):
            limits = ContextLimits(**limits)
        return replace(limits, window=min(limits.window, profile.get("context_window", limits.window)),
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
        profile, key = self._select(profile_revision) if _snapshot is None else _snapshot
        revision = _hash(profile)
        if profile_revision not in (None, revision, profile["id"]):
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
                payload, prefix = _payload(profile, revision, logical_messages, tools, output, self._disabled(revision),
                                           conversation=conversation, epoch=epoch)
                wire = _encoded(payload)
                estimate, upper = self._measure(wire, revision)
                byte_limit, token_limit = limits.byte_limit, limits.window - limits.error_tokens
            manifest = _encoded(truncation_manifest or {})
        except (AttributeError, TypeError, ValueError, KeyError, IndexError, RecursionError, UnicodeError):
            raise ProviderError("Invalid logical model request") from None
        prepared = PreparedRequest(profile["protocol"], revision, profile.get("model") or "", wire, upper, output,
                                   prefix, groups, manifest, purpose, conversation, epoch)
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
            problems = {call["id"]: problem for call in result["tool_calls"]
                        if (problem := _call_problem(call, schemas))}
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
                 limits=None, profile_overrides=None, deadline_at=None, cancel=None, usage_observer=None):
        snapshot = self._select(model_id)
        if profile_overrides:
            if not profile_overrides.keys() <= {"streaming", "max_tokens", "thinking_mode"}:
                raise ValueError("Unsupported model invocation override")
            snapshot = ({**snapshot[0], **profile_overrides}, snapshot[1])
        return self._complete(snapshot, messages, tools, purpose=purpose, conversation=conversation,
                              epoch=epoch, limits=limits, deadline_at=deadline_at, cancel=cancel,
                              usage_observer=usage_observer)

    def _complete(self, snapshot, messages, tools, *, purpose, conversation=None, epoch=None, limits=None,
                  deadline_at=None, cancel=None, usage_observer=None):
        from .context import ContextContinuationError, ContextOverflow, ContextStructureError, Size, project

        profile = snapshot[0]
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
        key_scope = (purpose, conversation, epoch, revision, _hash(snapshot[1]))
        now = time.monotonic()
        endpoint_deadline = now + profile.get("timeout_seconds", 120)
        ticket_deadline = None if deadline_at is None else now + (deadline_at - time.time())
        deadline = endpoint_deadline if ticket_deadline is None else min(endpoint_deadline, ticket_deadline)
        budget = _DispatchBudget(deadline, ticket_deadline=ticket_deadline, cancel=cancel, usage_observer=usage_observer)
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
                                        limits.output_tokens, disabled, speculative=True,
                                        conversation=conversation, epoch=epoch)
                wire = _encoded(candidate)
                digest = sha256(wire).digest()
                if digest not in sizes:
                    sizes[digest] = Size(self._measure(wire, revision)[1], len(wire))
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
                    with _LOCK:
                        self._rejected_fields.setdefault(revision, set()).add(error.parameter)
                    last_error = error
                    continue
                if error.category not in {"input_overflow", "request_too_large"}:
                    raise
                last_error = error
                if error.category == "request_too_large":
                    byte_rejection = error
                    limits = replace(limits, byte_limit=max(1, min(limits.byte_limit, len(prepared.wire_bytes) - 1)))
            else:
                if conversation is not None:
                    projection.state.observe(rejection.reply if rejection else result, len(prepared.wire_bytes))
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
