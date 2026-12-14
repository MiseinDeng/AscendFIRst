"""Bounded SDK header search shared by the local and SSH tools."""

import hashlib
import json
import os
import platform
import re
import stat
import sys
from itertools import islice
from pathlib import Path


SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*){0,4}\Z")
VERSION = re.compile(r"\d+\.\d+(?:\.[0-9x]+)?(?:[-.]?(?:beta|rc)[-.]?\d+)?\Z", re.I)
BASES = ("/usr/local/Ascend", "/opt/Ascend", "/usr/local/ascend", "/opt/ascend")
FAMILY = r"(?:cann|ascend-toolkit)"
RELEASE_DIRECTORY = r"[0-9][A-Za-z0-9._+\-]{0,39}"
METADATA = ("share/info/runtime/version.info", "runtime/version.info", "compiler/version.info", "opp/version.info", "version.info")
PUBLIC_METADATA = (*METADATA, "share/info/asc-devkit/version.info")
INCLUDE = ("include/ascendc", "inc/ascendc", "compiler/tikcpp/tikcfw")
PUBLIC_INCLUDE = ("asc/include", *INCLUDE[:2], "compiler/tikcpp/tikcfw/include", "compiler/tikcpp/tikcfw/interface",
                  "tikcpp/tikcfw/include", "tikcpp/tikcfw/interface", "include/acl", "include/aclnn", "include/aclnnop")
HEADER = re.compile(r"[A-Za-z0-9_./+-]+\Z")
DECLARATION = re.compile(r"[A-Za-z_]\w*(?:[\w:<>,*&\[\] \t]+)?[ \t]+(?:[A-Za-z_]\w*::)*\Z", re.ASCII)
COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


def _read(path, limit, *, public=False):
    try:
        info = path.lstat()
        if path.resolve() != path or not stat.S_ISREG(info.st_mode) or (public and info.st_nlink != 1):
            return b""
        with path.open("rb") as source:
            opened = os.fstat(source.fileno())
            if (info.st_dev, info.st_ino) == (opened.st_dev, opened.st_ino):
                return source.read(limit)
    except (OSError, RuntimeError, ValueError):
        pass
    return b""


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _inside_sdk(path, root):
    try:
        actual = path.resolve(strict=True)
        return actual if actual.is_relative_to(root) else None
    except (OSError, RuntimeError, ValueError):
        return None


def public_metadata_path(relative):
    native = re.sub(r"^[A-Za-z0-9_]+-linux/", "", relative)
    return native in PUBLIC_METADATA or (native != relative and native == "ascend_toolkit_install.info")


def metadata(root, *, public=False):
    machine = platform.machine()
    candidates = (*PUBLIC_METADATA, f"{machine}-linux/ascend_toolkit_install.info") if public else METADATA
    for relative in candidates:
        path = _inside_sdk(root / relative, root) if public else root / relative
        if path is None or (public and not public_metadata_path(path.relative_to(root).as_posix())):
            continue
        data = _read(path, 16 * 1024 if public else 8192, public=public)
        match = re.search(rb"^\s*version\s*=\s*([A-Za-z0-9.+-]+)\s*$", data, re.M | re.I)
        if match and VERSION.fullmatch(version := match[1].decode("ascii")):
            return {"version": version, "metadata": relative, "metadata_sha256": _sha(data)}
    return {}


def _headers(root, public):
    includes = INCLUDE
    walked, found = set(), set()
    if public:
        arch = platform.machine()
        includes = (*PUBLIC_INCLUDE, *(f"{arch}-linux/{item}" for item in PUBLIC_INCLUDE))
        includes = (*(f"{item}/basic_api" for item in includes), *includes)
    for relative in includes:
        directory = root / relative
        if public:
            directory = _inside_sdk(directory, root)
            if directory is None or not _public_tree(directory.relative_to(root).as_posix()):
                continue
        if directory in walked or directory.resolve() != directory or not directory.is_dir():
            continue
        for folder, names, files in islice(os.walk(directory), 180):
            parent = Path(folder)
            if parent in walked:
                names[:] = []
                continue
            walked.add(parent)
            names[:] = sorted(name for name in names if (parent / name).resolve() == parent / name)
            for name in sorted(files):
                if Path(name).suffix.lower() not in {".h", ".hpp", ".inl"}:
                    continue
                path = _inside_sdk(parent / name, root) if public else parent / name
                if path is not None and path not in found:
                    found.add(path)
                    yield path


