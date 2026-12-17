"""Read-only skills and indexed documentation at immutable source revisions."""

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from itertools import islice
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile
from threading import RLock
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import sdk_headers
from .eval import VERIFIED, digest, run_command, ssh_client, ssh_route
from .official_docs import OfficialDocs, REFERENCE, RELEASE
from .store import new_id, now


_SKILLS = "knowledge.skills"
_METHODS = Path(__file__).resolve().parent / "operator_skills"
_MOUNTS = "knowledge.mounts"
_OFFICIAL_REFS = "knowledge.official_refs:"
_REVISION = "knowledge.revision:"
_TICKET_BACKFILL = "knowledge.ticket_backfill:"
_IGNORED_DIRS = {".git", ".state", "__pycache__"}
_IGNORED_FILES = {"model-secrets.json", "workspace.sqlite3", "workspace-v2.sqlite3"}
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _directory(path):
    path = Path(path).expanduser()
    if not path.is_absolute():
        raise ValueError("An absolute local path is required")
    return path.resolve()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _safe_name(name):
    if (not isinstance(name, str) or not name.strip() or len(name) > 128 or name in (".", "..")
            or re.search(r"[\\/:\x00-\x1f]", name)):
        raise ValueError("Invalid documentation mount name")


def _ignored(name):
    name = name.casefold()
    return (name in _IGNORED_FILES or name in _IGNORED_DIRS or
            any(name.startswith(item + "-") for item in _IGNORED_FILES))


def _relative(raw):
    path = PurePosixPath(raw)
    if not path.parts or path.is_absolute() or any(part == ".." or "\\" in part or ":" in part for part in path.parts):
        raise ValueError("Knowledge file path must stay within its source")
    if os.name == "nt":
        is_reserved = getattr(os.path, "isreserved", None)
        if any(is_reserved(part) if is_reserved else Path(part).is_reserved() for part in path.parts):
            raise ValueError("Knowledge file uses a reserved Windows name")
    return path


def _open_source(path):
    source = path.open("rb")
    try:
        physical = os.fstat(source.fileno())
        logical = path.lstat()
        if (path.resolve() != path or not stat.S_ISREG(logical.st_mode) or
                (physical.st_dev, physical.st_ino) != (logical.st_dev, logical.st_ino)):
            raise ValueError("Knowledge source changed its file binding")
        return source
    except BaseException:
        source.close()
        raise


def _source_stamp(path):
    entry = path.lstat()
    return (entry.st_dev, entry.st_ino, entry.st_mode, entry.st_size, entry.st_mtime_ns,
            entry.st_ctime_ns, getattr(entry, "st_reparse_tag", 0))


def _sources_unchanged(stamps):
    try:
        return all(_source_stamp(path) == stamp for path, stamp in stamps.items())
    except OSError:
        return False


def _regular_skill(path):
    try:
        return path.is_file() and path.resolve() == path
    except (OSError, RuntimeError, ValueError):
        return False


def _configuration(path):
    try:
        if path.resolve() != path or not path.is_file():
            return {}
        with _open_source(path) as source:
            data = json.loads(source.read(64 * 1024))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cann_version(value):
    if isinstance(value, str):
        version = value.strip().removeprefix("v")
        if RELEASE.fullmatch(version):
            return version
    return None


def _declared_target(raw):
    if isinstance(raw, str):
        return {"type": raw}
    if not isinstance(raw, dict):
        return {}
    environment = raw.get("env")
    environment = environment if isinstance(environment, dict) else {}
    target = {key: raw[key] for key in ("product", "arch", "edition", "type") if isinstance(raw.get(key), str)}
    target["cann_version"] = _cann_version(raw.get("cann_version") or raw.get("cann") or environment.get("AF_CANN_VERSION"))
    target["offline"] = raw.get("offline") is True or raw.get("network") in (False, "offline", "disabled")
    return target


def _recorded_target(run):
    context = run.get("evidence", {}).get("comparison_context")
    if not isinstance(context, dict) or run.get("status") != VERIFIED:
        return {}
    environment = context.get("environment")
    if not isinstance(environment, dict):
        return {}
    sdk, device, build = environment.get("sdk"), environment.get("device"), context.get("build_target")
    if not isinstance(sdk, dict) or not _cann_version(sdk.get("version")):
        return {}
    return {"cann_version": _cann_version(sdk["version"]), "run_id": run["id"],
            "product": device.get("name") if isinstance(device, dict) else None,
            "arch": build.get("architecture_flag") if isinstance(build, dict) else None}


def _sdk_locations():
    for key in ("ASCEND_HOME_PATH", "ASCEND_TOOLKIT_HOME", "ASCEND_HOME", "AF_CANN_HOME"):
        configured = os.environ.get(key)
        if configured and (root := Path(configured)).is_absolute() and root.is_dir():
            return root.resolve()
    return None


def _verified_ssh_target(store, ticket):
    if not ticket or not ticket.get("grant_id"):
        return None
    spec = ticket["spec"]
    selection, grant = spec.get("environment"), spec.get("execution_grant")
    if not isinstance(selection, dict) or not selection.get("target_id") or not isinstance(grant, dict):
        return None
    target = grant.get("contract", {}).get("target")
    if (not isinstance(target, dict) or target.get("type") != "ssh" or target != spec.get("contract", {}).get("target")
            or grant.get("target_digest") != digest(target)
            or not re.fullmatch(r"[\w][\w.@:\-]*", str(target.get("host", "")), re.ASCII)
            or not re.fullmatch(r"[a-f0-9]{64}", str(target.get("route_digest", "")))):
        return None
    approval = store.one("SELECT params,bindings FROM actions WHERE id=? AND kind='create_ticket'"
                         " AND status IN ('running','succeeded')", (ticket["grant_id"],))
    if approval:
        selected = (json.loads(approval["params"]).get("options") or {}).get("environment")
        approved = json.loads(approval["bindings"]).get("execution_grant", {})
        if selected == selection and approved.get("target_digest") == grant["target_digest"]:
            return target
    return None


