"""Local text previews for direct main-chat writes and their ticket baselines."""

import difflib
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from .chat_activity import file_target


MAX_BYTES = 128 * 1024
MAX_LINES = 3000
_CURRENT_EPOCH = "coalesce((SELECT value FROM settings WHERE key='history.epoch:router'), '0')"
_FILE_PART = re.compile(r"[^\W_][\w. -]{0,79}")
_PRIVATE_PART = re.compile(
    r"(?:^|[. _-])(?:credentials?|secrets?|tokens?|passwords?|private[ _-]?keys?|api[ _-]?keys?)(?:$|[. _-])"
    r"|(?:密码|密钥|令牌)", re.I)
_CREDENTIAL = (r"api[ _-]?key|password|(?:access[ _-]?|refresh[ _-]?)?token|secret|"
               r"client[ _-]?secret|authorization|密码|密钥|令牌")
_PRIVATE = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----|"
                      rf"(?:{_CREDENTIAL})['\"]?[ \t]*[:=：][ \t]*[^\s,;}}\]]", re.I)
_PRIVATE_CSV = re.compile(rf"(?:^|[,;])[ \t]*[\"']?(?:{_CREDENTIAL})[\"']?[ \t]*(?:[,;]|$)", re.I)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _previewable_path(path):
    if len(path) > 512:
        return False
    parts = path.split("/")
    if any(not _FILE_PART.fullmatch(part) or part.endswith((".", " ")) or _PRIVATE_PART.search(part)
           for part in parts):
        return False
    _, dot, suffix = parts[-1].rpartition(".")
    return bool(dot and (suffix.lower() == "csv" or file_target("file." + suffix)))


def _owner(runtime, action):
    binding = action["bindings"]
    authority = binding.get("_authority", {})
    turn = authority.get("scope", {}).get("turn_id")
    if (action["kind"] != "write_file" or action["origin"] != "main"
            or authority.get("role") != "main_chat" or type(turn) is not int):
        return None
    relative = Path(binding["path"]).relative_to(binding["root"]).as_posix()
    if not _previewable_path(relative) or runtime._redact(relative) != relative:
        return None
    # An approval for another root must never become a file-reading API.
    selected = runtime.store.one(f"""SELECT json_extract(t.context,'$.effective_project_id') AS project_id, p.root
        FROM turns t LEFT JOIN projects p ON p.id=json_extract(t.context,'$.effective_project_id') AND p.archived=0
        WHERE t.id=? AND t.epoch=CAST({_CURRENT_EPOCH} AS INTEGER) AND json_extract(t.context,'$.scope')='router'
          AND json_extract(t.context,'$.origin')='user'
          AND json_type(t.context,'$.effective_project_id') IN ('null','text')
          AND EXISTS (SELECT 1 FROM messages m WHERE m.turn_id=t.id AND m.role='user')""", (turn,))
    if not selected:
        return None
    root = selected["root"] if selected["project_id"] else (
        str(runtime.default_workspace) if binding.get("default_workspace") else None)
    if root and Path(root) == Path(binding["root"]):
        return turn, relative


def _text(runtime, data, path):
    if data is None or len(data) > MAX_BYTES:
        return None
    try:
        text = data.decode("utf-8") if not isinstance(data, str) else data
        size = len(text.encode("utf-8"))
    except UnicodeError:
        return None
    lines = text.splitlines()
    if (size > MAX_BYTES or _CONTROL.search(text) or len(lines) > MAX_LINES
            or _PRIVATE.search(text) or runtime._redact(text) != text):
        return None
    if lines and path.lower().endswith(".csv") and _PRIVATE_CSV.search(lines[0].lstrip("\ufeff")):
        return None
    return text


