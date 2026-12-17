"""Optional read-only adapters for operator-configured Ascend knowledge servers."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager, suppress
from functools import partial
from hashlib import sha256
from html import unescape
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote, urlsplit

from .feedback import ToolProblem


_PREFIXES = {"ascend_doc": "ASCENDFIRST_ASCEND_DOC_MCP", "knowledge_card": "ASCENDFIRST_KNOWLEDGE_CARD_MCP"}
_CARD_REPO = "https://gitcode.com/cann/cannbot-knowledge"
_MAX_CONTENT = 120_000
_MAX_RESPONSE = 512_000
_REPO_DIRECTORY_PAGE = 40
_RELEASE = re.compile(r"\b\d{1,2}\.\d{1,2}\.\d{1,2}(?:(?:-|\.)(?:alpha|beta|rc)\.?\d+)?\b", re.I)
_COMMIT = re.compile(r"[a-f0-9]{40}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_CARD_PATH = re.compile(r"(?:common|contrib|model|ops|runtime)(?:/[\w.+-]+)+")
_PLATFORM_ID = re.compile(r"[a-z0-9][a-z0-9_]{0,31}")
_PLATFORM_HELP = "Set product to the cannbot-knowledge platform ID in lowercase letters, digits and underscores."
_COMMUNITY = "https://www.hiascend.com"
_REPO_URL = re.compile(r"https://(?:atomgit\.com|gitcode\.com|github\.com)/([A-Za-z0-9_-]+/[A-Za-z0-9_-][\w.-]*)")


class _Unavailable(ValueError):
    """An adapter result can report this reason without exposing connection details."""


def _result(status, items=(), reason=None):
    return {"status": status, "items": list(items), **({"reason": reason} if reason else {})}


def _public_term(value, length):
    return (isinstance(value, str) and bool(re.fullmatch(r"[\w .:+()（）,\-，]{1,%d}" % length, value.strip()))
            and bool(re.search(r"\w", value)))


def _config(source):
    prefix = _PREFIXES[source]
    command, url = (os.environ.get(prefix + suffix) for suffix in ("_COMMAND", "_URL"))
    if bool(command) == bool(url):
        if command:
            raise _Unavailable("conflicting_configuration")
        return None
    if command:
        try:
            argv = json.loads(command) if len(command) <= 4096 else None
        except ValueError:
            argv = None
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 16 or
                not all(isinstance(item, str) and not any(ord(char) < 32 for char in item) for item in argv) or
                not Path(argv[0]).is_absolute() or (os.name == "nt" and Path(argv[0]).suffix.lower() != ".exe")):
            raise _Unavailable("invalid_command_configuration")
        return argv
    try:
        parsed = urlsplit(url)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (len(url) > 512 or any(char.isspace() or ord(char) < 32 for char in url) or not parsed.hostname or
                parsed.username is not None or parsed.query or parsed.fragment or parsed.port == 0 or
                not (parsed.scheme == "https" or parsed.scheme == "http" and local)):
            raise ValueError
    except ValueError:
        raise _Unavailable("invalid_url_configuration") from None
    return url


def local_status():
    """Inspect local configuration only. Do not launch anything or expose addresses."""
    status = {}
    for source in _PREFIXES:
        try:
            if not _config(source):
                status[source] = "unconfigured"
                continue
            major = package_version("mcp").partition(".")[0]
            status[source] = "configured" if major == "2" else "sdk_unavailable"
        except PackageNotFoundError:
            status[source] = "sdk_unavailable"
        except _Unavailable as error:
            status[source] = str(error)
    return status


@asynccontextmanager
async def _client(config):
    from mcp import Client, StdioServerParameters

    if isinstance(config, list):
        from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS, stdio_client

        with TemporaryDirectory(prefix="ascendfirst-mcp-") as working, open(os.devnull, "w") as discard:
            system = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PROCESSOR_ARCHITECTURE"}
            child_env = {key: "" for key in DEFAULT_INHERITED_ENV_VARS if key not in system}
            child_env.update(HOME=working, USERPROFILE=working, TMP=working, TEMP=working, TMPDIR=working,
                             CANNBOT_MCP_LOG="off")
            parameters = StdioServerParameters(command=config[0], args=config[1:], env=child_env, cwd=working)
            async with Client(stdio_client(parameters, errlog=discard)) as client:
                yield client
    else:
        import httpx2
        from mcp.client.streamable_http import streamable_http_client

        async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(12.0, connect=5.0)) as http:
            transport = streamable_http_client(config, http_client=http, max_sse_event_size=_MAX_RESPONSE)
            async with Client(transport) as client:
                yield client


async def _call(client, name, arguments):
    response = await client.call_tool(name, arguments)
    structured = response.structured_content
    blocks = [block.text for block in response.content if getattr(block, "type", None) == "text"]
    if response.is_error:
        if isinstance(structured, dict) and structured.get("error_kind") in {"path_not_indexed", "platform_missing"}:
            raise _Unavailable(structured["error_kind"])
        if name == "search" and blocks and any(marker in blocks[0][:320].lower()
                                               for marker in ("platform is required", "unknown platforms:")):
            raise _Unavailable("platform_missing")
        if name == "read_card" and blocks and any(
                marker in blocks[0][:120].lower()
                for marker in ("card file does not exist:", "card is not present in the knowledge index:")):
            raise _Unavailable("path_not_indexed")
        raise _Unavailable("tool_rejected")
    if isinstance(structured, dict):
        try:
            size = len(json.dumps(structured, ensure_ascii=False, separators=(",", ":")))
        except (TypeError, ValueError, RecursionError):
            raise _Unavailable("invalid_response") from None
        if size > _MAX_RESPONSE:
            raise _Unavailable("invalid_response")
        return structured
    if len(blocks) != 1 or len(blocks[0]) > _MAX_RESPONSE:
        raise _Unavailable("invalid_response")
    if name == "get_repo_file":
        return blocks[0]  # A file containing JSON is still the original text.
    try:
        payload = json.loads(blocks[0])
    except ValueError:
        return blocks[0]
    if not isinstance(payload, dict):
        raise _Unavailable("invalid_response")
    return payload


def _doc_url(value):
    if not isinstance(value, str) or len(value) > 800 or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    if re.match(r"(?:zh|en)/[\w-]+/[\w.-]+/", value):
        value = "/doc_center/source/" + value
    try:
        url = urlsplit(value if not value.startswith("/") else _COMMUNITY + value)
        path = unquote(url.path)
        if (url.scheme != "https" or url.hostname not in {"www.hiascend.com", "hiascend.com"} or
                url.username is not None or url.port not in (None, 443) or url.query or url.fragment or
                not path.startswith(("/doc_center/source/", "/document/detail/", "/en-sg/document/detail/")) or
                "\\" in path or "%" in path or "//" in path or any(item in {".", ".."} for item in path.split("/")) or
                any(ord(char) < 32 for char in path)):
            return None
        return url.geturl()
    except ValueError:
        return None


def _card_path(value):
    if not isinstance(value, str) or len(value) > 360:
        return None
    path = value.removeprefix("/").removesuffix(".md")
    return path if _CARD_PATH.fullmatch(path) and not {".", ".."}.intersection(path.split("/")) else None


def _repo_path(value):
    if not isinstance(value, str) or len(value) > 500:
        return None
    parts = value.removesuffix("/").split("/")
    if len(parts) >= 2 and all(re.fullmatch(r"[\w-][\w .()+@,~-]*", part) for part in parts):
        return value if len(parts) > 2 else "/".join(parts) + "/"
    return None


def _title(title, fallback):
    return " ".join(title.split())[:240] if isinstance(title, str) and title.strip() else fallback


def _version(*values):
    for value in values:
        if isinstance(value, str) and (match := _RELEASE.search(value[:240])):
            return match.group()
    return None


def _channel(version):
    if not version:
        return None
    match = re.fullmatch(r"(\d{1,2})\.(\d)\.(\d)(?:[-.](alpha|beta|rc)\.?(\d+))?", version, re.I)
    return "".join(value or "" for value in match.groups()).lower() if match else None


def _doc_body(payload, fallback):
    if isinstance(payload, dict):
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            raise _Unavailable("document_unavailable")
        text, link = data.get("content"), data.get("url", fallback)
        return text, link, data.get("version"), data.get("title"), data.get("path"), bool(data.get("truncated"))
    header, separator, body = payload.replace("\r\n", "\n").partition("\n\n")
    if not separator or not header.startswith("> 文档链接："):
        raise _Unavailable("document_unavailable")
    link = header.splitlines()[0].removeprefix("> 文档链接：").strip()
    version = next((line for line in header.splitlines() if line.startswith("> 产品版本：")), None)
    origin = next((line.removeprefix("> 源文件路径：").split("（", 1)[0].strip()
                   for line in header.splitlines() if line.startswith("> 源文件路径：")), None)
    body = body.rsplit("\n\n---\n数据来源：", 1)[0]
    body, clipped = re.subn(r"\n\n⚠\ufe0f?\s*本文档共\s*\d+\s*字符[^\n]*\s*$", "", body)
    title = re.search(r"(?m)^#\s+([^\n]+)|<h1\b[^>]*>(.*?)</h1>", body, re.I | re.S)
    heading = unescape(re.sub(r"<[^>]*>", "", title[1] or title[2])) if title else None
    return body, link, version, heading, origin, bool(clipped)


async def _docs(client, query, target, limit, path, items):
    requested = target.get("cann_version")
    if path is not None:
        candidates = [{"url": path, "title": query or path}]
    else:
        arguments = {"keyword": quote(query), "tab": "DOC", "limit": limit * 2, "output": "json"}
        if target.get("product"):
            arguments["product"] = target["product"]
        if channel := _channel(requested):
            arguments["version"] = channel
        payload = await _call(client, "search_docs", arguments)
        data = payload.get("data", payload) if isinstance(payload, dict) else None
        if not isinstance(data, dict) or payload.get("meta", {}).get("degraded"):
            raise _Unavailable("search_unavailable")
        candidates = [*data.get("results", [])[:limit * 2], *data.get("vectorRecall", [])[:limit * 2]]
    candidates = [entry for entry in candidates if isinstance(entry, dict)]
    candidates.sort(key=lambda entry: _version(entry.get("version")) != requested if requested else False)
    seen = set()
    failures = False
    for entry in candidates:
        source = _doc_url(entry.get("sourcePath") or entry.get("path") or entry.get("firstDetailLink"))
        link = _doc_url(entry.get("url") or entry.get("link") or entry.get("onlineLink") or entry.get("链接"))
        location = source or link
        if not location or location in seen:
            continue
        seen.add(location)
        try:
            raw = await _call(client, "get_doc_content", {"url": location, "format": "detail"})
            content, url, version, title, origin, clipped = _doc_body(raw, link or location)
            url = _doc_url(url)
            if not url or not isinstance(content, str) or not content.strip() or len(content) > _MAX_CONTENT:
                raise _Unavailable("document_unavailable")
            source_path = urlsplit(_doc_url(origin) or location).path
            channel = re.search(r"/(?:source|detail)/(?:zh|en)/[^/]+/([\w.-]+)/", source_path)
            items.append({"title": _title(title or entry.get("title") or entry.get("标题"), query), "source_url": url,
                          "source_kind": "ascend_doc", "source_path": source_path,
                          "document_version": _version(version, entry.get("version")), "content": content,
                          **({"version_channel": channel[1]} if channel else {}),
                          **({"excerpt_only": True} if clipped else {})})
        except _Unavailable:
            failures = True
        if len(items) == limit or len(seen) == limit + 1:
            break
    if any(item.get("excerpt_only") for item in items):
        return "upstream_excerpt"
    return "document_unavailable" if failures or candidates and not items else None


def _card_revision(payload):
    state = payload.get("index", {}).get("built_repository_state", {})
    value = state.get("commit")
    return value if isinstance(value, str) and _COMMIT.fullmatch(value) and state.get("dirty") is False else None


def _related_paths(page, own_path):
    related = []
    for header in (page.get("source_headers") or [])[:8]:
        if not isinstance(header, str) or not re.fullmatch(r"(?:include|impl)/.+\.(?:h|hpp|hh|hxx|inc|inl)", header):
            continue
        try:
            from .devkit import public_path
            path = public_path(header)
        except (ImportError, ValueError):
            continue
        if not any(item["path"] == path for item in related):
            related.append({"path": path, "source": "devkit", "label": "header_hint"})
    for row in (page.get("links") or [])[:8]:
        if not isinstance(row, dict) or not isinstance(handle := row.get("path"), str) or handle.startswith("/"):
            continue
        if (path := _card_path(handle)) and path != own_path and not any(item["path"] == path for item in related):
            related.append({"path": path, "source": "knowledge_card", "label": _title(row.get("text"), "card_link")})
    return related[:8]


async def _read_card(client, path):
    pages, offset, revision, digest = [], 0, None, None
    for _ in range(3):
        page = await _call(client, "read_card", {"path": path, "offset": offset, "limit": 200})
        if (not isinstance(page, dict) or _card_path(page.get("path")) != path or
                not isinstance(page.get("content"), str) or page.get("offset") != offset):
            raise _Unavailable("card_unavailable")
        current = page.get("card_sha256")
        page_revision = _card_revision(page)
        if (not isinstance(current, str) or not _SHA256.fullmatch(current) or
                offset and (current != digest or page_revision != revision)):
            raise _Unavailable("card_changed")
        revision, digest = page_revision, current
        pages.append(page["content"])
        if sum(map(len, pages)) > _MAX_CONTENT:
            break
        if not page.get("truncated"):
            content = "".join(pages)
            if sha256(content.encode("utf-8")).hexdigest() != digest:
                raise _Unavailable("card_changed")
            url = f"{_CARD_REPO}/blob/{revision}/knowledge/{quote(path)}.md" if revision else None
            related = _related_paths(page, path)
            return {"title": _title(page.get("title"), path), "source_url": url, "source_kind": "knowledge_card",
                    "source_path": path, "source_revision": revision, "source_sha256": digest, "content": content,
                    **({"related_paths": related} if related else {})}
        next_offset = page.get("next_offset")
        if type(next_offset) is not int or next_offset <= offset:
            break
        offset = next_offset
    raise _Unavailable("card_unavailable")


async def _cards(client, query, target, limit, path, items):
    if path is not None:
        paths = [path]
    else:
        response = await _call(client, "search", {"query": query, "platform": [target["product"]], "limit": limit})
        if not isinstance(response, dict) or not isinstance(response.get("results"), list):
            raise _Unavailable("search_unavailable")
        paths = dict.fromkeys(_card_path(row.get("path")) for row in response["results"][:limit] if isinstance(row, dict))
    failure = None
    for path in paths:
        try:
            if not path:
                raise _Unavailable("invalid_card_path")
            items.append(await _read_card(client, path))
        except _Unavailable as error:
            failure = str(error)
    return failure


async def _repos(client, query, target, limit, path, items, *, offset=0):
    """Return index entries for discovery. Only an opened file becomes a readable snapshot."""
    args = {"keyword": query, "output": "json"}
    if path:
        org, name, file = path.split("/", 2)
        args.update(org=org, keyword=name)
    index = await _call(client, "search_repos", args)
    if not isinstance(index, dict) or not isinstance(index.get("data", {}).get("results"), list):
        raise _Unavailable("search_unavailable")
    for row in index["data"]["results"]:
        url = row.get("repoUrl") if isinstance(row, dict) else None
        match = _REPO_URL.fullmatch(url) if isinstance(url, str) else None
        if not match:
            continue
        key = match[1] + "/"
        if not path:
            items.append({"type": "repository", "path": key, "source_url": url,
                          "summary": _title(row.get("summary"), match[1])})
            if len(items) == limit:
                break
        elif path.startswith(key):
            # Do not let a server's fuzzy repo correction select a different project.
            break
    else:
        if path:
            raise _Unavailable("path_not_indexed")
    if not path:
        return None
    if path.endswith("/"):
        tree = await _call(client, "list_repo_files", {"repoUrl": url, "path": file, "output": "json"})
        data = tree.get("data") if isinstance(tree, dict) else None
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _Unavailable("directory_unavailable")
        children = {}
        for entry in rows:
            child = entry.get("path") if isinstance(entry, dict) else None
            if (not isinstance(child, str) or not child.startswith(file) or "/" in child[len(file):].rstrip("/")
                    or not child[len(file):].rstrip("/") or not _repo_path(key + child)):
                continue
            directory = entry.get("isDir") is True
            child_path = key + child.rstrip("/") + ("/" if directory else "")
            children[child_path] = {"type": "directory" if directory else "file", "path": child_path}
        if rows and not children:
            raise _Unavailable("directory_unavailable")
        meta = tree.get("meta")
        partial_listing = data.get("truncated") is True or (isinstance(meta, dict) and meta.get("degraded") is True)
        status = "ok"
        if partial_listing:
            status = "partial" if children else "unavailable"
        end = offset + _REPO_DIRECTORY_PAGE
        next_offset = end if end < len(children) else None
        return {**_result(status, reason="upstream_directory_partial" if partial_listing else None),
                "entries": [children[name] for name in sorted(children)[offset:end]],
                "directory": path, "offset": offset, "next_offset": next_offset,
                "available_entries": len(children),
                "limitation": "Pages cover direct children returned by the indexed repository provider. "
                              "The upstream directory tool has no pagination parameter.",
                **({"next_step": "Repeat with the same directory path and pass next_offset as offset."}
                   if next_offset is not None else {})}
    body = await _call(client, "get_repo_file", {"repoUrl": url, "filePath": file})
    if not isinstance(body, str) or not body.strip() or len(body) > _MAX_CONTENT:
        raise _Unavailable("document_unavailable")
    # The index SHA identifies the index. A branch read has no proof of the file's commit.
    branch = row.get("resolvedRef")
    if isinstance(branch, str) and re.fullmatch(r"[\w-][\w.-]{0,100}", branch):
        url += f"/blob/{branch}/{quote(file)}"
    items.append({"title": path, "source_kind": "ascend_repo", "source_path": path,
                  "source_url": url, "document_version": None, "content": body})


async def _bounded(config, query, target, limit, path, remaining, retrieve, items):
    async def lookup():
        async with _client(config) as client:
            return await retrieve(client, query, target, limit, path, items)

    # Keep time for the SDK to close a started stdio process (including a Windows job).
    cleanup = (5.0 if os.name == "nt" else 7.0) if isinstance(config, list) else 0
    if remaining() <= cleanup:
        raise _Unavailable("timeout")
    task = asyncio.create_task(lookup())
    try:
        while not task.done():
            seconds = remaining() - cleanup
            if seconds <= 0:
                raise _Unavailable("timeout")
            await asyncio.wait((task,), timeout=min(seconds, 0.1))
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task


def search(source, query, target, limit, *, remaining, path=None, offset=None):
    """Query one explicitly chosen source with public terms and return bounded source material."""
    sources = {"ascend_doc": (_docs, _doc_url), "knowledge_card": (_cards, _card_path),
               "ascend_repo": (_repos, _repo_path)}
    if source not in sources:
        raise ValueError("Unknown MCP knowledge source")
    try:
        config = _config("ascend_doc" if source == "ascend_repo" else source)
    except _Unavailable as error:
        return _result("unavailable", reason=str(error))
    if config is None:
        return _result("unconfigured")
    if path is not None and (query is None or isinstance(query, str) and not query.strip()):
        query = ""
    elif not _public_term(query, 96):
        raise ValueError("Use a short public query for keyword searches.")
    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("Use a short public query and a result limit between 1 and 5")
    product = target.get("product")
    if not isinstance(product, str) or not _public_term(product.replace(" / ", " ").replace("&", " "), 120):
        product = None
    elif product:
        product = product.strip()
    target = {"product": product, "cann_version": _version(target.get("cann_version"))}
    retrieve, validate = sources[source]
    if path is not None and not (path := validate(path)):
        return _result("unavailable", reason="invalid_source_path")
    if offset is not None:
        if source != "ascend_repo" or not path or not path.endswith("/") or type(offset) is not int or offset < 0:
            raise ValueError("Use a nonnegative offset for an ascend_repo directory path.")
        retrieve = partial(retrieve, offset=offset)
    if source == "knowledge_card" and path is None and not _PLATFORM_ID.fullmatch(product or ""):
        return _result("target_required", reason=_PLATFORM_HELP)
    items = []
    try:
        failure = asyncio.run(_bounded(config, query.strip(), target, limit, path, remaining, retrieve, items))
    except ToolProblem:
        raise
    except ImportError:
        failure = "sdk_unavailable"
    except _Unavailable as error:
        failure = str(error)
    except Exception:
        failure = "connection_or_protocol_error"
    if isinstance(failure, dict):
        return failure
    if failure == "platform_missing":
        return _result("target_required", items, _PLATFORM_HELP)
    if failure == "path_not_indexed" and not items:
        return _result("no_match", reason=failure)
    if source == "ascend_repo" and items and "type" in items[0]:
        return {**_result("partial" if failure else "ok", reason=failure), "entries": items}
    if failure:
        return _result("partial" if items else "unavailable", items, failure)
    return _result("ok" if items else "no_match", items)
