"""Read small parts of the public asc-devkit tree at one verified Git revision."""

import base64
import hashlib
import json
import posixpath
import re
from urllib.parse import quote, unquote, urlsplit
from urllib.error import HTTPError

from .feedback import ToolProblem


REPO = "cann/asc-devkit"
API = f"https://api.gitcode.com/api/v5/repos/{REPO}/"
REFS = f"https://gitcode.com/{REPO}.git/git-upload-pack"
RAW = f"https://raw.gitcode.com/{REPO}/raw/"
WEB = f"https://gitcode.com/{REPO}/blob/"
SHA = re.compile(r"[0-9a-f]{40}")
LINK = re.compile(r"\[([^]\n]{1,320})\]\(([^)\s]{1,768})\)")
TEXT = re.compile(r".+\.(?:md|rst|txt|h|hpp|hxx|hh|inc|inl|c|cc|cpp|cxx|asc|py|sh|cmake|json|yaml|yml)$", re.I)
WORD = re.compile(r"[a-zA-Z0-9]+|[\u3400-\u9fff]+")
CJK = re.compile(r"[\u3400-\u9fff]")
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
MAX_CALLS = 14


def public_path(path):
    if (not isinstance(path, str) or not path or len(path) > 500 or
            not all(part and not part.startswith(".") and re.fullmatch(r"[\w .,()+=@~\-（）]+", part)
                    for part in path.rstrip("/").split("/"))):
        raise ValueError("Use a public asc-devkit repository path without a ref, URL, traversal or local prefix")
    return path.rstrip("/")


def _link(base, target):
    try:
        parts = urlsplit(target)
        if parts.scheme or parts.netloc or parts.query or not parts.path or parts.path.startswith("/"):
            return None
        path = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(parts.path)))
        return public_path(path)
    except ValueError:
        return None


def _clean(title):
    return re.sub(r"<[^>]+>", "", title).strip(" #*")


def _entries(path, body):
    """Keep heading ownership even in old flat directories with opaque filenames."""
    stack = []
    for line in body.splitlines():
        level = len(line) - len(line.lstrip())
        while stack and stack[-1][0] >= level:
            stack.pop()
        for item in LINK.finditer(line):
            label = _clean(item[1])
            target = _link(path, item[2])
            if label and target:
                yield label, target, " ".join(parent for _, parent in stack)
                if line.lstrip().startswith(("-", "*")):
                    stack.append((level, label))


def _related(path, body):
    paths = {}
    for label, candidate, _ in _entries(path, body):
        if candidate != path and (not posixpath.splitext(candidate)[1] or TEXT.fullmatch(candidate)):
            paths.setdefault(candidate, label[:80])
        if len(paths) >= 12:
            break
    headers = {}
    for header in re.findall(r'["<]((?:[\w-]+/)+[\w.-]+\.h(?:pp)?)[">]', body):
        if len(headers) >= 4:
            break
        if header.split("/")[-1].startswith("."):
            continue
        source = header if header.startswith(("include/", "impl/")) else "include/" + header
        headers[source] = "header_hint"
    return [{"path": p, "label": label} for p, label in {**headers, **paths}.items()]


def _component_matches(terms, names):
    """Find qualifier terms between identifier boundaries, never arbitrary substrings."""
    matches = set()
    for raw in names:
        points = [match.start() for match in CAMEL_BOUNDARY.finditer(raw)]
        if not points:
            continue
        starts = [0, *points]
        ends = {*points, len(raw)}
        name = raw.casefold()
        for term in terms - matches:
            if any(start + len(term) in ends and name.startswith(term, start) for start in starts):
                matches.add(term)
    return matches


