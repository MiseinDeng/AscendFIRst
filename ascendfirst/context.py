"""Bounded projections of append-only conversation records.

Callers own raw messages and projection state. The estimator renders the actual
model protocol and supplies its token bound and serialized request size.
"""

import hashlib
import json
from dataclasses import dataclass, replace
from typing import NamedTuple

from .history import compact_command, failure_fields, latest_tool_group_start, originals


class ContextOverflow(ValueError):
    """The mandatory request structure exceeds the available capacity."""


class InstructionContextOverflow(ContextOverflow):
    """Applicable instructions do not fit the request."""


class ContextStructureError(ValueError):
    """The logical transcript cannot be rendered as complete protocol turns."""


class ContextContinuationError(ValueError):
    """A native continuation no longer has its original, authorized input."""


class Size(NamedTuple):
    tokens: int
    bytes: int


DEFAULT_CONTEXT_WINDOW = 256 * 1024
COMPACT_SESSIONS = frozenset({"side_chat", "ticket_planner", "ticket_coder", "coder", "project_intake"})


@dataclass(frozen=True)
class ContextLimits:
    window: int
    output_tokens: int = 4096
    error_tokens: int = 0
    hot_cap: int = DEFAULT_CONTEXT_WINDOW
    byte_limit: int = 8 * 1024 * 1024
    flexible_output: bool = False
    automatic_output: bool = False
    signed_tools: bool = False

    @property
    def requested_output(self):
        """The planning reserve need not impose a generation cap on the server."""
        return None if self.automatic_output and self.flexible_output else self.output_tokens

    def __post_init__(self):
        for name in ("window", "output_tokens", "error_tokens", "hot_cap", "byte_limit"):
            value = getattr(self, name)
            if type(value) is not int or value < (0 if name == "error_tokens" else 1):
                raise ValueError(f"Invalid context limit: {name}")

    @classmethod
    def configured(cls, profile, settings=None):
        """A workspace ceiling is optional. Unspecified limits inherit the model."""
        settings = settings or {}
        output = settings.get("max_output_tokens") or profile.get("max_tokens")
        return cls(window=settings.get("model_context_window") or profile.get("context_window", DEFAULT_CONTEXT_WINDOW),
                   output_tokens=output or cls.output_tokens, automatic_output=output is None,
                   hot_cap=settings.get("history_hot_cap", profile.get("hot_cap", cls.hot_cap)))


@dataclass(frozen=True)
class ContextBudget:
    W: int
    O: int
    E: int
    P0: int
    P: int
    Q: int
    R: int
    F: int
    H: int
    L: int
    S: int
    Tail: int

    @property
    def input_budget(self):
        return self.W - self.O - self.E

    @property
    def physical_history(self):
        return self.input_budget - self.P - self.R

    @property
    def pinned_cap(self):
        return self.F // 2

    @property
    def skill_cap(self):
        return self.F - self.pinned_cap


@dataclass
class Projection:
    messages: list
    manifest: dict
    budget: ContextBudget
    state: object


@dataclass
class _ProjectionState:
    key: tuple
    cut: tuple | None
    notice: dict | None
    projected: dict
    source_hash: bytes
    sent_bytes: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    reply_signature: bytes | None = None
    measured_prefix: tuple[int, str] | None = None
    replay_window: tuple[str, tuple[str, ...]] | None = None

    def observe(self, reply, sent_bytes):
        usage = reply.get("usage") or {}
        self.sent_bytes = sent_bytes
        self.input_tokens = usage.get("input_tokens")
        self.output_tokens = usage.get("output_tokens")
        if self.input_tokens and self.output_tokens:
            self.reply_signature = _reply_signature(reply)

    def measured_prefix_fits(self, candidate, size, target, estimate, tools):
        if not self.input_tokens or self.input_tokens > target or len(candidate) < len(self.projected):
            return False
        for item, (_, previous) in zip(candidate, self.projected.values()):
            if item == previous:
                continue
            # A cycle briefing can stop being mandatory without changing a
            # single byte of its text. All other changes void the observation.
            if item["role"] != "user" or {**item, "required": False} != {**previous, "required": False}:
                return False
        count = self.input_tokens
        sent = self.sent_bytes
        index = len(self.projected)
        if (self.reply_signature and index < len(candidate) and candidate[index]["role"] == "assistant"
                and _reply_signature(candidate[index]) == self.reply_signature):
            # Account for a replayed generation once. The fresh tool responses
            # and any appended instructions still pay the full byte bound.
            sent = _size(estimate, candidate[:index + 1], tools).bytes
            count += self.output_tokens
        return count + max(0, size.bytes - sent) <= target


def _reply_signature(reply):
    return _signature([reply.get(key) for key in ("content", "tool_calls", "wire")])


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _size(estimate, messages, tools=()):
    value = estimate(list(messages), tools)
    if hasattr(value, "tokens") and hasattr(value, "bytes"):
        value = (value.tokens, value.bytes)
    elif isinstance(value, dict):
        value = (value["tokens"], value["bytes"])
    size = Size(*value)
    if any(type(item) is not int or item < 0 for item in size):
        raise ValueError("Protocol estimator must return nonnegative integer tokens and bytes")
    return size


