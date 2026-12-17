"""An isolated CLI workspace for one temporary Coder delegation."""

import hashlib
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .actions import MODEL_PERMISSION_REASON
from .agent import atomic_text
from .codex_draft import (_apply, _conflict, _delta, _directory_identity, _entry, _owned_directory, _private, _retained,
                          _scan, _stage)
from .feedback import ToolProblem


class AssistDraft:
    """Quiesce Codex before syncing; host file tools remain usable between syncs."""

    def __init__(self, coder, loop):
        if coder.caller_role != "main_chat":
            raise PermissionError("Only a main chat Coder can use an assistance draft")
        self.coder, self.loop = coder, loop
        self.root = None
        self.runtime = coder.runtime

    def _check(self):
        if self.runtime._closed or self.coder.cancel():
            raise InterruptedError("The temporary delegation was interrupted")
        self.coder._check_material_project()
        if self.runtime._chat_active != self._turn:
            raise InterruptedError("The originating main chat turn changed")
        if self.root is not None and _directory_identity(self.root) != self._copy_identity:
            raise _conflict("The Codex workspace directory was replaced.")

    @contextmanager
    def _source(self):
        self._check()
        root = self.coder.material_root or self.runtime.default_root()
        if root != self.runtime.default_workspace and self.coder.material_project is None and not self.runtime.store.one(
                "SELECT 1 FROM projects WHERE root=? AND archived=0", (str(root),)):
            raise PermissionError("Select a registered project before starting an experiment.")
        with self.runtime._command_copy(root, create=True) as source:
            self._check()
            yield source

    def _snapshot(self, source):
        identity = source, _directory_identity(source)
        entries = _scan(source, omit=lambda name: _private(name) or source / name == self.runtime.state_dir,
                        cancel=self.coder.cancel)
        return identity, entries

    def __enter__(self):
        if self.root is not None:
            raise RuntimeError("The Codex workspace is already open")
        self._turn = self.runtime._chat_active
        base = Path(tempfile.gettempdir()).resolve(strict=True)
        if any(base.is_relative_to(path) for path in (self.coder.material_root, self.runtime.state_dir) if path):
            raise _conflict("A system temporary directory outside the project and private state is required.")
        with self._source() as source:
            self._identity, self._baseline = self._snapshot(source)
            self._workspace = _owned_directory(base, "ascendfirst-assist")
            self.root, self._copy_identity = self._workspace.__enter__()
            try:
                _stage(source, self.root, self._baseline)
                self._check()
                if (self._identity, self._baseline) != self._snapshot(source):
                    raise _conflict("The temporary Coder's original files changed while opening the workspace.")
            except BaseException:
                self.__exit__(None, None, None)
                raise
        return self

    def __exit__(self, *exc):
        self.root = None
        return self._workspace.__exit__(*exc)

    def _changes(self, source, *, check_source=True):
        candidate = _scan(self.root, cancel=self.coder.cancel)
        changed = _delta(self._baseline, candidate)
        if deleted := sorted(self._baseline.keys() - candidate.keys()):
            raise ToolProblem("codex_assist_delete", "Temporary assistance cannot delete files: " + ", ".join(deleted),
                              "Restore the original paths before syncing.", paths=deleted, execution_state="not_run")
        if private := sorted(name for name in changed if _private(name)):
            raise _conflict("Temporary assistance cannot write private files: " + ", ".join(private), paths=private)
        edits, ignored = {}, []
        for name in sorted(changed):
            previous = self._baseline.get(name)
            if check_source and previous is None and os.path.lexists(source / name):
                raise _conflict(f"The destination is already occupied: {name}")
            proposed = self._read(self.root / name, candidate[name]["hash"])
            try:
                content = proposed.decode("utf-8")
                original = ""
                if check_source and previous is not None:
                    original = self._read(source / name, previous["hash"]).decode("utf-8")
            except UnicodeDecodeError:
                content, original = None, None
            if content is None or "\0" in content or "\0" in original:
                if previous is not None:
                    raise _conflict(f"Temporary assistance can only edit UTF-8 text files: {name}")
                ignored.append(name)
                continue
            if candidate[name]["mode"] != (previous["mode"] if previous else 0):
                raise _conflict(f"Temporary assistance cannot change file execution permissions: {name}")
            edits[name] = content
        return edits, candidate, ignored

    @staticmethod
    def _read(path, expected_hash):
        if path.resolve(strict=True) != path:
            raise _conflict(f"The file was replaced with a link: {path.name}")
        expected = _entry(path)
        with path.open("rb") as stream:
            if not os.path.samestat(expected, os.fstat(stream.fileno())):
                raise _conflict(f"The file was replaced while opening it: {path.name}")
            content = stream.read()
        if hashlib.sha256(content).hexdigest() != expected_hash:
            raise _conflict(f"The file changed while reading it: {path.name}")
        return content

    def _apply_copy(self, source, edits, expected):
        # Keep the command-copy lease held through publication. The ordinary write tool
        # takes the same non-reentrant lease, so use its UTF-8 writer inside this lease.
        with _owned_directory(source.parent, "assist-import", retain=_retained) as (staging, _):
            incoming, backup = staging / "incoming", staging / "backup"
            incoming.mkdir()
            backup.mkdir()
            for name, content in edits.items():
                atomic_text(incoming / name, content)
                if name in self._baseline:
                    shutil.copymode(source / name, incoming / name)
            self._check()
            if self._snapshot(source) != (self._identity, self._baseline):
                raise _conflict("The command copy changed before publishing the assistance edits.")
            with _apply(source, set(edits), self._baseline, incoming, backup):
                self._check()
                if self._snapshot(source) != (self._identity, expected):
                    raise _conflict("The command copy did not match the staged assistance edits.")

    def _edit_default(self, name, content):
        # A native file edit has no structured tool argument for the approval subject.
        if MODEL_PERMISSION_REASON.get() != "":
            return self.coder._edit(name, content=content)
        token = MODEL_PERMISSION_REASON.set("将临时编排器修改的文本保存到默认工作区。")
        try:
            return self.coder._edit(name, content=content)
        finally:
            MODEL_PERMISSION_REASON.reset(token)

    def sync(self):
        """Return applied paths and any existing default-workspace approval objects."""
        if self.root is None:
            raise RuntimeError("The Codex workspace is closed")
        with self._source() as source:
            if self._snapshot(source) != (self._identity, self._baseline):
                raise _conflict("The original files changed while Codex was working.")
            edits, candidate, ignored = self._changes(source)
            receipt = {"added": [], "modified": [], "ignored": ignored, "approvals": []}
            if not edits:
                return receipt

            def record(name):
                receipt["modified" if name in self._baseline else "added"].append(name)
                self.loop.copy_files[name] = None
                self._baseline[name] = candidate[name]

            if source == self.runtime.default_workspace:
                for name, content in edits.items():
                    self._check()
                    result = self._edit_default(name, content)
                    if approval := result.get("approval"):
                        receipt["approvals"].append(approval)
                    elif result.get("changed"):
                        record(name)
            else:
                self._apply_copy(source, edits, {**self._baseline, **{name: candidate[name] for name in edits}})
                for name in edits:
                    record(name)
            return receipt

    def refresh(self):
        """Refresh from an explicit host edit without replacing pending CLI text."""
        if self.root is None:
            raise RuntimeError("The Codex workspace is closed")
        with self._source() as source:
            identity, host = self._snapshot(source)
            if identity != self._identity:
                raise _conflict("The original temporary Coder directory was replaced.")
            edits, candidate, _ = self._changes(source, check_source=False)
            if edits:
                raise _conflict("Sync the pending Codex changes before refreshing the workspace.")
            changed = _delta(self._baseline, host)
            if changed & (candidate.keys() - self._baseline.keys()):
                raise _conflict("A local Codex output already occupies a refreshed source path.")
            if changed:
                with _owned_directory(self.root.parent, "assist-refresh", retain=_retained) as (staging, _):
                    incoming, backup = staging / "incoming", staging / "backup"
                    incoming.mkdir()
                    backup.mkdir()
                    _stage(source, incoming, {name: host[name] for name in changed & host.keys()})
                    with _apply(self.root, changed, self._baseline, incoming, backup):
                        self._check()
                        if self._snapshot(source) != (identity, host):
                            raise _conflict("The original files changed before the workspace was refreshed.")
            self._baseline = host