def _ranker(query):
    # A full title or filename outranks prose. Components inside longer names
    # qualify an already matched name, but cannot substitute for that name.
    *owners, topic = (part.strip().casefold() for part in query.split("::"))
    owners = [s for s in owners if s and s != "ascendc"]
    words = WORD.findall(topic)
    latin = {word for word in words if word.isascii()}
    phrases = [word for word in words if not word.isascii()]
    compact = "".join(words)

    def score(title, path, parents):
        if not words:
            return 0
        context = (parents + " " + path).casefold()
        if owners and not all(s in WORD.findall(context) for s in owners):
            return 0
        label_words = WORD.findall(title)
        stem_words = WORD.findall(posixpath.splitext(posixpath.basename(path))[0])
        tokens = [word.casefold() for word in label_words]
        stem = [word.casefold() for word in stem_words]
        stem_name = "".join(stem)
        if compact in ("".join(tokens), stem_name):
            return 1000
        in_title = latin.intersection(tokens)
        literal = in_title | latin.intersection(stem)
        covered = literal | (_component_matches(latin - literal, (*label_words, *stem_words)) if literal else set())
        extra = (latin - covered).intersection(WORD.findall(posixpath.dirname(path).casefold()))
        if latin and not phrases and (covered | extra) != latin:
            return 0
        chinese = "".join(word for word in tokens if not word.isascii())
        matches = sum(p in chinese for p in phrases)
        overlap = sum(len({p[i:i + 2] for i in range(len(p) - 1) if p[i:i + 2] in chinese})
                      for p in phrases if p not in chinese)
        if not covered and not matches and not overlap:
            return 0
        first_label = tokens[0] if tokens else ""
        named = bool(latin.intersection({first_label, stem_name}))
        if phrases and not matches and not overlap and not named and not any(len(w) > 6 for w in literal):
            return 0
        if latin and not covered and not extra and not matches:
            return 0
        return min(999, 105 * len(covered) + 25 * len(in_title) + 35 * len(extra)
                   + 90 * matches + min(30, 6 * overlap) + 5 * (first_label == words[0]))

    return score


def _json(raw, expected):
    obj = json.loads(raw)
    if not isinstance(obj, expected):
        raise ValueError("Unexpected GitCode response")
    return obj


def _contents(raw, path):
    item = _json(raw, dict)
    encoded = item.get("content")
    if (item.get("type") != "file" or item.get("path") != path or item.get("encoding") != "base64"
            or not isinstance(encoded, str) or type(item.get("size")) is not int):
        raise ValueError("Unexpected repository file response")
    payload = base64.b64decode("".join(encoded.split()), validate=True)
    blob = f"blob {len(payload)}\0".encode() + payload
    if len(payload) != item["size"] or hashlib.sha1(blob, usedforsecurity=False).hexdigest() != item.get("sha"):
        raise ValueError("Repository file did not match its Git object")
    return payload


def _example_entries(fetch, sha, rank):
    tree_url = API + "git/trees/"

    def tree(ref, query):
        page = _json(fetch(tree_url + ref + query), dict)
        if page.get("sha") != ref or not isinstance(page.get("tree"), list):
            raise ValueError("Unexpected GitCode tree response")
        return [item for item in page["tree"] if isinstance(item, dict)]

    root = tree(sha, "?per_page=100")
    subtree = next((item.get("sha") for item in root
                    if item.get("path") == "examples" and item.get("type") == "tree"), None)
    if not isinstance(subtree, str) or not SHA.fullmatch(subtree):
        return [], len(root) == 100
    entries = []
    for number in (1, 2):
        suffix = "?recursive=1&per_page=100" + ("&page=2" if number == 2 else "")
        page = tree(subtree, suffix)
        for item in page:
            try:
                path = public_path(item.get("path"))
            except ValueError:
                continue
            kind = item.get("type")
            if kind not in ("tree", "blob") or (kind == "blob" and not TEXT.fullmatch(path)):
                continue
            name = posixpath.basename(path)
            if max(rank(name, path, ""), rank(posixpath.splitext(name)[0], path, "")) == 1000:
                entries.append({"path": "examples/" + path, "type": "dir" if kind == "tree" else "file"})
        if entries or len(page) < 100:
            break
    return entries, len(page) == 100


def _published_refs(raw):
    # Git protocol v2 ls-refs. An annotated tag must resolve to its peeled
    # commit, not the annotated tag object.
    refs = {}
    while raw != b"0000":
        length = int(raw[:4], 16)
        if not 5 <= length <= len(raw):
            raise ValueError("Invalid Git reference record")
        fields = raw[4:length].decode("utf-8").split()
        raw = raw[length:]
        if len(fields) >= 2:
            sha, name, *meta = fields
            sha = next((field[7:] for field in meta if field.startswith("peeled:")), sha)
            if SHA.fullmatch(sha) and (name == "HEAD" or name.startswith("refs/tags/")):
                refs[name] = sha
    if "HEAD" not in refs:
        raise ValueError("Missing Git revision")
    return refs


