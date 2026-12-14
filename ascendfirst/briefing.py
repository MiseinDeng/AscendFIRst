"""Original instructions, research dialogue and a planner's read-only view of the work."""

from pathlib import Path

from . import calculation
from .agent import AgentLoop, ToolSequence, file_list, file_read, file_search, json_text, ticket_scope, tool
from .eval import EvaluationBlocked, VERIFIED
from .evidence import run_view
from .history import bounded_wire_text
from .store import new_id


_DIRECTIVES = {"steer", "goal", "constraint", "user"}
_INLINE_BUDGET = 4096
_GOAL_BUDGET = 640
_READ_BUDGET = 1536
_DIRECTORY_PAGE = 8
_GUIDANCE = ("Current assessment defines acceptance criteria, including replacements and removals. Other approved "
             "instructions still apply unless revised. Read earlier originals or missing text with read_ticket_input.")


def input_reader_tool(handler):
    return tool(handler, "List inputs, read original instruction seq (0=goal), or read the current brief's named "
                         "field as JSON. Optional exact query. Continue with next_offset.", cache=True,
                seq="integer", offset="integer", field="string", query="string")


class TicketBrief:
    def __init__(self, ticket_id, cut, goal, inputs):
        self.scope = ticket_scope(ticket_id)
        self.cut = cut
        self.fields = {}
        self._original = {0: ("goal", goal)}
        for row in inputs:
            seq, kind, body = row["seq"], row["kind"], row["body"]
            if row.get("ticket_id") != ticket_id or not 0 < seq <= cut or kind not in _DIRECTIVES:
                continue
            text = body.get("message") if isinstance(body, dict) else body
            if isinstance(text, str):
                self._original[seq] = kind, text
        self._seqs = sorted(self._original)
        remaining = _INLINE_BUDGET
        self.paged = False
        for seq in self._seqs:
            text = self._original[seq][1]
            if len(text) > remaining:
                self.paged = True
                break
            remaining -= len(json_text(json_text(text)).encode("utf-8")) + 96
            if remaining < 0:
                self.paged = True
                break

    def _segment(self, seq, offset, budget):
        kind, text = self._original[seq]
        if offset > len(text):
            raise ValueError("Offset is beyond the approved text")
        content = bounded_wire_text(text[offset:offset + budget], budget)
        end = offset + len(content)
        return {"seq": seq, "kind": kind, "offset": offset, "content": content,
                "next_offset": end if end < len(text) else None}

    @property
    def goal(self):
        return self._original[0][1] if not self.paged else self._segment(0, 0, _GOAL_BUDGET)["content"]

    def model_inputs(self):
        if not self.paged:
            return [{"seq": seq, "kind": self._original[seq][0], "body": self._original[seq][1]}
                    for seq in self._seqs[1:]]
        shown = []
        if len(self._seqs) > 2:
            shown.append(self._segment(self._seqs[1], 0, 192))
        if len(self._seqs) > 1:
            shown.append(self._segment(self._seqs[-1], 0, 1280))
        return {"through": self._seqs[-1], "input_count": len(self._seqs) - 1,
                "goal_next_offset": self._segment(0, 0, _GOAL_BUDGET)["next_offset"],
                "shown": shown, "guidance": _GUIDANCE}

    def messages(self):
        if self.paged:
            data = {"goal": self.goal, **self.model_inputs()}
            return [{"role": "user", "required": True, "locator": f"{self.scope}/approved",
                     "content": "Approved ticket instructions:\n" + json_text(data)}]
        return [{"role": "user", "required": True, "content": self._original[seq][1],
                 "locator": f"{self.scope}/inputs/{seq}" if seq else f"{self.scope}/goal"}
                for seq in self._seqs]

    def present(self, records):
        """Keep a small orientation in the conversation, with exact reads of larger public fields."""
        # The original instructions have their own allowance. Share two more
        # between project information and the current state across both roles.
        result = dict(records)
        candidates = []
        for key, value in records.items():
            if key in {"goal", "approved_inputs"}:
                continue
            if key in {"contract", "assessment"} and isinstance(value, dict):
                result[key] = dict(value)
                entries = [(key + "." + k, result[key], k) for k in value]
            else:
                entries = [(key, result, key)]
            for name, parent, item in entries:
                encoded = json_text(parent[item])
                size = len(json_text(encoded).encode("utf-8"))
                if size > _GOAL_BUDGET:
                    candidates.append((size, name, parent, item, encoded))
        for _, name, parent, key, encoded in sorted(candidates, key=lambda entry: -entry[0]):
            body = {k: v for k, v in result.items() if k not in {"goal", "approved_inputs"}}
            if len(json_text(json_text(body)).encode("utf-8")) <= 2 * _INLINE_BUDGET:
                break
            self.fields[name] = encoded
            parent[key] = {"field": name, "chars": len(encoded), "read": "read_ticket_input"}
        return result

    def read_ticket_input(self, seq=None, offset=0, field=None, query=None):
        if type(offset) is not int or offset < 0:
            raise ValueError("Offset must be a nonnegative integer")
        if field is not None:
            if seq is not None or not isinstance(field, str) or field not in self.fields:
                raise ValueError("Choose a field from the current brief, without seq")
            text = self.fields[field]
            if offset > len(text):
                raise ValueError("Offset is beyond the end of this field")
            if query is not None:
                if not isinstance(query, str) or not query:
                    raise ValueError("Use a nonempty literal query")
                position = text.find(query, offset)
                if position < 0:
                    return {"field": field, "offset": offset, "found": False, "next_offset": None}
                offset = position
            content = bounded_wire_text(text[offset:offset + _READ_BUDGET], _READ_BUDGET)
            end = offset + len(content)
            return {"field": field, "offset": offset, "content": content, "next_offset": end if end < len(text) else None}
        if query is not None:
            raise ValueError("Supply a field to search")
        if seq is not None:
            if type(seq) is not int or seq not in self._original:
                raise ValueError("No approved input with that sequence in this ticket at the current cut")
            return self._segment(seq, offset, _READ_BUDGET)
        if offset > len(self._seqs):
            raise ValueError("Offset is beyond the approved input list")
        page = self._seqs[offset:offset + _DIRECTORY_PAGE]
        end = offset + len(page)
        return {"inputs": [self._segment(key, 0, 80) for key in page],
                "next_offset": end if end < len(self._seqs) else None}


