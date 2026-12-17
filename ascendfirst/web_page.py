"""Read a public, unauthenticated web page without a browser."""

import ipaddress
import re
import socket
import ssl
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import quote, unquote, unquote_plus, urljoin, urlsplit, urlunsplit

from .feedback import ToolProblem
from .web_transport import NonPublicAddress, PublicConnection, public_address, within_web_deadline


_TIMEOUT = 12
_MAX_REDIRECTS = 4
_MAX_URL = 2048
_MAX_BODY = 1024 * 1024
_MAX_TEXT = 16_000
_CONTENT_TYPES = {"text/html", "application/xhtml+xml", "text/plain", "text/markdown"}
_REDIRECTS = {301, 302, 303, 307, 308}
_LOCAL_SUFFIXES = (".local", ".localhost", ".localdomain", ".internal", ".home.arpa", ".test", ".invalid",
                   ".example", ".corp", ".lan", ".home", ".onion")
_CREDENTIAL_FIELDS = {
    "accesstoken", "apikey", "auth", "authorization", "awsaccesskeyid", "clientsecret", "credential", "idtoken",
    "key", "passwd", "password", "refreshtoken", "secret", "sig", "signature", "token", "xamzcredential",
    "xamzsecuritytoken", "xamzsignature", "xgoogcredential", "xgoogsignature",
}
_CREDENTIAL_VALUE = re.compile(r"(?<!\w)(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{30,}|sk-[\w-]{24,}|"
                               r"AKIA[A-Z0-9]{16}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,})", re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


def _invalid_url():
    return ToolProblem("web_invalid_url", "The page URL must be a public HTTP or HTTPS URL without credentials.",
                       "Use the public article or documentation URL.", execution_state="not_run")


def _blocked_address():
    return ToolProblem("web_address_blocked", "This page resolves to a local, private, or reserved address.",
                       "Use a publicly accessible web page.", execution_state="not_run")


def _check_url_text(url):
    if (not isinstance(url, str) or not url or len(url) > _MAX_URL or "\\" in url
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)):
        raise _invalid_url()


def _has_credentials(parts):
    values = f"{parts.path}?{parts.query}#{parts.fragment}"
    if _CREDENTIAL_VALUE.search(unquote(values)):
        return True
    for field in re.findall(r"[?&#;/]([^=?&#;/]+)=", values):
        name = re.sub(r"[^a-z0-9]", "", unquote_plus(field).lower())
        if name in _CREDENTIAL_FIELDS:
            return True
    return False


def _public_url(url):
    _check_url_text(url)
    try:
        parts = urlsplit(url)
        port = parts.port
        hostname = parts.hostname
        default_port = {"http": 80, "https": 443}.get(parts.scheme)
        if (default_port is None or not hostname or "@" in parts.netloc or "%" in hostname
                or port not in (None, default_port) or _has_credentials(parts)):
            raise _invalid_url()
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            hostname = hostname.removesuffix(".").encode("idna").decode("ascii").lower()
            if len(hostname) > 253 or not all(_LABEL.fullmatch(label) for label in hostname.split(".")):
                raise _invalid_url()
            if "." not in hostname or hostname.endswith(_LOCAL_SUFFIXES):
                raise _blocked_address()
            authority = hostname
        else:
            if not public_address(address):
                raise _blocked_address()
            hostname = str(address)
            authority = f"[{hostname}]" if address.version == 6 else hostname
        if parts.netloc.startswith("[") and not authority.startswith("["):
            raise _invalid_url()
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
    except ToolProblem:
        raise
    except (UnicodeError, ValueError):
        raise _invalid_url() from None
    target = path + (f"?{query}" if query else "")
    return urlunsplit((parts.scheme, authority, path, query, "")), hostname, default_port, authority, target


