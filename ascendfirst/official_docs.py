"""Look up Ascend C references in the public CANN manuals and retain exact source snapshots."""

import hashlib
import json
import re
import time
from collections import OrderedDict
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urljoin, urlsplit

from .feedback import ToolProblem
from .web_transport import PublicConnection, within_web_deadline


ORIGIN = "https://www.hiascend.com"
SOURCE = "/doc_center/source/"
PAGE = re.compile(r"/(?:zh|en)/(?:CANNCommunityEdition|canncommercial)/[a-zA-Z0-9]+/.+\.(?:html|md)")
RELEASE = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})(?:\.([0-9]{1,3}|[xX]))?(?:[-.]?(beta|rc)[-.]?([0-9]{1,3}))?", re.I)
REFERENCE = re.compile(r"[a-f0-9]{64}")
HEADING = re.compile(r"^#{1,6}\s+(.+)$", re.M)
MARKDOWN_LINK = re.compile(r"\[([^]\n]+)\]\(([^)\s]+)\)")
MARKDOWN_META = re.compile(r"\A\s*<!--Metadata\s*(.*?)-->", re.S)
MAX_BYTES = 2 * 1024 * 1024
MAX_FETCHES = 9


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _encode(item):
    return json.dumps(item, sort_keys=True, ensure_ascii=False).encode("utf-8")


def _scoped_url(value, base=None):
    """Canonical raw paths only. Reject traversal, redirects and unrelated hosts."""
    if base is not None:
        value = urljoin(base, value)
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc != "www.hiascend.com" or url.query:
        return None
    path = url.path
    for prefix in (SOURCE, "/document/detail/"):
        if path.startswith(prefix):
            relative = unquote(path[len(prefix) - 1:])
            break
    else:
        return None
    if not PAGE.fullmatch(relative) or any(
        part in ("", ".", "..") or not all(char.isprintable() and char not in "\\:#?%" for char in part)
        for part in relative[1:].split("/")
    ):
        return None
    canonical = ORIGIN + SOURCE + quote(relative[1:], safe="/-._~")
    if base is not None and canonical.split("/")[:8] != base.split("/")[:8]:
        return None
    return canonical


def _download(url, remaining):
    target = urlsplit(url)
    refs = url == "https://gitcode.com/cann/asc-devkit.git/git-upload-pack"
    if not (refs or url.startswith(("https://api.gitcode.com/api/v5/repos/cann/asc-devkit/",
                            "https://raw.gitcode.com/cann/asc-devkit/raw/")) or _scoped_url(url) == url):
        raise ValueError("Unrecognized public documentation path")
    deadline = time.monotonic() + 6

    def budget():
        seconds = min(deadline - time.monotonic(), remaining())
        if seconds <= 0:
            raise TimeoutError("Document request exceeded its time budget")
        return seconds

    conn = PublicConnection(target.netloc, 443, remaining=budget, connect_timeout=4)
    try:
        headers = {"User-Agent": "AscendFIRst-Docs/1", "Accept-Encoding": "identity"}
        if refs:
            # Only ask for HEAD and published tags. No pack, client data or repository checkout.
            headers.update({"Git-Protocol": "version=2", "Content-Type": "application/x-git-upload-pack-request",
                            "Accept": "application/x-git-upload-pack-result"})
            conn.request("POST", target.path, headers=headers,
                         body=b"0014command=ls-refs\n00010009peel\n0014ref-prefix HEAD\n001aref-prefix refs/tags/\n0000")
        else:
            conn.request("GET", target.path + ("?" + target.query if target.query else ""), headers=headers)
        with conn.getresponse() as response:
            if response.status not in (200, 201):
                raise HTTPError(url, response.status, "Public source error", {}, None)
            if response.headers.get_content_type() not in {"text/html", "text/plain", "text/markdown",
                                                          "application/x-git-upload-pack-result",
                                                          "application/json", "application/octet-stream"}:
                raise ValueError("Official document was not text")
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Official document exceeds the read budget")
        return raw
    except HTTPException as exc:
        raise OSError("Invalid document response") from exc
    finally:
        conn.close()


def _reason(exc):
    if isinstance(exc, HTTPError):
        exc.close()
        return f"http_{exc.code}"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "unreachable" if isinstance(exc, OSError) else "invalid_response"


def _channel(version_match):
    major, minor, patch, stage, sequence = version_match.groups()
    channel = major + minor + (patch if patch and patch.isdecimal() else "0")
    return channel + stage.lower() + sequence if stage else channel