def _boundary(inputs):
    return max((item["seq"] for item in inputs if item["kind"] in {"steer", "restart_ticket"}), default=0)


def research_scope(ticket_id, inputs):
    """A request for advice or a transport failure does not start another conversation."""
    return f"research:{ticket_id}:{_boundary(inputs)}"


def research_context(detail, inputs, draft_hash, *, calculation):
    """Orient both roles from actual state. Research judgments stay attributed and verbatim."""
    cycles, runs = detail["cycles"], detail["runs"]
    current = cycles[-1]
    progress = current["progress"]
    assessment = detail["assessment"]
    statements = []
    if not detail.get("champion_run_id"):
        statements.append("还没有通过独立校验的实现。")
    elif assessment["continue_research"]:
        if assessment["status"] == "met":
            statements.append("已达到验收目标。用户仍委托继续优化，当前成果可以先交付。")
        else:
            statements.append("有已验证的版本。用户委托持续研发，阶段交付后仍可继续。")
    elif assessment["status"] == "unmet":
        statements.append("已通过独立校验，仍有验收目标未达到。")
    elif assessment["status"] == "insufficient":
        statements.append("已有合格实现，部分目标还缺判断依据。")
    if origin := progress.get("resumed_from_attempt"):
        statements.append(f"工作区承接第{origin}轮的草稿。")
    elif progress.get("recovered"):
        statements.append("工作区从中断处恢复。")
    match = next((r for r in reversed(runs) if r["source_hash"] == draft_hash and r["units"]
                  and not r.get("probe") and r["status"] not in {"running", "stale"}), None)
    champion = next((r for r in runs if r["id"] == detail.get("champion_run_id")), None)
    if champion and champion["source_hash"] == draft_hash:
        statements.append("当前草稿与保留的最优版源码一致。")
    elif not match:
        statements.append("当前草稿的这份修改还没有正式评测记录。")
    elif match["status"] == VERIFIED:
        statements.append("当前草稿有验证记录，与保留版本不同。")
    else:
        statements.append(f"当前草稿最近一次正式评测的状态为 {match['status']}。")
    if seconds := detail.get("timing", {}).get("remaining_seconds"):
        statements.append(f"本轮开始时剩余授权时间约 {int(seconds)} 秒。")
    limits, used = detail["budget"], detail["consumed"]
    if "max_evals" in limits:
        statements.append(f"还可申请 {max(0, limits['max_evals'] - used['evals'])} 次评测。")
    data = {"situation": "".join(statements),
            "draft_run_id": match["id"] if match else None,
            "execution": ("Approved stages and isolated Python on selected draft text. No shell." if calculation
                          else "Only the approved stages can execute. No shell or ad hoc code execution.")}
    earliest = _boundary(inputs)
    if not earliest and (note := detail.get("spec", {}).get("research_note")):
        data["advisory_from_chat"] = note
    prior = [c for c in cycles[:-1] if c["cut"] >= earliest]
    if prior and (interruption := prior[-1]["progress"].get("interruption")):
        data["interruption"] = interruption
    for cycle in reversed(prior):
        if account := cycle["progress"].get("handoff"):
            # Use the author's last contribution even if a later cycle ended at a transport limit.
            note = bounded_wire_text(account["note"], 2000)
            data["previous_cycle"] = {**account, "attempt_no": cycle["attempt_no"], "note": note,
                                      **({"truncated": True} if note != account["note"] else {})}
            break
    return data


