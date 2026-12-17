"""Public, optional work updates from the existing assistant message before a tool group."""

from threading import Lock

from .environment_methods import contains_secret
from .store import now


def public_status(message, redact):
    """Read only the explicitly public first line of a scrubbed reply, never reasoning or tool data."""
    content = message.get("content")
    if not message.get("tool_calls") or not isinstance(content, str):
        return None
    line = content.lstrip().partition("\n")[0].strip()
    if not line.startswith("[status]"):
        return None
    text = line[len("[status]"):].strip()
    if not text or not text.isprintable() or "[private draft or method]" in text or contains_secret(text):
        return None
    try:
        return text if redact(text) == text else None
    except (ValueError, OSError, RuntimeError):
        # A failed redaction check suppresses the caption, never the work.
        return None


class WorkActivities:
    """One ephemeral entry per active assignment in this workbench."""

    def __init__(self):
        self.lock = Lock()
        self.active = {}

    def get(self, work_id, generation):
        with self.lock:
            entry = self.active.get(work_id)
            if entry and entry.current and entry.generation == generation and not entry.cancel.is_set():
                return dict(entry.current)

    def clear(self, ticket_id=None):
        with self.lock:
            for entry in list(self.active.values()):
                if ticket_id is None or entry.ticket_id == ticket_id:
                    entry._remove()


class WorkActivity:
    def __init__(self, board, item):
        self.feed = board.service.activities
        self.events = board.runtime.events
        self.ticket_id, self.cancel = board.ticket_id, board.cancel
        self.redact = board.runtime._redact
        self.work_id, self.generation, self.role = item["id"], item["generation"], item["role"]
        self.current = {}

    def __enter__(self):
        with self.feed.lock:
            if not self.cancel.is_set():
                self.feed.active[self.work_id] = self
        return self

    def __exit__(self, *_):
        with self.feed.lock:
            self._remove()

    def _remove(self):
        if self.feed.active.get(self.work_id) is self:
            del self.feed.active[self.work_id]
            self._publish(None)

    def _publish(self, text):
        if self.current.get("text") == text:
            return
        self.current = {"text": text, "since": now()} if text else {}
        self.events.emit("work.activity", {"work_id": self.work_id, "role": self.role,
                         "active": bool(text), **self.current}, self.ticket_id)

    def observe(self, message):
        text = public_status(message, self.redact)
        with self.feed.lock:
            if self.feed.active.get(self.work_id) is self and not self.cancel.is_set():
                self._publish(text)
