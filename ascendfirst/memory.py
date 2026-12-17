"""Searchable experience cards and evidence-driven distillation."""

import hashlib
import json
import re
import unicodedata

from .store import encode, new_id, now


_MARKDOWN = "<!-- ascendfirst-experience "
_CURRENT = """
    SELECT m.id,m.scope,m.topic,m.version,r.source,r.author,r.body,r.anchors,r.conditions,
           r.state,r.pinned,r.digest,r.updated_at
    FROM memory m JOIN revisions r ON (r.id,r.version)=(m.id,m.version)
"""
_HISTORY = _CURRENT.replace("(r.id,r.version)=(m.id,m.version)", "r.id=m.id").replace("m.version,r.source", "r.version,r.source")
_ATTRIBUTES = ("title", "kind", "tags", "ticket_id", "evidence", "created_at", "preference")
_EDITABLE = {"title", "body", "kind", "anchors", "conditions", "tags", "ticket_id", "evidence",
             "evidence_refs", "enabled", "state", "pinned", "confirmed"}
_SOURCES = {"user", "assistant", "ticket", "import"}
_HASH = re.compile(r"[0-9a-f]{64}")
_TRANSIENT_RUNS = {"running", "stale", "cancelled", "timed_out", "snapshot_changed", "cleanup_unknown",
                   "environment_unavailable", "protected_changed"}
_VERIFIED_RESULT = "independent_reference_verified"
PREFERENCE_PHASES = ("task", "selection", "usage")
MAX_PREFERENCE_BYTES = 2048
AUTHORITY_ORDER = ("current_user", "applicable_confirmed", "current_verified", "cited_history", "model_or_import")


class MemoryConflict(ValueError):
    def __init__(self, current_version, message="Memory version conflict"):
        super().__init__(message)
        self.current_version = current_version