def checked_draft(store, ticket_id, attempt, root):
    expected = store.state_dir / "tickets" / ticket_id / "attempts" / str(attempt) / "draft"
    path = Path(root).resolve()
    if path != expected or not path.is_dir():
        raise ValueError("Research draft is outside the current ticket attempt")
    return path


class PlanningSlice(Exception):
    """The consultation can continue under the next scheduling allocation."""


class PlanningStalled(EvaluationBlocked):
    """The adviser exhausted its reads without producing a decision."""


class PlannerSession:
    """One private consultation, independent of the checkout used for each read."""

    def __init__(self, identity):
        self.identity = identity
        self.scope = f"plan:{new_id()}"
        self.messages = []
        self.brief = None
        self.sequence = ToolSequence()


class PlannerView:
    """Share the checkout and frozen run readers. No action or evaluator dispatch."""

    def __init__(self, runtime, ticket, draft, scope, session):
        self.runtime, self.ticket, self.root, self.scope = runtime, ticket, draft, scope
        self.session = session

    def list_files(self, path=".", limit=100, offset=0):
        return file_list(self.root, path, limit, offset)

    def read_file(self, path, start_line=1, end_line=None):
        return file_read(self.root, path, start_line, end_line)

    def search_files(self, query, path=".", limit=30):
        return file_search(self.root, query, path, limit)

    def read_run(self, run_id, artifact=None, offset=0, query=None):
        run = self.runtime.store.run(run_id)
        if not run or run["ticket_id"] != self.ticket["id"]:
            raise ValueError("No such run in this ticket")
        return run_view(self.runtime.store, run, self.ticket["spec"],
                        self.runtime.evaluator.contract(self.ticket["id"]), redact=self.runtime._redact,
                        artifact=artifact, offset=offset, query=query)

    def tools(self, *, cancel, deadline_at):
        return [
            tool(self.list_files, "List files in the current working draft.", cache=True,
                 path="string", limit="integer", offset="integer"),
            tool(self.read_file, "Read lines of a draft file.", ("path",), True,
                 path="string", start_line="integer", end_line="integer"),
            tool(self.search_files, "Find text in the draft.", ("query",), True,
                 query="string", path="string", limit="integer"),
            *calculation.draft_tools(self.root, cancel=cancel, deadline_at=deadline_at),
            tool(self.read_run, "List frozen files or read an artifact, e.g. 1/test/stderr or source/<path>.",
                 ("run_id",), True, run_id="string", artifact="string", offset="integer", query="string"),
        ]


def complete_ticket_plan(complete, messages, model_id, *, brief=None, view=None, reserve_model_call=None,
                         deadline_at=None, cancel=None):
    """One independent decision, with the same tool and context semantics as coding."""
    session = view.session if view else PlannerSession(None)
    if not session.messages:
        session.messages.extend(messages)
        session.brief = brief
    brief = session.brief
    readers = view.tools(cancel=cancel, deadline_at=deadline_at) if view else []
    if brief is not None and (brief.paged or brief.fields):
        readers.append(input_reader_tool(brief.read_ticket_input))
    if readers and reserve_model_call is None:
        raise ValueError("Ticket planning with tools requires a model budget reservation")
    if not readers:
        if cancel and cancel():
            raise InterruptedError("Ticket planning was interrupted")
        if reserve_model_call and reserve_model_call() is False:
            raise EvaluationBlocked("Authorized ticket model call budget is exhausted")
        reply = complete(messages, tools=(), model_id=model_id, purpose="ticket_planner",
                         deadline_at=deadline_at, cancel=cancel)
    else:
        loop = AgentLoop(view.runtime if view else None, session.scope, None, readers,
                         messages=session.messages, purpose="ticket_planner", cancel=cancel, model_cancel=cancel,
                         add_history_tool=view is not None, history_scope=view.scope if view else None,
                         reserve_model_call=reserve_model_call, deadline_at=deadline_at)
        suspended = False
        try:
            reply = loop.run(model_id=model_id, max_turns=None, complete=complete, sequence=session.sequence)
        except PlanningSlice:
            suspended = True
            raise
        finally:
            if not suspended:
                loop.close()
        if reply["status"] == "interrupted":
            raise InterruptedError("Ticket planning was interrupted")
        if reply.get("stop_reason") == "repeated_request":
            raise PlanningStalled(reply["content"])
        if reply["status"] != "completed":
            raise EvaluationBlocked(reply.get("content") or "Planning was interrupted")
    if cancel and cancel():
        raise InterruptedError("Ticket planning was interrupted")
    return reply
