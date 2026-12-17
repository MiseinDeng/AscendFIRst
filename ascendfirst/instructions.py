"""Applicable private preferences and repository instructions for a model decision."""

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re

from .history import card_ref
from .store import encode


INDEX_PATH = "memory/MEMORY.md"
RULES_PATH = "memory/project-rules"
_DOCUMENT_BYTES = 64 * 1024
_DECISION_BYTES = 96 * 1024
_PAGE_COUNT = 20
_PATH_OPERATIONS = {"read_file", "write_file", "edit_file", "save_file", "list_files", "search_files",
                    "run_command", "run_in_environment", "run_probe", "calculate", "run_eval", "save_contract", "delegate", "create_ticket"}


def ticket_environment(ticket, contract=None):
    selection = ticket.get("spec", {}).get("environment") or {}
    target = getattr(contract, "target", None) or ticket.get("spec", {}).get("contract", {}).get("target", {})
    if isinstance(target, str):
        target = {"type": target}
    return selection.get("target_id") or target.get("environment_id") or (
        "local" if target.get("type", "local") == "local" else None)


def _relative(root, value):
    try:
        candidate = Path(value)
        path = (root / candidate).resolve()
        if path.is_relative_to(root):
            return path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _file_stamp(state):
    return (state.st_dev, state.st_ino, state.st_mtime_ns, state.st_ctime_ns, state.st_size)


class RepositoryInstructions:
    """Read only explicitly applicable ancestors, with stat-keyed file versions."""

    def __init__(self):
        self.cache = {}

    def _read(self, root, path):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            return None
        try:
            state = path.stat()
        except FileNotFoundError:
            return None
        if not path.is_file():
            return None
        stamp = _file_stamp(state)
        if cached := self.cache.get(path):
            if stamp == cached[0]:
                return cached[1]
        with path.open("rb") as source:
            raw = source.read(_DOCUMENT_BYTES + 1)
        if len(raw) > _DOCUMENT_BYTES:
            raise ValueError(f"Applicable project instructions exceed the file limit: {path.relative_to(root).as_posix()}")
        if _file_stamp(path.stat()) != stamp:
            raise ValueError("Applicable project instructions changed during the read. Retry the decision.")
        relative = path.relative_to(root).as_posix()
        try:
            body = raw.decode("utf-8-sig")
        except UnicodeError:
            raise ValueError(f"Project instructions must be UTF-8: {relative}") from None
        document = {"path": relative, "version": sha256(raw).hexdigest(), "body": body}
        if len(self.cache) > 512:
            self.cache.clear()
        self.cache[path] = (stamp, document)
        return document

    def documents(self, root, paths=()):
        if root is None:
            return ()
        root = Path(root).resolve()
        directories = {root}
        for value in paths:
            if relative := _relative(root, value):
                path = root / relative
                directory = path if path.is_dir() else path.parent
                directories.update((directory, *(parent for parent in directory.parents if parent.is_relative_to(root))))
        candidates = sorted(directories, key=lambda path: (len(path.parts), path.as_posix()))
        return tuple(doc for path in candidates if (doc := self._read(root, path / "AGENTS.md")) is not None)

    def frozen(self, root, refs):
        if not refs:
            return ()
        if root is None:
            return None
        root = Path(root).resolve()
        documents = []
        for relative, version in refs:
            path = _relative(root, relative)
            if path is None or path.name != "AGENTS.md":
                return None
            doc = self._read(root, root / path)
            if doc is None or doc["version"] != version:
                return None
            documents.append(doc)
        return tuple(documents)


def static_work_paths(contract):
    # A writable glob may name an entire subtree. Visit only its explicit
    # ancestor, and discover specific children when the agent targets them.
    paths = []
    for pattern in getattr(contract, "writable", ()):
        parts = PurePosixPath(pattern).parts
        fixed = []
        for part in parts:
            if any(char in part for char in "*?["):
                break
            fixed.append(part)
        if fixed:
            paths.append(PurePosixPath(*fixed).as_posix())
    return tuple(paths)


