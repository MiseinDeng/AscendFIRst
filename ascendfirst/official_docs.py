"""Look up Ascend C references in the public CANN manuals and retain exact source snapshots."""

import hashlib
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


ORIGIN = "https://www.hiascend.com"
SOURCE = "/doc_center/source/"
PAGE = re.compile(r"/(?:zh|en)/(?:CANNCommunityEdition|canncommercial)/[a-zA-Z0-9]+/.+\.(?:html|md)")
RELEASE = re.compile(r"(\d)\.(\d)(?:\.(\d|[xX]))?(?:[-.]?(beta|rc)[-.]?(\d+))?", re.I)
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


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _download(url):
    if _scoped_url(url) != url:
        raise ValueError("Unrecognized official document path")
    transport = build_opener(ProxyHandler({}), _NoRedirect())
    request = Request(url, headers={"Accept": "text/html,text/plain,text/markdown", "Accept-Encoding": "identity"})
    with transport.open(request, timeout=5) as response:
        if response.headers.get_content_type() not in {"text/html", "text/plain", "text/markdown", "application/octet-stream"}:
            raise ValueError("Official document was not text")
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Official document exceeds the read budget")
    return raw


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
        rows = [" ".join(row.strip().split())[:240].rstrip(" |")
                for row in content[section.end():end].splitlines() if row.strip(" |")]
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

    def __init__(self, state_dir, *, fetch=None):
        self.directory = Path(state_dir) / "official-docs"
        self.fetch = fetch or _download

    def _cache(self, url, raw, content, version, title):
        snapshot = {"title": title, "source_url": url, "source_sha256": _sha(raw),
                    "document_version": version, "version_channel": url.split("/")[7],
                    "product_scope": _scope(content), "content": content}
        record = _encode(snapshot)
        reference = _sha(record)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{reference}.json"
        if not path.exists():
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

    def search(self, query, target=None, limit=3):
        """Find a CANN Ascend C API or short topic in the specified release channel."""
        if not isinstance(query, str) or not re.fullmatch(r"[\w .:()\-]{1,96}", query.strip()):
            raise ValueError("Use an API name, qualified symbol, or short topic")
        if type(limit) is not int or not 1 <= limit <= 5:
            raise ValueError("limit must be between 1 and 5")
        target = target or {}
        if not isinstance(target, dict):
            raise ValueError("target must contain the declared CANN version and optional product")
        version = target.get("cann_version") or target.get("cann")
        match = RELEASE.fullmatch(str(version or "").strip())
        if not match:
            return {"status": "target_required", "results": [], "message": "Provide the target CANN release version."}
        major, minor, patch, stage, sequence = match.groups()
        channel = major + minor + (patch if patch and patch.isdecimal() else "0")
        if stage:
            channel += stage.lower() + sequence
        edition = "canncommercial" if target.get("edition") == "commercial" else "CANNCommunityEdition"
        landing = f"{ORIGIN}{SOURCE}zh/{edition}/{channel}/index/index.html"
        *qualifiers, symbol = query.strip().split("::")
        qualifiers = [name for name in qualifiers if name.casefold() != "ascendc"]
        owner = qualifiers[-1].casefold() if qualifiers else None
        calls = 0
        errors = 0
        responses = {}

        def get(url):
            nonlocal calls, errors
            if url not in responses and calls < MAX_FETCHES:
                calls += 1
                try:
                    raw = self.fetch(url)
                    responses[url] = (raw, *_page(raw, url))
                except (OSError, ValueError):
                    errors += 1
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
                    reference, metadata = self._cache(link, raw, content, actual_version, heading)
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
                "results": results}

    def read(self, reference, start_line=1, max_lines=80):
        """Read immutable extracted lines. No network request is made."""
        if not isinstance(reference, str) or not REFERENCE.fullmatch(reference):
            raise ValueError("Use an official document reference returned by search")
        if type(start_line) is not int or start_line < 1 or type(max_lines) is not int or not 1 <= max_lines <= 120:
            raise ValueError("Use a positive start line and a range of at most 120 lines")
        try:
            record = (self.directory / f"{reference}.json").read_bytes()
        except FileNotFoundError:
            raise KeyError(reference) from None
        if _sha(record) != reference:
            raise ValueError("Official document snapshot did not match the reference")
        snapshot = json.loads(record)
        lines = snapshot.pop("content").splitlines()
        stop = min(start_line + max_lines - 1, len(lines))
        excerpt = lines[start_line - 1:stop]
        while excerpt and len("\n".join(excerpt)) > 16_000:
            excerpt.pop()
        return {**snapshot, "reference": reference, "start_line": start_line, "total_lines": len(lines),
                "next_line": start_line + len(excerpt) if excerpt and start_line + len(excerpt) <= len(lines) else None,
                "content": "\n".join(excerpt)}