def _declaration(line, match):
    prefix = line[:match.start()].lstrip()
    if (len(prefix) > 200 or not DECLARATION.fullmatch(prefix) or prefix.split()[0] in
            {"return", "co_return", "throw", "if", "else", "case", "while", "switch", "for"}):
        return None
    # Return the first line of the declaration. Inline definitions may put
    # their bodies on that line, so stop before the first opening brace.
    declaration = re.split(r"\{|(?<=;)", line.strip(), maxsplit=1)[0]
    if '"' in declaration or "'" in declaration:
        return None
    return re.sub(r"[ \t]+", " ", declaration.rstrip())


def _public_tree(relative):
    unqualified = re.sub(r"^[A-Za-z0-9_]*-linux/", "", relative)
    return any(unqualified == include or unqualified.startswith(include + "/") for include in PUBLIC_INCLUDE)


def public_header_path(relative):
    if not HEADER.fullmatch(relative) or len(relative) > 250 or ".." in relative.split("/"):
        return False
    return Path(relative).suffix.lower() in {".h", ".hpp", ".inl"} and _public_tree(relative)


def search(root, symbol, *, public=False):
    match = re.compile(r"\b" + re.escape(symbol.rsplit("::", 1)[-1]) + r"\s*\(")
    inspected, size, hits = 0, 0, []
    for header in _headers(root, public):
        if inspected >= 400 or size >= 24 * 1024 * 1024 or len(hits) >= 8:
            break
        relative = header.relative_to(root).as_posix()
        if public and not public_header_path(relative):
            continue
        inspected += 1
        raw = _read(header, 512 * 1024 + 1, public=public)
        size += len(raw)
        if len(raw) > 512 * 1024:
            continue
        content = raw.decode("utf-8", errors="replace")
        if public:
            content = COMMENTS.sub(lambda item: "\n" * item[0].count("\n"), content)
        for number, line in enumerate(content.splitlines(), 1):
            if len(hits) >= 8:
                break
            if found := match.search(line):
                declaration = _declaration(line, found) if public else line.strip()
                if declaration:
                    hits.append({"header": relative, "line": number, "text": declaration[:400], "sha256": _sha(raw)})
    return hits, inspected


def _official_root(root):
    for base in map(Path, BASES):
        if root.is_relative_to(base):
            relative = root.relative_to(base).as_posix()
            return bool(re.fullmatch(rf"{FAMILY}(?:-{RELEASE_DIRECTORY}|/(?:latest|(?:cann-)?{RELEASE_DIRECTORY}))?", relative))
    return False


def _observed_roots(setup):
    observed = Path(setup)
    if observed.name != "set_env.sh" or not _official_root(observed.parent):
        return
    try:
        script = observed.resolve(strict=True)
        root = observed.parent.resolve(strict=True)
        if not script.is_file():
            return
        if not script.is_relative_to(root):
            if script.name != observed.name:
                return
            root = script.parent
        if not _official_root(root):
            return
        if re.fullmatch(FAMILY, root.name) and (root / "latest").is_dir():
            latest = (root / "latest").resolve(strict=True)
            if latest != root and _official_root(latest):
                yield latest
        yield root
    except (OSError, RuntimeError, ValueError):
        return


def remote_search(symbol, expected, observations):
    if not SYMBOL.fullmatch(symbol) or not VERSION.fullmatch(expected):
        return {"status": "remote_sdk_identity_unknown"}
    roots = {}
    for row in islice(observations, 4):
        if not isinstance(row, dict) or not isinstance(row.get("set_env"), str) or not isinstance(row.get("version"), str):
            continue
        if row["version"].casefold() != expected.casefold():
            continue
        for root in _observed_roots(row["set_env"]):
            evidence = metadata(root, public=True)
            if evidence and evidence["version"].casefold() == expected.casefold():
                roots[root] = evidence
    if len(roots) != 1:
        return {"status": "remote_sdk_ambiguous" if roots else "remote_sdk_version_unconfirmed"}
    sdk, evidence = next(iter(roots.items()))
    hits, inspected = search(sdk, symbol, public=True)
    return {"status": "remote_header_matches" if hits else "no_remote_header_match", "remote_sdk": evidence,
            "matches": hits, "inspected_headers": inspected}


if __name__ == "__main__":
    try:
        request = json.loads(sys.argv[1])
        result = remote_search(request["symbol"], request["version"], request["observations"])
        print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    except (IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        print('{"status":"remote_sdk_unavailable"}')
