"""A disposable native workspace backed by a claim's existing source draft."""

import hashlib
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from .agent import private_work_file as _private, project_text
from .eval import manifest, relative_path
from .feedback import ToolProblem


_WINDOWS_RESERVED = getattr(os.path, "isreserved", None)


def _conflict(message, **details):
    return ToolProblem("codex_draft_conflict", message,
                       "Review the current work draft before resuming Codex.", execution_state="not_run", **details)


def _entry(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise _conflict(f"Unsupported link or special file in the draft: {path.name}")
    return info


def _directory_identity(path):
    info = _entry(path)
    if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
        raise _conflict("The expected draft directory is unavailable.")
    return info.st_dev, info.st_ino


@contextmanager
def _owned_directory(parent, prefix, *, retain=None):
    # On Windows, the default inherited ACL permits the Codex sandbox token to enter.
    directory = parent / f"{prefix}-{uuid4().hex}"
    directory.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    identity = _directory_identity(directory)
    try:
        yield directory, identity
    finally:
        try:
            same_directory = _directory_identity(directory) == identity
        except (OSError, ToolProblem):
            same_directory = False
        # rmtree does not follow symlinks or Windows junctions.
        if same_directory and not (retain and retain(directory)):
            shutil.rmtree(directory, onerror=_remove_readonly)


def _remove_readonly(function, name, error):
    path = Path(name)
    if os.name == "nt" and isinstance(error[1], PermissionError) and not _entry(path).st_mode & stat.S_IWRITE:
        path.chmod(stat.S_IWRITE | stat.S_IREAD)
        function(name)
    else:
        raise error[1]


def _signature(path, info):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened):
            raise _conflict(f"The draft file was replaced while reading: {path.name}")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        final = os.fstat(stream.fileno())
    if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
            final.st_size, final.st_mtime_ns, final.st_ctime_ns):
        raise _conflict(f"The draft file changed while reading: {path.name}")
    return {"hash": digest.hexdigest(), "mode": 0 if os.name == "nt" else opened.st_mode & 0o111}


def _scan(root, *, omit=None, cancel=None):
    def fail(error):
        raise error

    entries = {}
    for folder, directories, names in os.walk(root, onerror=fail):
        if cancel and cancel():
            raise InterruptedError("The work claim was interrupted while reading the draft")
        for leaf in directories + names:
            path = Path(folder) / leaf
            name = path.relative_to(root).as_posix()
            if omit and omit(name):
                if leaf in directories:
                    directories.remove(leaf)
                continue
            reserved = os.name == "nt" and (_WINDOWS_RESERVED(name) if _WINDOWS_RESERVED else
                                             PureWindowsPath(name).is_reserved())
            if not relative_path(name) or leaf.endswith((".", " ")) or reserved:
                raise _conflict(f"Invalid draft path: {name}")
            info = _entry(path)
            if stat.S_ISREG(info.st_mode):
                entries[name] = _signature(path, info)
    return entries


def _delta(before, after):
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


def _stage(source, destination, entries):
    for name in entries:
        original = source / name
        if original.resolve(strict=True) != original or not stat.S_ISREG(_entry(original).st_mode):
            raise _conflict(f"The draft file was replaced before staging: {name}")
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target, follow_symlinks=False)
        if not stat.S_ISREG(_entry(target).st_mode):
            raise _conflict(f"The staged draft entry is not a regular file: {name}")
        if os.name != "nt":
            target.chmod(0o600 | entries[name]["mode"])
    if manifest(destination) != entries:
        raise _conflict("The source changed while preparing the file updates.")