def _remote_header_receipt(stdout, expected):
    """Only return bounded declaration evidence from a successful transport."""
    try:
        if len(stdout) > 16 * 1024:
            return None
        receipt = json.loads(stdout.rstrip().splitlines()[-1])
        status = receipt["status"]
        if status in {"remote_sdk_unavailable", "remote_sdk_ambiguous", "remote_sdk_version_unconfirmed"}:
            return {"status": status, "matches": []}
        if status not in {"remote_header_matches", "no_remote_header_match"}:
            return None
        metadata = receipt["remote_sdk"]
        version, path, metadata_hash = (metadata[key] for key in ("version", "metadata", "metadata_sha256"))
        if (version.casefold() != expected.casefold() or not sdk_headers.public_metadata_path(path)
                or not re.fullmatch(r"[a-f0-9]{64}", metadata_hash)):
            return None
        hits, inspected = receipt["matches"], receipt["inspected_headers"]
        if (not isinstance(hits, list) or len(hits) > 8 or bool(hits) != (status == "remote_header_matches")
                or type(inspected) is not int or not 0 <= inspected <= 400):
            return None
        matches = []
        for hit in hits:
            path, line, text, checksum = (hit[key] for key in ("header", "line", "text", "sha256"))
            if (not sdk_headers.public_header_path(path)
                    or type(line) is not int or line < 1 or not 0 < len(text) <= 400 or not text.isprintable()
                    or not re.fullmatch(r"[a-f0-9]{64}", checksum)):
                return None
            matches.append({"header": path, "line": line, "text": text, "sha256": checksum})
        return {"status": status, "matches": matches, "inspected_headers": inspected,
                "remote_sdk": {"version": version, "metadata": metadata["metadata"], "metadata_sha256": metadata_hash},
                "version_matches_target": True, "scope": "lexical_public_sdk_declarations_only"}
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def _skill_id(path):
    # Built-in preferences survive reinstalling the package in a new location.
    identity = ("operator:" + path.parent.name if path.parent.parent == _METHODS
                else os.path.normcase(str(path)))
    return _digest(identity.encode("utf-8"))[:16]


def _skill_metadata(source, default):
    # Catalog labels are bounded. The archived source is always kept byte-for-byte.
    front = re.match(rb"\A(?:\xef\xbb\xbf)?---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", source[:65536], re.DOTALL)
    metadata = {}
    if front:
        text = front[1].decode("utf-8")
        try:
            import yaml
        except ImportError:
            metadata = dict(re.findall(r"(?m)^(name|description|tags):[ \t]*([^\r\n]+)", text))
            if tags := metadata.get("tags"):
                try:
                    metadata["tags"] = json.loads(tags)
                except ValueError:
                    metadata["tags"] = [tags]
        else:
            try:
                parsed = yaml.safe_load(text)
                if isinstance(parsed, dict):
                    metadata = parsed
            except (yaml.YAMLError, RecursionError):
                pass
    name, description, tags = (metadata.get(field) for field in ("name", "description", "tags"))
    return {"name": (name if isinstance(name, str) and name.strip() else default)[:128],
            "description": description[:512] if isinstance(description, str) else "",
            "tags": [tag[:64] for tag in tags[:16] if isinstance(tag, str)] if isinstance(tags, list) else []}


def private_skill_description(name, source):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 48:
        raise ValueError("Choose a private Skill name in lowercase letters, digits and hyphens")
    metadata = _skill_metadata(source, "")
    if metadata["name"] != name or not metadata["description"].strip():
        raise ValueError("Supply Skill front matter with the chosen name and a description")
    return metadata["description"]


def _git(directory, *args, **streams):
    controls = ["git", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
                "-c", "protocol.http.allow=always", "-c", "protocol.https.allow=always",
                "-c", "protocol.ssh.allow=always", "-c", "protocol.git.allow=always"]
    try:
        return subprocess.run([*controls, *args], cwd=directory, check=True, timeout=120,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                              stderr=subprocess.PIPE, **streams).stdout
    except FileNotFoundError:
        raise ValueError("Git is required to sync documentation") from None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise ValueError(f"Git {args[0]} failed while syncing documentation") from None


def _git_files(repository, revision, destination):
    tree = _git(repository, "ls-tree", "-rz", revision, stdout=subprocess.PIPE)
    entries = []
    for item in tree.split(b"\0"):
        if not item:
            continue
        header, raw_name = item.split(b"\t", 1)
        mode, kind, oid = header.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            continue
        path = _relative(raw_name.decode("utf-8"))
        if not any(part.casefold() in _IGNORED_DIRS for part in path.parts) and not _ignored(path.name):
            entries.append((oid, path))
    with TemporaryFile() as requests, TemporaryFile() as blobs:
        for oid, _ in entries:
            requests.write(oid + b"\n")
        requests.seek(0)
        _git(repository, "cat-file", "--batch", stdin=requests, stdout=blobs)
        blobs.seek(0)
        for expected, path in entries:
            oid, kind, size = blobs.readline().split()
            if oid != expected or kind != b"blob":
                raise ValueError("Git documentation blob did not match its frozen tree")
            remaining = int(size)
            target = destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                while remaining:
                    data = blobs.read(min(1024 * 1024, remaining))
                    if not data:
                        raise ValueError("Truncated Git documentation blob")
                    output.write(data)
                    remaining -= len(data)
            if blobs.read(1) != b"\n":
                raise ValueError("Invalid Git documentation blob boundary")


