"""Merge source manifests by path without checking out project files."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def find_git():
    name = "git.exe" if os.name == "nt" else "git"
    for directory in os.get_exec_path():
        candidate = Path(directory) / name
        if candidate.is_absolute() and (git := shutil.which(str(candidate))):
            return git
    return None


def _is_text(data):
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _merge_text(base, left, right):
    if not all(_is_text(content) for content in (base, left, right)):
        return None, "binary_conflict"
    git = find_git()
    if git is None:
        return None, "git_unavailable"

    names = ("left", "base", "right")
    # Git settings in the parent process may point at a user's repository.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    try:
        with tempfile.TemporaryDirectory(prefix="ascendfirst-merge-") as temporary:
            root = Path(temporary).resolve()
            for name, content in zip(names, (left, base, right)):
                (root / name).write_bytes(content)
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                       GIT_CONFIG_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=str(root.parent))
            result = subprocess.run(
                (git, "merge-file", "--stdout", "--diff3", *names), cwd=root, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30,
            )
    except (OSError, subprocess.TimeoutExpired):
        return None, "git_merge_failed"
    if result.returncode == 0:
        return result.stdout, None
    if 1 <= result.returncode <= 127:
        return None, "content_conflict"
    return None, "git_merge_failed"


def _merge_entry(store, base, left, right):
    if left == right:
        return left, None
    if left == base:
        return right, None
    if left is None or right is None:
        return None, "delete_modify"
    if base is None:
        return None, "mode_conflict" if left["hash"] == right["hash"] else "add_add"

    if left["mode"] == base["mode"]:
        mode = right["mode"]
    elif right["mode"] in (base["mode"], left["mode"]):
        mode = left["mode"]
    else:
        return None, "mode_conflict"

    if left["hash"] in (base["hash"], right["hash"]):
        entry = right
    elif right["hash"] == base["hash"]:
        entry = left
    else:
        content, reason = _merge_text(*(store.read_object(entry["hash"]) for entry in (base, left, right)))
        if reason:
            return None, reason
        # Keep the new bytes private until all paths have been reconciled.
        # Existing blobs are already shared and need no extra copy.
        entry = {"merged_content": content}
    return {**entry, "mode": mode}, None


def _path_conflicts(manifest, added):
    if not added:
        return set()
    filenames = {}
    directories = {}
    for path in manifest:
        filenames.setdefault(path.casefold(), []).append(path)
        parent = path.rpartition("/")[0]
        while parent:
            directories.setdefault(parent.casefold(), {}).setdefault(parent, []).append(path)
            parent = parent.rpartition("/")[0]

    conflicts = set()

    def record(paths, reason):
        if added.intersection(paths):
            conflicts.update((path, reason) for path in paths)

    for key, paths in filenames.items():
        if len(paths) > 1:
            record(paths, "path_collision")
        if key in directories:
            record(paths + [path for children in directories[key].values() for path in children],
                   "path_prefix_conflict")
    for spellings in directories.values():
        if len(spellings) > 1:
            record([path for children in spellings.values() for path in children], "path_collision")
    return conflicts


def merge_manifests(store, base, left, right, *, paths=None, cancel=None):
    """Apply changes from right onto left using base as the common ancestor.

    A path selection names complete relative file paths. Conflicts leave the
    left entry in place. The result can be published only with no conflicts.
    """
    merged = {path: entry.copy() for path, entry in left.items()}
    conflicts = set()
    selected = base.keys() | right.keys() if paths is None else set(paths)
    for path in sorted(selected):
        if cancel and cancel():
            raise InterruptedError("Version merge cancelled")
        ancestor, incoming = base.get(path), right.get(path)
        if ancestor == incoming:
            continue
        entry, reason = _merge_entry(store, ancestor, left.get(path), incoming)
        if reason:
            conflicts.add((path, reason))
        elif entry is None:
            merged.pop(path, None)
        else:
            merged[path] = entry.copy()

    added = merged.keys() - left.keys()
    structural = _path_conflicts(merged, added)
    for path, _ in structural:
        if path in added:
            merged.pop(path, None)
    conflicts.update(structural)
    for path, entry in merged.items():
        if "merged_content" in entry:
            merged[path] = (left[path].copy() if conflicts else
                            {**store.put_object(entry["merged_content"]), "mode": entry["mode"]})
    return merged, [{"path": path, "reason": reason} for path, reason in sorted(conflicts)]