def _diff(path, before, after, created):
    # Compare line endings separately from the unified diff of the text.
    left = before.replace("\r\n", "\n").replace("\r", "\n").splitlines(keepends=True)
    right = after.replace("\r\n", "\n").replace("\r", "\n").splitlines(keepends=True)
    lines = list(difflib.unified_diff(left, right, "/dev/null" if created else "a/" + path, "b/" + path, n=2))
    summary = {"path": path, "kind": "created" if created else "modified",
               "added": sum(line.startswith("+") for line in lines[2:]),
               "removed": sum(line.startswith("-") for line in lines[2:])}
    if not created and before == after:
        summary["kind"] = "unchanged"
    return {**summary, "diff": "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                                         for line in lines)}


def record_edit(runtime, action, captured, text):
    """Group only contiguous writes to the same file with matching bytes."""
    try:
        if not (owner := _owner(runtime, action)):
            return
        turn, path = owner
        binding = action["bindings"]
        item = binding["file_change"]
        base = action["id"]
        before, after = _text(runtime, captured, path), _text(runtime, text, path)
        created = item["before"] is None
        if not created:
            previous = runtime.store.one("""SELECT e.base_id, b.original,
                   json_extract(e.summary,'$.kind') AS kind,
                   json_extract(a.bindings,'$.file_change.after') AS digest
                FROM chat_file_edits e JOIN actions a ON a.id=e.action_id
                JOIN chat_file_edits b ON b.action_id=e.base_id
                WHERE e.turn_id=? AND b.turn_id=e.turn_id AND a.status='succeeded' AND json_extract(a.bindings,'$.path')=?
                  AND json_extract(a.bindings,'$.root_identity')=json(?)
                ORDER BY e.rowid DESC LIMIT 1""", (turn, binding["path"], json.dumps(binding["root_identity"])))
            if previous and previous["digest"] == item["before"]:
                base, before = previous["base_id"], _text(runtime, previous["original"], path)
                created = previous["kind"] == "created"
        summary = {"path": path, "kind": "created" if created else "modified"}
        if before is not None and after is not None:
            summary = _diff(path, before, after, created)
            del summary["diff"]
        if after is not None:
            summary["sha256"] = item["after"]
        summary["path"] = Path(path).name
        runtime.store.write(f"""INSERT INTO chat_file_edits(action_id,turn_id,base_id,original,summary)
            SELECT ?,t.id,?,?,? FROM turns t WHERE t.id=? AND t.epoch=CAST({_CURRENT_EPOCH} AS INTEGER)""",
                            (action["id"], base, before if base == action["id"] and after is not None else None,
                             json.dumps(summary), turn))
    except (ValueError, OSError, sqlite3.Error):
        # Optional display data cannot turn an already committed save into a failure.
        return


def edit_summaries(store, turns, epoch, *, ticket_id=None, redact=None):
    """Select the newest visible write in each chain up to the applicable baseline."""
    if not turns and not ticket_id:
        return []
    rows = store.query(f"""WITH edits AS (
        SELECT e.action_id, e.turn_id, e.summary, e.rowid AS position,
            row_number() OVER (PARTITION BY e.base_id ORDER BY e.rowid DESC) AS last,
            json_group_array(e.action_id) OVER (PARTITION BY e.base_id ORDER BY e.rowid) AS action_ids,
            k.id AS ticket_id, json_extract(a.bindings,'$.file_change.after') AS saved_hash,
            json_extract(g.bindings, '$.execution_grant.source_manifest."' ||
                replace(substr(json_extract(a.bindings,'$.path'),
                    length(rtrim(json_extract(a.bindings,'$.root'), '/'||char(92))) + 2), char(92), '/') || '".hash')
                AS baseline_hash
        FROM chat_file_edits e JOIN actions a ON a.id=e.action_id JOIN turns t ON t.id=e.turn_id
        LEFT JOIN tickets k ON k.id=? LEFT JOIN actions g ON g.id=k.grant_id
        LEFT JOIN projects p ON p.id=json_extract(t.context,'$.effective_project_id') AND p.archived=0
        WHERE a.status='succeeded' AND t.epoch=? AND t.epoch=CAST({_CURRENT_EPOCH} AS INTEGER)
          AND json_extract(t.context,'$.scope')='router'
          AND (json_extract(a.bindings,'$.root')=p.root OR json_type(t.context,'$.effective_project_id')='null'
               AND json_extract(a.bindings,'$.default_workspace')=1)
          AND (? IS NULL AND e.turn_id IN (SELECT value FROM json_each(?))
            OR g.kind='create_ticket' AND g.origin='main' AND g.status='succeeded'
               AND e.turn_id=json_extract(g.bindings,'$._authority.scope.turn_id')
               AND json_extract(a.bindings,'$.root_identity')=json_extract(g.bindings,'$.root_identity')
               AND json_extract(a.bindings,'$.root')=json_extract(g.bindings,'$.root')
               AND a.updated_at<=g.created_at))
        SELECT action_id,turn_id,summary,action_ids FROM edits
        WHERE last=1 AND (ticket_id IS NULL OR saved_hash=baseline_hash) ORDER BY position DESC LIMIT 201""",
                       (ticket_id, epoch, ticket_id, json.dumps(sorted(turns))))
    items = []
    for row in reversed(rows):
        summary = json.loads(row["summary"])
        if not _previewable_path(summary["path"]):
            continue
        if redact is not None and redact(summary["path"]) != summary["path"]:
            continue
        item = {"id": row["action_id"], "turn_id": row["turn_id"], **summary}
        action_ids = json.loads(row["action_ids"])
        if len(action_ids) > 1:
            item["action_ids"] = action_ids
        items.append(item)
    return items


def _still_visible(runtime, action, turn):
    return runtime.store.one(f"""SELECT 1 FROM actions a JOIN turns t ON t.id=?
        WHERE a.id=? AND a.status=? AND t.epoch=CAST({_CURRENT_EPOCH} AS INTEGER)""",
                             (turn, action["id"], action["status"])) is not None


def edit_preview(runtime, action, *, download=False):
    """A proposal is checked against its binding. History never rereads disk."""
    if action["status"] not in {"pending", "succeeded"} or not (owner := _owner(runtime, action)):
        return None
    turn, path = owner
    pending = action["status"] == "pending"
    target = action["bindings"]["file_change"]
    if download:
        if pending or not runtime.store.one("SELECT 1 FROM chat_file_edits WHERE action_id=? AND turn_id=?",
                                            (action["id"], turn)):
            return None
        text = _text(runtime, action["params"]["content"], path)
        if (text is None or hashlib.sha256(text.encode()).hexdigest() != target["after"]
                or not _still_visible(runtime, action, turn)):
            return None
        return {"id": action["id"], "turn_id": turn, "filename": Path(path).name,
                "sha256": target["after"], "content": text}
    if pending:
        captured = bytearray()
        binding, text = runtime._file_change("write_file", action["params"], capture=captured)
        runtime._assert_bound(action, binding)
        created = target["before"] is None
    else:
        edit = runtime.store.one("""SELECT b.original, e.summary FROM chat_file_edits e
            JOIN chat_file_edits b ON b.action_id=e.base_id AND b.turn_id=e.turn_id WHERE e.action_id=? AND e.turn_id=?""",
                                 (action["id"], turn))
        if not edit:
            return None
        created = json.loads(edit["summary"])["kind"] == "created"
        captured, text = edit["original"], action["params"]["content"]
    left, right = _text(runtime, captured, path), _text(runtime, text, path)
    if left is None or right is None or hashlib.sha256(right.encode()).hexdigest() != target["after"]:
        return None
    preview = _diff(path, left, right, created)
    if _still_visible(runtime, action, turn):
        return {"id": action["id"], "turn_id": turn, "pending": pending, "digest": action["digest"], **preview}