# Content selectors and row-wise table extraction adapted from openJiuwen
# agent-core v0.1.22, Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# Licensed under Apache-2.0. This adaptation uses the standard HTMLParser.
# https://gitcode.com/openJiuwen/agent-core/blob/v0.1.22/openjiuwen/harness/tools/web/fetch_webpage.py
class _PageText(HTMLParser):
    _hidden = {"aside", "button", "canvas", "footer", "form", "iframe", "nav", "noscript", "object", "script",
               "style", "svg", "template"}
    _hidden_roles = {"banner", "complementary", "contentinfo", "navigation", "search"}
    _chrome = {"aside", "breadcrumb", "footer", "menu", "nav", "navbar", "recommend", "related", "share",
               "sidebar", "toolbar"}
    _content = {"article", "article-body", "article-content", "content", "detail", "entry-content", "main",
                "main-content", "news", "post", "post-body", "post-content"}
    _void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    _block = {"article", "blockquote", "br", "dd", "div", "dl", "dt", "h1", "h2", "h3", "h4", "h5", "h6",
              "header", "hr", "li", "main", "ol", "p", "section", "table", "tr", "ul"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden_tag = None
        self.hidden_depth = 0
        self.main_tag = None
        self.main_depth = 0
        self.main_start = None
        self.best_section = None
        self.page = []
        self.text_size = 0
        self.title = []
        self.open_graph_title = ""
        self.in_title = False
        self.pre = None
        self.row_cells = None

    def handle_starttag(self, tag, attrs):
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth += 1
            return
        attrs = dict(attrs)
        role = (attrs.get("role") or "").casefold()
        classes = set((attrs.get("class") or "").casefold().split())
        outside_header = self.main_tag is None and (tag == "header" or "header" in classes)
        if (tag in self._hidden or role in self._hidden_roles or classes & self._chrome or outside_header
                or "hidden" in attrs or (attrs.get("aria-hidden") or "").casefold() == "true"):
            if tag not in self._void:
                self.hidden_tag = tag
                self.hidden_depth = 1
            return
        if tag == "title":
            self.in_title = True
        if tag == "meta" and attrs.get("property") == "og:title" and not self.open_graph_title:
            self.open_graph_title = attrs.get("content") or ""
        if self.main_tag is None and tag not in self._void:
            semantic = role == "main" or tag == "main"
            if semantic or tag == "article" or classes & self._content or attrs.get("id") in self._content:
                self.main_tag = tag
                self.main_start = (len(self.page), self.text_size, semantic)
        if tag == self.main_tag:
            self.main_depth += 1
        if tag == "pre" and self.pre is None:
            self.pre = []
        elif tag == "br" and self.pre is not None:
            self.pre.append("\n")
        elif self.pre is not None:
            return
        elif tag == "tr":
            self.page.append(("\n", False))
            self.row_cells = 0
        elif tag in {"td", "th"} and self.row_cells is not None:
            if self.row_cells:
                self.handle_data(" | ")
            self.row_cells += 1
        elif tag in self._block:
            self.handle_data("\n")

    def handle_endtag(self, tag):
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth -= 1
                if not self.hidden_depth:
                    self.hidden_tag = None
            return
        if tag == "title":
            self.in_title = False
        if tag == "pre":
            self._finish_pre()
        if tag == "tr":
            self.row_cells = None
        if self.pre is None and tag in self._block:
            self.handle_data("\n")
        if tag == self.main_tag:
            self.main_depth -= 1
            if not self.main_depth:
                self._finish_section()

    def handle_data(self, data):
        if self.hidden_tag:
            return
        if self.in_title:
            self.title.append(data)
            return
        if self.pre is None:
            if self.row_cells is not None:
                data = data.replace("\r", " ").replace("\n", " ")
            self.page.append((data, False))
        else:
            self.pre.append(data)
        self.text_size += len(data.strip())

    def _finish_pre(self):
        if self.pre is not None:
            self.page.append(("".join(self.pre).replace("\x00", ""), True))
            self.pre = None

    def _finish_section(self):
        if self.main_start is not None:
            start, original_size, semantic = self.main_start
            size = self.text_size - original_size
            score = (semantic, size)
            if size and (self.best_section is None or score > self.best_section[0]):
                self.best_section = (score, start, len(self.page))
            self.main_start = None
            self.main_tag = None

    def body(self):
        self._finish_pre()
        self._finish_section()
        _, start, end = self.best_section or (None, 0, len(self.page))
        blocks, prose = [], []
        for value, verbatim in self.page[start:end]:
            if verbatim:
                if text := _text_lines("".join(prose)):
                    blocks.append(text)
                prose.clear()
                if value.strip():
                    blocks.append(value)
            else:
                prose.append(value)
        if text := _text_lines("".join(prose)):
            blocks.append(text)
        return "\n".join(blocks)


def _text_lines(text):
    return "\n".join(line for raw in text.splitlines() if (line := " ".join(raw.replace("\x00", "").split())))


def _extract(body, content_type, charset):
    html = content_type in {"text/html", "application/xhtml+xml"}
    if not charset and html:
        meta = re.search(rb"<meta\b[^>]*\bcharset\s*=\s*['\"]?([a-zA-Z0-9_-]+)", body[:8192], re.IGNORECASE)
        if meta:
            charset = meta[1].decode("ascii")
    try:
        text = body.decode(charset or "utf-8-sig", errors="replace")
    except (LookupError, UnicodeError):
        text = body.decode("utf-8-sig", errors="replace")
    if not html:
        text = text.replace("\x00", "")
        return "", text if text.strip() else ""
    parser = _PageText()
    parser.feed(text)
    parser.close()
    title = " ".join(("".join(parser.title).strip() or parser.open_graph_title).split())[:240]
    return title, parser.body()


def _read(url, remaining):
    visited = set()
    for _ in range(_MAX_REDIRECTS + 1):
        remaining()
        url, hostname, port, authority, target = _public_url(url)
        if url in visited:
            break
        visited.add(url)
        connection = PublicConnection(hostname, port, remaining=remaining)
        try:
            connection.request("GET", target, headers={"Host": authority, "Accept-Encoding": "identity",
                               "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown",
                               "User-Agent": "AscendFIRst Public Page Reader", "Connection": "close"})
            with connection.getresponse() as response:
                if response.status in _REDIRECTS:
                    location = response.getheader("Location")
                    _check_url_text(location)
                    remaining()
                    try:
                        url = urljoin(url, location)
                    except ValueError:
                        raise _invalid_url() from None
                    continue
                if response.status != 200:
                    raise ToolProblem("web_http_error", f"The public site returned HTTP {response.status}.",
                                      "Try another public source for the same content.")
                content_type = response.headers.get_content_type()
                encoding = response.getheader("Content-Encoding", "identity").strip().lower()
                disposition = response.getheader("Content-Disposition", "").partition(";")[0].strip().lower()
                if (not response.headers.get("Content-Type") or content_type not in _CONTENT_TYPES
                        or encoding != "identity" or disposition == "attachment"):
                    raise ToolProblem("web_unsupported_content", "This URL did not return a supported page or text document.",
                                      "Use an HTML or plain-text public page.")
                body = response.read(_MAX_BODY + 1)
                title, text = _extract(body[:_MAX_BODY], content_type, response.headers.get_content_charset())
                remaining()
                if not text:
                    raise ToolProblem("web_no_readable_text", "No readable text was found in the page response.",
                                      "Try a static page or an alternate public source.")
                return {"title": title, "text": text[:_MAX_TEXT], "url": url, "content_type": content_type,
                        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "truncated": len(body) > _MAX_BODY or len(text) > _MAX_TEXT}
        except NonPublicAddress:
            raise _blocked_address() from None
        except TimeoutError:
            remaining()
            raise ToolProblem("web_request_timeout", "The public page request timed out.",
                              "Try again or use another public source.") from None
        except ssl.SSLCertVerificationError:
            remaining()
            raise ToolProblem("web_tls_error", "The public site's TLS certificate could not be verified.",
                              "Use a source with a valid HTTPS certificate.") from None
        except socket.gaierror:
            remaining()
            raise ToolProblem("web_dns_error", "The public site's hostname could not be resolved.",
                              "Check the hostname or use another public source.") from None
        except (OSError, HTTPException):
            remaining()
            raise ToolProblem("web_connection_failed", "The connection to the public site failed.",
                              "Check the public URL or try another source.") from None
        finally:
            connection.close()
    raise ToolProblem("web_redirect_limit", "The public page redirected too many times or formed a loop.",
                      "Use the direct public page URL.")


def read_web_page(url, *, cancel=None):
    """Return bounded static text from a public HTTP(S) source."""
    _public_url(url)
    return within_web_deadline(lambda remaining: _read(url, remaining), cancel=cancel, timeout=_TIMEOUT)
