"""Read-only public web search through the Bing RSS endpoint."""

import http.client
import ipaddress
import re
import unicodedata
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

from . import __version__
from .feedback import ToolProblem
from .web_transport import PublicConnection, public_address, request_timeout, within_web_deadline


_BING_HOST = "cn.bing.com"
_MAX_QUERY = 128
_MAX_LIMIT = 8
_MAX_RESPONSE = 256 * 1024
_RSS_TYPES = {"application/rss+xml", "application/xml", "text/xml"}
_PRIVATE_HOST = re.compile(r"\b(?:localhost|[a-z0-9-]+\.(?:local|internal|lan|corp|home))\.?(?![.\w-])", re.I)
_PRIVATE_QUERY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bBearer\s+[\w.+/-]{6,}|"
    r"(?:\b(?:authorization|api[ _-]?key|(?:access[ _-]?)?token|secret|password|passwd|credential)|密码|密钥|访问令牌)\s*[:=]\s*\S|"
    r"\b(?:sk-[\w-]{12,}|gh[pousr]_[\w]{12,}|github_pat_[\w]{12,}|AKIA[A-Z0-9]{16})\b|"
    r"(?<!\w)[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b|"
    r"\b(?:https?|ftp)://[^\s/]+@|\bfile://|\b[A-Z]:[\\/]|\\\\|(?:^|\s)(?:~[/\\]|/(?:users|home|root|private|mnt)/)|"
    r"(?<!\d)(?:1[3-9]\d{9}|\d{6}(?:19|20)\d{9}[0-9X])(?!\d)",
    re.I,
)
_IPV4_TEXT = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])")
_IPV6_TEXT = re.compile(r"(?<![\w:])(?:[\da-f]{0,4}:){2,7}[\da-f:]{0,4}(?![\w:])", re.I)


def _problem(code, message, next_step):
    return ToolProblem(code, message, next_step, execution_state="not_run")


