"""One foreground, read-only question about an existing research ticket."""

import json
from pathlib import Path
import re

from .actions import _root_identity
from .agent import AgentLoop, file_list, file_read, file_search, json_text, ticket_scope, tool, version_reader_tool
from .briefing import PlannerSession, PlannerView, TicketBrief, checked_draft, input_reader_tool, material_origin
from .eval import research_contract, safe_path
from .evidence import ticket_run_reader_tool
from .feedback import ToolProblem
from .history import model_log


_PROMPT = (
    "Answer the main conversation's specific question about this ticket, in the question's language. "
    "Start from the current facts and inspect recorded evidence or authorized files when needed. "
    "Distinguish measurements, working files and hypotheses. Use read_work to find the exact work ID "
    "before inspecting its draft. A draft or work summary is not a measurement. Read earlier advice only if relevant. "
    "You can read existing material. This consultation does not run jobs, write files or change the ticket. "
    "Return a brief answer, citing the run, file or input that supports it and noting material uncertainty."
)
_WORK_ID = re.compile(r"[0-9a-f]{32}\Z")
_FILE_READERS = {"list_files": file_list, "read_file": file_read, "search_files": file_search}


def _read_location(runtime, ticket, project, *, separate_drafts):
    store = runtime.store
    ticket_dir = store.state_dir / "tickets" / ticket["id"]
    attempt = ticket["attempt_no"]
    draft = ticket_dir / "attempts" / str(attempt) / "draft"
    if not separate_drafts:
        try:
            return "current_draft", _root_identity(checked_draft(store, ticket["id"], attempt, draft))
        except (OSError, ValueError):
            pass
    baseline = ticket_dir / "baseline"
    try:
        identity = _root_identity(baseline)
        if Path(identity["path"]) == baseline:
            return "frozen_baseline", identity
    except (OSError, ValueError):
        pass
    # The registered original is a preview, separate from any failed run's frozen source.
    try:
        original = _root_identity(project["root"])
    except (OSError, ValueError):
        return None, None
    root = Path(original["path"])
    frozen = (ticket["spec"].get("execution_grant") or {}).get("project_root_identity")
    if root != Path(project["root"]) or root.is_relative_to(store.state_dir) or (frozen and frozen != original):
        return None, None
    return "original_project", original


