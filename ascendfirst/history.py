"""Interpret stored chat events for model replay and for source-only history reads."""

import json
import os
import re
from pathlib import Path

from .chat_output import ANSWER_PREFIXES
from .measurements import command_preview


MEMORY_ACTIONS = frozenset({"create_memory", "update_memory", "overwrite_user_memory", "delete_memory", "pin_memory"})
TICKET_ACTIONS = frozenset({"create_ticket", "steer_ticket", "pause_ticket", "stop_ticket",
                            "resume_ticket", "restart_ticket"})
MEMORY_READS = frozenset({"read_memory", "memory_search", "search_memory", "memory", "search_materials",
                          "read_reference"})
LOOKUPS = MEMORY_READS | MEMORY_ACTIONS | {"history_read", "history_search", "read_approval", "list_user_messages"}
OUTPUT_PAGE_BYTES = 8192
_HISTORY_LOOKUPS = {"history_read", "history_search"}
APPROVAL_OUTPUT = {
    "run_command": ("stdout", "stderr"),
    "read_file": ("content",),
    "list_files": ("entries",),
    "search_files": ("entries",),
}


def source_kind(role, meta):
    """Index only original, displayable records."""
    if meta.get("kind") == "error" or meta.get("legacy_role") == "approval" or meta.get("display_only"):
        return None
    if role in {"assistant", "user"}:
        return "history"
    if role == "tool" and meta.get("tool_name") and meta["tool_name"] not in LOOKUPS:
        return "tool"
    return None


