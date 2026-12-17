"""Permission-scoped, source-verifiable search over the workspace's derived index."""

import hashlib
import json
import re
import unicodedata
from contextlib import nullcontext
from itertools import zip_longest
from pathlib import Path
from typing import Protocol

from .context import history_read as read_context_history
from .feedback import ToolProblem
from .history import source_kind, transcript
from .store import decode, public_chat_row


KINDS = ("history", "tool", "memory", "ticket", "skill", "knowledge")
METADATA, TITLE, ANCHORS, BODY = range(4)
FRAGMENT_SIZE = 1800
MAX_TERM = 512
MAX_QUERY_TERMS = 24
PAGE_SIZE = 32
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_MESSAGE = re.compile(r"(?P<scope>[^/]+)/messages/(?P<seq>[1-9][0-9]*)(?:/result)?\Z")


class Retriever(Protocol):
    """A backend returns authorized, ranked clip references for literal query branches."""

    def search(self, query, *, scopes, kinds=None, limit=20, explicit=(), clip_chars=360, owner_path=None):
        ...


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _norm(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slots(values):
    return ",".join("?" for _ in values)


def _sequence(values):
    return (values,) if isinstance(values, str) else tuple(values or ())


def _side(value):
    if not isinstance(value, str):
        return False
    first = re.split(r"[:/]", value.casefold(), maxsplit=1)[0]
    return first in {"side", "side_chat", "side-chat", "sidechat", "compact"}


def _terms(query):
    values = _sequence(query)
    if len(values) > MAX_QUERY_TERMS:
        raise ValueError("Too many query branches")
    if any(not isinstance(value, str) or "\0" in value or len(_norm(value)) > MAX_TERM for value in values):
        raise ValueError("Query branches must be bounded text")
    return tuple(dict.fromkeys(value.strip() for value in values if value.strip()))


def _locator(raw, start, end):
    fields = raw.copy() if isinstance(raw, dict) else {"source": raw} if raw is not None else {}
    return {**fields, "start": start, "end": end}


def _revision_key(revision):
    if type(revision) is int and 0 <= revision < (1 << 63):
        return revision
    if isinstance(revision, str) and revision and len(revision) <= 160:
        return int(_digest(revision)[:15], 16)
    raise ValueError("Invalid search revision")


def _messages_text(body):
    return body.get("content") if isinstance(body, dict) else body


class SearchIndex:
    def __init__(self, store, resolvers=None):
        self.store = store
        self.redact = None
        self.resolvers = {"history": self._history_source, "tool": self._history_source}
        self.resolvers.update(resolvers or {})

    def register(self, kind, resolver):
        if kind not in KINDS or not callable(resolver):
            raise ValueError("Invalid search source resolver")
        self.resolvers[kind] = resolver

    def _clean(self, value):
        return self.redact(value) if self.redact else value

    def _clean_fields(self, value):
        if isinstance(value, str):
            return self._clean(value)
        if isinstance(value, list):
            return [self._clean_fields(item) for item in value]
        if isinstance(value, dict):
            return {self._clean(key): self._clean_fields(item) for key, item in value.items()}
        return value

    def replace(self, kind, scope, owner, revision, text, *, title="", topic="", anchors=(), locator=None,
                digest=None, updated_at=None, origin=None, db=None):
        """Replace one current searchable document atomically with its FTS postings."""
        if kind not in KINDS or not isinstance(scope, str) or not scope or not isinstance(owner, str) or not owner:
            raise ValueError("A known search kind, scope and owner are required")
        if locator is not None and not isinstance(locator, (str, dict)):
            raise ValueError("A locator must be a string or object")
        locator_fields = [locator.get(key) for key in ("scope", "origin", "source")] if isinstance(locator, dict) else [locator]
        if any(_side(value) for value in (scope, origin, *locator_fields)):
            return False
        if any(self._clean(value) != value for value in (scope, owner)) or self._clean_fields(locator) != locator:
            return False
        anchors = _sequence(anchors)
        if not all(isinstance(value, str) for value in (text, title, topic, *anchors)):
            raise ValueError("Search text, titles, topics and anchors must be strings")
        rev = _revision_key(revision)
        raw_digest = _digest(text)
        digest = raw_digest if digest is None else digest
        if not isinstance(digest, str) or not _HASH.fullmatch(digest):
            raise ValueError("A source digest must be SHA-256")
        safe_text, title, topic = [self._clean(value) for value in (text, title, topic)]
        anchors = [self._clean(anchor) for anchor in anchors if anchor]
        aliases = [owner, digest, topic, title]
        if isinstance(locator, str):
            aliases.append(locator)
        elif isinstance(locator, dict):
            aliases.extend(locator[key] for key in ("path", "source", "ticket_id", "id", "ref", "source_hash", "eval_key")
                           if isinstance(locator.get(key), str))
            if isinstance(locator.get("path"), str):
                aliases.append(locator["path"].replace("\\", "/").rsplit("/", maxsplit=1)[-1])
        meta = _json({
            "revision": revision, "digest": digest, "raw_digest": raw_digest, "title": title[:360],
            "locator": locator, "indexed_digest": _digest(safe_text), "updated_at": str(updated_at or ""),
            "owner_key": _norm(owner).strip(),
            "aliases": sorted({_norm(self._clean(value)).strip() for value in aliases if value.strip()}),
            "titles": _norm("\n".join(filter(None, (title, topic)))), "anchors": _norm("\n".join(anchors)),
        })
        rows = [(METADATA, meta)]
        for offset, value in ((TITLE, _norm("\n".join(filter(None, (title, topic))))),
                              (ANCHORS, _norm("\n".join(anchors)))):
            if value:
                rows.append((offset, value))
        step = FRAGMENT_SIZE - MAX_TERM
        for start in range(0, len(safe_text), step):
            rows.append((BODY + start, _norm(safe_text[start:start + FRAGMENT_SIZE])))
            if start + FRAGMENT_SIZE >= len(safe_text):
                break
        with self.store.transaction() if db is None else nullcontext(db) as conn:
            previous = conn.execute("""SELECT norm FROM fragments WHERE kind=? AND scope=? AND owner=?
                                       AND offset=0 LIMIT 1""", (kind, scope, owner)).fetchone()
            if previous is not None and previous["norm"] == meta:
                return False
            self.remove(kind, scope, owner, db=conn)
            for offset, value in rows:
                fid = conn.execute("INSERT INTO fragments(kind,scope,owner,rev,offset,norm) VALUES (?,?,?,?,?,?)",
                                   (kind, scope, owner, rev, offset, value)).lastrowid
                conn.execute("INSERT INTO search(rowid,norm) VALUES (?,?)", (fid, value))
        return True

    def remove(self, kind, scope, owner, *, db=None):
        with self.store.transaction() if db is None else nullcontext(db) as conn:
            rows = conn.execute("SELECT fid,norm FROM fragments WHERE kind=? AND scope=? AND owner=?",
                                (kind, scope, owner)).fetchall()
            conn.executemany("INSERT INTO search(search,rowid,norm) VALUES ('delete',?,?)",
                             ((row["fid"], row["norm"]) for row in rows))
            return conn.execute("DELETE FROM fragments WHERE kind=? AND scope=? AND owner=?",
                                (kind, scope, owner)).rowcount

    @staticmethod
    def _filters(scopes, kinds):
        scopes = tuple(dict.fromkeys(_sequence(scopes)))
        kinds = tuple(dict.fromkeys(KINDS if kinds is None else _sequence(kinds)))
        if any(not isinstance(scope, str) or not scope for scope in scopes) or any(kind not in KINDS for kind in kinds):
            raise ValueError("Invalid search scope or kind")
        return tuple(scope for scope in scopes if not _side(scope)), kinds

    def _branch(self, term, tier, scopes, kinds, owner_path=None):
        scope_sql = f"m.scope IN ({_slots(scopes)}) AND m.kind IN ({_slots(kinds)})"
        metadata = "CASE WHEN json_valid(m.norm) THEN m.norm ELSE '{}' END"
        updated = f"json_extract({metadata},'$.updated_at')"
        params = (*scopes, *kinds)
        if owner_path is not None:
            prefix = owner_path + "/"
            scope_sql += " AND (m.owner=? OR substr(m.owner,1,?)=?)"
            params += (owner_path, len(prefix), prefix)
        if tier == 1:
            sql = f"""SELECT m.*,m.norm AS metadata,-1 AS found_offset,'' AS found
                      FROM fragments m WHERE {scope_sql} AND m.offset=0
                        AND EXISTS (SELECT 1 FROM json_each({metadata},'$.aliases') WHERE value=?)
                      ORDER BY (json_extract({metadata},'$.owner_key')=?) DESC,
                               {updated} DESC,m.fid DESC LIMIT ? OFFSET ?"""
            params += (term, term)
        else:
            indexed = len(term) >= 3
            source = "search JOIN fragments f ON f.fid=search.rowid" if indexed else "fragments f"
            criterion = "search MATCH ?" if indexed else "instr(f.norm,?)>0"
            region = "f.offset IN (1,2)" if tier == 2 else "f.offset>=3"
            sql = f"""WITH candidates AS (
                         SELECT m.*,m.norm AS metadata,f.offset AS found_offset,f.norm AS found,
                                {updated} AS stamp,
                                row_number() OVER (
                                    PARTITION BY m.fid ORDER BY f.offset
                                ) AS choice
                         FROM {source} JOIN fragments m
                           ON (m.kind,m.scope,m.owner,m.rev)=(f.kind,f.scope,f.owner,f.rev) AND m.offset=0
                         WHERE {scope_sql} AND {region} AND {criterion}
                       )
                       SELECT * FROM candidates WHERE choice=1
                       ORDER BY stamp DESC,fid DESC LIMIT ? OFFSET ?"""
            params += ('"' + term.replace('"', '""') + '"' if indexed else term,)
        for page in self._pages(sql, params):
            yield from page

    def _pages(self, sql, params):
        offset = 0
        while True:
            rows = self.store.query(sql, (*params, PAGE_SIZE, offset))
            yield rows
            if len(rows) < PAGE_SIZE:
                return
            offset += len(rows)

    def _explicit(self, ref, scopes, kinds, owner_path=None):
        if isinstance(ref, str):
            if len(ref) <= MAX_TERM:
                yield from self._branch(_norm(ref).strip(), 1, scopes, kinds, owner_path)
            return
        if not isinstance(ref, dict):
            raise ValueError("Explicit references must be IDs or search reference objects")
        if ref.get("scope") not in scopes or ref.get("kind") not in kinds or not isinstance(ref.get("owner"), str):
            return
        if owner_path is not None and ref["owner"] != owner_path and not ref["owner"].startswith(owner_path + "/"):
            return
        row = self.store.one("""SELECT *,norm AS metadata,-1 AS found_offset,'' AS found FROM fragments
                               WHERE kind=? AND scope=? AND owner=? AND offset=0""",
                             (ref["kind"], ref["scope"], ref["owner"]))
        if row:
            meta = self._metadata(row)
            if meta is not None and all(key not in ref or ref[key] == meta[key] for key in ("revision", "digest")):
                yield row

    @staticmethod
    def _metadata(row):
        try:
            meta = json.loads(row["metadata"])
            if (not isinstance(meta, dict) or not _HASH.fullmatch(meta["digest"])
                    or not _HASH.fullmatch(meta["raw_digest"]) or not _HASH.fullmatch(meta["indexed_digest"])
                    or _revision_key(meta["revision"]) != row["rev"] or "locator" not in meta
                    or not all(isinstance(meta[key], str) for key in ("title", "titles", "anchors"))
                    or not isinstance(meta["aliases"], list)):
                return None
            return meta
        except (TypeError, KeyError, ValueError):
            return None

    def _reference(self, row, meta):
        return {**{key: row[key] for key in ("kind", "scope", "owner")},
                "revision": meta["revision"], "digest": meta["digest"], "locator": meta["locator"]}

    def _resolve(self, ref, meta):
        resolver = self.resolvers.get(ref["kind"])
        if resolver is None:
            raise KeyError(ref["kind"])
        value = resolver(ref)
        if isinstance(value, dict):
            for key in ("revision", "digest"):
                if key in value and value[key] != ref[key]:
                    raise ValueError("Source binding changed")
            value = value["text"]
        if not isinstance(value, str) or _digest(value) != meta["raw_digest"]:
            raise ValueError("Source digest changed")
        safe = self._clean(value)
        return safe, safe != value

    @staticmethod
    def _char_index(text, position):
        if len(text) == len(_norm(text)):
            return position
        low, high = 0, len(text)
        while low < high:
            middle = (low + high) // 2
            if len(_norm(text[:middle])) < position:
                low = middle + 1
            else:
                high = middle
        return low

    def _hit(self, row, terms, tier, clip_chars):
        meta = self._metadata(row)
        if meta is None:
            return None
        ref = self._reference(row, meta)
        offset = max(0, row["found_offset"] - BODY)
        resolved = ref["kind"] in self.resolvers
        if resolved:
            try:
                source, redacted = self._resolve(ref, meta)
            except (OSError, KeyError, RuntimeError, TypeError, ValueError):
                return None
            if _digest(source) != meta["indexed_digest"]:
                return None
            part = source[offset:offset + FRAGMENT_SIZE] if row["found_offset"] >= BODY else source
        else:
            part, redacted = row["found"], False
            if row["found_offset"] < BODY:
                fallback = self.store.one("""SELECT norm FROM fragments WHERE kind=? AND scope=? AND owner=?
                                             AND rev=? AND offset>=3 ORDER BY offset LIMIT 1""",
                                          (row["kind"], row["scope"], row["owner"], row["rev"]))
                part = fallback["norm"] if fallback else ""
        folded = _norm(part)
        branch_terms = [_norm(term) for term in terms]
        positions = [position for term in branch_terms if (position := folded.find(term)) >= 0]
        start = max(0, self._char_index(part, min(positions)) - clip_chars // 3) if positions else 0
        end = min(start + clip_chars, len(part))
        matches = [term for term in terms if (folded_term := _norm(term)) in folded
                   or folded_term in meta["titles"] or folded_term in meta["anchors"] or folded_term in meta["aliases"]]
        location = _locator(ref["locator"], offset + start, offset + end)
        if redacted or not resolved:
            location["view"] = "redacted" if redacted else "normalized"
        return {**ref, "locator": location,
                "tier": tier, "title": meta["title"], "matched_terms": matches, "snippet": part[start:end]}

    def search(self, query, *, scopes, kinds=None, limit=20, explicit=(), clip_chars=360, owner_path=None):
        scopes, kinds = self._filters(scopes, kinds)
        if type(limit) is not int or not 0 <= limit <= 512 or type(clip_chars) is not int or not 1 <= clip_chars <= 4096:
            raise ValueError("Invalid search limit or excerpt length")
        terms = tuple(term for term in _terms(query) if self._clean(term) == term)
        if not scopes or not kinds or not limit:
            return []
        references = (explicit,) if isinstance(explicit, dict) else _sequence(explicit)
        if len(references) > MAX_QUERY_TERMS:
            raise ValueError("Too many explicit references")
        tiers = [(0, [self._explicit(ref, scopes, kinds, owner_path) for ref in references])]
        tiers.extend((tier, [self._branch(_norm(term), tier, scopes, kinds, owner_path) for term in terms])
                     for tier in (1, 2, 3))
        hits, seen = [], set()
        for tier, branches in tiers:
            for row in (row for batch in zip_longest(*branches) for row in batch if row is not None):
                identity = tuple(row[key] for key in ("kind", "scope", "owner", "rev"))
                if identity in seen:
                    continue
                seen.add(identity)
                hit = self._hit(row, terms, tier, clip_chars)
                if hit is not None:
                    hits.append(hit)
                    if len(hits) >= limit:
                        return hits
        return hits

    def read(self, ref, *, scopes, start=None, end=None, limit=4096):
        scopes, kinds = self._filters(scopes, None)
        if not isinstance(ref, dict) or not scopes:
            raise KeyError("An authorized index reference is required")
        row = next(self._explicit(ref, scopes, kinds), None)
        if row is None:
            raise KeyError("Search source is unavailable")
        meta = self._metadata(row)
        canonical = self._reference(row, meta)
        source, redacted = self._resolve(canonical, meta)
        supplied = ref.get("locator")
        bounds = supplied if isinstance(supplied, dict) else {}
        start = bounds.get("start", 0) if start is None else start
        end = bounds.get("end", len(source)) if end is None else end
        if (any(type(value) is not int for value in (start, end, limit))
                or not 0 <= start <= end or not 1 <= limit <= 65536):
            raise ValueError("Invalid source character range")
        end = min(end, len(source), start + limit)
        if end < start:
            raise ValueError("Source range starts beyond the end")
        location = _locator(canonical["locator"], start, end)
        if redacted:
            location["view"] = "redacted"
        return {**canonical, "content": source[start:end], "locator": location,
                "length": len(source)}

    def _message(self, scope, seq):
        row = self.store.one("""SELECT m.seq AS id,m.turn_id,m.role,m.body AS content,m.meta,t.epoch,
                                       json_extract(t.context,'$.origin') AS origin
                                 FROM messages m JOIN turns t ON t.id=m.turn_id
                                 WHERE m.seq=? AND json_extract(t.context,'$.scope')=?""", (seq, scope))
        return decode(row, ("content", "meta")) if row and not _side(row["origin"]) else None

    def _history_source(self, ref):
        row = self._message(ref["scope"], ref["owner"])
        if (row is None or row["epoch"] != ref["revision"]
                or ref["scope"] == "router" and row["meta"].get("intake") is not None):
            raise KeyError("Message reference changed")
        if source_kind(row["role"], row["meta"]) != ref["kind"]:
            raise KeyError("Message is not an original history source")
        value = _messages_text(row["content"])
        if not isinstance(value, str):
            raise KeyError("Message has no display content")
        return value

    def _delegated_tool_in_project(self, row, tool_id, project_id):
        # Resolve only the request that owns this receipt. Its arguments are
        # authority checks, not part of the page returned to the recipient.
        request = self.store.one("""SELECT body AS content,meta FROM messages
                                  WHERE turn_id=? AND group_no=? AND role='assistant' AND seq<?
                                  ORDER BY seq DESC LIMIT 1""", (row["turn_id"], row["group_no"], row["id"]))
        if not request or not isinstance(tool_id, str):
            return False
        request = decode(request, ("content", "meta"))
        if (request["meta"].get("intake") is not None or request["meta"].get("display_only") is not None
                or not isinstance(request["content"], dict)):
            return False
        requests = request["content"].get("tool_calls") or ()
        calls = [call for call in requests if isinstance(call, dict) and call.get("id") == tool_id]
        if len(calls) != 1:
            return False
        name, args = calls[0].get("name"), calls[0].get("arguments")
        if name != row["meta"].get("tool_name") or not isinstance(args, dict) or name in ("list_projects", "list_tickets"):
            return False
        if name == "workspace":
            args = args.get("params")
            if not isinstance(args, dict) or not (args.get("project_id") or args.get("ticket_id")):
                return False
        if args.get("project_id") is not None and args["project_id"] != project_id:
            return False
        if ticket_id := args.get("ticket_id"):
            if not isinstance(ticket_id, str):
                return False
            ticket = self.store.one("SELECT project_id FROM tickets WHERE id=?", (ticket_id,))
            if ticket is None or ticket["project_id"] != project_id:
                return False
        if root := args.get("root"):
            if project_id is None or not isinstance(root, str):
                return False
            project = self.store.project(project_id)
            if project is None or project["archived"]:
                return False
            path = Path(root).expanduser()
            if path.is_absolute() and path != Path(project["root"]):
                return False
        return True

    def delegated_message(self, locator, project_id, *, cursor=None, active_refs=None):
        """Resolve one explicit reference, never the neighboring turns or a private intake."""
        match = _MESSAGE.fullmatch(locator) if isinstance(locator, str) else None
        if match is None or locator != f"router/messages/{match['seq']}":
            raise ToolProblem("invalid_reference", "Expected a delegated router message.",
                              "Pass one exact router/messages/... reference from this assignment.")
        unavailable = ToolProblem("reference_unavailable", "This message is unavailable to the active assignment.",
                                  "Use a supplied original reference from this project and current conversation.")
        row = self.store.one("""SELECT m.seq AS id,m.turn_id,m.group_no,m.role,m.body AS content,m.meta,t.epoch,
                                       json_extract(t.context,'$.origin') AS origin
                                FROM messages m JOIN turns t ON m.turn_id=t.id
                                WHERE m.seq=? AND json_extract(t.context,'$.scope')='router' AND t.status<>'pending'
                                 AND t.epoch=coalesce((SELECT json_extract(value,'$') FROM settings
                                                       WHERE key='history.epoch:router'),0)
                                 AND CASE WHEN json_type(t.context,'$.effective_project_id') IS NOT NULL
                                          THEN json_extract(t.context,'$.effective_project_id')
                                          ELSE json_extract(t.context,'$.project_id') END IS ?""", (match["seq"], project_id))
        if row is None or _side(row["origin"]):
            raise unavailable
        row = decode(row, ("content", "meta"))
        if _side(row["meta"].get("origin")) or row["meta"].get("display_only") is not None:
            raise unavailable
        row = public_chat_row(row)
        if row is None or source_kind(row["role"], row["meta"]) is None:
            raise unavailable
        body = row["content"] if isinstance(row["content"], dict) else {}
        refs = {tuple(ref) for ref in (*row["meta"].get("memory_refs", ()), *body.get("memory_refs", ()))}
        if refs and (active_refs is None or active_refs(refs) != refs):
            raise unavailable
        text = _messages_text(row["content"])
        if not isinstance(text, str) or not text:
            raise unavailable
        if row["role"] == "tool" and not self._delegated_tool_in_project(row, body.get("tool_call_id"), project_id):
            raise unavailable
        item = {"role": row["role"], "content": self._clean(text)}
        if row["role"] == "tool" and isinstance(body.get("tool_status"), str):
            item["tool_status"] = self._clean(body["tool_status"])
        content = _json(item)
        revision = "delegated:" + _digest(_json([locator, row["epoch"], project_id, content]))
        result = read_context_history([{"role": "user", "locator": locator, "content": content}], locator,
                                      budget=4096, revision=revision, cursor=cursor, radius=0)
        if (row["epoch"] != self.store.get_setting("history.epoch:router", 0)
                or refs and active_refs(refs) != refs):
            raise unavailable
        if result.get("cursor"):
            result["next_step"] = "Pass the same reference and the returned cursor to read the next page."
        return result

    def history_read(self, locator, *, scopes, budget=4096, estimate=None, cursor=None, radius=None, tools=(),
                     intake_turn_id=None, protocol="openai_compatible"):
        scopes, _ = self._filters(scopes, None)
        if isinstance(locator, dict):
            locator = locator.get("source", locator.get("locator"))
            if isinstance(locator, dict):
                locator = locator.get("source")
        match = _MESSAGE.fullmatch(locator) if isinstance(locator, str) else None
        if match is None:
            # A valid locator from a private consultation is scoped to that loop.
            if isinstance(locator, str) and re.fullmatch(r"[\w:./-]+/[0-9a-f]{32}", locator):
                raise KeyError("History locator is outside authorized scopes")
            raise ToolProblem("invalid_locator", "Expected a history locator string or an object with source.",
                              "Copy the returned locator directly, without JSON encoding or extra quotes.")
        if match["scope"] not in scopes:
            raise KeyError("History locator is outside authorized scopes")
        if isinstance(cursor, dict) and "source" in cursor and "revision" not in cursor:
            raise ToolProblem("invalid_cursor", "A search excerpt is not a page cursor.",
                              "Pass its locator alone. Only use cursor from a previous history_read page.")
        if radius is None:
            radius = cursor.get("radius", 1) if isinstance(cursor, dict) else 1
        if type(radius) is not int or not 0 <= radius <= 16:
            raise ValueError("History radius must be between 0 and 16 nearby turns. "
                             "To page, pass the returned locator and cursor without radius.")
        scope = match["scope"]
        source = self._message(scope, match["seq"])
        if source and scope == "router" and source["turn_id"] != intake_turn_id:
            source = public_chat_row(source)
        if source is None:
            raise KeyError("History source is unavailable")
        neighbors = [source["turn_id"]]
        for relation, direction in (("<", "DESC"), (">", "ASC")):
            rows = self.store.query(f"""SELECT id,json_extract(context,'$.origin') AS origin
                                       FROM turns WHERE epoch=? AND json_extract(context,'$.scope')=?
                                       AND id{relation}? ORDER BY id {direction} LIMIT ?""",
                                    (source["epoch"], scope, source["turn_id"], radius))
            neighbors.extend(row["id"] for row in rows if not _side(row["origin"]))
        rows = self.store.query(f"""SELECT seq AS id,turn_id,role,body AS content,meta FROM messages
                                    WHERE turn_id IN ({_slots(neighbors)}) ORDER BY seq""", neighbors)
        visible = []
        for row in rows:
            row["scope"] = scope
            decode(row, ("content", "meta"))
            if scope == "router" and row["turn_id"] != intake_turn_id:
                row = public_chat_row(row)
            if row is not None:
                visible.append(row)
        display_fields = {"role", "content", "locator", "tool_calls", "tool_call_id", "tool_status"}
        messages = [self._clean_fields({k: v for k, v in msg.items() if k in display_fields})
                    for msg in transcript(visible, recovery=True)]
        return read_context_history(messages, locator, budget=budget, estimate=estimate, revision=source["epoch"],
                                    cursor=cursor, radius=radius, tools=tools, protocol=protocol)