@contextmanager
def _apply(target, changes, before, incoming, backup):
    """Publish only the changed files, restoring the original files on failure."""
    undo = []

    def remove_directory(folder, identity):
        if _directory_identity(folder) != identity:
            raise _conflict(f"The destination directory was replaced: {folder.name}")
        folder.rmdir()

    def restore_directory(folder):
        _directory_identity(folder.parent)
        folder.mkdir()

    def make_parents(folder):
        if folder == target:
            _directory_identity(target)
            return
        make_parents(folder.parent)
        if not os.path.lexists(folder):
            folder.mkdir()
            identity = _directory_identity(folder)
            undo.append(lambda folder=folder, identity=identity: remove_directory(folder, identity))
        else:
            _directory_identity(folder)

    def publish(source, path):
        if os.name == "nt":
            source.rename(path)
        else:
            os.link(source, path)

    def restore(saved, path):
        if path.resolve() != path:
            raise OSError(f"Cannot restore a replaced path: {path.name}")
        publish(saved, path)
        if os.name != "nt":
            saved.unlink()

    def remove_published(path, identity, signature):
        info = _entry(path)
        if path.resolve(strict=True) != path or not os.path.samestat(info, identity) or _signature(path, info) != signature:
            raise OSError(f"Cannot remove a newer file: {path.name}")
        path.unlink()

    try:
        for name in sorted(changes & before.keys()):
            path = target / name
            if path.resolve(strict=True) != path or _signature(path, _entry(path)) != before[name]:
                raise _conflict(f"The destination changed before publishing: {name}")
            saved = backup / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            path.rename(saved)
            undo.append(lambda saved=saved, path=path: restore(saved, path))
            if _signature(saved, _entry(saved)) != before[name]:
                raise _conflict(f"The destination changed before publishing: {name}")
        for name in sorted(changes):
            source, path = incoming / name, target / name
            if not source.is_file():
                continue
            make_parents(path.parent)
            if os.path.lexists(path) and stat.S_ISDIR(_entry(path).st_mode):
                path.rmdir()
                undo.append(lambda path=path: restore_directory(path))
            info = _entry(source)
            signature = _signature(source, info)
            # Fail on a racing destination instead of replacing it.
            publish(source, path)
            undo.append(lambda path=path, info=info, signature=signature: remove_published(path, info, signature))
            if os.name != "nt":
                source.unlink()
        yield
    except BaseException:
        failure = None
        for reverse_change in reversed(undo):
            try:
                reverse_change()
            except (OSError, ToolProblem) as error:
                failure = error
        if failure is not None:
            (backup.parent / "recovery-required").touch()
            raise ToolProblem("codex_draft_recovery", "Rollback was interrupted. Original files were retained in staging.",
                              "Inspect the live draft and its retained backup before resuming.",
                              execution_state="unknown") from failure
        raise


def _retained(directory):
    return (directory / "recovery-required").exists()