def log_text(data):
    """Prefer UTF-8, falling back to the local Windows code page for native tool output."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("mbcs" if os.name == "nt" else "utf-8", "replace")


def model_log(text, root=None, *, cwd=None):
    """Page the same project-relative log the model sees. Keep the local receipt intact."""
    folders = [(str(path), ".") for path in (cwd, root) if path]
    folders.extend((os.environ.get(key), "<tmp>") for key in ("TEMP", "TMP", "TMPDIR"))
    folders.append((str(Path.home()), "~"))
    for folder, label in dict.fromkeys(folders):
        if not folder or not Path(folder).is_absolute() or Path(folder).parent == Path(folder):
            continue
        # JSON and exception repr can each escape separators again. Match the
        # path components without decoding or rewriting unrelated log content.
        variants = {folder, json.dumps(folder)[1:-1]}
        paths = {r"[\\/]+".join(map(re.escape, re.split(r"[\\/]+", value))) for value in variants}
        pattern = "(?:" + "|".join(paths) + r")(?=$|[\\/\s\x22\x27,:;)\]])"
        text = re.sub(pattern, label, text, flags=re.IGNORECASE if os.name == "nt" else 0)
    return text


def _command_text(text, action, receipt):
    cwd = receipt.get("working_directory")
    root = (action.get("params") or {}).get("root")
    return model_log(text, root, cwd=cwd)


def handoff(action):
    """Identify a committed ticket, including on delayed approval."""
    if action.get("kind") == "create_ticket" and action.get("status") == "succeeded":
        ticket_id = (action.get("receipt") or {}).get("id")
        if ticket_id:
            return {"status": "completed", "ticket_id": ticket_id, "content": "已交给后台研发。"}


def public_approval(value, *, measurement_conditions=False):
    """Replay a bounded decision summary. The original approval remains in the store."""
    action = value["approval"]
    kind = action.get("kind", action.get("action"))
    fields = ("id", "kind", "action", "status", "digest")
    receipt = action.get("receipt") or value.get("result")
    public = {key: action[key] for key in fields if key in action}
    if (entries := approval_entries(kind, receipt)) is not None:
        summary = {"entries": len(entries)}
        if isinstance(receipt, dict):
            summary.update(coverage=receipt["coverage"], next_step=receipt["next_step"])
        return {"approval": public, "result": summary}
    if not isinstance(receipt, dict):
        return {"approval": public}

    if kind in MEMORY_ACTIONS:
        fields = ("id", "version", "state", "deleted")
    elif kind in TICKET_ACTIONS:
        fields = ("id", "project_id", "status", "version")
    elif kind == "run_command":
        fields = ("workspace", "reused_copy", "exit_code", "timed_out", "cancelled", "stdout_chars", "stderr_chars",
                  "session_id", "running", "has_more", "truncated", "started", "process_lifetime", "files")
    elif kind == "workspace":
        fields = ("operation", "id", "name", "status", "version", "project_id", "run_id", "digest",
                  "archived", "cards", "enabled")
    elif kind == "read_file":
        fields = ("path", "start_line", "end_line", "total_lines", "content_chars")
    elif kind in {"list_files", "search_files"}:
        fields = ("entries",)
    else:
        fields = ("id", "status", "path", "changed")
    summary = _receipt_fields(receipt, (*fields, "error"))
    if kind == "run_command" and receipt.get("measurement"):
        summary["measurement"] = command_preview(receipt["measurement"], lambda s: _command_text(s, action, receipt),
                                                 conditions=measurement_conditions)
    if kind in {"write_file", "edit_file", "save_contract"} and summary.get("path"):
        root = (action.get("bindings") or {}).get("root")
        path = Path(summary["path"])
        if path.is_absolute():
            summary["path"] = path.relative_to(root).as_posix() if root and path.is_relative_to(root) else path.name
    for field in APPROVAL_OUTPUT.get(kind, ()):
        if isinstance(output := receipt.get(field), str):
            summary[f"{field}_chars"] = len(_command_text(output, action, receipt) if kind == "run_command" else output)
    if kind == "save_contract" and isinstance(project := receipt.get("project"), dict):
        summary["project"] = _receipt_fields(project, ("id", "name"))
    if kind in TICKET_ACTIONS:
        public["receipt"] = summary
        return {"approval": public}
    return {"approval": public, "result": summary}


def resolved_output(value, *, to_chat=False, page_limit=None):
    """Return the observation for the actual tool call, with larger receipts available by ID."""
    view = public_approval(value)
    action = value["approval"]
    if action.get("status") == "unknown":
        view.update(execution_state="unknown",
                    next_step="The command may have run. Check the receipt and the current state before resubmitting.")
    if to_chat and action.get("bindings", {}).get("_authority", {}).get("role") == "general_coder":
        # The parent can page the command log by approval ID if needed.
        return {**view, "output_tool": "read_approval"}
    receipt = action.get("receipt") or value.get("result")
    if not isinstance(receipt, (dict, list)):
        return view
    for field in APPROVAL_OUTPUT.get(action["kind"], ()):
        if not (field == "entries" and approval_entries(action["kind"], receipt) is not None or
                isinstance(receipt, dict) and isinstance(receipt.get(field), str) and receipt[field]):
            continue
        page = approval_output(value, field, 0, limit=min(OUTPUT_PAGE_BYTES, page_limit or OUTPUT_PAGE_BYTES))
        view.setdefault("result", {})[field] = page
        if to_chat and action["kind"] == "run_command" and page["next_offset"] is not None:
            view["output_tool"] = "read_approval"
    return view


def compact_command(message):
    """Keep a pageable command receipt intact when its previews cannot fit."""
    try:
        view = json.loads(message["content"])
    except (KeyError, TypeError, ValueError, RecursionError):
        return message
    if not isinstance(view, dict) or not isinstance(view.get("approval"), dict):
        return message
    result = view.get("result")
    if view["approval"].get("kind") != "run_command" or not isinstance(result, dict):
        return message
    fields = APPROVAL_OUTPUT["run_command"]
    if not any(field in result for field in fields):
        return message
    view["result"] = {k: v for k, v in result.items() if k not in fields}
    view["output_tool"] = "read_approval"
    return {**message, "content": json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}


def _receipt_fields(receipt, fields):
    return {key: bounded_wire_text(value, 96) if isinstance(value, str) else value
            for key in fields if key in receipt and isinstance(value := receipt[key], (int, float, str, type(None)))}


def approval_entries(kind, receipt):
    if kind in {"list_files", "search_files"} and isinstance(receipt, list):
        return receipt
    if (kind == "search_files" and isinstance(receipt, dict) and isinstance(receipt.get("hits"), list)
            and isinstance(receipt.get("coverage"), dict) and isinstance(receipt.get("next_step"), str)):
        return receipt["hits"]


def approval_output(value, field, offset, *, limit=OUTPUT_PAGE_BYTES):
    action = value["approval"]
    kind = action.get("kind", action.get("action"))
    if field not in APPROVAL_OUTPUT.get(kind, ()) or type(offset) is not int or offset < 0:
        raise ValueError("Select an available approval output field and a nonnegative offset")
    receipt = action.get("receipt") or value.get("result")
    if field == "entries" and (entries := approval_entries(kind, receipt)) is not None:
        output = _text(entries)
    elif isinstance(receipt, dict) and isinstance(receipt.get(field), str):
        output = receipt[field]
        if kind == "run_command":
            output = _command_text(output, action, receipt)
    else:
        raise ValueError("The approval has no output for this field")
    return output_page(field, output[offset:offset + limit], offset, None if offset + limit >= len(output)
                       else offset + limit, limit)


def output_page(field, content, offset, next_offset, limit):
    text = bounded_wire_text(content, limit)
    end = offset + len(text)
    return {"field": field, "offset": offset, "text": text,
            "next_offset": end if len(text) < len(content) else next_offset}


def card_ref(card):
    """Canonical reference both for a full card and for a mixed-search excerpt."""
    if isinstance(card, dict):
        if {"scope", "id", "version", "digest"} <= card.keys():
            return (card["scope"], card["id"], card["version"], card["digest"])
        if card.get("kind") == "memory" and "card_digest" in card:
            return (card["scope"], card["owner"], card["revision"], card["card_digest"])
    return None


def tool_meta(name, result):
    """Trust the dispatched handler, not fields in arbitrary tool output."""
    meta = {"tool_name": name}
    if name == "probe_environment" and isinstance(result, dict) and result.get("connection") == "verified":
        meta["turn_fact"] = "environment"
    elif name == "list_projects" and isinstance(result, list) and (not result or any(
            isinstance(item, dict) and item.get("active") and (
                item.get("contract") or item.get("intake") or item.get("delivery")) for item in result)):
        meta["turn_fact"] = "project"
    elif name in {"run_eval", "run_probe", "remeasure_baseline", "deliver"} and isinstance(result, dict):
        run_id = result.get("run_id" if name == "deliver" else "id")
        if run_id and result.get("status"):
            receipt = {"run_id": run_id, "status": result["status"]}
            if name == "deliver" and result.get("delivery_id"):
                receipt["delivery_id"] = result["delivery_id"]
            elif champion := (result.get("assessment") or {}).get("champion_run_id"):
                receipt["champion_run_id"] = champion
            meta["ticket_receipt"] = receipt
    elif name in TICKET_ACTIONS | {"delegate", "read_ticket", "control_ticket"} and isinstance(result, dict):
        action = result.get("approval") or {}
        if name in {"delegate", "create_ticket"} and (accepted := handoff(action)):
            meta["handoff"] = accepted
        ticket = result.get("ticket") if name == "read_ticket" else action.get("receipt")
        if isinstance(ticket, dict) and ticket.get("id") and ticket.get("status"):
            receipt = {"ticket_id": ticket["id"], "status": ticket["status"], "version": ticket.get("version")}
            if result.get("deliveries"):
                stage = result["deliveries"][0]
                receipt.update(delivery_id=stage["id"], run_id=stage["run_id"], assessment=stage.get("status"))
            meta["ticket_receipt"] = receipt
    if name not in LOOKUPS:
        return meta
    items = result if isinstance(result, list) else [result]
    refs, sources = [], []
    for item in items:
        if not isinstance(item, dict):
            continue
        if name in MEMORY_READS and (ref := card_ref(item)):
            refs.append(ref)
        if name in {"history_read", "history_search", "search_materials", "read_reference"}:
            location = item.get("locator")
            source = location.get("source") if isinstance(location, dict) else location
            # Only a successful history reader has already resolved the locator
            # in its caller's scope, including private research consultations.
            if isinstance(source, str) and (source.startswith("router/messages/") or (
                    name == "history_read" and isinstance(item.get("messages"), list) and "error" not in item)):
                sources.append(source)
    if refs:
        meta["memory_refs"] = refs
    if sources:
        meta["source_locators"] = sources
    return meta


def _text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def bounded_wire_text(value, byte_limit):
    """Leave room for the enclosing result and its second JSON encoding."""
    end = min(len(value), max(0, byte_limit))
    def fits(n):
        return len(_text(_text(value[:n])).encode("utf-8")) <= byte_limit
    if fits(end):
        return value[:end]
    start = 0
    while start + 1 < end:
        mid = (start + end) // 2
        if fits(mid):
            start = mid
        else:
            end = mid
    return value[:start]


def failure_fields(message):
    """Retain only the bounded diagnostic fields from a marked tool failure."""
    if message.get("tool_status") != "failed":
        return None
    try:
        value = json.loads(message["content"])
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    fields = {}
    for key, limit in (("error", 320), ("next_step", 192), ("code", 64)):
        text = value.get(key)
        if isinstance(text, str) and text.strip():
            fields[key] = bounded_wire_text(text, limit)
    return fields if fields.get("error") else None


def tool_view(message, meta):
    name = meta.get("tool_name")
    if "turn_fact" in meta:
        message = {**message, "turn_fact": meta["turn_fact"]}
    if "ticket_receipt" in meta:
        receipt = meta["ticket_receipt"]
        if "ticket_id" not in receipt and "locator" in message:
            receipt = {**receipt, "locator": message["locator"]}
        message = {**message, "ticket_receipt": receipt}
    if name not in LOOKUPS:
        return message
    view = {**message, "derived": True}
    if name in _HISTORY_LOOKUPS and failure_fields(message):
        view["history_failure"] = True
    for key in ("memory_refs", "source_locators"):
        if key in meta:
            view[key] = meta[key]
    if name in MEMORY_ACTIONS or name == "read_approval":
        try:
            result = json.loads(message["content"])
            if isinstance(result, dict) and isinstance(result.get("approval"), dict):
                view["content"] = _text(public_approval(result))
        except (KeyError, ValueError, TypeError):
            view["content"] = _text({"status": "unavailable"})
    return view


def visible_message(message, active):
    refs = message.get("memory_refs", ())
    if all(tuple(ref) in active for ref in refs):
        return message
    if message["role"] == "system":
        return {**message, "content": "", "expired": True, "memory_refs": []}
    if message["role"] == "assistant":
        # The model can copy the text of a card into a later search query.
        view = {**message, "memory_refs": []}
        view["tool_calls"] = [{**call, "arguments": {}} if call["name"] in LOOKUPS else call
                              for call in message["tool_calls"]]
        view.pop("wire", None)
        return view
    value = json.loads(message["content"])
    if isinstance(value, list):
        value = [item for item in value if (ref := card_ref(item)) is None or ref in active]
    else:
        value = {"status": "unavailable", "reason": "This memory revision is no longer active."}
    return {**message, "content": _text(value), "memory_refs": [r for r in refs if tuple(r) in active]}


def originals(unit, *, keep_history_failures=False):
    """Remove lookups from a recovery or summary view, preserving other calls in the group."""
    if len(unit) == 1:
        return unit
    if not any(item.get("derived") for item in unit[1:]):
        return unit
    results, without_query = [], set()
    for item in unit[1:]:
        if not item.get("derived"):
            results.append(item)
        elif keep_history_failures and item.get("history_failure") and (failure := failure_fields(item)):
            results.append({**item, "content": _text(failure)})
            without_query.add(item["tool_call_id"])
    ids = {item["tool_call_id"] for item in results}
    calls = [{**call, "arguments": {}} if call["id"] in without_query else call
             for call in unit[0]["tool_calls"] if call["id"] in ids]
    assistant = {**unit[0], "tool_calls": calls}
    assistant.pop("wire", None)
    return [assistant, *results] if calls or assistant.get("content") else []


def _group(assistant, results, *, recovery, settled):
    calls = assistant["tool_calls"]
    if recovery:
        return originals([assistant, *results], keep_history_failures=True)
    hidden = {r["tool_call_id"] for r in results if r.get("archived_lookup")}
    if settled:
        hidden.update(call["id"] for call in calls if call["name"] in MEMORY_ACTIONS)
    if hidden:
        # A completed proposal can include the whole old card in its arguments.
        calls = [{**call, "arguments": {}} if call["id"] in hidden else call for call in calls]
        assistant = {**assistant, "tool_calls": calls}
        assistant.pop("wire", None)
    return [assistant, *results]


def latest_tool_group_start(messages):
    """Find the current model tool group, ignoring appended system receipts."""
    if not messages or messages[-1]["role"] != "tool":
        return None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message["role"] == "tool" or message.get("synthetic_approval"):
            continue
        if message["role"] == "assistant" and message.get("tool_calls") and messages[index + 1]["role"] == "tool":
            return index
        break
    return None


def transcript(rows, *, recovery=False):
    """Replay only closed exchanges. Intervening user input follows the whole group."""
    rows = [row for row in rows if row.get("meta", {}).get("kind") != "error"]
    resolved = {row["meta"]["resolves_action"]: row["content"] for row in rows
                if row.get("meta", {}).get("resolves_action")}
    last_reply = next((row["id"] for row in reversed(rows) if row["role"] == "assistant" and not (
        isinstance(row["content"], dict) and row["content"].get("tool_calls"))), 0)
    last_user = next((row["id"] for row in reversed(rows) if row["role"] == "user"), 0)
    messages, deferred, pending = [], [], {}
    for row in rows:
        value, meta = row["content"], row.get("meta", {})
        role = meta.get("legacy_role", row["role"])
        locator = f"{row['scope']}/messages/{row['id']}"
        if role == "approval":
            if meta.get("resolves_action"):
                continue
            action = value.get("approval") if isinstance(value, dict) else None
            if not isinstance(action, dict) or not {"id", "status"} <= action.keys():
                continue
            call_id = f"approval-{row['id']}"
            required = row["id"] > last_reply
            (deferred if pending else messages).extend([
                {"role": "assistant", "content": "", "locator": locator, "required": required,
                 "synthetic_approval": True, "tool_calls": [{
                     "id": call_id, "name": "read_approval", "arguments": {"approval_id": action["id"]}}]},
                {"role": "tool", "tool_call_id": call_id,
                 "content": _text(resolved_output(value, to_chat=not meta.get("intake"))
                                  if meta.get("append_output") else public_approval(value)),
                 "required": required, "locator": f"{locator}/result", "tool_status": action["status"]}])
            continue
        body = value if role in {"assistant", "tool"} and isinstance(value, dict) else {"content": value}
        message = {**body, "role": role, "locator": locator}
        if role == "assistant":
            if (prefix := message.pop("reply_prefix", None)) in ANSWER_PREFIXES:
                message["content"] = prefix + message.get("content", "")
            messages.extend(deferred)
            deferred.clear()
            calls = message.get("tool_calls") or []
            pending = {}
            if not calls:
                messages.append(message)
                continue
            if not isinstance(calls, list) or any(not isinstance(c, dict) or not isinstance(c.get("id"), str)
                                                 or not c["id"] or not isinstance(c.get("name"), str)
                                                 or not isinstance(c.get("arguments"), dict) for c in calls):
                continue
            pending = {c["id"]: c["name"] for c in calls}
            if len(pending) != len(calls):
                pending.clear()
                continue
            assistant, results = message, []
            settled = row["id"] < max(last_user, last_reply)
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                continue
            name = pending.pop(call_id)
            if observed := resolved.get(meta.get("pending_action")):
                receipt = resolved_output(observed, to_chat=not meta.get("intake"))
                if name == "delegate" and "output_tool" in receipt:
                    previous = json.loads(message["content"])
                    receipt.update({key: previous[key] for key in ("workspace", "delivery", "copy_files", "copy_file_count", "deferred_commands")
                                    if key in previous})
                message["content"] = _text(receipt)
                message["tool_status"] = observed["approval"]["status"]
            if "tool_name" not in meta or meta.get("legacy_tool"):
                meta = {"tool_name": name}
                if name in LOOKUPS:
                    # Legacy copies can themselves contain retired copies. Consult the source again.
                    message["archived_lookup"] = True
                    message["content"] = _text({"status": "archived", "tool": name})
            results.append(tool_view(message, meta))
            if not pending:
                messages.extend(_group(assistant, results, recovery=recovery, settled=settled))
                messages.extend(deferred)
                deferred.clear()
        elif role == "user":
            if not recovery and meta.get("origin") == "user" and meta.get("workspace"):
                # Bound once when this input was accepted. Keep the text, search
                # offsets and handoff originals independent of its presentation.
                message["input_context"] = {**meta["workspace"], "user_message_id": row["id"]}
            (deferred if pending else messages).append(message)
    messages.extend(deferred)
    return messages