class ConsultationView(PlannerView):
    def __init__(self, runtime, ticket, project, session):
        self.separate_drafts = (ticket["spec"].get("work_protocol") == 2 or runtime.store.one(
            "SELECT 1 FROM work_items WHERE ticket_id=? LIMIT 1", (ticket["id"],)) is not None)
        self.location, self.identity = _read_location(runtime, ticket, project, separate_drafts=self.separate_drafts)
        root = Path(self.identity["path"]) if self.identity else None
        super().__init__(runtime, ticket, root, session.scope, session)

    def redact(self, value, *, root=None):
        if isinstance(value, str):
            return model_log(self.runtime._redact(value), root or self.root)
        if isinstance(value, dict):
            return {self.redact(key, root=root): self.redact(item, root=root) for key, item in value.items()}
        if isinstance(value, list):
            return [self.redact(item, root=root) for item in value]
        return value

    def _work_item(self, work_id):
        store = self.runtime.store
        item = None
        if isinstance(work_id, str) and _WORK_ID.fullmatch(work_id):
            item = store.one("""SELECT w.id,w.role,w.status,w.read_only,w.attempt_no,w.input_cut,w.brief,w.result,
                w.created_at,w.updated_at,t.attempt_no AS current_attempt,c.cut AS current_cut
                FROM work_items w JOIN tickets t ON w.ticket_id=t.id
                LEFT JOIN cycles c ON c.ticket_id=t.id AND c.attempt_no=t.attempt_no
                WHERE w.id=? AND w.ticket_id=?""", (work_id, self.ticket_id))
        if item is None:
            raise ToolProblem("work_unavailable", "No matching work item is available in this ticket.",
                              "Omit work_id in read_work to list this ticket's assignments.", execution_state="not_run")
        return item

    def _work_root(self, work_id):
        path = self.runtime.store.state_dir / "tickets" / self.ticket_id / "work" / work_id / "draft"
        try:
            return path if path.resolve(strict=True) == path and path.is_dir() else None
        except (OSError, RuntimeError, ValueError):
            return None

    def read_version(self, version_id=None, path=None, compare_to=None, offset=0):
        from .source_versions import VersionReader
        reader = VersionReader.for_ticket(self.runtime, self.ticket_id)
        return self.redact(reader.read(version_id, path=path, compare_to=compare_to, offset=offset))

    def read_work(self, work_id=None, offset=0, field=None):
        if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
            raise ToolProblem("work_offset", "Invalid work page offset.", "Start at 0 and follow next_offset.")
        store = self.runtime.store
        if work_id is None:
            if field is not None:
                raise ToolProblem("work_id_required", "A field belongs to one work item.",
                                  "Pass work_id together with field, or omit both to list work.")
            rows = store.query("""SELECT id,role,status,read_only,attempt_no,created_at,updated_at,
                json_extract(context,'$.version_id') AS version_id
                FROM work_items WHERE ticket_id=? ORDER BY rowid DESC LIMIT 9 OFFSET ?""", (self.ticket_id, offset))
            return {"work": [{**item, "read_only": bool(item["read_only"])} for item in rows[:8]],
                    "next_offset": offset + 8 if len(rows) > 8 else None}
        if field not in (None, "brief", "summary"):
            raise ToolProblem("work_field", "No such work field.", "Use field=brief or field=summary.")
        item = self._work_item(work_id)
        result = json.loads(item["result"])
        field = field or "summary"
        content = self.redact(item["brief"] if field == "brief" else (result.get("summary") or ""))
        if offset > len(content):
            raise ToolProblem("work_offset", "Offset is past this field.", "Restart at offset=0.", chars=len(content))
        run_ids = store.query("""SELECT run.id FROM json_each(?) entry JOIN runs run ON run.id=entry.value
            AND run.ticket_id=? ORDER BY entry.key""", (json.dumps((result.get("runs") or [])[-16:]), self.ticket_id))
        return {"work_id": work_id, "role": item["role"], "status": item["status"], "field": field,
                "current_inputs": item["input_cut"] == item["current_cut"] and item["attempt_no"] == item["current_attempt"],
                "draft_available": self._work_root(work_id) is not None, "content": content[offset:offset + 2400],
                "next_offset": offset + 2400 if offset + 2400 < len(content) else None,
                "runs": [row["id"] for row in run_ids]}

    def _require_bound_files(self):
        try:
            bound = self.root is not None and self.identity == _root_identity(self.root)
        except (OSError, ValueError):
            bound = False
        if not bound:
            raise ToolProblem("consultation_files_unavailable", "The working files are unavailable at the bound location.",
                              "Use read_run for frozen evidence or ask again from the current project.",
                              execution_state="not_run")

    def _ticket_analysis_path(self, path):
        self._require_bound_files()
        if self.location == "original_project":
            binding = self.runtime._read_binding("read_file", {"root": str(self.root), "path": path})
            return Path(binding["path"]), self.root, self.location
        return safe_path(self.root, path), self.root, self.location

    def _read(self, name, path, *, work_id=None, **arguments):
        if work_id is not None:
            self._work_item(work_id)
            root = self._work_root(work_id)
            if root is None:
                raise ToolProblem("work_draft_unavailable", "This work item has no available draft.",
                                  "Use read_work for its recorded status or read_run for frozen evidence.",
                                  execution_state="not_run")
            read = _FILE_READERS[name](root, path=path, **arguments)
            output = read if isinstance(read, dict) else {"entries": read}
            return {"work_id": work_id, "location": "work_draft", **self.redact(output, root=root)}
        self._require_bound_files()
        reader = (self.runtime.read_project(name, self.root, path, strict=True, **arguments)
                  if self.location == "original_project" else getattr(super(), name)(path=path, **arguments))
        return self.redact(reader)

    def list_files(self, path=".", limit=100, offset=0, work_id=None):
        return self._read("list_files", path, work_id=work_id, limit=limit, offset=offset)

    def read_file(self, path, start_line=1, end_line=None, work_id=None):
        return self._read("read_file", path, work_id=work_id, start_line=start_line, end_line=end_line)

    def search_files(self, query, path=".", limit=30, work_id=None):
        return self._read("search_files", path, work_id=work_id, query=query, limit=limit)

    def skill_read(self, path=None, start_line=None, end_line=None, offset=0):
        return self.redact(super().skill_read(path, start_line, end_line, offset))

    def list_knowledge(self, path=".", limit=100, offset=0):
        return self.redact(super().list_knowledge(path, limit, offset))

    def read_knowledge(self, path, start_line=1, end_line=None):
        if not path.startswith(("skills/", "docs/")):
            raise ToolProblem("consultation_material_unavailable", "A virtual knowledge path is required.",
                              "List the ticket's recorded knowledge and copy a returned path.")
        return self.redact(super().read_knowledge(path, start_line, end_line))

    def readers(self):
        entries = [ticket_run_reader_tool(self.read_run),
                   *self.analysis_tools(),
                   tool(self.read_work, "List this ticket's work items or page a work item's brief or summary. "
                        "Read a draft by passing that work_id to a file tool.", cache=True, work_id="string", offset="integer",
                        field={"type": "string", "enum": ["brief", "summary"]})]
        if self.separate_drafts:
            entries.append(version_reader_tool(self.read_version))
        if self.root is not None or self.separate_drafts:
            entries.extend([
                tool(self.list_files, "List files in the specified work_id's draft or the workspace shown in the brief.",
                     path="string", limit="integer", offset="integer", work_id="string"),
                tool(self.read_file, "Read lines of a file in the specified work_id's draft or the reported workspace.",
                     ("path",), path="string", start_line="integer", end_line="integer", work_id="string"),
                tool(self.search_files, "Find text in the specified work_id's draft or the reported workspace.",
                     ("query",), query="string", path="string", limit="integer", work_id="string"),
            ])
        if self.skills or any(skill["enabled"] for skill in self.material_snapshot.get("operator_skills", ())):
            entries.append(self.skill_tool())
        entries.extend(self.official_readers())
        if self.material_snapshot["mounts"]:
            entries.extend([
                tool(self.list_knowledge, "List approved knowledge files recorded with this ticket.", cache=True,
                     path="string", limit="integer", offset="integer"),
                tool(self.read_knowledge, "Read lines of a listed knowledge file.", ("path",), True,
                     path="string", start_line="integer", end_line="integer"),
            ])
        return entries