class _DocumentHTML(HTMLParser):
    hidden = {"head", "script", "style", "noscript", "template", "svg"}
    blocks = {"p", "div", "section", "article", "pre", "li", "tr", "br", "dd", "dt"}
    headings = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._hidden = []
        self._anchor = None
        self._label = []
        self._in_cell = False
        self._in_row = False
        self.parts = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self._hidden.append(tag)
        if self._hidden:
            return
        if tag == "a":
            self._anchor = dict(attrs).get("href")
            self._label = []
        if tag in {"td", "th"}:
            self._in_cell = True
        if tag == "tr":
            self._in_row = True
        if tag in self.headings:
            self.parts.append("\n" + "#" * int(tag[1]) + " ")
        elif tag in self.blocks and not self._in_cell:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self._hidden:
            if tag == self._hidden[-1]:
                self._hidden.pop()
            return
        if tag == "a" and self._anchor is not None:
            self.links.append((" ".join("".join(self._label).split()), self._anchor))
            self._anchor = None
        if tag in {"td", "th"}:
            self._in_cell = False
            self.parts.append(" | ")
        elif (tag in self.blocks and not self._in_cell) or tag in self.headings:
            self.parts.append("\n")
        if tag == "tr":
            self._in_row = False

    def handle_data(self, data):
        if not self._hidden and (data.strip() or not self._in_row):
            self.parts.append(" ".join(data.split()) + " " if self._in_cell else data)
            if self._anchor is not None:
                self._label.append(data)


def _page(raw, url):
    text = raw.decode("utf-8-sig")
    if "HuaweiCloudWAF" in text[:2048]:
        raise ValueError("The official source returned a browser challenge")
    version = None
    if url.endswith(".md"):
        if meta := MARKDOWN_META.match(text):
            match = re.search(r'^version:\s*"([^"\n]+)"', meta[1], re.M)
            if match and RELEASE.fullmatch(match[1]):
                version = match[1]
        content = re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()
        links = MARKDOWN_LINK.findall(content)
    else:
        page = _DocumentHTML()
        page.feed(text)
        page.close()
        content = "\n".join(line.strip() for line in "".join(page.parts).splitlines() if line.strip())
        links = page.links
    lines = (line for line in content.splitlines() if line.strip())
    content = "\n".join(line[i:i + 1200] for line in lines for i in range(0, len(line), 1200))
    return content, links, version


def _scope(content):
    """Keep the publisher's wording, including unsupported product rows."""
    sections = list(HEADING.finditer(content))
    supports = re.compile(r"^(?:产品支持情况|产品支持列表|适用产品|Applicability|Product Support(?:ed)?)\b", re.I)
    for index, section in enumerate(sections):
        label = section[1].split("<", 1)[0]
        if supports.search(label.rstrip()) is None:
            continue
        end = sections[index + 1].start() if index + 1 < len(sections) else len(content)
        relevant = re.sub(r"<!--.*?-->", "", content[section.end():end], flags=re.S)
        if "<table" in relevant.lower():
            page = _DocumentHTML()
            page.feed(relevant)
            page.close()
            relevant = "".join(page.parts)
        rows = [" ".join(row.strip().split())[:240].rstrip(" |")
                for row in relevant.splitlines() if row.strip(" |")]
        return rows[:24]
    return []


def _linked_pages(url, links):
    resolved = {}
    for label, target in links:
        if label and (link := _scoped_url(target, url)) and link != url:
            resolved.setdefault((label, link), None)
    return list(resolved)


def _names(value):
    return set(re.findall(r"[\w]+", value.casefold()))


def _matches(label, query):
    if label.casefold() == query.casefold():
        return 2
    if re.search(r"[^\x00-\x7f]", query):
        return int(query.casefold() in label.casefold())
    return int(query.casefold() in _names(label))


def _catalog_page(label, link, qualifiers):
    stem = unquote(link.rsplit("/", 1)[1]).casefold()
    return any(word.casefold() in _names(label) for word in qualifiers) or stem.endswith("_api_list.md")


