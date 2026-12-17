"""Read-only previews for source links on committed assistant messages."""

import re
from pathlib import Path
from urllib.parse import unquote

from .agent import file_read
from .eval import relative_path


def linked_file(runtime, message_id, href):
    """Resolve a clicked Markdown reference in its original turn, never in the current selection."""
    if (type(message_id) is not int or not 0 < message_id < 2**63 or not isinstance(href, str)
            or not 1 <= len(href) <= 4096):
        raise ValueError("无效的文件链接。")
    store = runtime.store
    row = store.one("""SELECT json_extract(m.body,'$.content') AS body,
                         json_extract(t.context,'$.effective_project_id') AS project_id
                      FROM messages m JOIN turns t ON m.turn_id=t.id
                      WHERE m.seq=? AND m.role='assistant' AND m.group_no>0 AND t.epoch=?
                        AND json_extract(t.context,'$.scope')='router'
                        AND json_extract(t.context,'$.origin')='user'
                        AND json_type(t.context,'$.effective_project_id') IN ('null','text')
                        AND json_extract(m.meta,'$.intake') IS NULL
                        AND json_extract(m.meta,'$.display_only') IS NULL AND json_extract(m.meta,'$.kind') IS NULL
                        AND json_type(m.body,'$.content')='text'
                        AND coalesce(json_array_length(m.body,'$.tool_calls'),0)=0""",
                    (message_id, store.get_setting("history.epoch:router", 0)))
    if not row:
        return None
    target = unquote(href, errors="strict").replace("\\", "/")
    body = unquote(runtime._redact(row["body"])).replace("\\", "/")
    if (target.strip() != target or target.startswith("//") or re.search(r"[\x00-\x1f\x7f@?<>|%]", target)
            or not any(link in body for link in (f"]({target})", f"](<{target}>)"))):
        return None
    anchor = re.search(r"(?:#L|:)([1-9]\d{0,8})$", target, re.I)
    line = int(anchor[1]) if anchor else 1
    path = target[:anchor.start()] if anchor else target
    if "#" in path.split("/")[-1] or ".." in path.split("/") or ":" in re.sub(r"^[a-zA-Z]:/", "", path):
        return None
    root = runtime.default_workspace
    if row["project_id"] is not None:
        project = store.project(row["project_id"])
        if not project or project.get("archived"):
            return None
        root = Path(project["root"])
    # Reject aliases, special files and private workspace paths before requesting
    # the same bounded, projected text that read_file would return.
    try:
        relative = (root / path).relative_to(root)
        if (not relative_path(relative) or any(part.startswith(".") for part in relative.parts)
                or relative.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}):
            return None
        file = runtime._working_path(root, relative)
        if file != root / relative or not file.is_file() or file.stat().st_size > 4_194_304:
            return None
        page = file_read(root, relative.as_posix(), start_line=max(1, line - 60), end_line=line + 100)
    except (OSError, ValueError, RuntimeError):
        return None
    if (line > max(1, page["total_lines"]) or "\0" in page["content"] or len(page["content"]) > 131_072):
        return None
    return {**page, "line": line, "content": runtime._redact(page["content"])}