def _private_ip(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not public_address(address)


def _public_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or any(
            char.isspace() or not char.isprintable() or char == "\\" for char in value):
        return False
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return False
    return (parsed.scheme in {"http", "https"} and bool(host) and parsed.username is None
            and ("." in host.rstrip(".") or ":" in host) and port != 0
            and not _PRIVATE_HOST.search(host) and not _private_ip(host.rstrip(".")))


def _validated_query(query):
    if not isinstance(query, str) or not 1 <= len(query) <= _MAX_QUERY or not query.strip() or not query.isprintable():
        raise _problem("web_search_query_invalid", f"Enter a one-line query with 1 to {_MAX_QUERY} characters.",
                       "Use short public search terms.")
    public_text = unicodedata.normalize("NFKC", query)
    if (_PRIVATE_QUERY.search(public_text) or _PRIVATE_HOST.search(public_text) or any(
            _private_ip(match.group()) for pattern in (_IPV4_TEXT, _IPV6_TEXT) for match in pattern.finditer(public_text))):
        raise _problem("web_search_private_query", "The query contains information that appears private.",
                       "Remove credentials, personal identifiers, and local addresses. Search using public keywords.")
    return " ".join(query.split())


def _response_error(status):
    if status == 429:
        return _problem("web_search_rate_limited", "The search service returned a rate limit.",
                        "Wait before retrying, or report that web search is temporarily unavailable.")
    if status in (408, 504):
        return request_timeout()
    if 300 <= status < 400:
        return _problem("web_search_redirect", "The search service returned a redirect.",
                        "Report that the configured search endpoint did not return results.")
    return _problem("web_search_unavailable", "The search service did not return a successful response.",
                    "Report that web search was unavailable. Retry later if the failure was temporary.")


def _invalid_response():
    return _problem("web_search_invalid_response", "The search service response was unreadable or exceeded its limits.",
                    "Report that web search could not be verified.")


def _download(query, remaining):
    path = "/search?" + urlencode({"format": "rss", "q": query})
    connection = PublicConnection(_BING_HOST, 443, remaining=remaining, connect_timeout=2.0)
    try:
        connection.request("GET", path, headers={"Host": _BING_HOST, "User-Agent": f"AscendFIRst/{__version__}",
                           "Accept-Encoding": "identity", "Accept": "application/rss+xml, application/xml, text/xml"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise _response_error(response.status)
            if (response.headers.get_content_type() not in _RSS_TYPES
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or response.length is not None and not 0 <= response.length <= _MAX_RESPONSE):
                raise _invalid_response()
            body = response.read(_MAX_RESPONSE + 1)
            if len(body) > _MAX_RESPONSE or response.length not in (0, None):
                raise _invalid_response()
            return body
    except http.client.IncompleteRead:
        raise _invalid_response() from None
    except TimeoutError:
        raise request_timeout() from None
    except (OSError, http.client.HTTPException):
        raise _problem("web_search_unavailable", "Could not connect to the search service or read its response.",
                       "Report that web search was unavailable, or retry later if needed.") from None
    finally:
        connection.close()


class _Snippet(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignored = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"} and self.ignored is None:
            self.ignored = tag
        elif tag in {"br", "p", "div", "li"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.ignored == tag:
            self.ignored = None

    def handle_data(self, text):
        if self.ignored is None:
            self.parts.append(text)


def _text(value, limit):
    parser = _Snippet()
    parser.feed(value)
    parser.close()
    text = " ".join("".join(char for char in "".join(parser.parts)
                            if char.isprintable() or char.isspace()).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


# Adapted from openJiuwen agent-core v0.1.22, harness/tools/web/free_search.py.
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved. Apache-2.0.
# We filter navigation URLs while reading the feed, without a model assessor.
def _is_search_navigation_url(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    engine = any(host == domain or host.endswith("." + domain) for domain in ("bing.com", "duckduckgo.com"))
    return engine and parsed.path.rstrip("/") in {"", "/s", "/ns", "/search", "/html", "/link"}


def _parse(body, limit):
    try:
        markup = body.decode("utf-8-sig")
        if re.search(r"<!\s*(?:doctype|entity)\b", markup, re.I):
            raise _invalid_response()
        root = ElementTree.fromstring(markup)
    except (ElementTree.ParseError, UnicodeError):
        raise _invalid_response() from None
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None or not channel.findtext("title", "").strip():
        raise _invalid_response()
    results, seen = [], set()
    for item in channel.iterfind("item"):
        title = _text(item.findtext("title", ""), 160)
        url = item.findtext("link", "").strip()
        if not title or url in seen or not _public_url(url) or _is_search_navigation_url(url):
            continue
        result = {"title": title, "url": url, "snippet": _text(item.findtext("description", ""), 360)}
        if date := _text(item.findtext("pubDate", ""), 64):
            result["date"] = date
        results.append(result)
        seen.add(url)
        if len(results) == limit:
            break
    if not results and channel.find("item") is not None:
        raise _invalid_response()
    return results


def _select(query, limit, remaining):
    """Preserve engine order. A missed identifier can get one alternate ordering."""
    def fetch(terms):
        return _parse(_download(terms, remaining), 16)

    def matches(row, term):
        return term.casefold() in (row["title"] + " " + row["snippet"]).casefold()

    rows = fetch(query)
    info = {}
    # Some feeds overweight the first word. Preserve quoted terms, operators
    # and site constraints verbatim. Both attempts share a single deadline.
    if re.fullmatch(r"[\w .-]+", query) and not re.search(r"\b(?:AND|OR|NOT)\b|(?:^| )-", query):
        for item in re.finditer(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,}", query):
            term = item.group()
            if not (any(c.isalpha() for c in term) and any(c.isdigit() for c in term)):
                continue
            matched = [r for r in rows if matches(r, term)]
            if not matched and item.start() and remaining() > 2:
                rest = (query[:item.start()].strip() + " " + query[item.end():].strip()).strip()
                alternate = " ".join((term + " " + rest).split())
                if len(alternate) <= _MAX_QUERY:
                    try:
                        matched = [r for r in fetch(_validated_query(alternate)) if matches(r, term)]
                    except ToolProblem as exc:
                        if exc.code == "web_request_cancelled" or not rows:
                            raise
                        info["alternate_error"] = exc.code
                    if matched:
                        info["matched_query"] = alternate
                        rows = matched
            if matched:
                rows = matched + [row for row in rows if row not in matched]
            else:
                info["unmatched_terms"] = [term]
            break
    return rows[:limit], info


def search_web(query, limit=5, *, cancel=None):
    """Return bounded public search results. Result text is external data."""
    query = _validated_query(query)
    if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
        raise _problem("web_search_limit_invalid", f"The result limit must be between 1 and {_MAX_LIMIT}.",
                       "Omit limit for the default, or select a result count in range.")
    results, info = within_web_deadline(lambda remaining: _select(query, limit, remaining), cancel=cancel)
    return {"status": "ok" if results else "no_results", "source": "bing_rss",
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "results": results, **info}