class OfficialDocs:
    """Online discovery over the official catalog, followed by offline reference reads."""

    def __init__(self, state_dir, *, fetch=None, devkit_fetch=None):
        self.directory = Path(state_dir) / "official-docs"
        self.fetch = fetch
        self.devkit_fetch = devkit_fetch
        self._catalogs = OrderedDict()
        self._lock = Lock()

    @staticmethod
    def optional_sources():
        try:
            from .knowledge_mcp import local_status
        except ImportError:
            return {}
        return local_status()

    def _cache(self, snapshot):
        snapshot.setdefault("product_scope", _scope(snapshot["content"]))
        record = _encode(snapshot)
        reference = _sha(record)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{reference}.json"
        # A failed digest check must be recoverable by retrieving the same
        # original again. Do not follow a stale link out of the snapshot store.
        if path.is_symlink() or not path.is_file() or path.stat().st_size != len(record) or path.read_bytes() != record:
            staged = None
            try:
                with NamedTemporaryFile(dir=self.directory, delete=False) as temp:
                    staged = Path(temp.name)
                    temp.write(record)
                staged.replace(path)
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
        return reference, {key: value for key, value in snapshot.items() if key != "content"}

    def _get(self, url, remaining):
        """Only cache small, commit-pinned catalogs in memory. Tags/HEAD stay live."""
        remaining()
        cacheable = (url.startswith("https://raw.gitcode.com/") and
                     url.endswith(("/README.md", "/guide/index.md")) or
                     url.startswith("https://api.gitcode.com/") and "/contents/docs?ref=" in url)
        if cacheable:
            with self._lock:
                if url in self._catalogs:
                    self._catalogs.move_to_end(url)
                    return self._catalogs[url]
        data = _download(url, remaining)
        if cacheable and len(data) <= 1_200_000:
            with self._lock:
                self._catalogs[url] = data
                if len(self._catalogs) > 8:
                    self._catalogs.popitem(last=False)
        return data

    def _snapshot_hit(self, item, version):
        body = item["content"]
        source = item["source_kind"]
        actual = item.get("document_version")
        metadata = {key: item.get(key) for key in ("title", "source_url", "document_version", "source_kind",
                                                   "source_path", "source_revision") if key in item}
        metadata["version_channel"] = item.get("version_channel") or actual or ""
        metadata["source_sha256"] = item.get("source_sha256") or _sha(body.encode("utf-8"))
        metadata["content"] = body
        relation = "unconfirmed"
        if source != "knowledge_card" and actual and version and RELEASE.fullmatch(actual):
            relation = ("exact" if RELEASE.fullmatch(actual.lower()).groups() ==
                        RELEASE.fullmatch(version.lower()).groups() else "different")
        if version and item.get("version_channel"):
            channel = item["version_channel"].lower()
            if re.fullmatch(r"[0-9]{3,}(?:(?:beta|rc)[0-9]+)?", channel) and channel != _channel(RELEASE.fullmatch(version)):
                relation = "different"
            elif not actual:
                relation = "channel_only"
        if item.get("excerpt_only"):
            metadata["excerpt_only"] = True
        if source == "knowledge_card":
            metadata["evidence_kind"] = "knowledge_hint"
        if item.get("related_paths"):
            metadata["related_paths"] = item["related_paths"]
        reference, saved = self._cache(metadata)
        excerpt = re.sub(r"<!--.*?-->", "", body[:5000], flags=re.S)
        excerpt = "\n".join(line for line in excerpt.splitlines() if line.strip())[:1100]
        # Longer link lists and the body remain available on the offline read.
        if "related_paths" in saved:
            saved["related_paths"] = saved["related_paths"][:4]
        return {**saved, "reference": reference, "version_relation": relation,
                "excerpt": excerpt}

    def search(self, query=None, target=None, limit=3, *, source="auto", path=None, revision=None, offset=None, cancel=None):
        """Compare document versions independently of the execution target."""
        if query is None or isinstance(query, str) and not query.strip():
            if path is None:
                raise ToolProblem("official_query_required", "A public search term or exact source path is required.",
                                  "Supply query for a text search or path for an explicit source lookup.",
                                  execution_state="not_run")
            query = ""
        elif (not isinstance(query, str) or not re.fullmatch(r"[\w .:+()（）,\-，]{1,96}", query.strip())
              or not re.search(r"\w", query)):
            raise ValueError("Use a public API name, qualified symbol, or short topic (max 96 characters)")
        if type(limit) is not int or not 1 <= limit <= 5:
            raise ValueError("limit must be between 1 and 5")
        if source not in ("auto", "manual", "devkit", "knowledge_card", "ascend_doc", "ascend_repo"):
            raise ValueError("source must be auto, manual, devkit, ascend_doc, ascend_repo or knowledge_card")
        if path is not None and (not isinstance(path, str) or not path or len(path) > 768 or source == "manual"):
            raise ValueError("Use a public path from the selected provider")
        if revision is not None and (source not in ("auto", "devkit") or not isinstance(revision, str) or
                                     not re.fullmatch("[0-9a-f]{40}", revision)):
            raise ValueError("revision must be a full asc-devkit commit ID")
        if offset is not None and (source != "ascend_repo" or not path or not path.endswith("/")
                                   or type(offset) is not int or offset < 0):
            raise ValueError("Use a nonnegative offset for an ascend_repo directory path ending in '/'.")
        target = {} if target is None else target
        if not isinstance(target, dict):
            raise ValueError("target must contain the declared CANN version and optional product")
        version = target.get("cann_version") or target.get("cann")
        if version and (not isinstance(version, str) or not RELEASE.fullmatch(version)):
            raise ValueError("Use a CANN release version")
        if target.get("offline"):
            return {"status": "offline", "results": []}
        query = query.strip()
        base = {"query": query, "target_version": version, "target_product": target.get("product") or target.get("arch")}
        if source != "auto":
            providers = [source]
        elif path or revision:
            providers = ["devkit"]
        elif (self.fetch and not self.devkit_fetch) or target.get("edition") == "commercial":
            providers = ["manual"]
        elif self.devkit_fetch and not self.fetch:
            providers = ["devkit"]
        else:
            providers = ["devkit", "manual"] if version else ["devkit"]

        if "devkit" in providers and path:
            try:
                from .devkit import public_path
            except ImportError:
                return {**base, "status": "unconfigured", "reason": "provider_not_installed", "results": []}
            public_path(path)

        def execute(remaining):
            attempts = []
            response = {"status": "no_match", "results": []}
            bytes_left = 10 * 1024 * 1024

            def get(url):
                nonlocal bytes_left
                if remaining() < 0.35:
                    raise TimeoutError("No time left to start another source request")
                if bytes_left <= 0:
                    raise ValueError("Document transfer budget exhausted")
                data = self._get(url, lambda: remaining() - 0.2)
                bytes_left -= len(data)
                if bytes_left < 0:
                    raise ValueError("Document transfer budget exhausted")
                return data

            for provider in providers:
                remaining()
                try:
                    if provider == "manual":
                        current = self._manual(query, target, limit, self.fetch or get)
                    else:
                        if provider == "devkit":
                            from . import devkit
                            current = devkit.search(query, version, limit, release=RELEASE, fetch=self.devkit_fetch or get,
                                                   path=path, revision=revision)
                        else:
                            from . import knowledge_mcp
                            current = knowledge_mcp.search(provider, query,
                                {"cann_version": version, "product": base["target_product"]}, limit,
                                remaining=remaining, path=path, offset=offset)
                        remaining()
                        current["results"] = [self._snapshot_hit(item, version)
                                              for item in current.pop("items", [])[:limit]]
                        if current["results"] and all(hit["version_relation"] == "different" for hit in current["results"]):
                            current["status"] = "version_mismatch"
                except ToolProblem:
                    raise
                except ImportError:
                    current = {"status": "unconfigured", "reason": "provider_not_installed", "results": []}
                except (ValueError, OSError) as exc:
                    current = {"status": "unavailable", "reason": _reason(exc), "results": []}
                attempts.append({"source": provider, **{k: current[k] for k in
                                 ("status", "reason", "document_version", "available_versions") if k in current}})
                if current["results"] or current.get("entries"):
                    response = current
                    break
                if len(attempts) == 1 or response["status"] == "unavailable" and current["status"] != "unavailable":
                    response = current
            return {**base, **response, "attempts": attempts,
                    **({"optional_sources": self.optional_sources()} if not response.get("results") else {})}

        try:
            return within_web_deadline(execute, cancel=cancel, timeout=20)
        except ToolProblem as exc:
            if exc.code not in ("web_request_timeout", "web_request_busy"):
                raise
            return {**base, "status": "unavailable", "reason": exc.code, "results": []}

    def _manual(self, query, target, limit, fetch):
        version = target.get("cann_version") or target.get("cann")
        match = RELEASE.fullmatch(str(version or "").strip())
        if not match:
            return {"status": "target_required", "results": [], "message": "Provide the target CANN release version."}
        channel = _channel(match)
        edition = "canncommercial" if target.get("edition") == "commercial" else "CANNCommunityEdition"
        landing = f"{ORIGIN}{SOURCE}zh/{edition}/{channel}/index/index.html"
        *qualifiers, symbol = query.strip().split("::")
        qualifiers = [name for name in qualifiers if name.casefold() != "ascendc"]
        owner = qualifiers[-1].casefold() if qualifiers else None
        calls = 0
        errors = []
        responses = {}

        def get(url):
            nonlocal calls
            if url not in responses and calls < MAX_FETCHES:
                calls += 1
                try:
                    raw = fetch(url)
                    responses[url] = (raw, *_page(raw, url))
                except ToolProblem:
                    raise
                except (OSError, ValueError) as exc:
                    errors.append(_reason(exc))
                    responses[url] = None
            return responses.get(url)

        results = []
        ready = get(landing)
        if ready is not None:
            roots = [link for label, link in _linked_pages(landing, ready[2]) if "ascend c api" in label.casefold()]
            queue = list(dict.fromkeys(roots))
            owner_pages = set()
            while queue and len(results) < limit and calls < MAX_FETCHES:
                current = queue.pop(0)
                page = get(current)
                if page is None:
                    continue
                links = _linked_pages(current, page[2])
                candidates = sorted(links, key=lambda item: -_matches(item[0], symbol))
                for label, link in candidates:
                    if link in responses or not _matches(label, symbol):
                        continue
                    if owner and current not in owner_pages and owner not in _names(unquote(link)):
                        continue
                    item = get(link)
                    if item is None:
                        continue
                    raw, content, _, actual_version = item
                    heading = next(iter(HEADING.findall(content)), "").split("<", 1)[0].strip()
                    if not _matches(heading, symbol):
                        continue
                    reference, metadata = self._cache({"title": heading, "source_url": link, "source_kind": "manual",
                        "source_sha256": _sha(raw), "document_version": actual_version,
                        "version_channel": channel, "content": content})
                    relation = "channel_only"
                    if actual_version:
                        relation = "exact" if RELEASE.fullmatch(actual_version).groups() == match.groups() else "different"
                    results.append({**metadata, "reference": reference, "version_relation": relation,
                                    "excerpt": "\n".join(content.splitlines()[:12])[:1500]})
                    if len(results) == limit:
                        break
                for label, link in links:
                    if owner and label.casefold() == owner:
                        owner_pages.add(link)
                    if link not in queue and link not in responses and _catalog_page(label, link, qualifiers):
                        queue.append(link)
        if results:
            status = "version_mismatch" if all(item["version_relation"] == "different" for item in results) else "ok"
        else:
            status = "unavailable" if errors else "no_match"
        return {"status": status, "query": query.strip(), "target_version": version,
                "target_product": target.get("product") or target.get("arch"), "version_channel": channel,
                "results": results, **({"reason": errors[0]} if errors else {})}

    def read(self, reference, start_line=1, max_lines=80):
        """Read immutable extracted lines. No network request is made."""
        if not isinstance(reference, str) or not REFERENCE.fullmatch(reference):
            raise ValueError("Use an official document reference returned by search")
        if type(start_line) is not int or start_line < 1 or (
                max_lines is not None and (type(max_lines) is not int or max_lines < 1)):
            raise ValueError("start_line and max_lines must be positive integers")
        try:
            record = (self.directory / f"{reference}.json").read_bytes()
        except FileNotFoundError:
            raise KeyError(reference) from None
        if _sha(record) != reference:
            raise ValueError("Official document snapshot did not match the reference")
        snapshot = json.loads(record)
        lines = snapshot.pop("content").splitlines()
        # A publisher may serialize an entire page on one line. Page over
        # display lines in that case, retaining the original bytes and hash.
        cap = 16_000
        if any(len(line) > cap for line in lines):
            snapshot["wrapped_lines"] = True
            lines = [line[i:i + cap] for line in lines for i in range(0, max(1, len(line)), cap)]
        excerpt, remaining = [], cap
        stop = start_line - 1 + max_lines if max_lines is not None else len(lines)
        for line in lines[start_line - 1:stop]:
            if len(line) > remaining:
                break
            excerpt.append(line)
            remaining -= len(line) + 1
        return {**snapshot, "reference": reference, "start_line": start_line, "total_lines": len(lines),
                "next_line": start_line + len(excerpt) if excerpt and start_line + len(excerpt) <= len(lines) else None,
                "content": "\n".join(excerpt)}