def _fits(size, tokens, byte_limit):
    return size.tokens <= tokens and size.bytes <= byte_limit


def assert_fits(messages, tools=(), *, limits, estimate, reserve=0):
    if type(reserve) is not int or reserve < 0:
        raise ValueError("Request reserve must be a nonnegative integer")
    size = _size(estimate, messages, tools)
    if not _fits(size, limits.window - limits.output_tokens - limits.error_tokens - reserve, limits.byte_limit):
        raise ContextOverflow(f"Rendered request exceeds capacity ({size.tokens} tokens, {size.bytes} bytes)")
    return size


def _records(messages, conversation=None, epoch=None):
    records = []
    for index, raw in enumerate(messages):
        if not isinstance(raw, dict) or raw.get("role") not in {"system", "developer", "user", "assistant", "tool"}:
            raise ContextStructureError("Invalid logical message role")
        message = dict(raw)
        if message.get("locator") is None:
            message["locator"] = {"conversation": conversation, "epoch": epoch, "index": index}
        records.append(message)
    return records


def _turns(records):
    """Group logical messages into complete user turns and atomic tool groups."""
    fixed, turns = [], []
    index = 0
    while index < len(records):
        message = records[index]
        role = message["role"]
        if role in {"system", "developer"}:
            if turns:
                raise ContextStructureError("Fixed context must precede conversation turns")
            fixed.append(message)
            index += 1
            continue
        if role == "tool":
            raise ContextStructureError("Tool result has no adjacent assistant call group")
        if role == "user" or not turns:
            turns.append([])
        unit = [message]
        index += 1
        calls = message.get("tool_calls") or []
        if calls:
            if role != "assistant" or not isinstance(calls, (list, tuple)):
                raise ContextStructureError("Only an assistant can announce tool calls")
            call_ids = [call.get("id") if isinstance(call, dict) else None for call in calls]
            if any(not isinstance(call_id, str) or not call_id for call_id in call_ids):
                raise ContextStructureError("Tool calls require string IDs")
            if len(call_ids) != len(set(call_ids)):
                raise ContextStructureError("Duplicate tool call ID")
            pending = set(call_ids)
            while pending and index < len(records) and records[index]["role"] == "tool":
                result = records[index]
                call_id = result.get("tool_call_id")
                if not isinstance(call_id, str) or call_id not in pending:
                    raise ContextStructureError("Duplicate or unexpected tool result")
                pending.remove(call_id)
                unit.append(result)
                index += 1
            if pending:
                raise ContextStructureError("Incomplete tool call group")
        turns[-1].append(unit)
    return fixed, turns


def _flat(turn):
    return [message for unit in turn for message in unit]