def _earlier_advice(brief, detail, redact):
    directory = []
    for cycle in reversed(detail["cycles"]):
        attempt = cycle["attempt_no"]
        plan = cycle["plan"]
        if plan.get("result"):
            ref = brief.reference(f"planner_advice_{attempt}", redact(plan["result"]))
            directory.append({"author": "Planner", "attempt_no": attempt, "draft_hash": plan.get("draft_hash"),
                              "run_ids": plan.get("evidence_refs", []), **ref})
        if note := (cycle["progress"].get("handoff") or {}).get("note"):
            ref = brief.reference(f"coder_handoff_{attempt}", redact(note))
            directory.append({"author": "Coder", "attempt_no": attempt, **ref})
    if note := detail["spec"].get("research_note"):
        directory.append({"author": "Main chat", **brief.reference("original_advice", redact(note))})
    return brief.reference("earlier_advice", directory) if directory else None


def _facts(brief, detail, view, project, question):
    facts = {"question": view.redact(question), "ticket_id": detail["id"], "project": view.redact(project["name"]),
             "ticket_status": detail["status"], "phase": detail["current_phase"],
             "attempt_no": detail["attempt_no"], "goal": brief.goal, "approved_inputs": brief.model_inputs(),
             "assessment": view.redact(detail["assessment"]),
             "contract": view.redact(research_contract(detail["spec"].get("contract", {}))),
             "budget": {"authorized": detail["budget"], "consumed": detail["consumed"]}}
    if view.location:
        facts["workspace"] = {"location": view.location, "read_only": True}
    if view.separate_drafts:
        facts["work"] = {"read": "read_work", "draft_parameter": "work_id"}
    if references := detail["spec"].get("official_document_refs"):
        facts["official_document_refs"] = references
    if runs := detail["runs"]:
        current = {"baseline": detail["baseline_run_id"], "champion": detail["champion_run_id"], "latest": runs[-1]["id"]}
        relevant = set(current.values())
        names = ("id", "source_hash", "status", "verified", "metrics", "measurement_issues", "promotion_issues", "probe")
        facts["evidence"] = {"references": {key: value for key, value in current.items() if value is not None},
                             "observations": [view.redact({key: run[key] for key in names if key in run})
                                              for run in runs if run["id"] in relevant]}
    if earlier := _earlier_advice(brief, detail, view.redact):
        facts["earlier_advice"] = earlier
    return brief.present(facts)


