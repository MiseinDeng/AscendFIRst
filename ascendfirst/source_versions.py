"""Ticket-scoped source history. Work ownership, file ancestry and measurements are independent."""
from __future__ import annotations

import json
import os
from pathlib import PurePosixPath
import re
import shutil
import subprocess

from .eval import manifest, safe_path, source_identity, text_diff
from .feedback import ToolProblem, brief
from .store import StoreError, encode, new_id, now
from .version_merge import find_git, merge_manifests


def git_origin(root):
    """Observe local HEAD only. The grant's exact working files are always authoritative."""
    marker = root / ".git"
    if not marker.exists() or marker.is_symlink():
        return {}
    info = {"git": {"head": None}}
    executable = find_git()
    if not executable:
        return info
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    try:
        result = subprocess.run(
            [executable, "--no-optional-locks", "-C", str(root), "rev-parse", "--verify", "-q", "HEAD"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=3)
        if result.returncode == 0 and re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", result.stdout.strip()):
            info["git"]["head"] = result.stdout.strip().decode("ascii")
    except (OSError, subprocess.TimeoutExpired):
        pass  # Git metadata is optional, including for an unborn branch.
    return info


def _insert(db, ticket_id, cut, work_id, kind, source_hash, files, parent=None, *,
            merge_parent=None, metadata=None, version_id=None):
    if parent and not merge_parent and not metadata:
        previous = db.execute("SELECT source_hash FROM source_versions WHERE ticket_id=? AND id=?",
                              (ticket_id, parent)).fetchone()
        if previous and previous["source_hash"] == source_hash:
            return parent
    version_id = version_id or new_id()
    db.execute("""INSERT INTO source_versions
               (id,ticket_id,work_id,input_cut,parent_id,merge_parent_id,source_hash,kind,files,metadata,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
               (version_id, ticket_id, work_id, cut, parent, merge_parent, source_hash, kind,
                encode(files), encode(metadata or {}), now()))
    return version_id


def _set_head(db, work_id, version_id):
    db.execute("UPDATE work_items SET context=json_set(context,'$.version_id',?) WHERE id=?",
               (version_id, work_id))


def record_evaluation(db, ticket, contract, run_id, recorded, work_claim, *, baseline=False,
                      comparison_only=False, origin=None, reused_run=None):
    """Called in the receipt transaction. A probe never moves a draft head."""
    ticket_id = ticket["id"]
    # Only evaluations of the private draft can advance the author's head.
    # Measuring the frozen original on behalf of a worker is independent.
    work_id = work_claim[0] if work_claim else None
    parent = None
    cut = 0
    if work_id:
        row = db.execute("""SELECT input_cut,json_extract(context,'$.version_id') AS head
                          FROM work_items WHERE ticket_id=? AND id=? AND generation=?
                          AND attempt_no=? AND status='running' AND read_only=0""",
                         (ticket_id, *work_claim, ticket["attempt_no"])).fetchone()
        if row is None:
            raise InterruptedError("Work no longer owns evaluation access")
        parent, cut = row["head"], row["input_cut"]
    elif not baseline:
        prior_id = ticket["champion_run_id"] if comparison_only else ticket["baseline_run_id"]
        prior = db.execute("""SELECT json_extract(manifest,'$.version_id') AS version FROM runs
                            WHERE ticket_id=? AND id=? AND source_hash=?""",
                           (ticket_id, prior_id, recorded["source_hash"])).fetchone()
        if prior and prior["version"]:
            return prior["version"]
    files = {k: v for k, v in recorded["source"].items() if contract.allows(k)}
    kind = "checkpoint" if reused_run else "baseline" if baseline else "evaluation"
    version_id = _insert(db, ticket_id, cut, work_id, kind, recorded["source_hash"], files, parent,
                         metadata=origin, version_id=run_id)
    if reused_run and version_id != (reused_run["manifest"].get("version_id") or reused_run["id"]):
        receipt = reused_run["id"]
        db.execute("""UPDATE source_versions
            SET metadata=CASE WHEN json_type(metadata,'$.reused_run_ids')='array'
                THEN json_insert(metadata,'$.reused_run_ids[#]',?)
                ELSE json_set(metadata,'$.reused_run_ids',json_array(?)) END
            WHERE ticket_id=? AND id=? AND NOT EXISTS (
                SELECT 1 FROM json_each(metadata,'$.reused_run_ids') WHERE value=?)""",
                   (receipt, receipt, ticket_id, version_id, receipt))
    if work_id:
        _set_head(db, work_id, version_id)
        if reused_run:
            db.execute("UPDATE work_items SET context=json_set(context,'$.parent_run_id',?) WHERE id=?",
                       (reused_run["id"], work_id))
    return version_id


def _version_error():
    return ToolProblem("version_unavailable", "No such saved source in this ticket.",
                       "List the ticket's versions or use a recorded non-probe run with saved source.",
                       execution_state="not_run")


def _damaged_file(path):
    return ToolProblem("version_file_unavailable", "A saved file is missing or fails its integrity check.",
                       "Use an intact version or recover the exact file from its original source.",
                       path=path, execution_state="not_run")


def _info(row, *, preview=False):
    metadata = json.loads(row["metadata"])
    if "reused_run_ids" in metadata:
        metadata["reused_run_count"] = len(metadata.pop("reused_run_ids"))
    if preview:
        for field in ("paths", "adapted_from"):
            if field in metadata:
                metadata[field+"_count"] = len(metadata.pop(field))
    parents = [p for p in (row["parent_id"], row["merge_parent_id"]) if p]
    return {"version_id": row["id"], "source_hash": row["source_hash"], "parents": parents,
            "work_id": row["work_id"], "kind": row["kind"], "created_at": row["created_at"],
            "input_cut": row["input_cut"],
            **metadata}


def _ancestors(graph, version):
    seen, pending = set(), [version]
    while pending:
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(graph.get(node, ()))
    return seen


def merge_bases(graph, left, right):
    """All maximal common ancestors, including criss-cross histories."""
    common = _ancestors(graph, left) & _ancestors(graph, right)
    return common - {p for v in common for p in graph[v]}


class VersionReader:
    """Frozen, authorized files only. No draft paths, active claims or session history."""

    def __init__(self, store, ticket_id, grant, contract, redact):
        self.store, self.ticket_id = store, ticket_id
        self.grant, self.contract, self.redact = grant, contract, redact

    @classmethod
    def for_ticket(cls, runtime, ticket_id):
        from .actions import ExecutionGrant
        from .workboard import authorized

        ticket = runtime.ticket(ticket_id)
        if not authorized(runtime, ticket):
            raise PermissionError("The project is no longer available for this ticket.")
        grant = ExecutionGrant.from_dict(ticket["spec"]["execution_grant"])
        return cls(runtime.store, ticket_id, grant, runtime.evaluator.contract(ticket_id), runtime._redact)

    def _identity(self, files):
        entries = dict(self.grant.trusted_execution_manifest)
        for name, obj in files.items():
            if (not self.contract.allows(name) or PurePosixPath(name).as_posix() != name
                    or not isinstance(obj, dict) or type(obj.get("mode")) is not int or obj["mode"] & ~0o111
                    or set(obj) != {"hash", "mode", "size"}
                    or type(obj.get("size")) is not int or obj["size"] < 0
                    or not re.fullmatch("[0-9a-f]{64}", str(obj.get("hash", "")))):
                raise _version_error()
            entries[name] = {"hash": obj["hash"], "mode": obj["mode"]}
        self.grant.validate_overlay(entries, self.contract)
        return source_identity(entries)

    def get(self, ref):
        if not isinstance(ref, str) or not ref:
            raise _version_error()
        row = self.store.one("SELECT * FROM source_versions WHERE ticket_id=? AND id=?", (self.ticket_id, ref))
        if not row:
            # Permit a run ID wherever a version is requested. Earlier workspaces
            # still have immutable run objects, but cannot prove parentage.
            run = self.store.one("""SELECT r.id,r.source_hash,r.created_at,r.manifest,c.cut AS input_cut,
                    coalesce(json_type(r.result,'$.probe'),json_type(r.result,'$.evidence.probe')) AS probe
                    FROM runs r JOIN cycles c ON c.ticket_id=r.ticket_id AND c.attempt_no=r.attempt_no
                    WHERE r.ticket_id=? AND r.id=? AND r.status NOT IN ('running','stale','snapshot_changed','protected_changed')""",
                                 (self.ticket_id, ref))
            if not run or run["probe"] in {"object", "true"}:
                raise _version_error()
            data = json.loads(run["manifest"])
            if data.get("version_id"):
                row = self.store.one("SELECT * FROM source_versions WHERE ticket_id=? AND id=?",
                                     (self.ticket_id, data["version_id"]))
                if not row or row["source_hash"] != run["source_hash"]:
                    raise _version_error()
            elif (isinstance(data.get("source"), dict) and data.get("source_hash") == run["source_hash"]
                  and not data.get("observation", {}).get("probe")):
                editable = {k: v for k, v in data["source"].items() if self.contract.allows(k)}
                if self._identity(editable) != run["source_hash"]:
                    raise _version_error()
                row = dict(run, kind="legacy", parent_id=None, merge_parent_id=None, work_id=None,
                           files=encode(editable), metadata="{}")
        if not row:
            raise _version_error()
        files = json.loads(row["files"])
        if self._identity(files) != row["source_hash"]:
            raise _version_error()
        return {**row, "files": files}

    def _anchors(self):
        rows = self.store.query("""SELECT t.baseline_run_id,t.champion_run_id,r.id,
            coalesce(json_extract(r.manifest,'$.version_id'),r.id) AS version FROM tickets t
            JOIN runs r ON t.id=r.ticket_id AND r.id IN (t.baseline_run_id,t.champion_run_id)
            WHERE t.id=?""", (self.ticket_id,))
        return {key: r["version"] for r in rows for key in ("baseline", "champion") if r["id"] == r[key+"_run_id"]}

    def read(self, version_id=None, *, compare_to=None, path=None, offset=0):
        if type(offset) is not int or not 0 <= offset <= 2**31-1:
            raise ToolProblem("invalid_offset", "Offset must be a non-negative integer.", "Start at 0 or use next_offset.")
        if version_id is None:
            if compare_to is not None or path is not None:
                raise _version_error()
            rows = self.store.query("""SELECT id,parent_id,merge_parent_id,source_hash,work_id,created_at,kind,metadata,input_cut
                       FROM source_versions WHERE ticket_id=? ORDER BY created_at DESC,id DESC LIMIT 9 OFFSET ?""",
                                    (self.ticket_id, offset))
            return {**self._anchors(), "versions": [_info(r, preview=True) for r in rows[:8]],
                    "next_offset": offset+8 if len(rows)>8 else None}
        selected = self.get(version_id)
        result = _info(selected, preview=path is not None)
        anchors = self._anchors()
        result["is_champion"] = selected["id"] == anchors.get("champion")
        result["is_baseline"] = selected["id"] == anchors.get("baseline")
        files = selected["files"]
        start = self.get(compare_to)["files"] if compare_to is not None else {}
        if path is None:
            recent = self.store.query("""SELECT id,coalesce(json_extract(manifest,'$.version_id'),id)<>? AS reused
                FROM runs WHERE ticket_id=? AND source_hash=? AND status NOT IN ('running','stale')
                AND (coalesce(json_extract(manifest,'$.version_id'),id)=?
                     OR id IN (SELECT value FROM json_each(?,'$.reused_run_ids')))
                ORDER BY rowid DESC LIMIT 3""", (selected["id"], self.ticket_id, selected["source_hash"],
                                                selected["id"], selected["metadata"]))
            result["recent_run_ids"] = [r["id"] for r in recent]
            if reused := [r["id"] for r in recent if r["reused"]]:
                result["recent_reused_run_ids"] = reused
            changes = [{"path": name, "change": ("removed" if name not in files else "added" if name not in start
                                                 else "modified")} if compare_to is not None else {"path": name}
                       for name in sorted(files.keys() | start.keys()) if files.get(name) != start.get(name)]
            return {**result, "files": changes[offset:offset+30], "total": len(changes),
                    "next_offset": offset+30 if offset+30 < len(changes) else None}
        if not isinstance(path, str) or path not in files.keys() | start.keys():
            raise ToolProblem("version_path", "No such editable file in this selection.",
                              "Omit path to see the available filenames.")
        result.update(path=path, file=files.get(path))

        def read(fileset):
            if path not in fileset:
                return None
            try:
                data = self.store.read_object(fileset[path]["hash"])
            except (OSError, StoreError):
                raise _damaged_file(path) from None
            if len(data) != fileset[path]["size"]:
                raise _damaged_file(path)
            if b"\0" in data:
                raise ValueError("binary")
            return data.decode("utf-8")

        try:
            text = read(files)
            if compare_to is not None:
                result.update(compare_to=compare_to, previous_file=start.get(path))
                text = text_diff(path, read(start), text)
        except ValueError as exc:
            if isinstance(exc, ToolProblem):
                raise
            return {**result, "binary": True}
        text = self.redact(text)
        return {**result, "offset": offset, "content": text[offset:offset+2400],
                "next_offset": offset+2400 if offset+2400 < len(text) else None}


class SourceHistory(VersionReader):
    update_head = staticmethod(_set_head)

    def __init__(self, board):
        super().__init__(board.store, board.ticket_id, board.grant, board.contract, board.runtime._redact)
        self.board = board

    def head(self, work_id):
        if not work_id:
            return None
        row = self.store.one("""SELECT json_extract(context,'$.version_id') AS head
                              FROM work_items WHERE id=? AND ticket_id=?""", (work_id, self.ticket_id))
        return row and row["head"]

    def ensure_saved(self, db, row):
        if row["kind"] == "legacy" and not db.execute(
                "SELECT 1 FROM source_versions WHERE ticket_id=? AND id=?", (self.ticket_id, row["id"])).fetchone():
            _insert(db, self.ticket_id, row["input_cut"], None, "legacy", row["source_hash"], row["files"],
                    version_id=row["id"])

    def cycle_origin(self):
        row = self.store.one("""SELECT r.id, json_extract(r.manifest,'$.version_id') AS version_id
                  FROM tickets t JOIN cycles c ON c.ticket_id=t.id AND c.attempt_no=t.attempt_no
                  JOIN runs r ON r.ticket_id=t.id AND r.id=coalesce(c.base_run_id,t.baseline_run_id)
                  WHERE t.id=?""", (self.ticket_id,))
        if not row or row["version_id"]:
            return row and row["version_id"]
        # Older receipts have their original objects but no version table.
        # Keep this exact root when a new branch starts after an upgrade.
        try:
            saved = self.get(row["id"])
        except ToolProblem:
            return None
        with self.store.transaction() as db:
            self.board.active(db)
            self.ensure_saved(db, saved)
        return saved["id"]

    def parent_run(self, row):
        """The first parent's closest evaluation, independent of performance comparisons."""
        if row["kind"] == "legacy":
            return row["id"]
        match = self.store.one("""WITH RECURSIVE lineage(id,depth) AS (
            SELECT ?,0 UNION ALL SELECT v.parent_id,l.depth+1 FROM source_versions v
            JOIN lineage l ON v.id=l.id WHERE v.ticket_id=? AND v.parent_id IS NOT NULL),
        receipts AS (
            SELECT r.id,l.depth,r.rowid AS position FROM runs r
            JOIN lineage l ON coalesce(json_extract(r.manifest,'$.version_id'),r.id)=l.id
            WHERE r.ticket_id=? AND r.status NOT IN ('running','stale')
            UNION ALL
            SELECT r.id,l.depth,r.rowid FROM lineage l JOIN source_versions v ON v.id=l.id
            JOIN json_each(v.metadata,'$.reused_run_ids') ref JOIN runs r ON r.id=ref.value
            WHERE r.ticket_id=? AND r.source_hash=v.source_hash AND r.status NOT IN ('running','stale'))
        SELECT id FROM receipts ORDER BY depth,position LIMIT 1""",
                               (row["id"], self.ticket_id, self.ticket_id, self.ticket_id))
        return match and match["id"]

    def prepare_return(self, owner, result):
        expected = result.get("source_hash")
        if not expected or result.get("pending"):
            return None
        head = self.head(owner["id"])
        if head and self.store.one("SELECT 1 FROM source_versions WHERE ticket_id=? AND id=? AND source_hash=?",
                                    (self.ticket_id, head, expected)):
            return head, (expected, None)
        try:
            root = self.board.root(owner["id"])
            entries = manifest(root)
            if source_identity(entries) == expected:
                return head, self.capture(root, entries, head)
        except (ValueError, OSError):
            # Never pin a damaged or out-of-scope tree as a valid checkpoint.
            pass
        result["version_unavailable"] = True
        return None

    def capture(self, root, entries, parent):
        """Hash once, store only authorized files. Do not retain generated scratch or protected material."""
        self.grant.validate_overlay(entries, self.contract)
        identity = source_identity(entries)
        if parent and self.store.one("SELECT 1 FROM source_versions WHERE ticket_id=? AND id=? AND source_hash=?",
                                     (self.ticket_id, parent, identity)):
            return identity, None
        files = {}
        for name, entry in entries.items():
            if self.board.cancel.is_set():
                raise InterruptedError("Saving version cancelled")
            if self.contract.allows(name):
                obj = self.store.put_object(safe_path(root, name), expected_hash=entry["hash"])
                files[name] = {**entry, **obj}
        return identity, files

    def commit(self, db, captured, parent, work_id, kind, metadata=None):
        identity, files = captured
        if files is None:
            if not metadata:
                return parent
            files = self.get(parent)["files"]
        return _insert(db, self.ticket_id, self.board.cut, work_id, kind, identity, files, parent, metadata=metadata)

    def _validate_source(self, row):
        # An old snapshot never confers permission to run with an old contract.
        if not self.board.accepts_files(row["input_cut"]) and row["id"] not in self._anchors().values():
            raise ToolProblem("superseded_version", "New instructions superseded this draft.",
                              "Inspect the saved files with read_version and apply relevant changes to a current draft.")

    def checkout(self, row, directory):
        """Construct a fresh private work tree. Never restore over a live writer."""
        self._validate_source(row)
        baseline = self.board.directory.parent / "baseline"
        directory.mkdir(parents=True)
        for name, obj in self.grant.trusted_execution_manifest.items():
            if self.board.cancel.is_set():
                raise InterruptedError("Checkout cancelled")
            path = safe_path(directory, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(safe_path(baseline, name), path)
        for name, obj in row["files"].items():
            if self.board.cancel.is_set():
                raise InterruptedError("Checkout cancelled")
            path = safe_path(directory, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() or not self.store.verify_object(obj["hash"], obj["size"]):
                raise _damaged_file(name)
            shutil.copyfile(self.store.object_path(obj["hash"]), path)
            if os.name != "nt":
                path.chmod(0o600 | obj["mode"])
        entries = manifest(directory)
        self.grant.validate_overlay(entries, self.contract)
        if source_identity(entries) != row["source_hash"]:
            raise _version_error()
        return entries

    def save(self, owner, note=None, adapted_from=None):
        if note is not None and not isinstance(note, str):
            raise ToolProblem("invalid_note", "Expected a short note.", "Omit note or supply plain text.")
        metadata = {}
        if note and note.strip():
            metadata["note"] = brief(note.strip(), redact=self.board.runtime._redact, limit=360)
        if adapted_from:
            if not isinstance(adapted_from, list):
                raise ToolProblem("invalid_sources", "Provide version IDs as a list.", "Omit adapted_from or use read_version.")
            metadata["adapted_from"] = list(dict.fromkeys(self.get(v)["id"] for v in adapted_from))
        root = self.board.root(owner["id"])
        parent = self.head(owner["id"])
        captured = self.capture(root, manifest(root), parent)
        with self.store.transaction() as db:
            self.board.active(db, owner)
            version = self.commit(db, captured, parent, owner["id"], "checkpoint", metadata)
            _set_head(db, owner["id"], version)
        if version != parent:
            self.board.notify()
        return {"version_id": version, "source_hash": captured[0], "reused": version == parent}

    def combine(self, owner, left, right, paths=None, base=None):
        left, right = self.get(left), self.get(right)
        self._validate_source(left)
        self._validate_source(right)
        a, b = left["id"], right["id"]
        graph = {r["id"]: [p for p in (r["parent_id"], r["merge_parent_id"]) if p]
                 for r in self.store.query("SELECT id,parent_id,merge_parent_id FROM source_versions WHERE ticket_id=?",
                                           (self.ticket_id,))}
        graph.setdefault(a, [])
        graph.setdefault(b, [])
        bases = merge_bases(graph, a, b)
        if not bases:
            raise ToolProblem("no_merge_base", "The versions have no known common ancestor.",
                              "Read both versions. Adapt the desired changes in a new draft and save with adapted_from.")
        chosen = self.get(base)["id"] if base is not None else next(iter(bases)) if len(bases) == 1 else None
        if chosen not in bases:
            raise ToolProblem("merge_base_required", "Choose one of the nearest common ancestors.",
                              "Inspect the candidates with read_version and pass its version_id as base.",
                              candidates=sorted(bases))
        ancestor = self.get(chosen)
        if paths is not None:
            available = {p for p in right["files"].keys() | ancestor["files"].keys()
                         if right["files"].get(p) != ancestor["files"].get(p)}
            if not isinstance(paths, list) or not paths or any(not isinstance(p, str) or p not in available for p in paths):
                raise ToolProblem("invalid_merge_paths", "Select file paths changed by the right side.",
                                  "Use read_version(version_id=right, compare_to=base) for the exact paths.",
                                  base=chosen)
            paths = sorted(set(paths))
        if chosen == b or (chosen == a and paths is None):
            result = left if chosen == b else right
            return {"version_id": result["id"], "source_hash": result["source_hash"], "base": chosen,
                    "reused": True, "draft_changed": False}
        merged, conflicts = merge_manifests(self.store, ancestor["files"], left["files"], right["files"],
                                            paths=paths, cancel=self.board.cancel.is_set)
        if conflicts:
            raise ToolProblem("merge_conflict", "No combination was published. Both versions are intact.",
                              "Use read_version on the conflicting paths. Select independent paths or work from one "
                              "side with assign_work(from_version=...) and save a manual resolution with adapted_from.",
                              base=chosen, left=a, right=b, conflicts=conflicts[:8], total=len(conflicts),
                              execution_state="not_run")
        source_hash = self._identity(merged)
        for name, entry in merged.items():
            if self.board.cancel.is_set():
                raise InterruptedError("Version merge cancelled")
            if not self.store.verify_object(entry["hash"], entry["size"]):
                raise _damaged_file(name)
        # A partial pick cannot make all other changes on that branch ancestors.
        metadata = {"base": chosen}
        if paths is not None:
            metadata.update(picked_from=b, paths=paths)
        with self.store.transaction() as db:
            self.board.active(db, owner)
            self.ensure_saved(db, left)
            self.ensure_saved(db, right)
            version = _insert(db, self.ticket_id, self.board.cut, owner["id"], "merge" if paths is None else "pick",
                              source_hash, merged, a, merge_parent=b if paths is None else None, metadata=metadata)
        self.board.notify()
        return {"version_id": version, "source_hash": source_hash, "base": chosen, "draft_changed": False,
                "evaluated": False, "parents": [a, b] if paths is None else [a]}