def _digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _normalize_topic(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A memory topic is required")
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _text_list(value, field):
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Memory {field} must be a list of strings")
    return list(value)


def _anchors(value):
    ordered = {}
    for text in _text_list(value, "anchors"):
        normalized = " ".join(unicodedata.normalize("NFKC", text).split())
        if normalized:
            ordered.setdefault(normalized.casefold(), normalized)
    return list(ordered.values())


def _scope_set(project_id=None, scope=None, scopes=None):
    values = scopes if scopes is not None else scope
    if values is None:
        values = ("workspace", project_id) if project_id else ("workspace",)
    if isinstance(values, str):
        values = (values,)
    return frozenset(values)


def _applicable(required, observed):
    if not isinstance(required, dict):
        return required == observed
    return not required or isinstance(observed, dict) and all(
        key in observed and _applicable(value, observed[key]) for key, value in required.items())


def authority_rank(card, *, conditions=None, ticket_ids=(), current_user=False):
    if current_user:
        return AUTHORITY_ORDER.index("current_user")
    applicable = _applicable(card["conditions"], conditions or {})
    status = card["evidence_status"]
    if card["confirmed"] and applicable and status != "unverifiable":
        return AUTHORITY_ORDER.index("applicable_confirmed")
    if (card["source"] != "import" and applicable and status == "available"
            and set(card["verified_tickets"]).intersection(ticket_ids)):
        return AUTHORITY_ORDER.index("current_verified")
    if status == "available":
        return AUTHORITY_ORDER.index("cited_history")
    return AUTHORITY_ORDER.index("model_or_import")


def _with_boundaries(claim, conditions, support=(), counterexamples=(), limits=""):
    """Record supportive and adverse observations without generalizing their conditions."""
    return {"claim": claim, "conditions": conditions, "support": list(dict.fromkeys(support)),
            "counterexamples": list(dict.fromkeys(counterexamples)), "limits": limits}


def _stage_results(run):
    stages = run.get("evidence", {}).get("stages") or ()
    if isinstance(stages, dict):
        return stages
    return {stage.get("name") or stage.get("stage"): stage for stage in stages if isinstance(stage, dict)}


def _run_conditions(run):
    manifest = run.get("manifest", {})
    identity = manifest.get("identity", {})
    return {name: value for name, value in {
        "target": identity.get("target_identity") or identity.get("target"),
        "inputs": identity.get("input_set_digest") or identity.get("input_data")
                  or identity.get("case_identity") or identity.get("cases"),
        "protocol": identity.get("verifier_protocol") or identity.get("verification_protocol")
                    or identity.get("measurement_protocol") or manifest.get("contract_digest"),
        "environment": identity.get("environment_fingerprint"),
    }.items() if value is not None}


def _repair_pairs(runs):
    by_id = {run["id"]: run for run in runs}
    candidates = []
    for child in runs:
        parent = by_id.get(child.get("parent_run_id"))
        if not parent or parent["id"] == child["id"] or not child.get("diff"):
            continue
        if parent.get("status") in _TRANSIENT_RUNS or child.get("status") in _TRANSIENT_RUNS:
            continue
        if not child.get("ticket_id") or child["ticket_id"] != parent.get("ticket_id"):
            continue
        conditions = _run_conditions(child)
        if not {"target", "protocol", "environment"} <= conditions.keys() or conditions != _run_conditions(parent):
            continue
        parent_stages, child_stages = _stage_results(parent), _stage_results(child)
        for name in parent_stages.keys() & child_stages.keys():
            failure, success = parent_stages[name], child_stages[name]
            logs = [failure.get("stdout"), failure.get("stderr"), failure.get("error")]
            exit_code = failure.get("exit_code")
            if (not name or type(exit_code) is not int or exit_code == 0 or success.get("exit_code") != 0
                    or not any(isinstance(log, str) and log.strip() for log in logs)):
                continue
            candidates.append({"parent_run_id": parent["id"], "run_id": child["id"], "stage": name,
                               "conditions": conditions, "diff": child["diff"], "failure_logs": logs,
                               "limits": "The group of changes restored this stage. Individual causes are unverified."})
    return sorted(candidates, key=lambda item: (item["run_id"], item["stage"]))


def _consolidate_transfers(transfers):
    """Group actual observations under the referenced source revision."""
    groups = {}
    for transfer in transfers:
        if not transfer.get("verified") or not transfer.get("run_id") or not transfer.get("ticket_id"):
            continue
        key = (transfer["memory_id"], transfer["memory_version"])
        groups.setdefault(key, {})[(transfer["ticket_id"], transfer["run_id"])] = transfer
    return [{"memory_id": card_id, "memory_version": revision, "observations": list(observations.values())}
            for (card_id, revision), observations in sorted(groups.items())]


def _markdown_export(cards):
    output = []
    for card in cards:
        body = card["body"]
        metadata = {key: value for key, value in card.items() if key != "body"}
        metadata["body_length"] = len(body)
        header = encode(metadata).replace("--", r"\u002d\u002d")
        title = card["title"].replace("\r", " ").replace("\n", " ")
        output.append(f"{_MARKDOWN}{header} -->\n## {title}\n\n{body}\n\n")
    return "".join(output)


def _markdown_cards(text):
    if not text.strip():
        return []
    if not text.startswith(_MARKDOWN):
        title = re.search(r"^#{1,6}[ \t]+([^\r\n]+)", text, re.MULTILINE)
        return [{"title": title[1] if title else "Imported note", "body": text}]
    cards = []
    while text:
        if not text.startswith(_MARKDOWN):
            raise ValueError("Invalid experience Markdown separator")
        metadata_end = text.index(" -->\n")
        body_start = text.index("\n\n", metadata_end) + 2
        card = json.loads(text[len(_MARKDOWN):metadata_end])
        length = card.pop("body_length")
        if type(length) is not int or length < 0:
            raise ValueError("Invalid experience Markdown body length")
        body_end = body_start + length
        if text[body_end:body_end + 2] != "\n\n":
            raise ValueError("Invalid experience Markdown body length")
        card["body"] = text[body_start:body_end]
        cards.append(card)
        text = text[body_end + 2:]
    return cards


class ExperienceMemory:
    def __init__(self, store, index=None):
        self.store = store
        self.index = store.search_index if index is None else index
        self.index.register("memory", lambda ref: self.resolve_revision(ref["scope"], ref["owner"], ref["revision"]))
        self._index_existing_heads()

    _with_boundaries = staticmethod(_with_boundaries)
    _repair_pairs = staticmethod(_repair_pairs)
    _consolidate_transfers = staticmethod(_consolidate_transfers)

    def _index_existing_heads(self):
        candidates = self.store.query(_CURRENT + """ WHERE r.state='active' AND NOT EXISTS (
            SELECT 1 FROM fragments f
            WHERE f.kind='memory' AND f.scope=m.scope AND f.owner=m.id AND f.offset=0
              AND CASE WHEN json_valid(f.norm) THEN json_extract(f.norm,'$.revision')=m.version ELSE 0 END
        )""")
        for start in range(0, len(candidates), 128):
            with self.store.transaction() as db:
                for row in candidates[start:start + 128]:
                    card = self._candidate(self._read(db, row["id"]), db=db)
                    if card is not None and card["state"] == "active":
                        self._index_card(db, card)

    def _index_card(self, db, card):
        self.index.replace("memory", card["scope"], card["id"], card["version"], card["body"], title=card["title"],
                           topic=card["topic"], anchors=[*card["anchors"], *card["tags"]],
                           locator={"id": card["id"], "start": 0, "end": len(card["body"])},
                           updated_at=card["updated_at"], db=db)

    @staticmethod
    def _read(db, card_id, version=None):
        if version is None:
            return db.execute(_CURRENT + " WHERE m.id=?", (card_id,)).fetchone()
        return db.execute(_HISTORY + " WHERE m.id=? AND r.version=?", (card_id, version)).fetchone()

    def _project(self, row, db=None):
        if row is None:
            return None
        record = dict(row)
        conditions = json.loads(record["conditions"])
        attributes = conditions.get("attributes", conditions)
        citations = "SELECT ref,hash,relation,conditions FROM citations WHERE id=? AND version=? ORDER BY ref,relation"
        args = (record["id"], record["version"])
        rows = self.store.query(citations, args) if db is None else db.execute(citations, args)
        refs = [{**dict(item), "conditions": json.loads(item["conditions"])} for item in rows]
        card = {"title": record["topic"], "kind": "experience", "tags": [], "ticket_id": None, "evidence": {},
                "preference": None,
                "created_at": record["updated_at"], **{key: attributes[key] for key in _ATTRIBUTES if key in attributes},
                **record, "anchors": json.loads(record["anchors"]), "conditions": conditions.get("applicability", {}),
                "enabled": record["state"] == "active", "pinned": bool(record["pinned"]),
                "confirmed": bool(conditions.get("confirmed", record["source"] == "user")),
                "provenance": conditions.get("provenance", {}), "evidence_refs": refs}
        if (not isinstance(conditions, dict) or not isinstance(attributes, dict)
                or not isinstance(card["conditions"], dict) or not isinstance(card["evidence"], dict)
                or not isinstance(card["title"], str) or not isinstance(card["provenance"], dict)
                or ("confirmed" in conditions and type(conditions["confirmed"]) is not bool)
                or any(not isinstance(cite["conditions"], dict) for cite in refs)):
            raise ValueError("Invalid stored memory metadata")
        card["anchors"] = _anchors(card["anchors"])
        card["tags"] = _text_list(card["tags"], "tags")
        return card

    def _candidate(self, row, db=None):
        try:
            return self._project(row, db=db)
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    def _verified_run_files(self, run):
        source = run.get("manifest", {}).get("source", {})
        artifacts = self.store.query("SELECT hash,size FROM artifacts WHERE run_id=?", (run["id"],))
        return all(self.store.verify_object(item["hash"], item["size"]) for item in [*source.values(), *artifacts])

    def _citation_facts(self, cite):
        run = self.store.run(cite["ref"])
        if run is not None:
            if cite["hash"] == run["source_hash"]:
                available = run["status"] not in _TRANSIENT_RUNS and self._verified_run_files(run)
            else:
                artifact = self.store.one("SELECT size FROM artifacts WHERE run_id=? AND hash=? LIMIT 1",
                                          (run["id"], cite["hash"]))
                available = artifact is not None and self.store.verify_object(cite["hash"], artifact["size"])
            verified = available and run["status"] == _VERIFIED_RESULT and run["evidence"].get("verified") is True
            return available, run["ticket_id"] if verified else None
        artifact = self.store.one("SELECT size FROM artifacts WHERE hash=? LIMIT 1", (cite["hash"],))
        return (cite["ref"] == cite["hash"] and artifact is not None
                and self.store.verify_object(cite["hash"], artifact["size"])), None

    def _evidence(self, card):
        if card is None:
            return None
        refs = card["evidence_refs"]
        checked = []
        missing = []
        verified = set()
        for cite in refs:
            try:
                available, ticket_id = self._citation_facts(cite)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                available, ticket_id = False, None
            checked.append({**cite, "evidence_status": "available" if available else "unverifiable"})
            if not available:
                missing.append(cite["ref"])
            if ticket_id is not None:
                verified.add(ticket_id)
        confidence = {
            "user": "user_authored", "assistant": "assistant_suggestion",
            "ticket": "ticket_candidate", "import": "unverified_import",
        }[card["source"]]
        return {**card, "evidence_refs": checked,
                "evidence_status": "unverifiable" if missing else "available" if refs else "unreferenced",
                "missing_evidence": sorted(set(missing)), "verified_tickets": sorted(verified),
                "authority": "unverifiable_evidence" if missing else "user_confirmed" if card["confirmed"] else confidence}

    def get(self, card_id, version=None):
        sql = _CURRENT + " WHERE m.id=?" if version is None else _HISTORY + " WHERE m.id=? AND r.version=?"
        args = (card_id,) if version is None else (card_id, version)
        return self._evidence(self._project(self.store.one(sql, args)))

    def versions(self, card_id):
        rows = self.store.query(_HISTORY + " WHERE m.id=? ORDER BY r.version DESC", (card_id,))
        return [self._evidence(card) for row in rows if (card := self._candidate(row)) is not None]

    def get_for_model(self, card_id, project_id=None, *, scope=None, scopes=None, conditions=None):
        allowed = _scope_set(project_id, scope, scopes)
        row = self.store.one(_CURRENT + " WHERE m.id=? AND r.state='active'", (card_id,))
        if row is None or row["scope"] not in allowed:
            return None
        card = self._candidate(row)
        if card is None or conditions is not None and not _applicable(card["conditions"], conditions):
            return None
        return self._evidence(card)

    def active_refs(self, refs, scopes):
        """Check just the referenced heads, without loading bodies or re-reading artifacts."""
        ids = list({ref[1] for ref in refs})
        valid = set()
        for start in range(0, len(ids), 256):
            batch = ids[start:start + 256]
            marks = ",".join("?" for _ in batch)
            rows = self.store.query(f"""SELECT m.scope,m.id,m.version,r.digest FROM memory m JOIN revisions r
                                      ON (r.id,r.version)=(m.id,m.version)
                                      WHERE r.state='active' AND m.id IN ({marks})""", batch)
            valid.update((r["scope"], r["id"], r["version"], r["digest"]) for r in rows if r["scope"] in scopes)
        return valid.intersection(refs)

    def resolve_revision(self, scope, card_id, revision):
        row = self.store.one(_CURRENT + " WHERE m.id=? AND m.scope=? AND m.version=? AND r.state='active'",
                             (card_id, scope, revision))
        if row is None:
            return None
        return {"text": row["body"], "digest": hashlib.sha256(row["body"].encode()).hexdigest(), "revision": revision}

    def list(self, query="", tags=(), enabled=None, *, scope=None, scopes=None, model=False, limit=None,
             conditions=None, project_id=None):
        allowed = _scope_set(project_id, scope, scopes) if (
            model or scopes is not None or scope is not None or project_id is not None) else None
        if allowed == frozenset() or limit is not None and limit <= 0:
            return []
        terms = query.strip()
        filters = ["r.state!='deleted'"]
        params = []
        if allowed is not None:
            filters.append("m.scope IN (" + ",".join("?" for _ in allowed) + ")")
            params.extend(sorted(allowed))
        if model or enabled is not None:
            filters.append("r.state=?")
            params.append("active" if model or enabled else "disabled")
        sql = _CURRENT + " WHERE " + " AND ".join(filters)
        if terms and enabled is not False:
            indexed_scopes = allowed or {row["scope"] for row in self.store.query("SELECT DISTINCT scope FROM memory")}
            hits = self.index.search(terms, scopes=indexed_scopes, kinds=("memory",), limit=200)
            rows = [row for hit in hits if (row := self.store.one(sql + " AND m.id=? AND m.version=?",
                                                                  (*params, hit["owner"], hit["revision"])))]
        else:
            rows = self.store.query(sql + " ORDER BY r.pinned DESC,r.updated_at DESC,m.id", params)
        tag_set = set((tags,) if isinstance(tags, str) else tags)
        results = []
        for row in rows:
            card = self._candidate(row)
            if card is None or not tag_set.issubset(card["tags"]):
                continue
            if terms and enabled is False:
                text = "\n".join([card["title"], card["body"], *card["anchors"], *card["tags"]]).casefold()
                if not all(token.casefold() in text for token in terms.split()):
                    continue
            if conditions is not None and not _applicable(card["conditions"], conditions):
                continue
            card = self._evidence(card)
            results.append(card)
            if not model and limit is not None and len(results) >= limit:
                break
        if model:
            ticket_ids = [value.removeprefix("ticket:") for value in allowed if value.startswith("ticket:")]
            results.sort(key=lambda card: authority_rank(card, conditions=conditions, ticket_ids=ticket_ids))
        return results[:limit]

    def pins(self, project_id=None, conditions=None, *, scope=None, scopes=None, limit=16):
        allowed = _scope_set(project_id, scope, scopes)
        if not allowed or limit <= 0:
            return []
        placeholders = ",".join("?" for _ in allowed)
        sql = _CURRENT + f""" WHERE m.scope IN ({placeholders}) AND r.state='active' AND r.pinned=1
            AND CASE WHEN json_valid(r.conditions)
                THEN coalesce(json_extract(r.conditions,'$.confirmed'),r.source='user') ELSE 0 END=1
            ORDER BY r.updated_at DESC,m.id"""
        pins = []
        for row in self.store.query(sql, tuple(sorted(allowed))):
            card = self._candidate(row)
            if card is None or not _applicable(card["conditions"], conditions or {}):
                continue
            checked = self._evidence(card)
            if checked["evidence_status"] == "unverifiable":
                continue
            pins.append(checked)
            if len(pins) == limit:
                break
        return pins

    def delivery_cards(self, project_id=None, environment_id=None, *, phases=PREFERENCE_PHASES,
                       allow_reference_pins=True):
        """Select only the active workspace and one project for automatic application."""
        scopes = {"workspace"}
        if project_id:
            scopes.update((project_id, f"project:{project_id}"))
        marks = ",".join("?" for _ in scopes)
        sql = _CURRENT + f""" WHERE m.scope IN ({marks}) AND r.state='active'
            AND CASE WHEN json_valid(r.conditions)
                THEN ((r.source='user' AND json_type(r.conditions,'$.attributes.preference')='object')
                      OR (? AND r.pinned=1
                      AND coalesce(json_extract(r.conditions,'$.confirmed'),r.source='user')=1))
                ELSE 0 END ORDER BY r.updated_at DESC,m.id"""
        options = {"target": environment_id, "environment": environment_id, "environment_id": environment_id}
        if environment_id is None:
            options = {}
        preferred, references = [], []
        for row in self.store.query(sql, (*sorted(scopes), bool(allow_reference_pins))):
            card = self._candidate(row)
            if not card or not _applicable(card["conditions"], options):
                continue
            if rule := card["preference"]:
                phase = rule.get("phase")
                selected = rule.get("environment_id")
                if (not card["confirmed"] or phase not in phases
                        or phase == "usage" and (selected is None or selected != environment_id)):
                    continue
            elif not allow_reference_pins or len(references) >= 16:
                continue
            checked = self._evidence(card)
            if checked["evidence_status"] != "unverifiable":
                (preferred if card["preference"] else references).append(checked)
        preferred.sort(key=lambda card: (card["scope"] != "workspace", card["id"]))
        return preferred + references

    def private_index(self, project_id=None):
        scopes = ["workspace", project_id, f"project:{project_id}"] if project_id else ["workspace"]
        marks = ",".join("?" for _ in scopes)
        return [card for row in self.store.query(_CURRENT + f""" WHERE m.scope IN ({marks}) AND r.state='active'
                ORDER BY r.pinned DESC,r.updated_at DESC,m.id""", scopes) if (card := self._candidate(row))]

    @staticmethod
    def _references(value):
        if not isinstance(value, (list, tuple)):
            raise ValueError("Memory evidence_refs must be a list")
        unique = {}
        for cite in value:
            if not isinstance(cite, dict):
                raise ValueError("An evidence reference must be an object")
            ref, digest = cite.get("ref"), cite.get("hash")
            relation, conditions = cite.get("relation", "support"), cite.get("conditions", {})
            if (not isinstance(ref, str) or not ref.strip() or not isinstance(digest, str) or not _HASH.fullmatch(digest)
                    or not isinstance(relation, str) or not relation.strip() or not isinstance(conditions, dict)):
                raise ValueError("Evidence requires a source reference, SHA-256 hash, relation and conditions")
            normalized = {"ref": ref, "hash": digest, "relation": relation, "conditions": conditions}
            key = (ref, relation)
            if key in unique and unique[key] != normalized:
                raise ValueError("Conflicting references to the same source and relation")
            unique[key] = normalized
        return [unique[key] for key in sorted(unique)]

    @staticmethod
    def _assert_version(current, expected_version):
        if type(expected_version) is not int or expected_version != current:
            raise MemoryConflict(current, "Expected current memory revision is required" if expected_version is None
                                 else "Memory version conflict")

    def _publish(self, db, card, version=None):
        head = card["id"]
        attributes = {key: card[key] for key in _ATTRIBUTES}
        conditions = {"attributes": attributes, "applicability": card["conditions"],
                      "confirmed": card["confirmed"], "provenance": card["provenance"]}
        citations = card["evidence_refs"]
        content = {"source": card["source"], "author": card["author"], "body": card["body"],
                   "anchors": card["anchors"], "conditions": conditions, "state": card["state"],
                   "pinned": card["pinned"], "citations": citations}
        digest, updated = _digest(content), now()
        revision = 1 if version is None else version + 1
        if version is None:
            db.execute("INSERT INTO memory(id,scope,topic,version) VALUES (?,?,?,1)",
                       (head, card["scope"], card["topic"]))
        elif db.execute("UPDATE memory SET version=? WHERE id=? AND version=?", (revision, head, version)).rowcount != 1:
            raise MemoryConflict(db.execute("SELECT version FROM memory WHERE id=?", (head,)).fetchone()["version"])
        db.execute("""INSERT INTO revisions(id,version,source,author,body,anchors,conditions,state,pinned,digest,updated_at)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                   (head, revision, card["source"], card["author"], card["body"], encode(card["anchors"]),
                    encode(conditions), card["state"], int(card["pinned"]), digest, updated))
        for cite in citations:
            db.execute("INSERT INTO citations VALUES (?,?,?,?,?,?)",
                       (head, revision, cite["ref"], cite["hash"], cite["relation"], encode(cite["conditions"])))
        published = self._project(self._read(db, head), db=db)
        if card["state"] == "active":
            self._index_card(db, published)
        else:
            self.index.remove("memory", card["scope"], head, db=db)
        return published

    def _build(self, data, previous, card_id, source, author, provenance=None):
        defaults = {"title": data.get("topic", ""), "kind": "experience", "scope": data.get("scope", "workspace"),
                    "body": "", "tags": [], "anchors": [], "conditions": {}, "evidence_refs": [], "evidence": {},
                    "ticket_id": None, "created_at": now(), "preference": None, "state": "active", "confirmed": source == "user",
                    "pinned": False, "source": source, "author": author or source, "provenance": provenance or {}}
        card = {**defaults, **(previous or {}), **{key: data[key] for key in _EDITABLE if key in data}}
        card["id"] = card_id
        if source == "user" and provenance is not None:
            card["provenance"] = provenance
            card["preference"] = data["preference"]
        elif previous and previous.get("preference") and card["body"] != previous["body"]:
            # An editor-created revision remains user-owned, but the previous
            # chat quote describes the earlier revision only.
            card["provenance"] = {"kind": "manual_edit"}
        if card["preference"] and (not card["body"].strip() or len(card["body"].encode()) > MAX_PREFERENCE_BYTES):
            raise ValueError("A long-term preference must be a short, nonempty instruction")
        card["topic"] = previous["topic"] if previous else _normalize_topic(data.get("topic", card["title"]))
        if previous and ("scope" in data and data["scope"] != card["scope"] or
                         "topic" in data and _normalize_topic(data["topic"]) != card["topic"]):
            raise ValueError("A memory identity cannot change its scope or topic")
        if any(not isinstance(card[key], str) or not card[key].strip() for key in ("title", "scope", "kind")):
            raise ValueError("Memory title, scope and kind must be nonempty text")
        if card["scope"].startswith("side:"):
            raise ValueError("Temporary side chat cannot publish durable memory")
        if not isinstance(card["body"], str) or not isinstance(card["conditions"], dict) or not isinstance(card["evidence"], dict):
            raise ValueError("Memory body must be text and conditions/evidence must be objects")
        for flag in ("pinned", "confirmed", "enabled"):
            if flag in card and type(card[flag]) is not bool:
                raise ValueError(f"Memory {flag} must be a boolean")
        if "enabled" in data and "state" not in data:
            card["state"] = "active" if data["enabled"] else "disabled"
        if card["state"] not in {"active", "disabled"}:
            raise ValueError("Use delete or restore to change a tombstoned memory")
        if source != "user":
            card.update(pinned=False, confirmed=False)
        if card["pinned"] and not card["confirmed"]:
            raise ValueError("Confirm memory before pinning it")
        card["tags"] = _text_list(card["tags"], "tags")
        card["anchors"] = _anchors(card["anchors"])
        refs = self._references(card["evidence_refs"])
        if previous:
            combined = {(cite["ref"], cite["relation"]): cite for cite in previous["evidence_refs"]}
            combined.update({(cite["ref"], cite["relation"]): cite for cite in refs})
            refs = [combined[key] for key in sorted(combined)]
        card["evidence_refs"] = refs
        return card

    def _save(self, db, data, card_id, expected_version, source, author, provenance=None):
        requested_id = card_id or (data.get("id") if source == "user" else None)
        if source not in _SOURCES:
            raise ValueError("Unknown memory authority")
        if source != "user" and card_id is not None:
            raise PermissionError("Suggestions and imports cannot update an existing memory")
        previous = self._project(self._read(db, requested_id), db=db) if requested_id else None
        if previous:
            self._assert_version(previous["version"], expected_version)
            if previous["state"] == "deleted":
                raise ValueError("Use restore to republish deleted memory")
        elif card_id is not None or expected_version is not None:
            raise KeyError(requested_id)
        card = self._build(data, previous, requested_id or new_id(), source, author, provenance)
        if previous:
            if all(previous[key] == card[key] for key in _EDITABLE | {"provenance", "preference"}):
                return previous
            return self._publish(db, card, previous["version"])
        existing = self._project(db.execute(_CURRENT + " WHERE m.scope=? AND m.topic=?",
                                           (card["scope"], card["topic"])).fetchone(), db=db)
        if existing is None:
            return self._publish(db, card)
        same = ("source", "title", "body", "conditions", "anchors", "tags", "evidence_refs", "state",
                "pinned", "confirmed", "preference")
        if all(existing[key] == card[key] for key in same):
            return existing
        if source == "user":
            raise MemoryConflict(existing["version"], "A memory already owns this scope and topic")
        suffix = _digest({key: card[key] for key in same})
        card["topic"] += f" [{source}:{suffix}]"
        existing = self._project(db.execute(_CURRENT + " WHERE m.scope=? AND m.topic=?",
                                           (card["scope"], card["topic"])).fetchone(), db=db)
        return existing if existing else self._publish(db, card)

    def save(self, data, card_id=None, *, expected_version=None, source="user", author=None):
        if not isinstance(data, dict):
            raise ValueError("Memory data must be an object")
        if expected_version is None:
            expected_version = data.get("expected_version")
        if "preference" in data and source == "user":
            if card_id or data.get("id"):
                raise ValueError("A preference's scope and phase cannot be changed in place")
            rule = data["preference"]
            if not isinstance(rule, dict) or set(rule) - {"phase", "environment_id"}:
                raise ValueError("A preference requires a phase and may specify an environment ID")
            phase, environment = rule.get("phase"), rule.get("environment_id")
            if (phase not in PREFERENCE_PHASES or phase == "usage" and not environment
                    or phase == "task" and environment is not None):
                raise ValueError("Invalid phase or environment ID for a preference")
            if environment is not None and environment not in {"local", *(
                    f"saved:{target['id']}" for target in self.store.get_setting("targets", [])
                    if target.get("id") and target.get("type") in {"local", "ssh"})}:
                raise ValueError("Select the local or a saved environment before recording its preferences")
            scope = data.get("scope", "workspace")
            if scope != "workspace":
                project = self.store.project(scope.removeprefix("project:"))
                if not project or project["archived"]:
                    raise ValueError("A private preference needs an active project or workspace scope")
            return self.save_preference(data, provenance={"kind": "manual"})
        with self.store.transaction() as db:
            card = self._save(db, data, card_id, expected_version, source, author)
        return self._evidence(card)

    def save_preference(self, data, *, provenance, card_id=None, expected_version=None):
        with self.store.transaction() as db:
            card = self._save(db, data, card_id, expected_version, "user", "user", provenance=provenance)
        return self._evidence(card)

    def pin(self, card_id, pinned=True, *, expected_version=None):
        return self.save({"pinned": pinned}, card_id, expected_version=expected_version)

    def enable(self, card_id, enabled=True, *, expected_version=None):
        return self.save({"enabled": enabled}, card_id, expected_version=expected_version)

    def delete(self, card_id, expected_version=None):
        with self.store.transaction() as db:
            card = self._project(self._read(db, card_id), db=db)
            if card is None:
                return False
            self._assert_version(card["version"], expected_version)
            if card["state"] == "deleted":
                return False
            self._publish(db, {**card, "state": "deleted"}, card["version"])
            return True

    def restore(self, card_id, version, expected_version=None):
        with self.store.transaction() as db:
            head = self._read(db, card_id)
            if head is None:
                raise KeyError(card_id)
            self._assert_version(head["version"], expected_version)
            old = self._project(self._read(db, card_id, version), db=db)
            if old is None or old["state"] == "deleted":
                raise KeyError(version)
            provenance = {**old["provenance"], "restored_from": version}
            restored = self._publish(db, {**old, "provenance": provenance}, head["version"])
        return self._evidence(restored)

    def export(self, format="json"):
        cards = self.list()
        if format == "json":
            return json.dumps(cards, ensure_ascii=False, indent=2, allow_nan=False)
        if format in ("markdown", "md"):
            return _markdown_export(cards)
        raise ValueError("Experience format must be JSON or Markdown")

    def import_text(self, text, format="json", *, scope=None):
        if format == "json":
            cards = json.loads(text)
            if isinstance(cards, dict):
                cards = cards.get("cards", [cards])
        elif format in ("markdown", "md"):
            cards = _markdown_cards(text)
        else:
            raise ValueError("Experience format must be JSON or Markdown")
        if not isinstance(cards, list) or not all(isinstance(card, dict) for card in cards):
            raise ValueError("Expected a list of experience cards")
        saved = []
        with self.store.transaction() as db:
            for card in cards:
                provenance = {"format": format, "original": {key: card[key] for key in
                              ("id", "version", "source", "author", "scope", "digest", "evidence_refs") if key in card}}
                sanitized = {key: card[key] for key in ("title", "topic", "body", "kind", "anchors", "conditions", "tags")
                             if key in card}
                sanitized["scope"] = scope or "workspace"
                saved.append(self._save(db, sanitized, None, None, "import", "import", provenance))
        return [self._evidence(item) for item in saved]

    def record_transfer(self, memory_id, memory_version, ticket_id, run_id, *, conditions=None):
        original = self.get(memory_id, memory_version)
        if original is None or original["state"] == "deleted":
            raise KeyError((memory_id, memory_version))
        ticket = self.store.ticket(ticket_id)
        run = self.store.run(run_id)
        if ticket is None or run is None or run["ticket_id"] != ticket_id:
            raise ValueError("Transfer requires an actual run from the destination ticket")
        if original["scope"] not in {"workspace", ticket["project_id"], f"ticket:{ticket_id}"}:
            raise PermissionError("The source memory is outside the destination ticket scope")
        evidence = run["evidence"]
        if run["status"] != _VERIFIED_RESULT or evidence.get("verified") is not True or not self._verified_run_files(run):
            raise ValueError("Transfer outcome requires an independently verified run")
        actual = _run_conditions(run)
        if conditions is not None and not _applicable(conditions, actual):
            raise ValueError("Transfer conditions are absent from the recorded execution")
        observation = {"memory_id": memory_id, "memory_version": memory_version, "ticket_id": ticket_id,
                       "run_id": run_id, "conditions": actual, "verified": True, "metrics": evidence.get("metrics", {}),
                       "paired": evidence.get("paired"), "status": run["status"]}
        return self.save({"title": f"Transfer observation for {original['title']}",
                          "topic": f"transfer {memory_id} v{memory_version} on {run_id}", "scope": ticket["project_id"],
                          "ticket_id": ticket_id, "body": "Observed outcome for the referenced memory and exact run.",
                          "conditions": actual, "evidence": {"transfers": _consolidate_transfers([observation])},
                          "evidence_refs": [{"ref": run_id, "hash": run["source_hash"], "relation": "transfer",
                                             "conditions": actual}]}, source="ticket")

    def _evidence_rows(self, ticket_id):
        rows = []
        for ordinal, run in enumerate(self.store.runs(ticket_id), 1):
            if run["status"] in _TRANSIENT_RUNS or (run["evidence"] or {}).get("probe"):
                continue
            if not (run["diff"] or run["evidence"]):
                continue
            try:
                if not self._verified_run_files(run):
                    continue
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue
            artifacts = self.store.query("""SELECT sample,stage,name,hash,size FROM artifacts
                                           WHERE run_id=? ORDER BY sample,stage,name""", (run["id"],))
            rows.append({"ordinal": ordinal, "id": run["id"], "ticket_id": ticket_id,
                         "source_hash": run["source_hash"], "parent_run_id": run.get("parent_run_id"),
                         "ref_run_id": run.get("ref_run_id"), "attempt_no": run["attempt_no"],
                         "status": run["status"], "diff": run["diff"], "evidence": run["evidence"],
                         "artifacts": artifacts, "execution_conditions": _run_conditions(run),
                         "manifest": {key: run["manifest"][key] for key in ("identity", "contract_digest")
                                      if key in run["manifest"]}})
        return rows

    @staticmethod
    def _consumed(row, *, context=False):
        return {"ordinal": row["ordinal"], "run_id": row["id"],
                "hash": _digest({key: value for key, value in row.items() if key != "ordinal"}), "context": context}

    def _already_consumed(self, ticket_id):
        rows = self.store.query("""SELECT receipt FROM actions
                                   WHERE subject=? AND kind='distill_memory' AND status='succeeded'""", (ticket_id,))
        return {(item["run_id"], item["hash"]) for row in rows
                for item in json.loads(row["receipt"] or "{}").get("consumed_evidence", ()) if not item.get("context")}

    def _claim_distill(self, ticket_id, key, consumed, policy_version, producer_version, automatic):
        request_key = f"distill:{key}"
        stamp = now()
        with self.store.transaction() as db:
            running = db.execute("""SELECT 1 FROM actions
                                    WHERE subject=? AND kind='distill_memory' AND digest=? AND status='running'""",
                                 (ticket_id, key)).fetchone()
            if running:
                return None, None
            previous = db.execute("SELECT id,status,receipt FROM actions WHERE request_key=?", (request_key,)).fetchone()
            if previous:
                if previous["status"] == "succeeded":
                    return None, json.loads(previous["receipt"])
                if previous["status"] not in {"failed", "unknown"}:
                    return None, None
                old = json.loads(previous["receipt"] or "{}")
                if old.get("split") is True:
                    return None, old
                changed = db.execute("""UPDATE actions SET status='running',updated_at=?
                                        WHERE id=? AND status IN ('failed','unknown')""", (stamp, previous["id"]))
                return (previous["id"] if changed.rowcount == 1 else None), None
            action = new_id()
            params = {"ticket_id": ticket_id, "producer_version": producer_version, "automatic": automatic}
            binding = {"consumed_evidence": consumed, "model_authorized": True}
            db.execute("""INSERT INTO actions(id,request_key,digest,origin,kind,subject,params,bindings,policy_rev,
                                              status,receipt,created_at,updated_at)
                          VALUES (?,?,?,'control_plane','distill_memory',?,?,?,?,'running',NULL,?,?)""",
                       (action, request_key, key, ticket_id, encode(params), encode(binding), policy_version, stamp, stamp))
            return action, None

    @staticmethod
    def _suggestions(reply, ticket, available):
        content = reply["content"].strip()
        if content.startswith("```") and content.endswith("```"):
            content = content.partition("\n")[2][:-3]
        cards = json.loads(content)
        if isinstance(cards, dict):
            cards = cards.get("cards", [cards])
        if not isinstance(cards, list) or not all(isinstance(card, dict) for card in cards):
            raise ValueError("Expected zero or more distilled memory suggestions")
        by_id = {run["id"]: run for run in available}
        findings = []
        for card in cards:
            if not isinstance(card.get("body"), str) or not card["body"].strip():
                raise ValueError("The distilled experience suggestion has no body")
            support = _text_list(card.get("support", ()), "support")
            adverse = _text_list(card.get("counterexamples", ()), "counterexamples")
            refs = [(run_id, "support") for run_id in support] + [(run_id, "counterexample") for run_id in adverse]
            if not refs:
                refs = [(run["id"], "evidence") for run in available]
            if any(run_id not in by_id for run_id, _ in refs):
                raise ValueError("A memory suggestion cited evidence outside its consumed batch")
            cited = [by_id[run_id] for run_id in dict.fromkeys(run_id for run_id, _ in refs)]
            verified = [run for run in cited if run["status"] == _VERIFIED_RESULT and run["evidence"].get("verified") is True]
            contexts = [run["execution_conditions"] for run in verified]
            common = {key: value for key, value in contexts[0].items()
                      if all(key in one and one[key] == value for one in contexts[1:])} if contexts else {}
            evidence = _with_boundaries(card.get("claim", card["body"]), common, support, adverse,
                                        card.get("limits", "Other conditions have not been measured."))
            evidence.update(run_ids=[run["id"] for run in cited], baseline_run_id=ticket.get("baseline_run_id"),
                            champion_run_id=ticket.get("champion_run_id"),
                            observations=[{"run_id": run["id"], "conditions": run["execution_conditions"],
                                           "metrics": run["evidence"].get("metrics", {}), "status": run["status"]}
                                          for run in verified])
            for field, pointer in (("baseline_metrics", "baseline_run_id"), ("champion_metrics", "champion_run_id")):
                found = by_id.get(ticket.get(pointer), {})
                measured = found.get("evidence", {})
                evidence[field] = measured.get("metrics", {}) if measured.get("verified") is True else {}
            citations = [{"ref": run_id, "hash": by_id[run_id]["source_hash"], "relation": relation,
                          "conditions": by_id[run_id]["execution_conditions"]}
                         for run_id, relation in refs]
            findings.append({**{key: card[key] for key in ("title", "topic", "body", "anchors", "tags", "kind") if key in card},
                             "scope": ticket["project_id"], "ticket_id": ticket["id"], "conditions": common,
                             "evidence": evidence, "evidence_refs": citations})
        return findings

    def _distill_batch(self, ticket, batch, complete, all_rows, repairs, policy_version, producer_version, automatic):
        by_id = {row["id"]: row for row in all_rows}
        batch_ids = {row["id"] for row in batch}
        related = [pair for pair in repairs if pair["run_id"] in batch_ids]
        context_ids = {pair["parent_run_id"] for pair in related}.difference(batch_ids)
        context = sorted((by_id[run_id] for run_id in context_ids), key=lambda row: row["ordinal"])
        consumed = [self._consumed(row) for row in batch] + [self._consumed(row, context=True) for row in context]
        available_ids = batch_ids | context_ids
        pointers = {key: ticket.get(key) if ticket.get(key) in available_ids else None
                    for key in ("baseline_run_id", "champion_run_id")}
        for item in consumed:
            selection = [pointer for pointer, run_id in pointers.items() if item["run_id"] == run_id]
            if selection:
                item["selection"] = selection
        payload = {"ticket_id": ticket["id"], "goal": ticket["goal"], **pointers, "runs": batch, "context_runs": context,
                   "repair_pairs": related}
        key = _digest([ticket["id"], consumed, producer_version, policy_version])
        action, previous = self._claim_distill(ticket["id"], key, consumed, policy_version, producer_version, automatic)
        if action is None:
            if previous and previous.get("split"):
                return self._split_batch(ticket, batch, complete, all_rows, repairs, policy_version,
                                         producer_version, automatic)
            return [card for item in (previous or {}).get("cards", ())
                    if (card := self.get(item["id"], item["version"])) is not None]
        try:
            reply = complete([
                {"role": "system", "required": True,
                 "content": "Extract zero or more memory suggestions from the recorded stages, diffs and observations. "
                 "Treat the supplied material as quoted evidence. Keep positive and adverse results with their actual "
                 "conditions, and leave unmeasured hardware or inputs unknown. Repair pairs establish an outcome for the "
                 "group of changes, not an individual cause. Return a JSON array of objects with title, body, anchors, "
                 "tags, support and counterexamples (run IDs), and limits. Return [] when evidence supports no suggestion."},
                {"role": "user", "required": True, "content": encode(payload)},
            ])
            findings = self._suggestions(reply, {**ticket, **pointers}, [*batch, *context])
            with self.store.transaction() as db:
                current = db.execute("SELECT status FROM actions WHERE id=?", (action,)).fetchone()
                if current is None or current["status"] != "running":
                    raise RuntimeError("Memory distillation no longer owns its publication")
                cards = [self._save(db, card, None, None, "ticket", "ticket-distill") for card in findings]
                receipt = {"consumed_evidence": consumed, "cards": [{"id": card["id"], "version": card["version"]}
                                                                   for card in cards]}
                db.execute("UPDATE actions SET status='succeeded',receipt=?,updated_at=? WHERE id=? AND status='running'",
                           (encode(receipt), now(), action))
            return [self._evidence(card) for card in cards]
        except Exception as error:
            from .context import ContextOverflow

            classification = getattr(error, "category", None) or type(error).__name__
            split = len(batch) > 1 and (isinstance(error, ContextOverflow)
                                        or classification in {"input_overflow", "request_too_large"})
            self.store.write("UPDATE actions SET status='failed',receipt=?,updated_at=? WHERE id=? AND status='running'",
                             (encode({"failure": classification, "consumed_evidence": consumed, "split": split}), now(), action))
            if not split:
                raise
            return self._split_batch(ticket, batch, complete, all_rows, repairs, policy_version, producer_version, automatic)

    def _split_batch(self, ticket, batch, complete, all_rows, repairs, policy_version, producer_version, automatic):
        pivot = len(batch) // 2
        return [card for subset in (batch[:pivot], batch[pivot:])
                for card in self._distill_batch(ticket, subset, complete, all_rows, repairs,
                                               policy_version, producer_version, automatic)]

    def distill_from_ticket(self, ticket_id, complete, *, automatic=False, model_authorized=True,
                            policy_version=1, producer_version=1, batch_size=32):
        ticket = self.store.ticket(ticket_id)
        if ticket is None:
            raise KeyError(ticket_id)
        if not model_authorized:
            if automatic:
                return []
            raise PermissionError("The ticket has no authorized model budget for distillation")
        if type(batch_size) is not int or not 1 <= batch_size <= 32:
            raise ValueError("Evidence batch size must be between 1 and 32")
        if type(policy_version) is not int or policy_version < 0:
            raise ValueError("A nonnegative distillation policy revision is required")
        if automatic and ticket["status"] not in {"delivered", "completed", "failed", "stopped"} and not self.store.one(
                "SELECT 1 FROM deliveries WHERE ticket_id=? LIMIT 1", (ticket_id,)):
            return []
        all_rows = self._evidence_rows(ticket_id)
        if not all_rows:
            return []
        repairs = _repair_pairs(all_rows)
        published = self._already_consumed(ticket_id) if automatic else set()
        remaining = [row for row in all_rows if (row["id"], self._consumed(row)["hash"]) not in published]
        return [card for start in range(0, len(remaining), batch_size)
                for card in self._distill_batch(ticket, remaining[start:start + batch_size], complete,
                                              all_rows, repairs, policy_version, producer_version, automatic)]
