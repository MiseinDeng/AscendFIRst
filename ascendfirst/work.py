"""Event-driven execution inside the existing ticket, grant and cycle scheduler."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

from . import continuation, delivery
from .actions import ActionConflict
from .budget import limit_reached
from .feedback import brief
from .providers import ProviderError
from .store import encode, new_id, now
from .tickets import CycleLimit, _model_usage_scope, model_account_unavailable, retryable_model_error
from .work_agent import WorkAgent
from .workboard import (WorkBoard, _digest, _work, authorized, command_offers, dependencies, instruction_cut,
                        unassigned_answers, work_returned)


_RESPONSE_BUDGET = "Authorized ticket model budget cannot accommodate dependency review and follow-up"


def _current_dependency(runtime, report, db):
    ticket_id = report["ticket_id"]
    ticket = runtime.store.ticket(ticket_id, db=db)
    if (not ticket or ticket["status"] not in {"queued", "running"}
            or ticket["spec"].get("work_protocol") != 2 or not authorized(runtime, ticket, db)):
        return None
    deadline = runtime.store.ticket_deadline(ticket, db=db)
    if deadline is not None and time.time() >= deadline:
        return None
    cut = db.execute("SELECT coalesce(max(seq),0) FROM inputs WHERE ticket_id=?", (ticket_id,)).fetchone()[0]
    if instruction_cut(runtime.store, ticket_id, cut, db=db) <= report["input_cut"] <= cut:
        return ticket, cut


def _public_dependency(report, ticket):
    return {**{key: report[key] for key in ("id", "ticket_id", "input_cut", "question")},
            "project_id": ticket["project_id"], "reason": report.get("reason", report["missing"]),
            "options": report.get("options", []), "fallback": report.get("fallback", "")}


def pending_dependencies(runtime, *, db=None, ticket_id=None):
    """Only expose decisions that still need the user and belong to current instructions."""
    if db is None:
        with runtime.store.transaction() as transaction:
            return pending_dependencies(runtime, db=transaction, ticket_id=ticket_id)
    pending = []
    for report in dependencies(runtime.store, db=db, ticket_id=ticket_id):
        if report["status"] == "require_user" and (current := _current_dependency(runtime, report, db)):
            ticket, _ = current
            pending.append(_public_dependency(report, ticket))
    return pending


def live_wait(runtime, detail, db):
    """Project live wait facts without exposing private commands or internal questions."""
    reason = detail["wait_reason"]
    if not detail["cycles"]:
        return {}
    cycle = detail["cycles"][-1]
    decision = cycle["progress"].get("wait_detail")
    if reason == "no_new_evidence":
        schedule = {"type": "backoff", "intervals_seconds": list(continuation.EVIDENCE_CHECKS),
                    "repeat_last": True, "early_check_on": ["new_ticket_input", "completed_run"]}
        if not decision:  # Earlier workspaces only saved a label.
            return {"check_schedule": schedule}
        waiting = {"role": decision["role"], "explicit": decision["explicit"],
                   "scope": "current_decision", "on_unchanged_check": "stay_asleep"}
        if decision["explicit"]:
            waiting["waiting_for"] = brief(detail["summary"], redact=runtime._redact, limit=600)
        return {"summary": decision["summary"], "summary_source": decision["role"],
                "wait_detail": waiting, "check_schedule": schedule}
    if decision and not reason and detail["status"] in {"paused", "stopped"}:
        # Controls preserve the old ticket label, which may be just a missing input.
        return {"summary": decision["summary"]}
    active = detail["status"] == "running"
    if not active and reason not in {"work_dependency", "work_approval", "work_command", "model_unavailable"}:
        return {}
    if not authorized(runtime, detail, db):
        return {}
    commands = command_offers(runtime.store, detail["id"], cycle["cut"])
    reports = pending_dependencies(runtime, db=db, ticket_id=detail["id"])
    questions = runtime.questions.ticket_questions(db, reports)
    delayed = db.execute("""SELECT role,count(*) AS workers,min(json_extract(result,'$.model_retry.at')) AS retry
        FROM work_items WHERE ticket_id=? AND status='suspended' AND json_type(result,'$.model_retry')='object'
        GROUP BY role ORDER BY retry""", (detail["id"],)).fetchall()
    if not commands and not reports and not delayed:
        if reason == "model_unavailable":
            return {}
        return {} if active else {"summary": "当前已无待处理的命令或问题，等待调度器继续。",
                                  "wait_detail": {"ready_to_resume": True}}
    waiting = {
        "scope": "assignment" if active else "ticket",
        "pending_approvals": sum(row["status"] == "pending" for row in commands),
        "running_commands": sum(row["status"] == "running" for row in commands),
        "questions_under_review": len(reports) - len(questions), "awaiting_user_answer": len(questions),
        "commands": [{"status": row["status"], "requested_at": row["created_at"],
                      "subject": brief(row["subject"], redact=runtime._redact, limit=320)}
                     for row in commands[:3]],
        "questions": [{k: brief(row[k], redact=runtime._redact, limit=320)
                       for k in ("question", "reason") if row.get(k)} for row in questions[:3]]}
    if delayed:
        stamp = time.time()
        waiting["model_retries"] = [{"role": row["role"], "assignments": row["workers"],
                                     "next_check_in_seconds": max(0, round(row["retry"] - stamp))} for row in delayed]
    if waiting["pending_approvals"]:
        waiting["approval_effects"] = {"approve": "attempt command and return receipt to worker",
                                       "reject": "return rejection to worker without executing"}
    return {"wait_detail": waiting}


def _respond_dependency(runtime, db, question_id, text, *, source, turn_id=None):
    if not isinstance(text, str) or not text.strip() or len(text) > 16000:
        raise ValueError("A dependency answer must contain between 1 and 16000 characters")
    reports = dependencies(runtime.store, dependency_id=question_id, db=db)
    if not reports or reports[0]["status"] != "require_user":
        raise ActionConflict("The dependency is no longer awaiting an answer")
    report = reports[0]
    current = _current_dependency(runtime, report, db)
    if current is None:
        raise ActionConflict("The dependency belongs to an expired or superseded ticket")
    ticket, cut = current
    ticket_id = ticket["id"]
    start = instruction_cut(runtime.store, ticket_id, cut, db=db)
    recipient = db.execute("""SELECT id FROM work_items w
        WHERE w.id=? AND w.ticket_id=? AND w.input_cut BETWEEN ? AND ? AND w.role='planner'
          AND w.status IN ('queued','running','finished','waiting','suspended')
          AND coalesce(json_extract(w.result,'$.keep_context'),1)
          AND NOT EXISTS(SELECT 1 FROM work_items n WHERE n.session_id=w.session_id AND n.rowid>w.rowid)""",
        (report["decision_owner"], ticket_id, start, cut)).fetchone()
    recipient_id = recipient["id"] if recipient else None
    stamp = now()
    body = {"dependency_id": question_id, "status": "answered", "response_source": source,
            "reason": report.get("reason", ""), "question": report["question"],
            "response_for": report["decision_owner"], "input_cut": cut}
    if source == "user":
        body.update(answer=runtime._redact(text.strip()), turn_id=turn_id)
    else:
        body["advice"] = runtime._redact(text.strip())
    db.execute("""INSERT INTO work_events(id,ticket_id,recipient_id,operation_key,kind,payload,created_at,claimed_at)
                  VALUES(?,?,?,?,'dependency_answer',?,?,?)""",
               (new_id(), ticket_id, recipient_id, "dependency-answer:" + question_id, encode(body), stamp,
                None if recipient else stamp))
    if recipient:
        db.execute("""UPDATE work_items SET status='queued',updated_at=?
                      WHERE id=? AND status IN ('finished','waiting','suspended')
                        AND NOT (status='suspended' AND json_extract(result,'$.model_retry') IS NOT NULL)""",
                   (stamp, recipient_id))
    db.execute("""UPDATE cycles SET progress=json_set(progress,'$.retry_at',0)
                  WHERE ticket_id=? AND attempt_no=? AND cut BETWEEN ? AND ?
                    AND json_extract(progress,'$.wait_reason') IN
                      ('work_dependency','work_approval','work_command','model_unavailable')""",
               (ticket_id, ticket["attempt_no"], start, cut))
    return _public_dependency(report, ticket)


def answer_dependency(runtime, db, question_id, text, turn_id):
    """Record the directed user answer in the same transaction as its chat turn."""
    return _respond_dependency(runtime, db, question_id, text, source="user", turn_id=turn_id)


def advice_dependency(runtime, db, question_id, text):
    """Return main-chat evidence or advice without granting authority."""
    return _respond_dependency(runtime, db, question_id, text, source="main_chat_advice")


def dependency_followup_room(runtime, db, ticket, cut, *, extra_calls=0):
    cap = runtime.tickets_service.budget(ticket).get("max_model_calls")
    if cap is None:
        return True, 0
    ticket_id = ticket["id"]
    used = db.execute("""SELECT coalesce(sum(json_extract(progress,'$.model_calls')),0)
                         FROM cycles WHERE ticket_id=?""", (ticket_id,)).fetchone()[0]
    current = dependencies(runtime.store, ticket_id=ticket_id, input_cut=cut, db=db)
    dependencies_to_answer = [item["id"] for item in current if item["status"] == "require_user"]
    offered = db.execute("""SELECT count(*) FROM work_events e JOIN json_each(?) d
                            ON e.operation_key='chat-question:' || d.value WHERE e.ticket_id=?""",
                         (encode(dependencies_to_answer), ticket_id)).fetchone()[0]
    # An answer accepted during review still needs to reach its worker.
    answered = sum(item["status"] == "answered" for item in current)
    return used + offered + answered + extra_calls < cap, offered


def reserve_dependency_review(runtime, db, question_id):
    """Charge the necessary main-chat decision to the current waiting slice."""
    reports = dependencies(runtime.store, dependency_id=question_id, db=db)
    if not reports or reports[0]["status"] != "require_user":
        return False
    current = _current_dependency(runtime, reports[0], db)
    if not current:
        return False
    ticket, cut = current
    if ticket["status"] != "queued":
        return False
    service = runtime.tickets_service
    cycle = service._cycle_at(ticket["id"], ticket["attempt_no"], db)
    if (not cycle or cycle["cut"] != cut
            or cycle["progress"].get("wait_reason") not in {
                "work_dependency", "work_approval", "work_command", "model_unavailable"}):
        return False
    limits = service.budget(ticket)
    calls = cycle["progress"].get("model_calls", 0)
    room, offered = dependency_followup_room(runtime, db, ticket, cut, extra_calls=1)
    if not room:
        if not offered:
            service._save_cycle(db, cycle, progress={**cycle["progress"], "retry_at": 0})
        return False
    if limit_reached(limits, "max_model_calls_per_cycle", calls):
        service._save_cycle(db, cycle, progress={**cycle["progress"], "retry_at": 0})
        return False
    service._save_cycle(db, cycle, progress={**cycle["progress"], "model_calls": calls + 1})
    return True


def _pending(board, work_id):
    return [r["id"] for r in board.store.query("""SELECT id FROM actions WHERE origin=?
        AND kind='run_command' AND status IN ('pending','running')
        AND coalesce(json_extract(params,'$.terminal_op'),'start')='start' ORDER BY created_at""",
        ("work:" + work_id,))]


def _model_account(runtime, selected):
    model_id = getattr(selected, "id", selected)
    for account in runtime.providers.list_providers():
        for model in account["models"]:
            if model["id"] == model_id or model_id is None and model["default"]:
                return [account["id"], account["revision"]]
    return [model_id]


def _record(board, item, actor, result):
    previous = item["result"]
    if result["outcome"] == "continue":
        for key in ("command_receipts", "returned_before_command"):
            if key in previous:
                result[key] = previous[key]
    pending = list(dict.fromkeys([*actor.pending, *_pending(board, item["id"])]))
    returned = previous.get("returned_before_command")
    if (returned and result["outcome"] == "report" and not pending
            and result.get("source_hash") == returned["source_hash"] and result.get("runs") == returned["runs"]
            and not board.store.one("""SELECT 1 FROM actions WHERE origin=? AND kind='run_command'
                AND created_at>=? AND status NOT IN ('rejected','expired')
                UNION ALL SELECT 1 FROM work_events WHERE ticket_id=? AND (
                    source_id=? AND created_at>=? AND kind IN ('delegation','question')
                    OR recipient_id=? AND claimed_at=? AND (kind='dependency_answer' OR operation_key GLOB 'return:*'))
                LIMIT 1""", ("work:" + item["id"], item["updated_at"], board.ticket_id,
                              item["id"], item["updated_at"], item["id"], item["updated_at"]))):
        # This acknowledges the decision on an unstarted command. Keep the
        # existing return unless the follow-up produced evidence or a new decision.
        result["acknowledges_return"] = True
        if returned.get("wait_for"):
            result["wait_for"] = returned["wait_for"]
    if pending:
        result["pending"] = pending
    if pending and result["outcome"] != "continue":
        status = "waiting"
    elif result.get("wait_for"):
        status = "waiting"
    elif result["outcome"] == "blocked":
        status = "blocked"
    elif result["outcome"] == "continue":
        status = "suspended"
    else:
        status = "finished"
    if result["outcome"] == "stalled":
        status = "waiting" if pending else "failed"
        if pending:
            result["pending"] = pending
    board.settle(item, status, result)
    return status


def _run_one(board, item):
    """Only this claim can publish the result. An interruption retains receipts and files."""
    with _model_usage_scope(board.runtime, board.ticket):
        actor = WorkAgent(board, item)
        try:
            return _record(board, item, actor, actor.run())
        except continuation.WorkYield:
            pending = list(dict.fromkeys([*actor.pending, *_pending(board, item["id"])]))
            board.requeue(item, actor.observed, pending)
        except continuation.FairYield:
            _record(board, item, actor, {"summary": "已在工具组边界让出调度。", "interruption": "scheduler_yield",
                                         "runs": actor.observed, "outcome": "continue"})
        except CycleLimit as error:
            _record(board, item, actor, {"summary": str(error), "interruption": "model_call_limit",
                                        "runs": actor.observed, "outcome": "continue"})
        except ProviderError as error:
            limited = error.category in {"input_overflow", "request_too_large"} or (
                error.category == "output_incomplete" and error.code in {"length", "max_tokens"})
            if limited and getattr(actor, "activity", None):
                # Only retry from concrete progress. A fresh opening exposes the
                # draft and receipts again without resubmitting a truncated call.
                _record(board, item, actor, {"summary": "已保留本次改动和回执，将从现有草稿继续。",
                                             "interruption": error.category, "runs": actor.observed,
                                             "outcome": "continue"})
                return
            retry = retryable_model_error(error)
            result = {
                "outcome": "interrupted", "interruption": error.category,
                "summary": board.runtime._redact(str(error)), "runs": actor.observed}
            if model_account_unavailable(error):
                result["unavailable_model_account"] = _model_account(board.runtime, actor.model_id)
            previous = item["result"].get("model_retry", {})
            profile = getattr(actor, "model_revision", None)
            same_model = previous.get("profile") == profile
            if retry and not continuation.extended(board.ticket):
                checkpoint = getattr(actor, "provider_retry_checkpoint", None)
                # Count the work that this actor completed, even when other actors
                # reserved requests that were interrupted at the same time.
                error.work_retry_exhausted = (same_model and "provider_retry_checkpoint" in item["result"]
                                              and item["result"]["provider_retry_checkpoint"] == checkpoint)
                result["provider_retry_checkpoint"] = checkpoint
            if retry and not getattr(error, "work_retry_exhausted", False):
                count = previous.get("count", 0) if same_model else 0
                wake = continuation.next_check("model_unavailable", count, time.time(), None, earliest=error.retry_at)
                result["model_retry"] = {"at": wake, "profile": profile, "code": error.code, "count": count + 1}
                for key in ("command_receipts", "returned_before_command"):
                    if key in item["result"]:
                        result[key] = item["result"][key]
                pending = list(dict.fromkeys([*actor.pending, *_pending(board, item["id"])]))
                if pending:
                    result["pending"] = pending
                board.settle(item, "suspended", result)
            else:
                board.settle(item, "failed", result)
                if retry:
                    raise
                return "failed"
        except InterruptedError:
            raise
        except (ValueError, KeyError, OSError, RuntimeError) as error:
            board.settle(item, "failed", {"outcome": "failed", "summary": board.runtime._redact(str(error)),
                                           "runs": actor.observed})
            return "failed"
        finally:
            board.release_rotation(item["id"])


def _items(board):
    return [_work(row) for row in board.store.query("""SELECT * FROM work_items
        WHERE ticket_id=? AND input_cut=? ORDER BY updated_at,rowid""", (board.ticket_id, board.cut))]


def _start(board, detail):
    if detail["cycles"][-1]["progress"].get("recovered"):
        # A crash can land after the final tool result but before settlement.
        # This consumes neither a new claim nor another model call.
        for item in _items(board):
            if item["status"] == "running" and item["attempt_no"] == board.attempt_no:
                if outcome := WorkAgent.recovered_result(board, item):
                    if outcome["outcome"] == "blocked" and outcome.get("missing"):
                        board.report_dependency(item, outcome["summary"], outcome.pop("missing"), outcome["runs"])
                        outcome.update(outcome="complete", summary="已记录内部依赖，等待复核。")
                    board.settle(item, "waiting" if outcome.get("wait_for") else
                                 "blocked" if outcome["outcome"] == "blocked" else "finished", outcome)
    board.recover()
    items = _items(board)
    if items:
        progress = detail["cycles"][-1]["progress"]
        if review := progress.get("dependency_evidence"):
            board.dispatch("planner", "Assess the new evidence and resolve any dependencies it supersedes.",
                           kind="review", key=f"dependency-evidence:{board.cut}:{review['basis']}", refs=review["refs"],
                           dependency_reports=_open_reports(board))
            with board.store.transaction() as db:
                board.active(db)
                db.execute("""UPDATE cycles SET progress=json_remove(progress,'$.dependency_evidence')
                              WHERE ticket_id=? AND attempt_no=?""", (board.ticket_id, board.attempt_no))
        # A dormant ticket received a new observation, not a request to repeat the last experiment.
        cycles = detail["cycles"]
        if (len(cycles) > 1 and cycles[-2]["progress"].get("outcome") == "wait" and
                not any(item["attempt_no"] == board.attempt_no for item in items)):
            with board.store.transaction() as db:
                board.active(db)
                db.execute("""UPDATE work_items SET status='finished',updated_at=?
                              WHERE ticket_id=? AND input_cut=? AND status='waiting'
                              AND json_extract(result,'$.pending') IS NULL""", (now(), board.ticket_id, board.cut))
            board.dispatch("planner", "Review the new evidence against the current objective.", kind="review",
                           key=f"evidence:{board.cut}:{board.attempt_no}", refs=progress.get("review_run_ids", ()))
        return
    change = next((r for r in reversed(detail["inputs"]) if r["kind"] in
                   {"steer", "replan", "restart_ticket"}), None)
    reason = change["body"].get("reason") if change and change["kind"] == "replan" else ""
    plan = bool(change and change["kind"] == "replan") or detail["assessment"]["continue_research"]
    brief = reason or ("Assess the objective and decide how to proceed." if plan else
                       "Implement and verify the approved request.")
    if not detail["baseline_run_id"]:
        plan = True
        brief = reason or "Inspect the unsuccessful baseline and resolve the obstacle within the approved scope."
    board.dispatch("planner" if plan else "coder", brief, kind="initial", key=f"initial:{board.cut}",
                   from_work=board.previous_source())


def _run_ready(board, pool, slots):
    """Accept handoffs and command receipts while other assignments run."""
    running = {}
    exhausted = None
    check_commands = True
    failed_return = False
    while True:
        board.changed.clear()
        if board.cancel.is_set():
            raise InterruptedError("Ticket work cancelled")
        done = [f for f in running if f.done()]
        for future in done:
            item = running.pop(future)
            try:
                if (future.result() == "failed" and item["role"] == "coder" and not item["read_only"]
                        and not item["context"].get("reply_to")):
                    failed_return = True
            except ProviderError as error:
                if not getattr(error, "work_retry_exhausted", False):
                    raise
                exhausted = error
        if done:
            check_commands = True
        if running and check_commands and not board.yield_requested.is_set():
            # After the initial check, poll only while a receipt is outstanding.
            # A worker settling later can put a new assignment into command wait.
            _, pending = _wake_commands(board, _command_waiters(board))
            check_commands = pending is not None
        if (running and done and failed_return and not exhausted and not board.yield_requested.is_set()
                and not any(item["role"] == "planner" and item["context"].get("can_conclude")
                            for item in running.values())):
            # A failed assignment is new evidence, not a timer for waking an
            # idle planner. Use the same event key and budget as end-of-batch
            # review. Never start comparison measurements from this callback.
            failed_return = False
            items = _items(board)
            if not any(item["role"] == "planner" and item["context"].get("can_conclude")
                       and item["status"] in ("queued", "running", "suspended")
                       for item in items):
                detail = board.service.decision_detail(board.ticket_id)
                assessment = detail["assessment"]
                if assessment["continue_research"] or assessment["status"] in {"unmet", "insufficient"}:
                    _review(board, items, detail)
        if len(running) < slots:
            board.wake_models()
        while len(running) < slots and (item := board.claim()):
            future = pool.submit(_run_one, board, item)
            running[future] = item
            future.add_done_callback(lambda _: board.changed.set())
        if not running:
            if exhausted:
                raise exhausted
            return
        board.changed.wait(1)


def _command_waiters(board):
    return [_work(row) for row in board.store.query("""SELECT * FROM work_items
        WHERE ticket_id=? AND input_cut=? AND status='waiting'
          AND json_array_length(result,'$.pending')>0 ORDER BY updated_at,rowid""", (board.ticket_id, board.cut))]


def _wake_commands(board, items):
    waiting = [item for item in items if item["status"] == "waiting" and item["result"].get("pending")]
    if not waiting:
        return False, None
    changed = False
    pending = None
    with board.store.transaction() as db:
        board.active(db)
        for item in waiting:
            result = item["result"].copy()
            ids = result.pop("pending")
            actions = db.execute("""SELECT a.id,a.status,a.receipt FROM json_each(?) p
                                    JOIN actions a ON a.id=p.value ORDER BY p.key""", (encode(ids),)).fetchall()
            remaining = [a["id"] for a in actions if a["status"] in {"pending", "running"}]
            if any(a["status"] == "pending" for a in actions):
                pending = "work_approval"
            elif remaining and not pending:
                pending = "work_command"
            if remaining == ids:
                continue
            received = [a for a in actions if a["id"] not in remaining and
                        not (a["receipt"] and json.loads(a["receipt"]).get("withdrawn"))]
            status = "waiting"
            if remaining:
                result["pending"] = remaining
            if received:
                status = "queued"
                result["command_receipts"] = [action["id"] for action in received]
                if any(action["status"] not in {"rejected", "expired"} for action in received):
                    result.pop("returned_before_command", None)
                elif result.get("outcome") == "complete" and result.get("source_hash"):
                    result["returned_before_command"] = {
                        "source_hash": result["source_hash"], "runs": result.get("runs", []),
                        "wait_for": result.get("wait_for")}
            elif not remaining:
                status = "finished"
                result["approval_withdrawn"] = bool(actions)
            db.execute("UPDATE work_items SET status=?,result=?,updated_at=? WHERE id=? AND status='waiting'",
                       (status, encode(result), now(), item["id"]))
            changed = True
    return changed, pending


def _command_wait(board, detail, reason):
    # Release the scheduler for other tickets. An action receipt can wake this exact slice.
    deadline = board.store.ticket_deadline(detail)
    wake = time.time() + 60
    record = {
        "outcome": "wait_approval" if reason == "work_approval" else "wait_command",
        "retry_same_attempt": True, "wait_reason": reason,
        "retry_at": min(wake, deadline) if deadline is not None else wake}
    _stage(board, detail, record)
    return "queued", "等待后台命令处理结果。", record


def _dependency_wait(board, detail, reports):
    record = {"outcome": "wait_dependency", "retry_same_attempt": True, "wait_reason": "work_dependency",
              "dependency_ids": [report["id"] for report in reports],
              **board.service._wait_snapshot(detail),
              "retry_at": continuation.next_check("work_dependency", 0, time.time(),
                                                   board.store.ticket_deadline(detail))}
    _stage(board, detail, record)
    return "queued", "存在尚未解决的研发依赖，已保留当前工作和验证记录。", record


def _stage(board, detail, record):
    if detail["assessment"]["status"] == "met":
        board.service._stage(detail, record)


def _exhausted(board, detail, reason):
    record = {"outcome": "budget", "stop_reason": reason}
    if detail["champion_run_id"] and detail["assessment"]["continue_research"]:
        board.service._stage(detail, record)
        return "delivered", reason, record
    return "blocked", reason, record


def _next_slice(board, detail, summary, *, preserve=False, interruption="model_call_limit"):
    try:
        board.service._continuation_allowed(detail)
    except CycleLimit as error:
        return _exhausted(board, detail, str(error))
    record = {"outcome": "continue", "resume_draft": True, "interruption": interruption,
              "retry_same_attempt": False, "wait_reason": None, "retry_at": 0}
    if preserve:
        _stage(board, detail, record)
    return "queued", summary, record


def _review(board, items, detail):
    """One independent assessment for a batch of returned implementation work."""
    # Pending commands keep their working copy but cannot hold back evidence
    # already available for review. Explicit blockers have a separate recipient.
    owner = _ticket_decision(items)
    waiting = owner and owner["result"].get("wait_for")
    returned = [item for item in items if item["role"] == "coder" and item["status"] != "blocked"
                and not (waiting and item["read_only"])
                and not item["result"].get("approval_withdrawn")
                and (work_returned(item["status"], item["result"])
                     or item["status"] == "waiting" and item["result"].get("runs"))]
    if not returned:
        return False
    latest = returned[-1]
    failed_account = latest["result"].get("unavailable_model_account")
    if failed_account and failed_account == _model_account(board.runtime, board.runtime.role_model("planner", detail["spec"])):
        return False
    if any(item["result"].get("close_ticket") and item["updated_at"] >= latest["updated_at"] for item in items):
        return False
    # A consultation does not own a continuing ticket. A directed reply only
    # reaches a live owner when that generation of the reply is actually claimed.
    continuous = detail["assessment"]["continue_research"]
    for item in items:
        if item["role"] != "planner" or (continuous and not item["context"].get("can_conclude")):
            continue
        if item["created_at"] >= latest["updated_at"] or (not continuous and item["parent_id"] == latest["id"]):
            return False
        if latest["context"].get("reply_to") == item["id"] and board.return_claimed(latest):
            return False
    direct = [run_id for item in returned for run_id in item["result"].get("runs", [])]
    winner = next((r for r in detail["runs"] if r["id"] == detail["champion_run_id"]), None)
    selected = next((item for item in reversed(returned)
                     if winner and item["result"].get("source_hash") == winner["source_hash"]), latest)
    reports = dependencies(board.store, ticket_id=board.ticket_id, input_cut=board.cut)
    # A second assignment can return new findings about unchanged files.
    # De-duplicate the return events themselves, not a guess at their meaning.
    review_key = _digest([board.cut, sorted((item["id"], item["generation"]) for item in returned)])
    receipt = board.dispatch("planner", "Assess the returned evidence and decide whether more work is useful.",
                             from_work=None if selected["result"].get("pending") else selected["id"],
                             refs=direct[-8:], kind="review",
                             key="review:" + review_key,
                             dependency_reports=[report["id"] for report in reports if report["status"] == "reported"])
    return not receipt["reused"]


def _open_reports(board):
    return [report["id"] for report in dependencies(board.store, ticket_id=board.ticket_id, input_cut=board.cut)
            if report["status"] == "reported"]


def _review_dependencies(board, items, detail, reported):
    """Give an unreviewed branch one chance to reach a qualified Planner."""
    owners = {item["id"]: item for item in items}
    decisions = {dep_id for item in items if item["role"] == "planner"
                 for dep_id in item["context"].get("dependency_reports", ())}
    reports = [report for report in reported if report["status"] == "reported" and report["id"] not in decisions
               and (source := owners.get(report["source_id"])) is not None
               and source["context"].get("kind") != "review"]
    if not reports:
        return False
    report_ids = [report["id"] for report in reports]
    refs = list(dict.fromkeys(ref for report in reports for ref in report["evidence_refs"]))
    source = owners[reports[-1]["source_id"]]
    from_work = source["id"] if work_returned(source["status"], source["result"]) else None
    # The same dependency reports are never re-dispatched for unchanged work.
    basis = [continuation.selection_basis(detail, detail["runs"]), detail["_wait_cursor"]]
    receipt = board.dispatch("planner", "Review the internal dependency reports and complete the independent "
                             "work before deciding whether the ticket needs the user.",
                             from_work=from_work, refs=refs[-8:], kind="review",
                             key="dependency-review:" + _digest([board.cut, report_ids, basis]),
                             dependency_reports=report_ids)
    return not receipt["reused"]


def _resume_answers(board):
    answers = unassigned_answers(board.store, board.ticket_id, board.cut)
    if not answers:
        return
    reports = {report["id"]: report for report in dependencies(board.store, ticket_id=board.ticket_id,
                                                               input_cut=board.cut)}
    for answer in answers:
        dep_id = answer["dependency_id"]
        report = reports.get(dep_id)
        if report and report["status"] == "answered":
            prior = board.get(report["response_for"] or report["source_id"])
            usable = prior["status"] in {"finished", "failed", "waiting"} and not prior["result"].get("pending")
            board.dispatch("planner", "Use the directed response to continue the current ticket within its grant.",
                           from_work=prior["id"] if usable else None,
                           refs=report["evidence_refs"], kind="review", key="review-answer:" + dep_id,
                           dependency_reports=[dep_id], dependency_answers=[dep_id])


def _review_idle(board, items, detail):
    """Give an unattended, still-running ticket one decision before it goes idle."""
    latest = items[-1]
    result = latest["result"]
    if (detail["status"] != "running" or not detail["assessment"]["continue_research"]
            or latest["status"] != "finished" or result.get("wait_for") or result.get("close_ticket")
            or result.get("approval_withdrawn") or result.get("acknowledges_return")
            or result.get("outcome") not in {"report", "complete"}):
        return False
    if _ticket_decision(items):
        return False
    # A ticket-level review that explicitly returned has already taken over.
    if latest["context"]["kind"] == "review" and result["outcome"] == "complete":
        return False
    # Reopening the same evidence after a crash or an unchanged, text-only
    # assessment must not create a chain of reviews of the reviews.
    # Reservations are append-only. Their count also covers a newly running
    # evaluation beyond the last completion, without reading every prior ID.
    basis = [board.cut, result.get("source_hash"), detail["consumed"]["evals"], detail["_wait_cursor"],
             [(item["id"], item["generation"]) for item in items if item["role"] == "coder"]]
    receipt = board.dispatch(
        "planner", "No other work is scheduled. Review progress and decide whether to continue, wait or conclude.",
        from_work=latest["id"], kind="review", key="progress:" + _digest(basis))
    return not receipt["reused"]


def _ticket_decision(items):
    """A supplemental report cannot supersede the latest ticket-level wait or closure."""
    owner = next((item for item in reversed(items) if item["context"].get("can_conclude")
                  and item["status"] in {"finished", "waiting"} and not item["result"].get("approval_withdrawn")), None)
    if owner and (owner["result"].get("wait_for") or owner["result"].get("close_ticket")):
        return owner


def _settle(board, items, detail):
    service = board.service
    decision = _ticket_decision(items)
    blocked = [item for item in items if item["status"] == "blocked" and not (decision and item["read_only"])]
    failed = [item for item in items if item["status"] == "failed" and not (decision and item["read_only"])]
    replies = [item for item in items if item["status"] in ("finished", "waiting")
               and not item["result"].get("approval_withdrawn")]
    owner = decision or (replies or blocked or failed or items)[-1]
    resolution = owner["result"]
    summary = resolution.get("summary", "")
    assessment = detail["assessment"]
    if assessment["status"] == "met" and not assessment["continue_research"]:
        return service._deliver(board.ticket_id, board.attempt_no, board.cut, board.cancel,
                                detail["champion_run_id"], delivery.describe_met(assessment))
    if blocked:
        question = blocked[-1]["result"]
        return "blocked", question["summary"], {"outcome": "blocked", "missing": question.get("missing", "")}
    if failed and (not replies or failed[-1]["updated_at"] > replies[-1]["updated_at"]):
        last = failed[-1]["result"]
        return "blocked", last["summary"], {"outcome": last["outcome"], "stop_reason": last.get("stop_reason")}
    if not detail["baseline_run_id"] and not resolution.get("wait_for"):
        failure = detail["runs"][-1] if detail["runs"] else {}
        problem = (failure.get("diagnostic") or {}).get("error") or failure.get("status", "")
        reason = "基线尚未建立。" + " ".join(dict.fromkeys(s for s in (problem, summary) if s))
        return "blocked", reason, {"outcome": "blocked", "stop_reason": "baseline_unavailable",
                                   "failed_run_id": failure.get("id")}
    if resolution.get("close_ticket"):
        record = {"outcome": "complete", "close_ticket": True}
        service._stage(detail, record)
        return "completed", summary, record
    if assessment["continue_research"] or resolution.get("wait_for"):
        wait = board.runtime._redact(resolution.get("wait_for") or summary)
        try:
            service._continuation_allowed(detail)
        except CycleLimit as error:
            return _exhausted(board, detail, str(error))
        status, message, record = service._wait_for_evidence(detail, wait)
        record["wait_detail"] = {"role": owner["role"], "explicit": bool(resolution.get("wait_for")),
                                 "summary": brief(summary, redact=board.runtime._redact, limit=600)}
        return status, message, record
    if any(item["result"].get("outcome") == "deliver" for item in replies) and detail["champion_run_id"]:
        return service._deliver(board.ticket_id, board.attempt_no, board.cut, board.cancel,
                                detail["champion_run_id"], summary)
    return "completed", summary, {"outcome": "complete"}


def run_work(service, ticket, cut, cancel, draft, *, initial_detail=None):
    board = WorkBoard(service, ticket, cut, cancel, draft)
    service._phase(ticket["id"], ticket["attempt_no"], cut, cancel, "work", plan={"status": "not_requested"})
    _start(board, initial_detail or service.decision_detail(ticket["id"]))
    # Capacity belongs to the host. Roles share the queue and have no fixed quotas.
    slots = board.runtime.work_concurrency
    with ThreadPoolExecutor(max_workers=slots, thread_name_prefix="ascendfirst-work") as pool:
        while True:
            _resume_answers(board)
            _run_ready(board, pool, slots)
            items = _items(board)
            if board.yield_requested.is_set():
                return service.yielded(ticket)
            wake, pending = _wake_commands(board, items)
            if wake:
                continue
            unfinished = [item for item in items if item["status"] in {"queued", "suspended"}
                          and not (item["status"] == "suspended" and item["result"].get("model_retry"))]
            if unfinished:
                detail = service.decision_detail(ticket["id"])
                result = unfinished[-1]["result"]
                reason = result.get("interruption") or (
                    "continue_cycle" if result.get("outcome") == "continue" else "model_call_limit")
                return _next_slice(board, detail, result.get("summary", ""), interruption=reason)
            delayed = [item["result"] for item in items if item["status"] == "suspended"]
            if delayed:
                result = min(delayed, key=lambda value: value["model_retry"]["at"])
                retry = result["model_retry"]
                error = ProviderError(result["summary"], result["interruption"], retry["code"], retry_at=retry["at"])
                error.work_retry_at = retry["at"]
                raise error
            detail = service._check_result(ticket["id"], ticket["attempt_no"], cut, cancel, focused=True)
            assessment = detail["assessment"]
            if assessment["status"] == "met" and not assessment["continue_research"] and not board.has_running_command():
                board.discard_reported("当前验证已满足工单验收条件。")
                return _settle(board, items, detail)
            if (assessment["continue_research"] or assessment["status"] in {"unmet", "insufficient"}) and (
                    _review(board, items, detail)):
                continue
            reports = dependencies(board.store, ticket_id=board.ticket_id, input_cut=board.cut)
            if _review_dependencies(board, items, detail, reports):
                continue
            external = [report for report in reports if report["status"] == "require_user"]
            if external:
                try:
                    service._continuation_allowed(detail, new_cycle=False)
                except CycleLimit as error:
                    return _exhausted(board, detail, str(error))
                if limit_reached(detail["budget"], "max_model_calls", detail["consumed"]["model_calls"] + 1):
                    with board.store.transaction() as db:
                        _, offered = dependency_followup_room(board.runtime, db, detail, board.cut)
                    if not offered:
                        return _exhausted(board, detail, _RESPONSE_BUDGET)
                if limit_reached(detail["budget"], "max_model_calls_per_cycle",
                                 detail["cycles"][-1]["progress"].get("model_calls", 0)):
                    return _next_slice(board, detail, "正在处理尚未解决的研发依赖。", preserve=True)
                if not pending:
                    return _dependency_wait(board, detail, external)
            if pending:
                return _command_wait(board, detail, pending)
            if _review_idle(board, items, detail):
                continue
            if assessment["status"] == "met":
                board.discard_reported("复核后按当前验证结果收尾，未发现原目标仍依赖这些事项。")
            return _settle(board, items, detail)