def _revision(fetch, version, release):
    try:
        refs = _published_refs(fetch(REFS))
        if not version:
            return refs["HEAD"], None, []
        tags = [{"name": k[10:], "commit": {"sha": v}} for k, v in refs.items() if k != "HEAD"]
    except ToolProblem:
        raise
    except (OSError, ValueError) as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        if not version:
            commit = _json(fetch(API + "commits/HEAD"), dict).get("sha")
            if not isinstance(commit, str) or not SHA.fullmatch(commit):
                raise ValueError("Missing Git revision")
            return commit, None, []
        tags = _json(fetch(API + "tags?per_page=100"), list)
    versions = {}
    for tag in tags:
        if not isinstance(tag, dict) or not isinstance(tag.get("name"), str):
            continue
        name = tag["name"].removeprefix("v")
        sha = tag.get("commit")
        sha = sha.get("sha") if isinstance(sha, dict) else None
        if release.fullmatch(name) and isinstance(sha, str) and SHA.fullmatch(sha):
            versions[name] = sha
    if not versions:
        raise ValueError("No Git release metadata")
    key = release.fullmatch(version.lower()).groups()
    for v, sha in versions.items():
        if release.fullmatch(v.lower()).groups() == key:
            return sha, v, []
    return None, None, sorted(versions, reverse=True)[:16]


def _file(path, raw, sha, version):
    text = raw.decode("utf-8-sig")
    if not text.strip() or "\0" in text or text.lstrip()[:70].casefold().startswith(("<!doctype html", "<html")):
        raise ValueError("Missing repository text")
    is_doc = path.lower().endswith(".md")
    title = re.search(r"^#\s+(.+)", text, re.M) if is_doc else None
    result = {"title": (_clean(title[1]) if title else path)[:240],
              "source_kind": "devkit", "source_path": path, "source_revision": sha,
              "source_url": WEB + sha + "/" + quote(path), "document_version": version,
              "source_sha256": hashlib.sha256(raw).hexdigest(), "content": text}
    if is_doc:
        result["related_paths"] = _related(path, text)
    return result