def operation_paths(name, arguments, root, *, directory=None):
    if not root or name not in _PATH_OPERATIONS or arguments.get("scope") == "knowledge":
        return ()
    paths = [arguments[key] for key in ("path", "runner_path", "cwd", "workdir")
             if isinstance(arguments.get(key), str)]
    if isinstance(files := arguments.get("files"), dict):
        paths += list(files)
    # Interpret a relative tool root the same way as the operation itself.
    if directory is None:
        other = arguments.get("root")
        directory = root / Path(other).expanduser() if isinstance(other, str) else root
    return tuple(relative.as_posix() for path in (paths or ["."]) if isinstance(path, str)
                 and (relative := _relative(root, directory / path)) is not None)


def index_page(cards, project_id, reference):
    match = re.fullmatch(r"memory/MEMORY\.md(?:#([0-9]{1,8}))?", reference)
    if match is None:
        raise ValueError("Open memory/MEMORY.md or a returned next reference")
    offset = int(match[1] or 0)
    entries = [{"id": card["id"], "version": card["version"], "title": card["title"],
                "scope": card["scope"], "kind": card["kind"], "source": card["source"],
                "preference": card["preference"]} for card in cards[offset:offset + _PAGE_COUNT]]
    lines = ["# Private memory", "", "Generated from current local workspace memory revisions.", ""]
    for entry in entries:
        title = " ".join(entry["title"].split())[:120]
        lines.append(f"- {title} ({entry['scope']}, version {entry['version']}) · {entry['id']}")
    end = offset + len(entries)
    return {"path": INDEX_PATH, "project_id": project_id, "revision": sha256(encode(
        [(card["id"], card["version"]) for card in cards]).encode()).hexdigest(),
            "content": "\n".join(lines), "entries": entries,
            "next_reference": f"{INDEX_PATH}#{end}" if end < len(cards) else None}


class DecisionInstructions:
    """Select current rules or reconstruct exactly the instructions seen by a tool call."""

    def __init__(self, *, cards, documents):
        self.cards = cards
        self.documents = documents
        self.card_refs = tuple(card_ref(card) for card in cards)
        self.document_refs = tuple((doc["path"], doc["version"]) for doc in documents)

    def manifest(self):
        return {"cards": self.card_refs, "files": self.document_refs}

    def appendix(self):
        required = []
        references = []
        for card in self.cards:
            fields = {key: card[key] for key in ("id", "version", "scope", "title", "body")}
            if card["preference"]:
                fields.update(preference=card["preference"], provenance=card["provenance"])
                required.append("User preference: " + encode(fields))
            else:
                references.append("Pinned reference note: " + encode(fields))
        for doc in self.documents:
            required.append(f"Repository rules {doc['path']} (sha256:{doc['version']})\n{doc['body']}")
        if required:
            required.insert(0, "Applicable instructions for this decision. Follow the current task's explicit exceptions "
                            "and use project-specific and deeper directory rules within their scope. "
                            "Preferences and repository rules do not change approvals, budgets or the acceptance contract.")
        body = "\n\n".join(required)
        if len(body.encode()) > _DECISION_BYTES:
            raise ValueError("Applicable instructions exceed the request limit. Reduce the current project rules before proceeding.")
        return body, "\n\n".join(references)


def attach_instructions(content, required, optional, *, structured=False):
    if structured:
        opening = content.find("{")
        if opening >= 0:
            try:
                facts = json.loads(content[opening:])
            except ValueError:
                facts = None
            if isinstance(facts, dict):
                facts = {**facts, "applicable_instructions": required} if required else facts
                mandatory = content[:opening] + encode(facts) if required else content
                full = content[:opening] + encode({**facts, "pinned_references": optional}) if optional else mandatory
                return mandatory, full
    mandatory = content + ("\n\n" + required if required else "")
    return mandatory, mandatory + ("\n\n" + optional if optional else "")