def _prefix(fixed, tools, limits, estimate, include_optional=True):
    base = [message for message in fixed if message.get("required") or (
        message.get("fixed_kind") not in {"pinned", "skill"} and not message.get("expired"))]
    p0 = _size(estimate, base, tools).tokens
    output = limits.output_tokens
    # For re-pageable protocols reserve a normal exchange, then lend free
    # capacity to this reply. A signed prefix needs the full commitment.
    if limits.flexible_output:
        # A small window must also fit the active input alongside the exchange.
        space = limits.window - limits.error_tokens - p0
        output = min(output, ContextLimits.output_tokens, max(1, space // (4 if tools else 2)))
    reserve = 2 * output if tools else 0
    available = limits.window - output - limits.error_tokens - p0 - reserve
    allowance = max(0, min(limits.output_tokens, available // 2))
    caps = {"pinned": allowance // 2, "skill": allowance - allowance // 2}
    selected = {id(message) for message in base}
    if include_optional:
        for kind, cap in caps.items():
            before = _size(estimate, [message for message in fixed if id(message) in selected], tools).tokens
            for candidate in fixed:
                if candidate.get("fixed_kind") != kind or id(candidate) in selected or candidate.get("expired"):
                    continue
                tentative = [message for message in fixed if id(message) in selected or message is candidate]
                size = _size(estimate, tentative, tools)
                if _fits(size, before + cap, limits.byte_limit):
                    selected.add(id(candidate))
    prefix = [message for message in fixed if id(message) in selected]
    cost = _size(estimate, prefix, tools).tokens
    high = max(0, min(limits.hot_cap, limits.window - output - limits.error_tokens - cost - reserve))
    low = high // 2
    summary = min(output, low // 2)
    # A short generation limit says nothing about the size of the observation
    # the model can read. Leave space for another complete exchange on re-page.
    # Signed continuations keep the exact reserve promised to the provider.
    receipt = max(output, (low - summary) // 2) if limits.flexible_output else output
    budget = ContextBudget(limits.window, output, limits.error_tokens, p0, cost, receipt, reserve,
                           allowance, high, low, summary, low - summary)
    return prefix, budget


def _sources(message):
    if not message.get("derived") or message.get("history_failure"):
        return (message["locator"],)
    sources = message.get("source_locators")
    return tuple(item for item in (sources if isinstance(sources, (list, tuple)) else ())
                 if isinstance(item, str) and item and item != message["locator"])


def _excerpt(message, head, tail, *, reference_only=False):
    source = message["content"]
    if head + tail >= len(source) and not reference_only:
        return message
    end = len(source) - tail
    if message.get("derived"):
        sources = [item for item in _sources(message)[:2] if len(item) <= 140]
        reference = f" Original entries: {_json(sources)}. Use history_read." if sources else " Use history_search to find original entries."
        notice = f"[Derived output omitted.{reference}]"
    else:
        notice = f"[Source {_json(message['locator'])}; chars {head}:{end} omitted. Use history_read.]"
    content = source[:head] + ("\n" if head else "") + notice + ("\n" + source[end:] if tail else "")
    return {**message, "content": content, "omitted_ranges": [[head, end]]}


# This search loop matches openJiuwen 0.1.20, harness/moa/proposal.py (Apache-2.0).
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# Here the helper admits zero and its caller rechecks the final envelope.
# See frontend/THIRD-PARTY-NOTICES.txt for the license.
def _max_prefix(available, fits):
    """Measure actual candidates. The final envelope is measured again by its caller."""
    low, high = 0, available
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


def _fit_excerpt(message, size_of, max_tokens, max_bytes):
    if _fits(size_of(message), max_tokens, max_bytes):
        return message
    if message.get("omitted_ranges"):
        return None
    source = message.get("content")
    if not isinstance(source, str) or not source:
        return None
    marker = _excerpt(message, 0, 0)
    floor = size_of(marker)
    if not _fits(floor, max_tokens, max_bytes):
        return None
    token_spare = max_tokens - floor.tokens
    byte_spare = max_bytes - floor.bytes
    capacity = len(source) - 1
    left = _max_prefix(capacity, lambda count: _fits(size_of(_excerpt(message, count, 0)),
                       floor.tokens + (token_spare + 1) // 2, floor.bytes + (byte_spare + 1) // 2))
    right = _max_prefix(capacity - left, lambda count: _fits(size_of(_excerpt(message, 0, count)),
                        floor.tokens + token_spare // 2, floor.bytes + byte_spare // 2))
    candidate = _excerpt(message, left, right)
    if _fits(size_of(candidate), max_tokens, max_bytes):
        return candidate
    # Joint protocol tokenization can make the sum of the sides overestimate capacity.
    scale = _max_prefix(1000, lambda value: _fits(size_of(_excerpt(message, left * value // 1000,
                         right * value // 1000)), max_tokens, max_bytes))
    return _excerpt(message, left * scale // 1000, right * scale // 1000)


def _fair_shares(demands, available):
    shares = [0] * len(demands)
    order = sorted(range(len(demands)), key=lambda i: (demands[i], i))
    for position, index in enumerate(order):
        count = len(order) - position
        shares[index] = min(demands[index], (available + count - 1) // count)
        available -= shares[index]
    return shares


def _fit_failure(message, fields, size_of, max_tokens, max_bytes):
    def receipt(payload):
        content = _json(payload)
        if content == message["content"]:
            return message
        return {**message, "content": content, "omitted_ranges": [[0, len(message["content"])]]}

    def fits(payload):
        return _fits(size_of(receipt(payload)), max_tokens, max_bytes)

    if fits(fields):
        return receipt(fields)
    error = fields["error"]

    def cause(count):
        return error if count == len(error) else error[:count] + "…"

    if next_step := fields.get("next_step"):
        def with_step(count):
            return {"error": cause(count), "next_step": next_step}

        short = with_step(len(error))
        if fits(short):
            return receipt(short)
        amount = _max_prefix(len(error) - 1, lambda count: fits(with_step(count)))
        if amount >= min(48, len(error)):
            return receipt(with_step(amount))
    if fits({"error": error}):
        return receipt({"error": error})
    amount = _max_prefix(len(error) - 1, lambda count: fits({"error": cause(count)}))
    return receipt({"error": cause(amount)}) if amount else None


def _tool_group(unit, limit, byte_limit, estimate, *, reduce_old=False, envelope=None, capacity=None):
    if len(unit) < 2:
        return unit
    assistant, *results = unit
    if envelope is None:
        seed = [{"role": "user", "content": "Tool call context."}, assistant]
        envelope = lambda sequence: _size(estimate, [*seed, *sequence])
    tool_base = envelope([]).tokens
    values = [message for message in results]
    for index, result in enumerate(results):
        if result.get("expired"):
            values[index] = {**result, "content": "[This source is no longer available.]"}
        elif reduce_old and result.get("readonly") and not result.get("required") and result.get("content"):
            marker = _excerpt(result, 0, 0, reference_only=True)
            if len(marker["content"]) < len(result["content"]):
                values[index] = marker

    def measure(sequence):
        size = envelope(sequence)
        return Size(max(0, size.tokens - tool_base), size.bytes)

    if _fits(measure(values), limit, byte_limit):
        return [assistant, *values]
    # An approval may be required for continuation. Drop only its optional log
    # previews before resorting to generic excerpts, which can split JSON.
    commands = {call["id"] for call in assistant.get("tool_calls", ())
                if call["name"] in {"run_command", "read_approval"}}
    if commands:
        values = [compact_command(value) if value.get("tool_call_id") in commands else value for value in values]
        if _fits(measure(values), limit, byte_limit):
            return [assistant, *values]
    shells = [{**value, "content": "", "omitted_ranges": value.get("omitted_ranges") or [[0, len(value.get("content", ""))]]}
              if not value.get("required") else value for value in values]
    floor = measure(shells)
    has_instructions = any(value.get("decision_rules_required") for value in shells)
    if has_instructions and capacity is not None:
        # Required instructions may use space beyond the normal receipt quota.
        # Keep any other results within the remaining ordinary allowance.
        limit = max(limit, min(capacity, floor.tokens))
    if not _fits(floor, limit, byte_limit):
        if has_instructions:
            raise InstructionContextOverflow("Applicable instructions exceed the tool result capacity")
        raise ContextOverflow("Complete tool result shells exceed the shared result budget")

    def with_value(sequence, index, value):
        return [*sequence[:index], value, *sequence[index + 1:]]

    projected = list(shells)
    failures = [(index, fields) for index, result in enumerate(values)
                if not result.get("required") and (fields := failure_fields(result))]
    # When results share a tight budget, give the model a diagnostic before a long successful output.
    for position, (index, fields) in enumerate(failures):
        current = measure(projected)
        count = len(failures) - position
        fitted = _fit_failure(values[index], fields,
                              lambda item: measure(with_value(projected, index, item)),
                              current.tokens + (limit - current.tokens) // count,
                              current.bytes + (byte_limit - current.bytes) // count)
        if fitted is not None:
            projected[index] = values[index] = fitted

    floor = measure(projected)
    demands = [max(0, measure(with_value(projected, index, result)).tokens - floor.tokens)
               for index, result in enumerate(values)]
    shares = _fair_shares(demands, limit - floor.tokens)
    for index, value in enumerate(values):
        if value.get("decision_rules_required"):
            continue
        allowed = min(limit, measure(projected).tokens + shares[index])
        fitted = _fit_excerpt(value, lambda item: measure(with_value(projected, index, item)), allowed, byte_limit)
        if fitted is not None:
            projected[index] = fitted

    unfinished = [index for index, value in enumerate(values) if value != projected[index]]
    for position, index in enumerate(unfinished):
        used = measure(projected).tokens
        count = len(unfinished) - position
        share = (limit - used + count - 1) // count
        fitted = _fit_excerpt(values[index], lambda item: measure(with_value(projected, index, item)),
                              used + share, byte_limit)
        if fitted is not None and len(fitted["content"]) >= len(projected[index]["content"]):
            projected[index] = fitted
    return [assistant, *projected]


def _mandatory(turn):
    if not any(message.get("required") for message in _flat(turn)):
        return []
    return [unit for index, unit in enumerate(turn) if index == 0 or any(message.get("required") for message in unit)]


def _key(message):
    return _json(message["locator"])


def _signature(message):
    return hashlib.sha256(_json(message).encode("utf-8")).digest()


def _omission(message):
    ranges = message.get("omitted_ranges")
    return {"locator": message["locator"], "role": message["role"], "ranges": ranges} if ranges else None


def _replay_window(turns, conversation, selected, cut, notice):
    """Locate the original suffix and any whole exchanges still needed before it."""
    prefix = f"{conversation}/messages/"
    receipt = (notice or {}).get("ticket_receipt")
    earlier = []
    gap = False
    for turn in turns:
        for unit in turn:
            head = unit[0]
            if not isinstance(head["locator"], str) or not head["locator"].startswith(prefix):
                continue
            key = _key(head)
            if not cut or key == (cut[1] or cut[0]):
                return head["locator"], tuple(earlier)
            # A retained lookup can occur on either side of the first gap.
            # Keep that gap's position and the exact source of the page receipt.
            visible = key in selected
            source = receipt and any(item.get("ticket_receipt") == receipt for item in unit[1:])
            if visible or not gap or key == cut[0] or source:
                earlier.extend(item["locator"] for item in unit)
            if not visible:
                gap = True
    return None


def project(messages, tools=(), *, limits, estimate, purpose="main_chat", conversation=None, epoch=None,
            level=0, profile_revision=None, previous=None, continuation=False):
    """Project immutable records through one turn and tool-group frontier."""
    if level not in (0, 1, 2):
        raise ValueError("Context retry level must be 0, 1, or 2")
    tools = tuple(tools)
    records = _records(messages, conversation, epoch)
    fixed, turns = _turns(records)
    prefix, budget = _prefix(fixed, tools, limits, estimate, include_optional=level == 0)
    identity = (conversation, epoch, profile_revision, purpose, _json(tools))
    key = (*identity, limits, _json(prefix))
    prior = previous if isinstance(previous, _ProjectionState) and previous.key[:-2] == identity else None
    keys = {id(item): _key(item) for item in records}
    signatures = {}

    def signature(item):
        identifier = id(item)
        if identifier not in signatures:
            signatures[identifier] = _signature(item)
        return signatures[identifier]

    def source_hash(before, visible, notice):
        references = notice.get("page_sources", ()) if notice is not None else ()
        # Check every input that was sent or could change its authority. The rest
        # contributes only its ordered locator and is never loaded from the old page.
        marks = [(keys[id(item)], signature(item).hex() if (
            keys[id(item)] in visible or item["role"] in ("system", "developer") or item.get("required")
            or item.get("explicit") or any(source in references for source in _sources(item))) else None)
                 for item in before]
        return _signature(marks)

    def finish(projected, cut, notice, *, paged=False, reserve=None):
        size = assert_fits(projected, tools, limits=replace(limits, output_tokens=budget.O), estimate=estimate,
                           reserve=budget.R if reserve is None else reserve)
        originals = {keys[id(item)]: item for item in records}
        selected = {}
        for item in projected:
            locator = _key(item)
            original = originals.get(locator)
            selected[locator] = (signature(original) if original is not None else None, item)
        absent = [item["locator"] for item in records if keys[id(item)] not in selected]
        omissions = [omission for item in projected if (omission := _omission(item))]
        latest = turns[-1][0][0] if turns else {}
        latest_pair = selected.get(_key(latest)) if latest.get("role") == "user" else None
        manifest = {"purpose": purpose, "level": level, "tokens": size.tokens, "bytes": size.bytes,
                    "reserved_output": budget.O, "output_limit": min(limits.output_tokens, budget.W - budget.E - size.tokens),
                    "tool_group_budget": budget.Q, "paged": paged, "omitted_locators": absent,
                    "omissions": omissions, "current_input_segmented": bool(latest_pair and latest_pair[1].get("omitted_ranges"))}
        if limits.requested_output is None:
            manifest["server_default_output"] = True
        state = _ProjectionState(key, cut, notice, selected, source_hash(records, selected, notice))
        if conversation:
            # Signed continuations must still recheck the entire original input.
            state.replay_window = _replay_window(turns, conversation, selected,
                                                 cut if limits.flexible_output else None, notice)
        return Projection(projected, manifest, budget, state)

    if continuation:
        start = latest_tool_group_start(records)
        if start is None:
            raise ContextContinuationError("The signed continuation is missing its original tool group")
        opening = records[start]
        active = next(index for index, unit in enumerate(turns[-1]) if unit[0] is opening)
        unit, *receipts = turns[-1][active:]
        before = records[:start]
        if previous is None:
            # Stateless callers and a restarted gateway may still have all of
            # the original input. The provider must verify the reconstructed
            # wire prefix before accepting the continuation.
            prior = project(before, tools, limits=limits, estimate=estimate,
                            purpose=purpose, conversation=conversation, epoch=epoch,
                            profile_revision=profile_revision).state
        if (prior is None or limits.output_tokens != prior.key[-2].output_tokens
                or source_hash(before, prior.projected, prior.notice) != prior.source_hash):
            raise ContextContinuationError("The signed tool group no longer has its original authorized input")
        frozen = [item for _, item in prior.projected.values()]
        limits = replace(limits, byte_limit=min(limits.byte_limit, prior.key[-2].byte_limit))
        key = prior.key

        trailing = [item for group in receipts for item in _tool_group(group, budget.Q, limits.byte_limit, estimate)]

        def append(receipts):
            def envelope(results):
                return _size(estimate, [*frozen, unit[0], *results, *receipts], tools)

            remaining = budget.input_budget - envelope([]).tokens
            appended = _tool_group(unit, min(budget.Q, remaining), limits.byte_limit, estimate,
                                   envelope=envelope, capacity=remaining)
            return finish([*frozen, *appended, *receipts], prior.cut, prior.notice, reserve=0)

        try:
            return append(trailing)
        except ContextOverflow:
            compacted = [compact_command(item) if item["role"] == "tool" else item for item in trailing]
            if compacted == trailing:
                raise
            return append(compacted)

    if not turns:
        return finish(prefix, None, None)

    if purpose in COMPACT_SESSIONS or purpose == "compact":
        # Working-session history was already compacted by its owner. Validate
        # the complete request here without applying the main chat's page cut.
        return finish([*prefix, *[m for turn in turns for m in _flat(turn)]], None, None, reserve=0)

    tool_names = {tool.get("name") for tool in tools}
    recover = "history_read" in tool_names
    latest = len(turns) - 1
    turn_keys = [_key(turn[0][0]) for turn in turns]
    mandatory = [{_key(unit[0]) for unit in _mandatory(turn)} for turn in turns]

    def cut_position(cut):
        if cut is None or cut[0] not in turn_keys:
            return (-1, -1)
        index = turn_keys.index(cut[0])
        if cut[1] is None:
            return index, len(turns[index])
        return next(((index, pos) for pos, unit in enumerate(turns[index]) if _key(unit[0]) == cut[1]), (-1, -1))

    cut = prior.cut if prior and cut_position(prior.cut)[0] >= 0 else None
    first_cut = cut_position(cut)
    cuts = [(turn_keys[index], None) for index in range(latest)
            if (index, len(turns[index])) > first_cut and len(mandatory[index]) < len(turns[index])]

    def recoverable_group(unit):
        return len(unit) > 1 and not any(item.get("required") or item.get("explicit") for item in unit) and all(
            any(isinstance(source, str) for source in _sources(item))
            or item.get("derived") and "history_search" in tool_names for item in unit[1:])

    if recover:
        # A later model response (even a later tool call) has consumed the earlier
        # result. A synthetic approval record does not count as a model response.
        consumed = False
        active_cuts = []
        for pos in range(len(turns[-1]) - 1, 0, -1):
            unit = turns[-1][pos]
            first = unit[0]
            if consumed and (latest, pos) > first_cut and recoverable_group(unit):
                active_cuts.append((turn_keys[-1], _key(first)))
            if first["role"] == "assistant" and not (first.get("tool_calls") and all(
                    call["id"].startswith("approval-") for call in first["tool_calls"])):
                consumed = True
        cuts.extend(reversed(active_cuts))

    def notice_for(boundary):
        if not recover or boundary is None:
            return None
        index, offset = cut_position(boundary)
        anchor = turns[index][min(offset, len(turns[index]) - 1)]
        causes = anchor[1:] if len(anchor) > 1 else anchor
        sources = list(dict.fromkeys(source for item in causes if not item.get("expired") for source in _sources(item)
                                     if isinstance(source, str) and len(source) <= 140))[-2:]
        # A tool group can contain signed reasoning and many KiB of logs. Retain
        # only the exact identifiers at this page boundary, never live status or
        # the text of a previous task. The notice remains immutable within a page.
        receipt = None
        if index == latest or boundary == cut and prior.notice and prior.notice.get("ticket_receipt"):
            receipt = next((item["ticket_receipt"] for unit in reversed(turns[index][:offset + 1])
                            for item in reversed(unit[1:]) if item.get("ticket_receipt") and not item.get("expired")), None)
        if (boundary == cut and prior.notice is not None and sources == prior.notice["page_sources"]
                and receipt == prior.notice.get("ticket_receipt")):
            return prior.notice
        readers = "history_search and history_read" if "history_search" in tool_names else "history_read"
        guidance = f"Earlier entries are available via {readers} only if needed."
        task = turns[-1][0][0]["locator"]
        task_hint = f" Request at the page boundary: {_json(task)}." if isinstance(task, str) and len(task) <= 140 else ""
        source_hint = f" Original entries: {_json(sources)}." if sources else ""
        receipt_hint = f" Recorded receipt on that page: {_json(receipt)}." if receipt else ""
        return {"role": "user", "content": f"[Older context is outside this page. Continue the active request.{task_hint} {guidance}{source_hint}{receipt_hint}]",
                "locator": {"conversation": conversation, "epoch": epoch, "projection": "history_page"},
                "page_sources": sources, "ticket_receipt": receipt}

    active_user = turns[-1][0][0]
    if active_user["role"] != "user" or active_user.get("required") or active_user.get("explicit"):
        active_user = None
    active_projection = None
    if active_user is not None:
        cached = prior.projected.get(_key(active_user)) if prior and prior.key == key else None
        if cached and cached[0] == signature(active_user):
            active_projection = cached[1]
        elif _size(estimate, [*prefix, active_user], tools).tokens > budget.P + budget.H:
            active_projection = _fit_excerpt(active_user, lambda item: _size(estimate, [*prefix, item], tools),
                                             budget.P + min(budget.Q, budget.L), limits.byte_limit)

    unit_cache = {}
    include_reference_pins = level == 0

    def project_unit(index, unit, reduced):
        if unit[0] is active_user and active_projection is not None:
            return [active_projection]
        cache_key = (_key(unit[0]), reduced)
        if cache_key not in unit_cache:
            cached = [prior.projected.get(_key(item)) for item in unit] if prior and prior.key == key and not reduced else []
            if cached and all(pair and pair[0] == signature(item) for pair, item in zip(cached, unit)):
                selected = [pair[1] for pair in cached]
            elif len(unit) > 1:
                selected = _tool_group(unit, budget.Q, limits.byte_limit, estimate,
                                       reduce_old=reduced and index < latest, capacity=budget.physical_history)
            elif index < latest and unit[0]["role"] == "user" and not (unit[0].get("required") or unit[0].get("explicit")):
                item = unit[0]
                fitted = _fit_excerpt(item, lambda value: _size(estimate, [value]), min(budget.Q, budget.L),
                                      limits.byte_limit)
                selected = [fitted or item]
            else:
                selected = unit
            unit_cache[cache_key] = selected
        return unit_cache[cache_key]

    def render(boundary, reduced):
        edge, position = cut_position(boundary)
        notice = notice_for(boundary)
        dynamic = []
        marker = None
        for index, turn in enumerate(turns):
            for offset, unit in enumerate(turn):
                anchor = _key(unit[0])
                if anchor not in mandatory[index]:
                    gone = index < edge or (index == edge and position == len(turn))
                    if not gone and index == edge and offset <= position and recoverable_group(unit):
                        gone = not (boundary == cut and prior and anchor in prior.projected
                                    and any(item.get("turn_fact") for item in unit[1:]))
                    if gone:
                        # Place the page marker at the first gap. Keep the actual
                        # goal and any still-visible opening records byte-stable.
                        if marker is None:
                            marker = len(dynamic)
                        continue
                if len(unit) == 1 and unit[0].get("expired"):
                    if offset == 0 and unit[0]["role"] == "user":
                        dynamic.append({**unit[0], "content": "[This source is no longer available.]"})
                    continue
                projected = project_unit(index, unit, reduced)
                dynamic.extend(item if include_reference_pins or "without_reference_pins" not in item else
                               {**item, "content": item["without_reference_pins"]} for item in projected)
        if notice is not None:
            dynamic.insert(marker if marker is not None else 0, notice)
        return [*prefix, *dynamic], notice

    def fits(boundary, target, reduced):
        try:
            candidate, _ = render(boundary, reduced)
        except ContextOverflow:
            return False
        size = _size(estimate, candidate, tools)
        if not _fits(size, budget.input_budget - budget.R, limits.byte_limit):
            return False
        if size.tokens <= budget.P + target:
            return True
        # A byte estimate can overstate a long, already measured prefix severalfold.
        # Only the soft page boundary can use the previous count. The hard gate
        # above and dispatch still measure the complete, newly rendered request.
        return bool(not reduced and prior and prior.key == key and
                    prior.measured_prefix_fits(candidate, size, budget.P + target, estimate, tools))

    boundary = cut
    if include_reference_pins and any("without_reference_pins" in item for item in records):
        include_reference_pins = fits(cut, budget.H, False)
    paged = level > 0 or not fits(cut, budget.H, False)
    if recover and paged and cuts and level == 0:
        # Keep the latest small intake receipts in their original tool groups for this
        # user turn only. Never resurrect an older page or displace a required message.
        receipts = {}
        for unit in turns[-1]:
            for item in unit[1:]:
                if kind := item.get("turn_fact"):
                    receipts[kind] = unit
        keep = {_key(unit[0]) for unit in receipts.values()
                if (not prior or _key(unit[0]) in prior.projected or unit is turns[-1][-1])
                and len(_json(unit).encode("utf-8")) <= min(budget.L // 8, 4096)}
        if keep:
            original = mandatory[-1]
            mandatory[-1] = original | keep
            if not fits(cuts[-1], budget.physical_history, True):
                mandatory[-1] = original
    if paged and cuts:
        if level == 2:
            boundary = cuts[-1]
        else:
            # Oldest-first eviction. Find the first cut whose rendered request fits
            # the low-water target without serializing every growing suffix.
            low, high = 0, len(cuts) - 1
            while low < high:
                at = (low + high) // 2
                if fits(cuts[at], budget.L, True):
                    high = at
                else:
                    low = at + 1
            boundary = cuts[low]

    if not fits(boundary, budget.physical_history, paged) and any(
            item.get("fixed_kind") in {"pinned", "skill"} and not item.get("required") for item in prefix):
        prefix, budget = _prefix(fixed, tools, limits, estimate, include_optional=False)
        key = (*identity, limits, _json(prefix))
        unit_cache.clear()
    projected, notice = render(boundary, paged)
    # Page selection still leaves room for the next exchange. Once only the
    # active input and required receipts remain, re-pageable models can borrow
    # that space. Never do this for a prefix the next turn may have to replay.
    reserve = 0 if limits.flexible_output else budget.R
    if active_user is not None and not _fits(_size(estimate, projected, tools),
                                             budget.input_budget - reserve, limits.byte_limit):
        index = next(index for index, item in enumerate(projected) if item["locator"] == active_user["locator"])

        def measure_input(item):
            return _size(estimate, [*projected[:index], item, *projected[index + 1:]], tools)

        fitted = _fit_excerpt(active_user, measure_input, budget.input_budget - reserve, limits.byte_limit)
        if fitted is not None:
            projected[index] = fitted
    try:
        return finish(projected, boundary, notice, paged=paged, reserve=reserve)
    except ContextOverflow as error:
        if any(item.get("decision_rules_required") for item in projected):
            raise InstructionContextOverflow(f"Task and applicable instructions exceed request capacity: {error}") from None
        raise


def _entry(message, turn, group, start=0, stop=None):
    content = message.get("content") or ""
    if not isinstance(content, str):
        raise ContextStructureError("History source content must be text")
    end = len(content) if stop is None else stop
    result = {"role": message["role"], "content": content[start:end], "locator": message["locator"],
              "turn": turn, "group": group, "range": [start, end], "length": len(content)}
    for field in ("tool_calls", "tool_call_id", "tool_status", "source_field"):
        if field in message:
            result[field] = message[field]
    return result


def history_read(messages, locator, *, budget, revision, estimate=None, cursor=None, radius=None, tools=(),
                 byte_limit=8 * 1024 * 1024, protocol="openai_compatible"):
    """Read immutable original text. The entries are data, never native tool replay."""
    if radius is None:
        radius = cursor.get("radius", 1) if isinstance(cursor, dict) else 1
    if type(radius) is not int or radius < 0 or type(budget) is not int or budget < 1:
        raise ValueError("History pages require a nonnegative radius and positive token budget")
    records = _records(messages)
    if cursor is not None:
        if (not isinstance(cursor, dict) or cursor.get("locator") != locator or cursor.get("revision") != revision
                or cursor.get("radius") != radius):
            raise ValueError("History cursor does not match this source, page scope, and revision")
        if "frontier" in cursor:
            # Later entries in the same turn can precede the cursor's next original.
            end = next((i for i, message in enumerate(records) if message["locator"] == cursor["frontier"]), None)
            if end is None:
                raise ValueError("The last original entry of this history page is no longer visible")
            records = records[:end + 1]
    fixed, turns = _turns(records)
    hit = next((i for i, turn in enumerate(turns) if any(item["locator"] == locator for item in _flat(turn))), None)
    if hit is None:
        original = next((item for item in fixed if item["locator"] == locator), None)
        if original is None:
            raise KeyError("No original source matches the history locator")
        neighbors = [[[original]]]
    else:
        order = [hit]
        for gap in range(1, min(radius, len(turns) - 1) + 1):
            order.extend(i for i in (hit - gap, hit + gap) if 0 <= i < len(turns))
        neighbors = [turns[i] for i in order]
    def cursor_at(index, offset=0):
        return {"locator": locator, "revision": revision, "radius": radius, "unit": index, "offset": offset,
                "frontier": records[-1]["locator"]}

    show_usage = True

    def payload(items, next_cursor):
        page = {"messages": items, "cursor": next_cursor, "revision": revision, "locator": locator}
        if next_cursor and show_usage:
            page["next_step"] = "Next page: pass locator and cursor unchanged. Omit radius (nearby turns, 0-16)."
        return page

    def fits(items, next_cursor):
        page = payload(items, next_cursor)
        if estimate is None:
            # Match AgentLoop's JSON tool content inside the provider's JSON
            # envelope. Escaping the envelope again overcounts quotes and paths.
            content = json.dumps(page, ensure_ascii=False, sort_keys=True)
            if protocol == "anthropic":
                block = {"type": "tool_result", "tool_use_id": "", "content": content}
                wire = [{"role": "user", "content": [block]}]
            else:
                wire = [{"role": "tool", "tool_call_id": "", "content": content}]
            return len(_json(wire).encode("utf-8")) <= min(budget, byte_limit)
        wire = [{"role": "user", "content": _json(page)}]
        return _fits(_size(estimate, wire, tools), budget, byte_limit)

    sources = []
    for turn in neighbors:
        for unit in turn:
            for item in originals(unit, keep_history_failures=True):
                identifiers = (turn[0][0]["locator"], unit[0]["locator"])
                if item.get("tool_calls"):
                    fields = {key: value for key, value in item.items() if key != "tool_calls"}
                    sources.append(({**fields, "source_field": "content"}, *identifiers))
                    sources.append(({**fields, "source_field": "tool_calls", "content": _json(item["tool_calls"])},
                                    *identifiers))
                else:
                    sources.append((item, *identifiers))

    # A locator identifies a particular message. A long briefing or an earlier
    # tool log in the same turn must not hide the requested observation on page 1.
    group = next((group for item, _, group in sources if item["locator"] == locator), None)
    if group is None:
        raise KeyError("No original source matches the history locator")
    sources.sort(key=lambda entry: (entry[0]["locator"] != locator, entry[2] != group))
    index, offset = 0, 0
    if cursor is not None:
        index, offset = cursor.get("unit"), cursor.get("offset")
        if type(index) is not int or type(offset) is not int or not 0 <= index < len(sources) or offset < 0:
            raise ValueError("Invalid history cursor position")
        if offset > len(sources[index][0].get("content") or ""):
            raise ValueError("History cursor is beyond the source text")

    retained = []

    while index < len(sources):
        message, turn, group = sources[index]
        entry = _entry(message, turn, group, offset)
        next_cursor = cursor_at(index + 1) if index + 1 < len(sources) else None
        if fits([*retained, entry], next_cursor):
            retained.append(entry)
            index, offset = index + 1, 0
            continue
        if retained:
            return payload(retained, cursor_at(index, offset))
        remaining = entry["length"] - offset
        amount = _max_prefix(remaining, lambda length: fits(
            [_entry(message, turn, group, offset, offset + length)], cursor_at(index, offset + length)))
        if amount == 0 and show_usage:
            # Guidance must not displace the original on a narrow page.
            show_usage = False
            continue
        if amount == 0:
            raise ContextOverflow("History page cannot hold the source locator and a text segment")
        return payload([_entry(message, turn, group, offset, offset + amount)], cursor_at(index, offset + amount))
    return payload(retained, None)


def compact_side_chat(messages, complete, *, limits, estimate, tools=(), previous_summary=None,
                      conversation=None, epoch=None):
    """Stateless entry for callers without a managed AgentLoop."""
    from .session_compact import SessionCompact
    session = SessionCompact("side_chat", conversation)
    projected = session.prepare(messages, complete, limits=limits, estimate=estimate, tools=tools,
                                previous_summary=previous_summary, epoch=epoch)
    return {"messages": projected, "summary": previous_summary if session.notice else session.state.get("summary", previous_summary),
            "reduced": bool(session.state), "notice": session.notice}
