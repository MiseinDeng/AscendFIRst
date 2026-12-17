"""Non-authorizing decisions for the one user-facing chat.

A chat question belongs to its turn. Work dependencies live on the ticket so
they survive chat rollover. Neither can claim or change an action approval.
"""
import json
import logging
import threading

from .feedback import ToolProblem
from .store import TurnConflict, encode, new_id, now


def _notice(store, db, text, *, question_id=None, ticket_id=None, turn_id=None):
    # Keep proactive notes out of tool replay, handoff originals and search.
    meta = {"display_only": True, "kind": "notice"}
    if question_id:
        meta["question_id"] = question_id
    if ticket_id:
        meta["notice_ticket_id"] = ticket_id
    return store.add_message("router", "assistant", text, meta=meta, turn_id=turn_id, db=db)


def _fields(question, options=None, reason=None, fallback=None):
    data = {"question": _text(question, "question", 600)}
    if options is not None:
        if not isinstance(options, list) or len(options) > 6:
            raise ToolProblem("invalid_question_options", "Too many or invalid options.",
                              "Omit options for free text or pass up to six distinct strings.")
        data["options"] = [_text(option, "option", 180) for option in options]
        if len(set(data["options"])) != len(options):
            raise ToolProblem("duplicate_options", "Repeated choice.", "Give each option a distinct label.")
    for field, value in (("reason", reason), ("fallback", fallback)):
        if value is not None:
            data[field] = _text(value, field, 500)
    return data