class CodexDraft:
    """Expose source in a separate directory. The host must quiesce Codex before syncing."""

    def __init__(self, actor):
        self.actor = actor
        self.root = None

    def _check(self):
        actor = self.actor
        if actor.runtime._closed or (actor.root, actor.claim, actor.generation) != self._owner:
            raise InterruptedError("The work claim changed")
        ticket = actor._active()
        if _directory_identity(actor.root) != self._live_identity:
            raise _conflict("The live draft directory was replaced.")
        if self.root is not None and _directory_identity(self.root) != self._copy_identity:
            raise _conflict("The Codex workspace directory was replaced.")
        return ticket.get("version"), actor.board.versions.head(actor.work_id)

    def _host(self):
        actor = self.actor
        entries = _scan(actor.root, omit=_private, cancel=actor._interrupted)
        for name in actor.grant.trusted_execution_manifest:
            if _private(name):
                path = actor.root / name
                try:
                    if path.resolve(strict=True) != path:
                        raise _conflict(f"A protected path was replaced with a link: {name}")
                    info = _entry(path)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    entries[name] = _signature(path, info)
        actor.grant.validate_overlay(entries, actor.contract)
        return entries

    def _visible(self, entries):
        actor = self.actor
        visible = {}
        for name, value in entries.items():
            if _private(name):
                continue
            parts = tuple(os.path.normcase(part) for part in name.split("/"))
            if any(parts[:len(prefix)] == prefix for prefix in actor.contract.trusted):
                try:
                    text, projected = project_text(actor.root / name)
                except UnicodeDecodeError:
                    continue
                if projected or actor.runtime._redact(text) != text:
                    continue
            visible[name] = value
        return visible

    def __enter__(self):
        if self.root is not None:
            raise RuntimeError("The Codex draft is already open")
        actor = self.actor
        temporary = Path(tempfile.gettempdir()).resolve(strict=True)
        if any(temporary.is_relative_to(root) for root in (actor.root, actor.contract.root, actor.runtime.state_dir)):
            raise _conflict("A system temporary directory outside the live project and workspace state is required.")
        with actor.runtime._condition:
            self._owner = actor.root, actor.claim, actor.generation
            self._live_identity = _directory_identity(actor.root)
            version = self._check()
            if not actor.read_only:
                actor._write_access()
            self._host_entries = self._host()
            self._baseline = self._visible(self._host_entries)
            self._workspace = _owned_directory(temporary, "ascendfirst-codex")
            self.root, self._copy_identity = self._workspace.__enter__()
            try:
                _stage(actor.root, self.root, self._baseline)
                if self._check() != version or self._host() != self._host_entries:
                    raise _conflict("The live draft changed while opening the Codex workspace.")
                self._version = version
            except BaseException:
                self.__exit__(None, None, None)
                raise
        return self

    def __exit__(self, *exc):
        self.root = None
        return self._workspace.__exit__(*exc)

    def _changes(self):
        actor = self.actor

        def allowed(name):
            return (not actor.read_only and not _private(name) and name not in actor.grant.trusted_execution_manifest
                    and actor.contract.allows(name))

        omitted = (self._host_entries.keys() - self._baseline.keys()) | {
            name for name in actor.grant.source_manifest if _private(name)}
        candidate = _scan(self.root, cancel=actor._interrupted)
        changed = _delta(self._baseline, candidate)
        protected = sorted(name for name in changed if name in omitted or name in self._baseline and not allowed(name))
        if protected:
            raise ToolProblem("codex_protected_files", "Codex changed protected draft files: " + ", ".join(protected),
                              "Restore the listed files in the Codex workspace before syncing.", paths=protected,
                              execution_state="not_run")
        authorized = {name for name in changed if allowed(name)}
        removed = {(self._baseline[name]["hash"], self._baseline[name]["mode"])
                   for name in authorized - candidate.keys()}
        moved_outside = sorted(name for name in changed - authorized if name not in self._baseline
                               and (candidate[name]["hash"], candidate[name]["mode"]) in removed)
        if moved_outside:
            raise _conflict("A source file was moved outside the write grant: " + ", ".join(moved_outside),
                            paths=moved_outside)
        return authorized, candidate, sorted(changed - authorized)

    def sync(self):
        """Import an authorized batch and leave version publication to the host."""
        if self.root is None:
            raise RuntimeError("The Codex draft is closed")
        actor = self.actor
        with actor.runtime._condition, actor.runtime.store.transaction():
            if self._check() != self._version or self._host() != self._host_entries:
                raise _conflict("The live draft or its source version changed after Codex opened it.")
            changed, candidate, ignored = self._changes()
            receipt = {"added": sorted(changed - self._baseline.keys()),
                       "modified": sorted(changed & self._baseline.keys() & candidate.keys()),
                       "deleted": sorted(changed - candidate.keys()), "ignored": ignored}
            if not changed:
                return receipt
            actor._write_access()
            for name in sorted(changed):
                actor._writable_path(name)
            selected = {name: candidate[name] for name in changed & candidate.keys()}
            expected = {name: value for name, value in self._host_entries.items() if name not in changed}
            expected.update(selected)
            with _owned_directory(actor.root.parent, "codex-import", retain=_retained) as (staging, _):
                incoming, backup = staging / "incoming", staging / "backup"
                incoming.mkdir()
                backup.mkdir()
                _stage(self.root, incoming, selected)
                if self._check() != self._version or self._host() != self._host_entries:
                    raise _conflict("The live draft changed before publishing the Codex updates.")
                with _apply(actor.root, changed, self._host_entries, incoming, backup):
                    if self._check() != self._version or self._host() != expected:
                        raise _conflict("The Codex updates could not be verified against the live draft.")
            self._host_entries = expected
            self._baseline = {name: value for name, value in self._baseline.items() if name not in changed}
            self._baseline.update(selected)
            return receipt

    def refresh(self):
        """Import a host tool's new source state into a synchronized Codex workspace."""
        if self.root is None:
            raise RuntimeError("The Codex draft is closed")
        actor = self.actor
        with actor.runtime._condition, actor.runtime.store.transaction():
            version = self._check()
            pending, candidate, _ = self._changes()
            if pending:
                raise _conflict("Sync the pending Codex source changes before refreshing the workspace.")
            host = self._host()
            visible = self._visible(host)
            changed = _delta(self._baseline, visible)
            if changed & (candidate.keys() - self._baseline.keys()):
                raise _conflict("A local Codex output already occupies a new source path.")
            if changed:
                with _owned_directory(self.root.parent, "codex-refresh", retain=_retained) as (staging, _):
                    incoming, backup = staging / "incoming", staging / "backup"
                    incoming.mkdir()
                    backup.mkdir()
                    _stage(actor.root, incoming, {name: visible[name] for name in changed & visible.keys()})
                    with _apply(self.root, changed, self._baseline, incoming, backup):
                        if self._check() != version or self._host() != host:
                            raise _conflict("The live draft changed before the Codex workspace was refreshed.")
            self._host_entries, self._baseline, self._version = host, visible, version