def consult_ticket(chat, ticket_id, question):
    """Answer within the current chat's authority and model budget, with no ticket-side writes."""
    if not isinstance(ticket_id, str) or not ticket_id.strip() or not isinstance(question, str) or not question.strip():
        raise ToolProblem("consultation_request", "A ticket ID and a specific question are required.",
                          "Use an ID from the ticket list and state what should be diagnosed.", execution_state="not_run")
    runtime = chat.runtime
    if ticket_scope(ticket_id) not in chat._scopes():
        raise ToolProblem(
            "consultation_scope", "Select the ticket's active project to consult its evidence.",
            "Use a ticket from the currently selected project, or ask the user to select its project.",
            execution_state="not_run", argument_issues=[{"kind": "out_of_scope", "field": "arguments.params.ticket_id"}],
        ).as_exception(PermissionError)
    calls = chat.chat_calls
    if calls is None:
        raise ToolProblem("consultation_unavailable", "This consultation requires an active main chat turn.",
                          "Ask the question from the main chat.", execution_state="not_run")
    cancel_chat = chat._cancel_probe or (lambda: False)
    ticket = runtime.ticket(ticket_id)
    project = runtime.store.project(ticket["project_id"])
    spec = ticket["spec"]
    policy_basis = spec.get("contract_source") == "inline" and spec.get("read_basis", "policy") == "policy"

    def authorized():
        current = runtime.store.project(ticket["project_id"])
        if (project is None or current is None or current["archived"] or current["root"] != project["root"]
                or chat.material_project not in (None, ticket["project_id"])):
            return False
        if policy_basis:
            root = Path(current["root"])
            try:
                return root.resolve() == root and any(root.is_relative_to(Path(allowed))
                                                      for allowed in runtime.actions.policy()["roots"])
            except (OSError, RuntimeError, ValueError):
                return False
        return True

    def cancelled():
        return cancel_chat() or not authorized()

    if cancel_chat():
        return {"ticket_id": ticket_id, "status": "interrupted", "content": ""}
    if not authorized():
        raise ToolProblem("consultation_scope_revoked", "This ticket's project read authorization is no longer active.",
                          "Confirm the project is active and the original read scope is still authorized.",
                          execution_state="not_run")
    detail = runtime.tickets_service.detail(ticket_id)
    session = PlannerSession(None)
    view = ConsultationView(runtime, detail, project, session)
    inputs = [{**row, "body": view.redact(row["body"])} for row in detail["inputs"]]
    cut = max((row["seq"] for row in inputs), default=0)
    brief = TicketBrief(ticket_id, cut, view.redact(detail["goal"]), inputs)
    facts = _facts(brief, detail, view, project, question)
    if origin := material_origin(view.material_snapshot):
        facts["materials"] = origin
    messages = [{"role": "user", "required": True, "content": json_text(facts)}]
    readers = [*view.readers(), input_reader_tool(brief.read_ticket_input)]
    loop = AgentLoop(runtime, session.scope, _PROMPT, readers, messages=messages, purpose="ticket_planner",
                     cancel=cancelled, model_cancel=cancelled, reserve_model_call=calls.reserve)
    try:
        model_id = runtime.role_model("planner", spec)
        if runtime.uses_codex(model_id):
            from .codex_work import run_consult
            reply = run_consult(loop, model_id)
        else:
            reply = loop.run(model_id=model_id)
    finally:
        loop.close()
    if reply["status"] == "blocked" and calls.remaining == 0:
        return {"ticket_id": ticket_id, "status": "paused", "stop_reason": "turn_limit",
                "content": "本轮主对话的模型调用额度已用完。工单的后台执行仍由自身调度负责。"}
    content = reply.get("content", "")
    if reply["status"] == "interrupted" and not cancel_chat() and not authorized():
        content = "工程的读取授权已撤回，咨询已停止。"
    result = {"ticket_id": ticket_id, "status": reply["status"], "content": view.redact(content)}
    if reason := reply.get("stop_reason"):
        result["stop_reason"] = reason
    return result