def search(query, version, limit, *, release, fetch, path=None, revision=None):
    """Fetch tag metadata plus indexes and matching files. No user query is sent."""
    if path:
        path = public_path(path)
    if revision and (not isinstance(revision, str) or not SHA.fullmatch(revision)):
        raise ValueError("revision must be a full asc-devkit Git commit ID")
    if revision and not version:
        sha, tag = revision, None
    else:
        sha, tag, available = _revision(fetch, version, release)
        if not sha:
            return {"status": "version_unavailable", "available_versions": available}
        if revision and sha != revision:
            return {"status": "version_mismatch", "reason": "revision_differs_from_tag", "source_revision": sha}
    result = {"source_revision": sha, "document_version": tag, "items": []}
    bodies = {}
    failures = []
    count = 0

    def retrieve(url):
        nonlocal count
        if count >= MAX_CALLS:
            raise TimeoutError("Repository lookup exhausted its request budget")
        count += 1
        return fetch(url)

    def read(p, *, optional=False):
        if p not in bodies and count < MAX_CALLS:
            try:
                try:
                    raw = retrieve(RAW + sha + "/" + quote(p))
                    bodies[p] = _file(p, raw, sha, tag)
                except ToolProblem:
                    raise
                except (HTTPError, ValueError) as primary:
                    if isinstance(primary, HTTPError):
                        if primary.code != 403:
                            raise
                        primary.close()
                    try:
                        raw = _contents(retrieve(API + "contents/" + quote(p) + "?ref=" + sha), p)
                        bodies[p] = _file(p, raw, sha, tag)
                    except ToolProblem:
                        raise
                    except (OSError, ValueError) as fallback:
                        if isinstance(fallback, HTTPError):
                            fallback.close()
                        raise primary from fallback
            except ToolProblem:
                raise
            except (OSError, ValueError) as exc:
                status = getattr(exc, "code", None)
                if isinstance(exc, HTTPError):
                    exc.close()
                if not (optional and status == 404):
                    failures.append(f"http_{status}" if status else
                                    "timeout" if isinstance(exc, TimeoutError) else "unreadable_source")
                bodies[p] = None
        return bodies.get(p)

    def listing(directory):
        data = _json(retrieve(API + "contents/" + quote(directory) + "?ref=" + sha), list)
        entries = []
        for item in data:
            if not isinstance(item, dict) or item.get("type") not in {"file", "dir"}:
                continue
            try:
                p = public_path(item.get("path"))
            except ValueError:
                continue
            if posixpath.dirname(p) == directory:
                entries.append({"path": p, "type": item["type"]})
        return entries

    rank = _ranker(query)
    if path:
        if TEXT.fullmatch(path):
            if item := read(path):
                result["items"].append(item)
        else:
            try:
                entries = listing(path)
            except ToolProblem:
                raise
            except (OSError, ValueError) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                failures.append("http_" + str(exc.code) if isinstance(exc, HTTPError) else "directory_unavailable")
                entries = []
                if item := read(path + "/README.md", optional=True):
                    result["items"].append(item)
            entries.sort(key=lambda e: -rank(posixpath.basename(e["path"]), e["path"], ""))
            result.update(entries=entries[:60], directory=path, listing_truncated=len(entries) > 60)
    else:
        candidates = {}

        def consider(p, score):
            if score > 0 and TEXT.fullmatch(p):
                candidates[p] = max(candidates.get(p, 0), score)

        def catalog(p, optional=False):
            item = read(p, optional=optional)
            if item is None:
                return False
            consider(p, rank(item["title"], p, ""))
            for title, link, parents in _entries(p, item["content"]):
                consider(link, rank(title, link, parents))
            return True

        # Resolve layouts from this tree. Older catalogs nest a flat API
        # directory, newer ones publish both a guide and a hierarchical API.
        intro = read("docs/README.md", optional=True)
        links = _entries("docs/README.md", intro["content"]) if intro else ()
        api = next((link for _, link, _ in links if link.endswith("/api/README.md")), None)
        if not api:
            api = ("docs/zh" if any(e["path"] == "docs/zh" for e in listing("docs")) else "docs") + "/api/README.md"
        root = posixpath.dirname(posixpath.dirname(api))
        if root == "docs":
            if not catalog(root + "/api/context/README.md", optional=True):
                catalog(api)
        else:
            catalog(api)
        if not candidates or CJK.search(query) or " " in query:
            catalog(root + "/guide/index.md", optional=True)
            for p in ("README.md", "examples/README.md", root + "/quick_start.md"):
                item = read(p, optional=True)
                if item:
                    consider(p, rank(item["title"], p, ""))
                    if "::" not in query and (CJK.search(query) or " " in query):
                        excerpt_score = max((rank(line, p, "") for line in item["content"].splitlines()
                                             if len(line) < 500), default=0)
                        consider(p, min(50, excerpt_score))
        if "::" not in query and max(candidates.values(), default=0) < 1000:
            try:
                examples, truncated = _example_entries(retrieve, sha, rank)
            except ToolProblem:
                raise
            except (OSError, ValueError) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
            else:
                if examples or truncated:
                    result.update(entries=examples[:limit], directory="examples",
                                  listing_truncated=truncated or len(examples) > limit)
                for example in examples[:limit]:
                    p = example["path"] + ("/README.md" if example["type"] == "dir" else "")
                    consider(p, 1000)
        ordered = sorted(candidates, key=candidates.get, reverse=True)
        for p in ordered:
            if len(result["items"]) == limit or count >= MAX_CALLS:
                break
            if item := read(p):
                result["items"].append(item)
        if len(ordered) > limit:
            result["other_paths"] = ordered[limit:limit + 8]
    found = result["items"] or result.get("entries")
    result["status"] = "ok" if found else "no_match"
    if failures:
        result.update(status="partial" if found else "unavailable", reason=failures[0])
    return result