class Knowledge:
    def __init__(self, state_dir, store, index=None):
        self.state_dir = Path(state_dir).resolve()
        self.library = self.state_dir / "knowledge"
        self.skill_directory = self.state_dir / "skills"
        self.official = OfficialDocs(self.state_dir)
        self.store = store
        self.index = store.search_index if index is None else index
        self.index.register("skill", self._resolve_index)
        self.index.register("knowledge", self._resolve_index)
        self._lock = RLock()
        self._mount_lock = RLock()
        self._skill_cache = {}
        self._indexed_methods = set()

    def _managed(self, *parts):
        path = self.library.joinpath(*parts)
        if path.resolve() != path or not path.is_relative_to(self.library):
            raise ValueError("Knowledge snapshot leaves its managed storage")
        return path

    def _private(self, path):
        return path.is_relative_to(self.state_dir) and not path.is_relative_to(self.skill_directory)

    def _project(self, root):
        if root is None:
            return None
        path = _directory(root)
        if path.is_relative_to(self.state_dir) or not any(Path(row["root"]) == path for row in self.store.projects()):
            raise ValueError("Skill discovery requires a registered project root outside workspace state")
        return path

    def _documentation_target(self, root=None, ticket_id=None, cann_version=None, product=None):
        ticket = self.store.ticket(ticket_id) if ticket_id else None
        if ticket_id and not ticket:
            raise KeyError(ticket_id)
        if ticket is not None:
            contract = ticket["spec"].get("contract", {})
            run_ids = dict.fromkeys((ticket.get("champion_run_id"), ticket.get("baseline_run_id")))
            measured = next((target for run_id in run_ids if run_id
                             and (target := _recorded_target(self.store.run(run_id) or {}))), {})
        else:
            measured = {}
            contract = _configuration(self._project(root) / "ascendfirst.json") if root is not None else {}
        registered = self._project(root) if root is not None and ticket is None else None
        context = _configuration(registered / ".cann" / "context.json") if registered else {}
        contract_target = _declared_target(contract.get("target"))
        project_target = _declared_target(context.get("target"))
        declared = {**{key: value for key, value in project_target.items() if value},
                    **{key: value for key, value in contract_target.items() if value}}
        if measured.get("cann_version"):
            source = "recorded_evaluation"
        elif declared.get("cann_version"):
            source = "frozen_contract" if ticket is not None else "project_declaration"
        else:
            source = "request" if cann_version else "unknown"
        target = {"cann_version": _cann_version(cann_version), "product": product,
                  **declared, **{key: value for key, value in measured.items() if value}}
        target["source"] = source
        target["version_conflicts"] = {label: value for label, value in (
            ("request", _cann_version(cann_version)), ("project_context", project_target.get("cann_version")),
            ("contract", contract_target.get("cann_version"))) if value and value != target.get("cann_version")}
        return target

    def search_official(self, query=None, *, root=None, ticket_id=None, cann_version=None, product=None, limit=3,
                        source="auto", path=None, revision=None, offset=None, cancel=None):
        if product is not None and (not isinstance(product, str) or len(product) > 120):
            raise ValueError("Use a short hardware product name")
        if cann_version is not None and not _cann_version(cann_version):
            raise ValueError("Use a declared CANN release version")
        target = self._documentation_target(root, ticket_id, cann_version, product)
        # A comparison request has its own scope. Never mutate the measured or
        # declared execution target used by local checks and formal evaluation.
        lookup = {"cann_version": _cann_version(cann_version) or target.get("cann_version"),
                  "product": product or target.get("product") or target.get("arch"),
                  "source": "request" if cann_version else target["source"]}
        context = {"target_evidence": target, "query_target": lookup}
        if target.get("offline"):
            return {"status": "offline", "results": [], **context}
        result = self.official.search(query, {**lookup, "edition": target.get("edition")}, limit,
                                      source=source, path=path, revision=revision, offset=offset, cancel=cancel)
        if result["results"]:
            query = result["query"]
            key = _OFFICIAL_REFS + (ticket_id or "workspace")
            with self.store.transaction() as db:
                records = self.store.get_setting(key, {}, db=db)
                for item in reversed(result["results"]):
                    previous = records.pop(item["reference"], {})
                    aliases = dict.fromkeys([query, previous.get("query"), *previous.get("aliases", ())])
                    # Keep history small. Full links and text live in the checked snapshot.
                    record = {k: v for k, v in item.items() if k not in {"excerpt", "related_paths"}}
                    records[item["reference"]] = {**record, **context, "query": query,
                        "aliases": [s for s in aliases if s and s != query][:5]}
                self.store.set_setting(key, records, db=db)
        return {**result, **context}

    def previous_official(self, ticket_id=None, query="", limit=16):
        if not isinstance(query, str) or len(query) > 96 or type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("Invalid official document history query")
        if ticket_id is not None and not self.store.ticket(ticket_id):
            raise KeyError(ticket_id)
        records = self.store.get_setting(_OFFICIAL_REFS + (ticket_id or "workspace"), {})
        matching = (item for item in reversed(list(records.values()))
                    if not query or any(query.casefold() in s.casefold() for s in
                                        (item["title"], item["query"], *item.get("aliases", ()))))
        return {"results": list(islice(matching, limit)), "source": "saved_documents",
                "scope": ticket_id or "workspace", "online_search": False,
                "optional_sources": self.official.optional_sources()}

    def read_official(self, reference, start_line=1, max_lines=60, *, ticket_id=None):
        """The content store is shared. The visible references are not."""
        if not isinstance(reference, str) or not REFERENCE.fullmatch(reference):
            raise ValueError("Use a reference returned by search_official_docs or list_official_docs")
        if ticket_id is not None and not self.store.ticket(ticket_id):
            raise KeyError(ticket_id)
        records = self.store.get_setting(_OFFICIAL_REFS + (ticket_id or "workspace"), {})
        if reference not in records:
            raise KeyError("Document not saved in this scope. List the saved references in this scope.")
        return self.official.read(reference, start_line, max_lines)

    def check_sdk_declaration(self, symbol, *, root=None, ticket_id=None, allow_remote=True):
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z_]\w*(?:::[A-Za-z_]\w*){0,4}", symbol) or len(symbol) > 96:
            raise ValueError("Use an API identifier or a qualified symbol")
        target = self._documentation_target(root, ticket_id)
        if target.get("type") == "ssh" and ticket_id:
            if not allow_remote:
                return {"status": "remote_sdk_not_authorized", "matches": [], "target_evidence": target,
                        "reason": "Remote SDK inspection requires an assignment with execution access."}
            ssh_target = _verified_ssh_target(self.store, self.store.ticket(ticket_id))
            if ssh_target is not None:
                return self._check_remote_sdk(symbol, ssh_target, target)
        if target.get("type") in {"ssh", "custom"}:
            return {"status": "not_local_target", "matches": [], "target_evidence": target}
        sdk = _sdk_locations()
        if sdk is None or sdk.is_relative_to(self.state_dir):
            return {"status": "local_sdk_unavailable", "matches": [], "target_evidence": target}
        metadata = sdk_headers.metadata(sdk)
        if not _cann_version(metadata.get("version")):
            return {"status": "local_sdk_identity_unknown", "matches": [], "target_evidence": target}
        hits, inspected = sdk_headers.search(sdk, symbol)
        matches_target = target.get("cann_version") == metadata["version"] if target.get("cann_version") else None
        return {"status": "local_header_matches" if hits else "no_local_header_match", "matches": hits,
                "local_sdk": metadata, "version_matches_target": matches_target, "target_evidence": target,
                "inspected_headers": inspected, "scope": "lexical_header_matches_only", "target_build_verified": False}

    def _check_remote_sdk(self, symbol, ssh_target, target):
        evidence = {"matches": [], "target_evidence": target, "target_build_verified": False}
        expected = target.get("cann_version") or ssh_target.get("cann_version")
        observed = ssh_target.get("sdk_observations")
        if not isinstance(expected, str) or not sdk_headers.VERSION.fullmatch(expected) or not isinstance(observed, list) or not observed:
            return {**evidence, "status": "remote_sdk_identity_unknown"}
        if not sdk_headers.SYMBOL.fullmatch(symbol):
            raise ValueError("Use an API identifier or a qualified symbol")
        host = ssh_target["host"]
        try:
            if ssh_route(host) != ssh_target["route_digest"]:
                return {**evidence, "status": "remote_sdk_route_changed"}
            ssh, env = ssh_client(host)
            request = _json({"symbol": symbol, "version": expected, "observations": observed[:4]})
            command = shlex.join([ssh_target.get("python") or "python3", "-I", "-S", "-B", "-", request])
            with TemporaryDirectory() as cwd, TemporaryFile() as stream:
                stream.write(Path(sdk_headers.__file__).read_bytes())
                stream.seek(0)
                result = run_command([*ssh, command], cwd, 25, stdin=stream, env=env)
        except (OSError, subprocess.SubprocessError):
            return {**evidence, "status": "remote_sdk_unavailable"}
        if result.get("exit_code") != 0 or any(result.get(key) for key in ("timed_out", "cancelled", "cleanup_error")):
            return {**evidence, "status": "remote_sdk_unavailable"}
        receipt = _remote_header_receipt(result.get("stdout", ""), expected)
        return {**evidence, **(receipt or {"status": "remote_sdk_unavailable"})}

    def _tree(self, directory, *, staged=False, stamps=None):
        def fail(error):
            raise error

        if stamps is not None:
            stamps[directory] = _source_stamp(directory)
        for folder, directories, files in os.walk(directory, onerror=fail, followlinks=False):
            parent = Path(folder)
            directories[:] = sorted(name for name in directories if name.casefold() not in _IGNORED_DIRS
                                    and (parent / name).resolve() == parent / name
                                    and (staged or not self._private(parent / name)))
            if stamps is not None:
                # Record names before os.walk enumerates each child directory.
                for name in directories:
                    child = parent / name
                    stamps[child] = _source_stamp(child)
            for name in sorted(files):
                path = parent / name
                if (not _ignored(name) and path.is_file() and path.resolve() == path
                        and (staged or not self._private(path))):
                    yield path

    def _stage_tree(self, source, destination, *, stamps=None):
        for path in self._tree(source, stamps=stamps):
            relative = path.relative_to(source)
            _relative(relative.as_posix())
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if stamps is not None:
                stamps[path] = _source_stamp(path)
            with _open_source(path) as input_file, target.open("xb") as output_file:
                shutil.copyfileobj(input_file, output_file)

    def _prepare(self, directory):
        files, texts = {}, {}
        for path in self._tree(directory, staged=True):
            relative = path.relative_to(directory).as_posix()
            source = path.read_bytes()
            files[relative] = {"digest": _digest(source), "size": len(source)}
            try:
                if b"\0" not in source:
                    texts[relative] = source.decode("utf-8")
            except UnicodeError:
                pass
        return files, texts

    def _index_revision(self, kind, header, files, texts, db):
        for relative, body in texts.items():
            name = f"{header['prefix']}/{relative}"
            title = header["name"] if kind == "skill" and relative == "SKILL.md" else PurePosixPath(relative).name
            self.index.replace(kind, header["scope"], name, header["revision"], body, title=title,
                               anchors=header.get("tags", ()) if kind == "skill" else (),
                               locator={"path": name, "relative": relative}, digest=files[relative]["digest"],
                               updated_at=header.get("updated_at"), db=db)

    def _publish_revision(self, kind, header, staged, files, texts, *, setting=None):
        identity = header["id"]
        revision = header["resolved_revision"]
        scope = f"{kind}:{identity}:{revision}"
        parts = ("skills", identity, revision) if kind == "skill" else (identity, revision)
        archive = self._managed(*parts)
        archive.parent.mkdir(parents=True, exist_ok=True)
        if not archive.exists():
            staged.rename(archive)
        elif ({file.relative_to(archive).as_posix() for file in self._tree(archive, staged=True)} != files.keys()
              or any(not self._verify_file(archive, rel, record) for rel, record in files.items())):
            raise ValueError("An immutable knowledge snapshot is damaged")
        header = {**header, "scope": scope, "revision": revision, "archive": str(archive)}
        if kind == "knowledge" and header["source_type"] == "git":
            header["path"] = str(archive)
        revision_key = _REVISION + scope
        with self.store.transaction() as db:
            previous = self.store.get_setting(revision_key, db=db)
            if previous is None:
                record = {"header": header, "files": files}
                # Merely opening a temporary chat or listing skills must not
                # populate the search index with every packaged method.
                if header.get("builtin"):
                    record["index_pending"] = True
                else:
                    self._index_revision(kind, header, files, texts, db)
                self.store.set_setting(revision_key, record, db=db)
            elif previous["files"] != files or previous["header"]["prefix"] != header["prefix"]:
                raise ValueError("Knowledge revision aliases different immutable content")
            if setting is not None:
                visible = self.store.get_setting(setting, {}, db=db)
                visible[identity] = header
                self.store.set_setting(setting, visible, db=db)
        return header

    @staticmethod
    def _verify_file(archive, relative, record):
        target = archive.joinpath(*_relative(relative).parts)
        return (target.resolve() == target and target.is_file() and
                _digest(target.read_bytes()) == record["digest"])

    def _skill_candidates(self, root, saved):
        candidates = {Path(record["path"]) for record in saved.values() if record.get("mounted")}
        folders = [self.skill_directory]
        if root is not None:
            folders.extend(root / folder for folder in ("skills", ".agents/skills", ".ascendfirst/skills"))
        for folder in folders:
            try:
                if folder.resolve() == folder and not self._private(folder):
                    candidates.update(folder.glob("*/SKILL.md"))
            except (OSError, RuntimeError, ValueError):
                continue
        return sorted((path for path in candidates if _regular_skill(path)
                       and not self._private(path)), key=lambda p: os.path.normcase(str(p)))

    def _freeze_skill(self, path, enabled, *, refresh=False, check_attachments=False):
        with _open_source(path) as stream:
            source = stream.read()
        source.decode("utf-8")
        content_digest = _digest(source)
        if not refresh and path in self._skill_cache:
            cached, stamps = self._skill_cache[path]
            if cached["content_digest"] == content_digest and (not check_attachments or _sources_unchanged(stamps)):
                return {**cached, "enabled": enabled}
        skill_id = _skill_id(path)
        metadata = _skill_metadata(source, path.parent.name)
        prefix = f"skills/{skill_id}"
        self._managed().mkdir(parents=True, exist_ok=True)
        stamps = {}
        with TemporaryDirectory(dir=self.library) as temporary:
            staged = Path(temporary) / "files"
            staged.mkdir()
            self._stage_tree(path.parent, staged, stamps=stamps)
            files, texts = self._prepare(staged)
            if files.get("SKILL.md", {}).get("digest") != content_digest or not _sources_unchanged(stamps):
                raise ValueError("Skill source changed during capture")
            header = {"id": skill_id, "path": str(path), "prefix": prefix, "virtual_path": prefix + "/SKILL.md",
                      "enabled": enabled, "metadata": metadata, **metadata, "digest": content_digest,
                      "content_digest": content_digest, "updated_at": now(),
                      "resolved_revision": _digest(_json(files).encode("utf-8"))}
            if path.parent.parent == _METHODS:
                header["builtin"] = True
            frozen = self._publish_revision("skill", header, staged, files, texts)
        self._skill_cache[path] = frozen, stamps
        return frozen

    def _disabled_skill(self, path, skill_id, override):
        if cached := self._skill_cache.get(path):
            return {**cached[0], "enabled": False}
        scope = override.get("scope")
        record = self.store.get_setting(_REVISION + scope) if isinstance(scope, str) else None
        if record and record["header"]["id"] == skill_id:
            return {**record["header"], "enabled": False}
        prefix = "skills/" + skill_id
        return {"id": skill_id, "path": str(path), "prefix": prefix, "virtual_path": prefix + "/SKILL.md",
                "name": path.parent.name, "description": "", "enabled": False,
                **({"builtin": True} if path.parent.parent == _METHODS else {})}

    def _discover(self, candidates, saved, *, check_attachments=False, enabled_only=False):
        result = []
        for path in candidates:
            skill_id = _skill_id(path)
            override = saved.get(skill_id, {})
            if override.get("deleted"):
                continue
            if not override.get("enabled", True):
                if not enabled_only:
                    result.append(self._disabled_skill(path, skill_id, override))
                continue
            try:
                skill = self._freeze_skill(path, True, check_attachments=check_attachments)
            except (OSError, ValueError):
                continue
            result.append(skill)
        return result

    def discover(self, project_root=None, *, seen=None):
        """Return stable catalog metadata. Only full body reads consume the caller's seen set."""
        root = self._project(project_root)
        with self._lock:
            saved = self.store.get_setting(_SKILLS, {})
            return self._discover(self._skill_candidates(root, saved), saved)

    def skills(self, root=None, *, snapshot=None, seen=None):
        return self.discover(root, seen=seen) if snapshot is None else self._selection(snapshot, "skills")

    def _methods(self, saved, *, check_attachments=False, enabled_only=False):
        paths = sorted(path for path in _METHODS.glob("*/SKILL.md") if _regular_skill(path))
        return self._discover(paths, saved, check_attachments=check_attachments, enabled_only=enabled_only)

    def operator_skills(self, root=None, *, snapshot=None):
        """On-demand methods use the same archive as user skills, never the fixed prompt."""
        if snapshot is not None:
            return self._selection(snapshot, "operator_skills") if "operator_skills" in snapshot else []
        with self._lock:
            return self._methods(self.store.get_setting(_SKILLS, {}))

    def add_skill(self, path):
        path = _directory(path)
        if path.is_dir():
            path = path / "SKILL.md"
        if path.is_relative_to(_METHODS):
            raise ValueError("Built-in operator skills are already in the catalog")
        if path.name != "SKILL.md" or not path.is_file() or path.resolve() != path or self._private(path):
            raise ValueError("The skill must point to a readable SKILL.md outside private workspace state")
        with self._lock:
            saved = self.store.get_setting(_SKILLS, {})
            skill_id = _skill_id(path)
            enabled = saved.get(skill_id, {}).get("enabled", True)
            skill = self._freeze_skill(path, enabled, refresh=True)
            saved[skill_id] = {"path": str(path), "enabled": enabled, "mounted": True, "scope": skill["scope"]}
            self.store.set_setting(_SKILLS, saved)
            return skill

    def create_private_skill(self, name, source):
        private_skill_description(name, source)
        folder = self.skill_directory / f"private-{name}"
        path = folder / "SKILL.md"
        with self._lock, TemporaryDirectory(dir=self.state_dir) as temporary:
            if self.skill_directory.resolve() != self.skill_directory or os.path.lexists(folder):
                raise FileExistsError("A private Skill with this name already exists")
            self.skill_directory.mkdir(exist_ok=True)
            staged = Path(temporary) / "skill"
            staged.mkdir()
            (staged / "SKILL.md").write_bytes(source)
            staged.rename(folder)
            try:
                return self._freeze_skill(path, enabled=True, refresh=True)
            except BaseException:
                self._skill_cache.pop(path, None)
                path.unlink()
                folder.rmdir()
                raise

    def toggle_skill(self, skill_id, enabled, root=None):
        if type(enabled) is not bool:
            raise ValueError("Skill enabled must be boolean")
        with self._lock:
            skill = next((entry for entry in (*self.discover(root), *self.operator_skills())
                          if entry["id"] == skill_id), None)
            if skill is None:
                raise KeyError(skill_id)
            saved = self.store.get_setting(_SKILLS, {})
            override = saved.setdefault(skill_id, {"path": skill["path"]})
            override["enabled"] = enabled
            if skill.get("scope"):
                override["scope"] = skill["scope"]
            self.store.set_setting(_SKILLS, saved)
            return {**skill, "enabled": enabled}

    def delete_skill(self, skill_id, root=None):
        with self._lock:
            if any(entry["id"] == skill_id for entry in self.operator_skills()):
                raise ValueError("Built-in skills can be disabled with toggle_skill")
            saved = self.store.get_setting(_SKILLS, {})
            skill = next((entry for entry in self.discover(root) if entry["id"] == skill_id), None)
            if skill is None and (skill_id not in saved or saved[skill_id].get("deleted")):
                return False
            if skill is not None:
                saved.setdefault(skill_id, {"path": skill["path"]})
            saved[skill_id].update(mounted=False, deleted=True)
            self.store.set_setting(_SKILLS, saved)
            return True

    def mounts(self, *, db=None):
        mounts = []
        for entry in self.store.get_setting(_MOUNTS, {}, db=db).values():
            # An existing declaration without a revision can be explicitly refreshed.
            mounts.append({"mount_id": entry["id"], "source_type": "git" if entry.get("url") else "local",
                           "source_location": entry.get("url") or entry["path"], "requested_ref": entry.get("ref"),
                           "resolved_revision": None, "enabled": True, **entry})
        return mounts

    def _mount_header(self, name, source_type, location, ref):
        _safe_name(name)
        previous = next((item for item in self.mounts() if item["name"].casefold() == name.casefold()), None)
        mount_id, name = (previous["id"], previous["name"]) if previous else (new_id(), name)
        prefix = f"docs/{name}"
        header = {"id": mount_id, "mount_id": mount_id, "name": name, "prefix": prefix, "virtual_path": prefix,
                  "source_type": source_type, "source_location": location, "requested_ref": ref,
                  "enabled": previous.get("enabled", True) if previous else True, "updated_at": now()}
        if source_type == "git":
            header.update(url=location, ref=ref)
        else:
            header["path"] = location
        return header

    def mount(self, path, name=None):
        root = _directory(path)
        if not root.is_dir() or root.is_relative_to(self.state_dir):
            raise ValueError("Documentation mount requires a directory outside private workspace state")
        with self._mount_lock:
            header = self._mount_header(name or root.name, "local", str(root), None)
            self._managed().mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.library) as temporary:
                staged = Path(temporary) / "files"
                staged.mkdir()
                self._stage_tree(root, staged)
                files, texts = self._prepare(staged)
                header["resolved_revision"] = _digest(_json(files).encode("utf-8"))
                return self._publish_revision("knowledge", header, staged, files, texts, setting=_MOUNTS)

    def refresh(self, mount_id):
        with self._mount_lock:
            mount = next((entry for entry in self.mounts() if entry["id"] == mount_id), None)
            if mount is None:
                raise KeyError(mount_id)
            if mount["source_type"] == "git":
                return self.sync_git_repo(mount["name"], mount["source_location"], mount["requested_ref"])
            return self.mount(mount["source_location"], mount["name"])

    def unmount(self, mount_id):
        with self._mount_lock, self.store.transaction() as db:
            saved = self.store.get_setting(_MOUNTS, {}, db=db)
            if saved.pop(mount_id, None) is None:
                return False
            self.store.set_setting(_MOUNTS, saved, db=db)
            return True

    def toggle_mount(self, mount_id, enabled):
        if type(enabled) is not bool:
            raise ValueError("Mount enabled must be boolean")
        with self._mount_lock, self.store.transaction() as db:
            saved = self.store.get_setting(_MOUNTS, {}, db=db)
            if mount_id not in saved:
                raise KeyError(mount_id)
            saved[mount_id].update(enabled=enabled, updated_at=now())
            self.store.set_setting(_MOUNTS, saved, db=db)
            return saved[mount_id]

    def _git_location(self, url):
        if not isinstance(url, str) or not url.strip() or url.startswith("-") or any(ord(char) < 32 for char in url):
            raise ValueError("A Git repository URL or local path is required")
        local = Path(url).expanduser()
        if local.exists():
            path = local.resolve()
            if path.is_relative_to(self.state_dir):
                raise ValueError("Cannot mount private workspace state as a Git source")
            return str(path)
        if "::" in url and "://" not in url:
            raise ValueError("Git remote helpers are not documentation sources")
        if "://" in url:
            parsed = urlsplit(url)
            if parsed.scheme not in {"git", "http", "https", "ssh", "file"}:
                raise ValueError("Unsupported Git source transport")
            if parsed.password is not None or (parsed.scheme in {"http", "https"} and parsed.username is not None):
                raise ValueError("Use Git credentials separately from the repository URL")
            if parsed.query or parsed.fragment:
                raise ValueError("Specify a repository URL and its reference separately")
            if parsed.scheme == "file":
                if parsed.netloc not in ("", "localhost"):
                    raise ValueError("A file Git source must point to a local repository")
                path = Path(url2pathname(parsed.path)).resolve()
                if path.is_relative_to(self.state_dir):
                    raise ValueError("Cannot mount private workspace state as a Git source")
                return str(path)
        return url

    def sync_git_repo(self, name, url, ref=None):
        location = self._git_location(url)
        if ref is not None and (not isinstance(ref, str) or not ref.strip() or ref.startswith("-")
                                or any(ord(char) < 32 for char in ref)):
            raise ValueError("Invalid Git reference")
        with self._mount_lock:
            header = self._mount_header(name, "git", location, ref)
            self._managed().mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.library) as temporary:
                repository, staged = Path(temporary) / "repo", Path(temporary) / "files"
                repository.mkdir()
                staged.mkdir()
                _git(repository, "init", "--bare", stdout=subprocess.PIPE)
                _git(repository, "fetch", "--depth=1", "--", location, ref or "HEAD", stdout=subprocess.PIPE)
                resolved = _git(repository, "rev-parse", "--verify", "FETCH_HEAD^{commit}", stdout=subprocess.PIPE)
                revision = resolved.decode("ascii").strip()
                if _OBJECT_ID.fullmatch(revision) is None:
                    raise ValueError("Git source did not resolve to an exact commit")
                _git_files(repository, revision, staged)
                files, texts = self._prepare(staged)
                header["resolved_revision"] = revision
                return self._publish_revision("knowledge", header, staged, files, texts, setting=_MOUNTS)

    def capture(self, root=None):
        root = self._project(root)
        with self._lock:
            saved = self.store.get_setting(_SKILLS, {})
            skills = self._discover(self._skill_candidates(root, saved), saved, check_attachments=True)
            methods = self._methods(saved, check_attachments=True)
            return self._snapshot(root, skills, self._enabled_mounts(), methods)

    snapshot = capture

    @staticmethod
    def _snapshot(root, skills, mounts, methods):
        return {"version": 1, "project_root": str(root) if root is not None else None,
                "skills": [item for item in skills if item.get("scope")], "mounts": mounts,
                "operator_skills": [{key: item[key] for key in ("id", "scope", "enabled")}
                                    for item in methods if item.get("scope")]}

    def _enabled_mounts(self, *, db=None):
        return [mount for mount in self.mounts(db=db) if mount.get("enabled") and mount.get("scope")]

    def _prepare_ticket_snapshot(self, root):
        """Preload an exact root already authorized by the ticket action, even before registration."""
        if not root.is_absolute() or root.resolve(strict=True) != root or root.is_relative_to(self.state_dir):
            raise ValueError("Ticket skill discovery requires a verified project root outside workspace state")
        with self._lock:
            saved = self.store.get_setting(_SKILLS, {})
            candidates = self._skill_candidates(root, saved)
            skills = self._discover(candidates, saved, check_attachments=True, enabled_only=True)
            methods = self._methods(saved, check_attachments=True, enabled_only=True)
            stamps = {skill["scope"]: self._skill_cache[Path(skill["path"])][1] for skill in (*skills, *methods)}
            return self._snapshot(root, skills, self._enabled_mounts(), methods), stamps

    def _available_ticket_snapshot(self, snapshot, stamps, *, db):
        # Optional catalog entries may disappear during capture. Keep the checked
        # selection and never widen it by discovering new sources in this transaction.
        saved = self.store.get_setting(_SKILLS, {}, db=db)
        mount_scopes = {mount["scope"] for mount in self._enabled_mounts(db=db)}

        def still_available(item):
            override = saved.get(item["id"], {})
            return (override.get("enabled", True) and not override.get("deleted")
                    and _sources_unchanged(stamps[item["scope"]]))

        return {**snapshot,
                "skills": [item for item in snapshot["skills"] if still_available(item)],
                "operator_skills": [item for item in snapshot["operator_skills"] if still_available(item)],
                "mounts": [item for item in snapshot["mounts"] if item["scope"] in mount_scopes]}

    def _backfill_ticket_snapshot(self, ticket_id, authorized_ticket):
        """Bind a current selection once without changing the ticket or its revision."""
        key = _TICKET_BACKFILL + ticket_id

        def with_snapshot(ticket, root, record):
            snapshot = record.get("snapshot") if isinstance(record, dict) else None
            if (not isinstance(snapshot, dict) or record.get("grant_id") != ticket["grant_id"]
                    or record.get("project_id") != ticket["project_id"] or snapshot.get("project_root") != str(root)):
                raise ValueError("The recovered knowledge snapshot belongs to a different project or authorization")
            spec = {**ticket["spec"], "knowledge_snapshot": snapshot}
            return {**ticket, "spec": spec, "options": spec.get("options", spec)}

        with self._lock:
            ticket, root = authorized_ticket()
            if root is None:
                return ticket
            if (record := self.store.get_setting(key)) is not None:
                return with_snapshot(ticket, root, record)
            snapshot, source = self._prepare_ticket_snapshot(root)
            snapshot.update(capture_source="current_authorized_project_backfill", captured_at=now())
            with self.store.transaction() as db:
                current, current_root = authorized_ticket(db=db)
                if current_root is None:
                    return current
                if (record := self.store.get_setting(key, db=db)) is not None:
                    return with_snapshot(current, current_root, record)
                if ((current["project_id"], current["grant_id"], current_root)
                        != (ticket["project_id"], ticket["grant_id"], root)):
                    raise ValueError("The ticket authorization changed before the knowledge snapshot was recovered")
                snapshot = self._available_ticket_snapshot(snapshot, source, db=db)
                record = {"grant_id": current["grant_id"], "project_id": current["project_id"], "snapshot": snapshot}
                self.store.set_setting(key, record, expected_version=0, db=db)
                return with_snapshot(current, current_root, record)

    def _selection(self, snapshot, key):
        if not isinstance(snapshot, dict) or snapshot.get("version") != 1 or not isinstance(snapshot.get(key), list):
            raise ValueError("Invalid knowledge snapshot")
        selection = []
        kind = "knowledge" if key == "mounts" else "skill"
        for entry in snapshot[key]:
            if (not isinstance(entry, dict) or not isinstance(entry.get("scope"), str)
                    or not entry["scope"].startswith(kind + ":") or type(entry.get("enabled")) is not bool):
                raise ValueError("Invalid knowledge snapshot source")
            record = self.store.get_setting(_REVISION + entry["scope"])
            if record is None or record["header"]["id"] != entry.get("id"):
                continue
            selection.append({**record["header"], "enabled": entry["enabled"]})
        return selection

    def _visible(self, root, snapshot):
        skills = self.skills(root, snapshot=snapshot)
        mounts = self.mounts() if snapshot is None else self._selection(snapshot, "mounts")
        methods = self.operator_skills(snapshot=snapshot)
        return [entry for entry in (*skills, *mounts, *methods) if entry.get("enabled") and entry.get("scope")]

    def scopes(self, root=None, *, snapshot=None):
        entries = self._visible(root, snapshot)
        pending = [entry["scope"] for entry in entries
                   if entry.get("builtin") and entry["scope"] not in self._indexed_methods]
        if pending:
            with self.store.transaction() as db:
                for scope in pending:
                    record = self.store.get_setting(_REVISION + scope, db=db)
                    if record.pop("index_pending", False):
                        header, files = record["header"], record["files"]
                        archive = Path(header["archive"])
                        texts = {rel: self._raw(archive.joinpath(*_relative(rel).parts), info["digest"])
                                 for rel, info in files.items() if rel.endswith(".md")}
                        self._index_revision("skill", header, files, texts, db)
                        self.store.set_setting(_REVISION + scope, record, db=db)
            self._indexed_methods.update(pending)
        return [entry["scope"] for entry in entries]

    def _files(self, root, snapshot):
        for header in self._visible(root, snapshot):
            revision = self.store.get_setting(_REVISION + header["scope"])
            for relative, record in revision["files"].items():
                path = Path(header["archive"]).joinpath(*_relative(relative).parts)
                yield header, relative, path, record

    def files(self, root=None, *, snapshot=None):
        for header, relative, path, _ in self._files(root, snapshot):
            yield f"{header['prefix']}/{relative}", path

    def _raw(self, path, expected):
        if path.resolve() != path or not path.is_relative_to(self.library):
            raise ValueError("Knowledge snapshot file is outside managed storage")
        source = path.read_bytes()
        if _digest(source) != expected:
            raise ValueError("Immutable knowledge source failed digest verification")
        return source.decode("utf-8")

    def _resolve_index(self, ref):
        revision = self.store.get_setting(_REVISION + ref["scope"])
        if revision is None:
            raise KeyError(ref["scope"])
        header = revision["header"]
        relative = ref["locator"]["relative"]
        record = revision["files"].get(relative)
        if (record is None or f"{header['prefix']}/{relative}" != ref["owner"]
                or header["revision"] != ref["revision"] or record["digest"] != ref["digest"]):
            raise ValueError("Knowledge reference no longer identifies its archived source")
        path = Path(header["archive"]).joinpath(*_relative(relative).parts)
        return {"text": self._raw(path, record["digest"]), "revision": header["revision"], "digest": record["digest"]}

    def read(self, path, start_line=1, end_line=None, root=None, *, snapshot=None, seen=None):
        if (type(start_line) is not int or start_line < 1 or
                (end_line is not None and (type(end_line) is not int or end_line < start_line))):
            raise ValueError("Invalid knowledge line range")
        path = os.fspath(path)
        for header, relative, frozen, record in self._files(root, snapshot):
            virtual = f"{header['prefix']}/{relative}"
            original = Path(header["path"]) if "content_digest" not in header else Path(header["path"]).parent
            if path not in (virtual, str(frozen), str(original.joinpath(*_relative(relative).parts))):
                continue
            lines = io.StringIO(self._raw(frozen, record["digest"]), newline="").readlines()
            end = len(lines) if end_line is None else min(end_line, len(lines))
            result = {"path": virtual, "start_line": start_line, "end_line": end, "total_lines": len(lines),
                      "digest": record["digest"], "revision": header["revision"]}
            if seen is not None and "content_digest" in header and relative == "SKILL.md" and start_line == 1 and end == len(lines):
                identifier = (header["id"], record["digest"])
                if identifier in seen:
                    return {**result, "skill_id": header["id"], "reference_only": True, "content": ""}
                seen.add(identifier)
            return {**result, "content": "".join(lines[start_line - 1:end])}
        raise KeyError(path)

    def search(self, query, root=None, limit=30, *, snapshot=None, path="."):
        if not query or limit <= 0:
            return []
        scopes = self.scopes(root, snapshot=snapshot)
        path_filter = {} if path in ("", ".") else {"owner_path": _relative(path).as_posix()}
        hits = self.index.search(query, scopes=scopes, kinds=("skill", "knowledge"), limit=min(512, limit * 4),
                                 **path_filter)
        results, seen = [], set()
        for hit in hits:
            locator = hit["locator"]
            # Search candidates come only from the index. Read their frozen lines for the older API.
            try:
                original = self._resolve_index(hit)["text"]
            except (OSError, ValueError, KeyError):
                continue
            redact = getattr(self.index, "redact", None)
            if redact is not None:
                original = redact(original)
            lines = io.StringIO(original, newline="").readlines()
            start = len(io.StringIO(original[:locator["start"]], newline="").readlines())
            if start and not original[:locator["start"]].endswith(("\r", "\n")):
                start -= 1
            end = max(start + 1, len(io.StringIO(original[:locator["end"]], newline="").readlines()))
            terms = [term.casefold() for term in hit["matched_terms"]]
            window = [(i, lines[i]) for i in range(start, min(end, len(lines)))]
            matches = [(i, line) for i, line in window if any(term in line.casefold() for term in terms)]
            for index, line in matches or window[:1]:
                key = locator["path"], index + 1
                if key not in seen:
                    seen.add(key)
                    results.append({**hit, "path": key[0], "line": key[1], "text": line.rstrip("\r\n")})
                    if len(results) == limit:
                        return results
        return results
