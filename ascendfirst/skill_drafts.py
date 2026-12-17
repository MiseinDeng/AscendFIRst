"""Short-lived drafts for user-requested private workspace Skills."""

from hashlib import sha256
from threading import RLock
from time import monotonic

from .actions import ActionConflict
from .environment_methods import private_text
from .knowledge import private_skill_description
from .store import new_id


_TTL_SECONDS = 1800
_MAX_OPEN_DRAFTS = 32
_MAX_MARKDOWN_BYTES = 24 * 1024


class SkillDrafts:
    def __init__(self, runtime):
        self.runtime = runtime
        self._lock = RLock()
        self._drafts = {}

    def _source(self, project_id, turn_id, quote):
        if (not isinstance(quote, dict) or set(quote) != {"message_id", "text"}
                or type(quote["message_id"]) is not int or quote["message_id"] < 1
                or not isinstance(quote["text"], str) or not quote["text"].strip()):
            raise ValueError("Include the exact user request and its original message ID")
        rows = self.runtime.store.handoff_messages(project_id, turn_id=turn_id, ids=[quote["message_id"]])
        if len(rows) != 1 or rows[0]["turn_id"] != turn_id or quote["text"] not in rows[0]["content"]:
            raise PermissionError("Use the user's original request to create a Skill in this turn")
        return {"message_id": rows[0]["id"], "turn_id": turn_id, "project_id": project_id,
                "digest": sha256(rows[0]["content"].encode()).hexdigest()}

    def _prune(self):
        deadline = monotonic()
        for draft_id in list(self._drafts):
            if self._drafts[draft_id]["expires_at"] <= deadline:
                del self._drafts[draft_id]

    def propose(self, *, name, markdown, source_quote, project_id, turn_id):
        source = self._source(project_id, turn_id, source_quote)
        text = private_text(markdown, "Skill draft", limit=_MAX_MARKDOWN_BYTES)
        raw = text.encode("utf-8") + b"\n"
        if len(raw) > _MAX_MARKDOWN_BYTES or self.runtime._redact(text) != text:
            raise ValueError("Use a short Markdown Skill draft without credential values")
        description = private_skill_description(name, raw)
        digest = sha256(raw).hexdigest()
        with self._lock:
            self._prune()
            for draft_id, draft in self._drafts.items():
                if (draft["source"], draft["name"], draft["digest"]) == (source, name, digest):
                    return {"draft_id": draft_id, "name": name, "digest": digest}
            if len(self._drafts) >= _MAX_OPEN_DRAFTS:
                raise ValueError("Too many open Skill drafts. Review earlier proposals before making a new one")
            draft_id = new_id()
            self._drafts[draft_id] = {"name": name, "description": description, "digest": digest,
                                     "source": source, "quote": dict(source_quote), "markdown": raw.decode("utf-8"),
                                     "expires_at": monotonic() + _TTL_SECONDS}
        return {"draft_id": draft_id, "name": name, "digest": digest}

    def _get(self, draft_id):
        self._prune()
        draft = self._drafts.get(draft_id)
        if draft is None:
            raise ActionConflict("The Skill draft expired or was lost on restart. Request a fresh review")
        return draft

    def _binding(self, args):
        draft = self._get(args["draft_id"])
        source = draft["source"]
        if (args["name"], args["digest"]) != (draft["name"], draft["digest"]) or self._source(
                source["project_id"], source["turn_id"], draft["quote"]) != source:
            raise ActionConflict("The Skill draft or original user request changed before approval")
        return {"draft_id": args["draft_id"], "name": draft["name"], "digest": draft["digest"],
                "source": source, "scope": "workspace"}

    def binding(self, args):
        with self._lock:
            return self._binding(args)

    def preview(self, draft_id):
        with self._lock:
            draft = self._get(draft_id)
            self._binding({"draft_id": draft_id, "name": draft["name"], "digest": draft["digest"]})
            return {"draft_id": draft_id, "scope": "workspace", **{
                key: draft[key] for key in ("name", "description", "digest", "source", "markdown")}}

    def discard(self, draft_id):
        with self._lock:
            self._drafts.pop(draft_id, None)

    def clear(self):
        with self._lock:
            self._drafts.clear()

    def publish(self, args, action):
        with self._lock:
            self.runtime._assert_bound(action, self._binding(args))
            draft = self._get(args["draft_id"])
            skill = self.runtime.knowledge.create_private_skill(draft["name"], draft["markdown"].encode("utf-8"))
            self._drafts.pop(args["draft_id"])
        self.runtime.events.emit("settings.updated", {"section": "skills"})
        return {key: skill[key] for key in ("id", "name", "enabled", "virtual_path", "content_digest")}