def _text(value, field, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise ToolProblem("invalid_question", f"Invalid {field}.",
                          f"Use non-empty plain text up to {limit} characters for {field}.")
    return value.strip()


def _redacted(runtime, fields):
    # Redact text, never serialized keys or JSON escapes.
    result = {key: [runtime._redact(item) for item in value] if isinstance(value, list)
              else runtime._redact(value) for key, value in fields.items()}
    if "options" in result:
        result["options"] = list(dict.fromkeys(result["options"]))
    return result


def _pending_chat(db, epoch):
    rows = db.execute("""SELECT q.value FROM turns t, json_each(t.context,'$.questions') q
        WHERE t.epoch=? AND json_extract(t.context,'$.scope')='router'
          AND json_extract(t.context,'$.user_stopped') IS NULL
          AND json_extract(q.value,'$.status')='pending'
          AND (json_extract(q.value,'$.project_id') IS NULL OR EXISTS
          (SELECT 1 FROM projects p WHERE p.id=json_extract(q.value,'$.project_id') AND p.archived=0))
        ORDER BY t.id,q.key""", (epoch,))
    return [json.loads(row[0]) for row in rows]


def _close_chat(db, item, status, turn_id):
    # Only touch the projection on the originating turn. Already submitted tool
    # groups and replies remain byte-for-byte stable across late answers.
    row = db.execute("SELECT json_extract(context,'$.questions') FROM turns WHERE id=?",
                     (item["turn_id"],)).fetchone()
    questions = json.loads(row[0])
    found = next(q for q in questions if q["id"] == item["id"] and q["status"] == "pending")
    found.update(status=status, closed_by=turn_id, closed_at=now())
    db.execute("UPDATE turns SET context=json_set(context,'$.questions',json(?)) WHERE id=?",
               (encode(questions), item["turn_id"]))


class Questions:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._review_loop, daemon=True, name="ascendfirst-chat-decisions")

    def ask(self, turn_id, question, options=None, reason=None, fallback=None, *, project_choices=None):
        data = _redacted(self.runtime, _fields(question, options, reason, fallback))
        with self.store.transaction() as db:
            epoch = self.store.get_setting("history.epoch:router", 0, db=db)
            row = db.execute("""SELECT context FROM turns WHERE id=? AND epoch=? AND status='running'
                                 AND json_extract(context,'$.scope')='router'
                                 AND json_extract(context,'$.user_stopped') IS NULL""", (turn_id, epoch)).fetchone()
            if not row:
                raise TurnConflict("This chat turn is no longer active")
            context = json.loads(row[0])
            project = context.get("effective_project_id", context.get("project_id"))
            old = next((item for item in _pending_chat(db, epoch)
                        if item["project_id"] == project and item["question"] == data["question"]), None)
            if old is None:
                item = {**data, "id": new_id(), "turn_id": turn_id, "project_id": project,
                        "status": "pending", "created_at": now()}
                if project_choices:
                    item["project_choices"] = project_choices
                questions = [*context.get("questions", []), item]
                db.execute("UPDATE turns SET context=json_set(context,'$.questions',json(?)) WHERE id=?",
                           (encode(questions), turn_id))
                _notice(self.store, db, data["question"], question_id=item["id"], turn_id=turn_id)
            else:
                item = old
        if old is None:
            self.runtime.events.emit("chat.updated", {"turn_id": turn_id, "reason": "question"})
        return {"question_id": item["id"], "status": "pending", "reused": old is not None,
                "next_step": "The question is visible. Continue independent work or finish without repeating it. "
                             "An answer supplies information only. Do not poll or infer permission."}

    def clarified(self, turn_id, selected, target):
        # Only a user reply can close a clarification. The model still interprets
        # its content and the normal operation grants still apply.
        return self.store.one("""SELECT 1 FROM turns t, json_each(t.context,'$.questions') q
            WHERE json_extract(q.value,'$.status')='answered' AND json_extract(q.value,'$.closed_by')=?
              AND json_extract(q.value,'$.project_id')=?
              AND EXISTS (SELECT 1 FROM json_each(q.value,'$.project_choices') WHERE value=?)
            LIMIT 1""", (turn_id, selected, target)) is not None

    def pending(self, *, db=None):
        from .work import pending_dependencies

        if db is None:
            with self.store.transaction() as conn:
                return self.pending(db=conn)
        epoch = self.store.get_setting("history.epoch:router", 0, db=db)
        items = _pending_chat(db, epoch)
        items.extend(self.ticket_questions(db, pending_dependencies(self.runtime, db=db)))
        return [{k: v for k, v in item.items() if k in {
            "id", "question", "options", "reason", "fallback", "turn_id", "created_at",
            "ticket_id", "project_id", "input_cut",
        }} for item in items]

    @staticmethod
    def ticket_questions(db, reports):
        items = []
        for report in reports:
            # A worker can report a need, but only a main-chat decision can
            # create a user-facing question. Superseded reports disappear here.
            view = db.execute("SELECT payload FROM work_events WHERE ticket_id=? AND operation_key=?",
                              (report["ticket_id"], "chat-question:" + report["id"])).fetchone()
            if view:
                items.append({**{k: report[k] for k in ("id", "project_id", "ticket_id", "input_cut")},
                              **json.loads(view[0])})
        return items

    def _bind(self, db, item, message, turn_id):
        if item.get("ticket_id"):
            from .work import answer_dependency
            answer_dependency(self.runtime, db, item["id"], message, turn_id)
        else:
            _close_chat(db, item, "answered", turn_id)
        return {k: item[k] for k in ("id", "question", "ticket_id", "input_cut") if k in item}

    def bind_input(self, db, *, question_id, turn_id, message, project_id):
        """Called inside the transaction accepting an actual user message."""
        items = [q for q in self.pending(db=db) if q.get("project_id") == project_id]
        if question_id is not None:
            item = next((q for q in items if q["id"] == question_id), None)
            if item is None:
                raise TurnConflict("问题已处理、已失效或所属工程已经改变，请刷新后查看。")
            return {"answer_to": self._bind(db, item, message, turn_id)}
        # A normal message can be unrelated to a pending question. Provide short
        # references at this new input only. Do not infer a selection or answer.
        if items:
            return {"open_questions": [{k: q[k] for k in ("id", "ticket_id") if k in q}
                                      | {"question": q["question"][:140]} for q in items[:4]]}
        return {}

    def respond(self, question_id, turn_id, *, withdraw=False):
        """Associate a natural-language reply without accepting model-authored text."""
        with self.store.transaction() as db:
            epoch = self.store.get_setting("history.epoch:router", 0, db=db)
            row = db.execute("""SELECT t.context,m.meta,m.body FROM turns t JOIN messages m ON t.id=m.turn_id
                WHERE t.id=? AND t.epoch=? AND t.status='running' AND m.role='user'
                  AND json_extract(t.context,'$.scope')='router' AND json_extract(t.context,'$.origin')='user'
                  AND json_extract(t.context,'$.user_stopped') IS NULL AND json_extract(m.meta,'$.origin')='user'""",
                             (turn_id, epoch)).fetchone()
            if not row:
                raise TurnConflict("No active user message")
            ctx, meta, message = (json.loads(v) for v in row)
            question = next((q for q in self.pending(db=db) if q["id"] == question_id
                             and q.get("project_id") == ctx.get("effective_project_id", ctx.get("project_id"))), None)
            if not question:
                raise ToolProblem("stale_question", "This question is no longer pending for this project.",
                                  "Use workspace list_questions. Do not guess the recipient.")
            if withdraw:
                if question.get("ticket_id"):
                    raise ToolProblem("ticket_dependency", "The ticket still needs this input.",
                                      "Leave it pending, or answer it with a direct user reply.")
                _close_chat(db, question, "withdrawn", turn_id)
            else:
                workspace = meta.get("workspace", {})
                if workspace.get("answer_to") or question_id not in {
                        ref["id"] for ref in workspace.get("open_questions", [])} or ctx.get("answered_question"):
                    raise ToolProblem("unrelated_answer", "No matching unanswered user input.",
                                      "Only match one pending question to a later reply, without altering its text.")
                self._bind(db, question, message, turn_id)
                db.execute("UPDATE turns SET context=json_set(context,'$.answered_question',?) WHERE id=?",
                           (question_id, turn_id))
        self.notify(question, turn_id)
        return {"question_id": question_id, "status": "withdrawn" if withdraw else "answered"}

    def notify(self, item, turn_id):
        if ticket_id := item.get("ticket_id"):
            with self.runtime._condition:
                self.runtime._condition.notify_all()
            self.runtime.events.emit("ticket.updated", {"id": ticket_id}, ticket_id)
        self.runtime.events.emit("chat.updated", {"turn_id": turn_id, "reason": "question"})

    def _review_loop(self):
        from .question_review import review_waiting

        while self.wake.wait():
            self.wake.clear()
            if self.runtime._closed:
                return
            try:
                review_waiting(self.runtime)
            except Exception:
                logging.getLogger(__name__).exception("Could not review background dependencies")
