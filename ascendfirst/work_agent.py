"""Role guidance over one ticket workspace and tool implementation."""

import json
import os

from .agent import tool, version_reader_tool, web_tools
from .briefing import TicketBrief, material_origin, ticket_materials
from .budget import evaluation_shortfall
from .coder import CODER_PROMPT, TicketCoder, _required_text
from .continuation import FairYield, WorkYield
from .environment_methods import PrivateEnvironmentExchange
from .environments import environment_preferences
from .eval import BaselineUnavailable, EvaluationBlocked, manifest, research_contract, source_identity
from .feedback import ToolProblem, brief
from .history import transcript
from .knowledge import _configuration, _declared_target
from .providers import ProviderError
from .store import encode
from .tickets import CycleLimit
from .workboard import dependencies
from .work_activity import WorkActivity
from .work_execution import close_execution, execution_tools
from .work_progress import planner_progress


PLANNER = """Your primary work is audit and planning. Assess the objective and evidence independently before consulting earlier opinions. Decide what to test and how to judge it. Normally delegate implementation and measurements to Coders with a clear review point, leaving local choices to them. Check uncertainties that affect your decisions. Review outcomes and explain decisions in the user's language."""
WORKSPACE = """
Work on your assignment in the approved draft. Delegated work runs independently. Use read_work for assignments and decisions, read_run for observations. Return your own work with finish. Distinguish measurements from hypotheses.
每批工具调用前，在正文首行写 [status] 和你正在做什么，给用户看。用用户的语言，一句话，15 字内，不带标点，不含参数或隐私。"""
DEPENDENCY_GUIDANCE = """
Make technical choices within the grant. Report unresolved external dependencies internally with report_dependency and continue unaffected work. Only the ticket Planner can refer a decision to main chat. Advice and answers do not extend permissions. Check uncertain effects before retrying."""


class WorkAgent(TicketCoder):
    """Role changes the remit. The grant, assignment and current claim determine access."""

    def __init__(self, board, item):
        self.board, self.item = board, item
        self.work_id, self.session_id = item["id"], item["session_id"]
        self.generation, self.role = item["generation"], item["role"]
        self.read_only = bool(item["read_only"])
        self.claim = (self.work_id, self.generation)
        self.scope = f"work:{board.ticket_id}:{self.session_id}"
        self.observed = list(item["result"].get("runs", ()))
        self.pending = list(item["result"].get("pending", ()))
        args = board.ticket_id, board.attempt_no, board.cut, board.cancel
        service = board.service
        publish = lambda run_id, note: service._publish_stage(*args, run_id, note)
        def repair():
            try:
                service._reserve(*args, "repairs", "max_repairs_per_cycle")
            except CycleLimit as error:
                raise ToolProblem("repair_budget_exhausted", str(error),
                                  "Inspect the recorded failures or continue other authorized work. "
                                  "Do not retry the original again in this slice.", execution_state="not_run") from None
            return True
        reserve = lambda: service._reserve(*args, "model_calls", "max_model_calls_per_cycle")
        super().__init__(board.runtime, board.ticket_id, board.cancel.is_set, attempt_no=board.attempt_no,
                         input_cut=board.cut, reserve_repair=repair, reserve_model_call=reserve, save_stage=publish)
        self.root = board.root(self.work_id)
        self.contract, self.grant = board.contract, board.grant
        self.deadline_at = board.store.ticket_deadline(board.ticket)
        self.material_project = board.ticket["project_id"]
        self.material_root = self.contract.root
        self.material_snapshot = ticket_materials(self.runtime, board.ticket)
        self._cancel_probe = self._interrupted

    def _interrupted(self):
        if self.cancel() or not self.board.authorized():
            return True
        generation = getattr(self, "codex_generation", None)
        if generation is not None and (not self.runtime.codex.enabled or self.runtime.codex.generation != generation):
            return True
        row = self.runtime.store.one("""SELECT 1 FROM work_items w
            JOIN tickets t ON w.ticket_id=t.id JOIN projects p ON p.id=t.project_id
            JOIN cycles c ON w.ticket_id=c.ticket_id AND w.attempt_no=c.attempt_no AND w.input_cut=c.cut
            WHERE w.id=? AND t.id=? AND p.archived=0 AND w.attempt_no=? AND t.attempt_no=w.attempt_no
            AND w.input_cut=? AND w.generation=? AND w.status='running' AND t.status='running' AND c.status='running'""",
            (self.work_id, self.ticket_id, self.attempt_no, self.input_cut, self.generation))
        return row is None

    def _active(self):
        ticket = super()._active()
        if self.board.root(self.work_id) != self.root:
            raise InterruptedError("The work directory changed")
        return ticket

    def _write_access(self):
        self._active()
        if self.read_only:
            raise PermissionError("This assignment only authorizes inspection")
        self.runtime._control_binding("resume_ticket", self.ticket_id)

    def _knowledge_scope(self, scope):
        self._active()
        return super()._knowledge_scope(scope)

    def _knowledge(self):
        self._active()
        return super()._knowledge()

    def _scopes(self):
        self._active()
        return super()._scopes()

    def read_run(self, *args, **kwargs):
        self._active()
        return super().read_run(*args, **kwargs)

    def check_sdk_declaration(self, symbol):
        self._active()
        return self.runtime.knowledge.check_sdk_declaration(
            symbol, root=self.material_root, ticket_id=self.ticket_id, allow_remote=not self.read_only)

    def _writable_path(self, path):
        self._write_access()
        return super()._writable_path(path)

    def delete_file(self, path):
        with self.runtime._condition:
            file = self._writable_path(path)
            if not file.exists():
                return {"path": path, "changed": False}
            if not file.is_file():
                raise ValueError("Select a regular draft file to remove")
            file.unlink()
        return {"path": path, "changed": True}

    def move_file(self, path, destination):
        with self.runtime._condition:
            source = self._writable_path(path)
            target = self._writable_path(destination)
            if not source.is_file():
                raise ValueError("Select an existing regular draft file to move")
            if target == source:
                return {"path": path, "destination": destination, "changed": False}
            if target.exists():
                raise ToolProblem("draft_destination_exists", "The draft destination already exists.",
                                  "Choose an unused writable path.", execution_state="not_run")
            target.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                source.rename(target)
            else:
                # A POSIX rename can overwrite a path created since the check above.
                target.hardlink_to(source)
                try:
                    source.unlink()
                except OSError:
                    target.unlink(missing_ok=True)
                    raise
        return {"path": path, "destination": destination, "changed": True}

    def _edits(self):
        return [*super()._edits(),
                tool(self.delete_file, "Remove one permitted file from this draft.", ("path",), path="string"),
                tool(self.move_file, "Move a draft file between permitted paths. The destination must be unused.",
                     ("path", "destination"), path="string", destination="string")]

    def schemas(self):
        inherited = super().schemas()
        replacements = {"request_plan", "finish", "continue_cycle"}
        if self.read_only:
            replacements.update({"write_file", "edit_file", "delete_file", "move_file", "run_eval", "run_probe",
                                 "remeasure_baseline", "deliver"})
        refs = {"type": "array", "items": {"type": "string"}}
        run_refs = {**refs, "description": "Optional run IDs from this ticket, as returned by read_run."}
        decisions = []
        if self.item["context"].get("dependency_tools"):
            replacements.add("ask_user")
            decisions = [
                tool(self.report_dependency, "Report an internal dependency without ending this assignment. "
                     "Continue unaffected work. State what is missing and which result depends on it.",
                     ("question", "missing"), question="string", missing="string", evidence_refs=run_refs),
                tool(self.read_dependencies, "Read this ticket's dependency decisions and pending command IDs. "
                     "Pass next_offset as offset for older records.", offset="integer"),
            ]
            decisions.extend([
                tool(self.resolve_dependency, "Planner only. Record a resolved or abandoned dependency. Use require_user "
                     "only when the original objective requires an external decision and no authorized alternative works.",
                     ("dependency_id", "decision", "reason"), dependency_id="string",
                     decision={"type": "string", "enum": ["resolved", "abandoned", "require_user"]},
                     reason="string", question="string", options=refs, fallback="string"),
                tool(self.withdraw_approval, "Withdraw an unnecessary, still-pending host command by its original "
                     "action ID. A Coder may withdraw only its own request. This never stops or forgets a running command.",
                     ("action_id", "reason"), action_id="string", reason="string"),
            ])
            # Keep the callable for older transcripts and clients that still issue it.
            decisions.append(tool(self.ask_user, "", ("question",), advertised=False,
                                  question="string", missing="string"))
        if self.read_only:
            inspection = tool(self.probe_environment, "List this ticket's approved destination without host contact.",
                              cache=True)
        else:
            inspection = tool(self.probe_environment, "Omit arguments to list this ticket's approved destination. "
                              "Pass its target_id to inspect the host and optionally check executables or top-level modules.",
                              target_id="string", executables=refs, modules=refs)
        return [
            *(entry for entry in inherited if entry.schema["name"] not in replacements),
            inspection,
            *([tool(self.read_environment_method, "Read this assignment's bound method privately. Optional target_id "
                     "must match. Keep method text out of reports and experience. Execution permissions still apply.",
                     target_id="string")] if self.contract.target.get("method_version") else []),
            *execution_tools(self),
             tool(self.assign_work, "Delegate this draft, a returned from_work, or a saved version/run via from_version. "
                  "An accepted work_id is scheduled "
                  "within the grant. resume=true reuses compatible context. The default reply_to=ticket returns the result "
                  "to the ticket. Use reply_to=issuer or a work_id to wake that assignment on return.", ("role", "brief"),
                 role={"type": "string", "enum": ["planner", "coder"]}, brief="string", read_only="boolean",
                 evidence_refs=run_refs, from_work="string", resume="boolean", reply_to="string", from_version="string"),
             tool(self.read_work, "List assignments or pass work_id for its status, reply destination and summary "
                  "(brief until a summary exists). measurements lists this session's command reports, outside formal runs. "
                  "Page with the returned field and next_offset.",
                  cache=True, work_id="string", offset="integer",
                 field={"type": "string", "enum": ["brief", "summary", "measurements"]}),
            tool(self.request_plan, "Send an open question to a Planner. No prior run required. "
                 "Use read_work for the reply, or return once accepted.", question="string",
                 reason="string", unresolved="string", evidence_refs=run_refs, reply_to="string"),
            *decisions,
            tool(self.continue_cycle, "Continue this assignment in the next cycle with its draft and context.",
                 ("summary",), summary="string"),
             tool(self.finish, "Return your assignment. Accepted work continues. Use wait_for to explicitly wait for "
                  "new evidence. An unattended continuous ticket may get a Planner review. keep_context=true permits directed replies. "
                  "close_ticket=true requires ticket-level authority and settled work, commands and dependencies. "
                  "Use evidence_refs for measured runs.", ("summary",),
                 summary="string", wait_for="string", keep_context="boolean", close_ticket="boolean", evidence_refs=run_refs),
            version_reader_tool(self.read_version),
            *([] if self.read_only else [
                tool(self.save_version, "Checkpoint this draft without evaluation. Optional adapted_from credits "
                     "sources of manual edits without claiming a full merge.", note="string", adapted_from=refs),
                tool(self.merge_versions, "Create a version combining left with right, optionally just selected right "
                     "paths. No draft or measurement changes. Supply base to disambiguate common ancestors.",
                     ("left", "right"), left="string", right="string", paths=refs, base="string"),
            ]),
            *web_tools(self.runtime, self._interrupted, authorize=self._authorize_public_web),
        ]

    def _authorize_public_web(self):
        ticket = self._active()
        context = _configuration(self.contract.root / ".cann" / "context.json")
        project = _configuration(self.contract.root / "ascendfirst.json")
        if any(_declared_target(declaration).get("offline") for declaration in (
                ticket["spec"], self.contract.target, context, context.get("target"), project, project.get("target"))):
            raise ToolProblem("web_offline", "Public web requests are disabled for this project or ticket.",
                              "Use locally available documents or recorded evidence.", execution_state="not_run")

    def probe_environment(self, executables=(), target_id=None, modules=()):
        if target_id is None or target_id == "":
            self._active()
        else:
            self._write_access()
        target = self.contract.target
        selection = self.board.ticket["spec"].get("environment") or {}
        key = selection.get("target_id") or target.get("environment_id") or (
            "local" if target["type"] == "local" else "ticket")
        report = self.runtime.environments.probe_bound(target, key, target_id, executables, modules,
                                                       cancel=self._interrupted)
        preferences = environment_preferences(self.runtime, self.material_project, key)
        if preferences:
            report["preferences"] = preferences
        return report

    def read_environment_method(self, target_id=None):
        self._active()
        if target_id is None:
            target_id = self.contract.target["environment_id"]
        return self.runtime.environments.read_method(target_id, frozen=self.contract.target)

    def assign_work(self, role, brief, read_only=None, evidence_refs=None, from_work=None, resume=False, reply_to=None,
                    from_version=None):
        self._active()
        return self.board.dispatch(role, brief, owner=self.item, from_work=from_work, from_version=from_version,
                                   resume=resume, reply_to=reply_to,
                                   read_only=self.read_only if read_only is None else read_only,
                                   refs=() if evidence_refs is None else evidence_refs)

    def read_version(self, version_id=None, compare_to=None, path=None, offset=0):
        self._active()
        return self.board.versions.read(version_id, compare_to=compare_to, path=path, offset=offset)

    def save_version(self, note=None, adapted_from=None):
        self._write_access()
        return self.board.versions.save(self.item, note, adapted_from)

    def merge_versions(self, left, right, paths=None, base=None):
        self._write_access()
        return self.board.versions.combine(self.item, left, right, paths, base)

    def read_work(self, work_id=None, offset=0, field=None):
        self._active()
        if field == "measurements":
            return self.runtime.work_execution.measurements(self, self.work_id if work_id is None else work_id, offset)
        result = self.board.list(work_id, offset, field)
        if work_id is None:
            for row in result["work"]:
                if row["id"] == self.work_id:
                    row["is_self"] = True
        elif work_id == self.work_id:
            result["is_self"] = True
        return result

    def request_plan(self, question=None, evidence_refs=None, reason=None, unresolved=None, reply_to=None):
        question = question or unresolved or reason
        if not isinstance(question, str) or not question.strip():
            raise ToolProblem("missing_question", "A consultation needs a question.",
                              "Pass question as nonempty text. Evidence references are optional.")
        self._active()
        receipt = self.board.dispatch("planner", question, owner=self.item, read_only=self.read_only,
                                      refs=() if evidence_refs is None else evidence_refs, kind="question",
                                      reply_to=reply_to)
        if receipt["reused"] and receipt["status"] in {"finished", "waiting"}:
            receipt["answer"] = self.read_work(receipt["work_id"])
        return receipt

    def finish(self, summary, wait_for=None, keep_context=True, close_ticket=False, evidence_refs=None):
        self._active()
        if type(keep_context) is not bool or type(close_ticket) is not bool:
            raise ToolProblem("finish_options", "Invalid finish options.", "Use true or false for each switch.")
        if wait_for is not None:
            _required_text(wait_for, "Evidence to wait for")
        if close_ticket:
            if not self.item["context"].get("can_conclude") or self.read_only:
                raise ToolProblem("assignment_only", "This assignment may return findings only.",
                                  "Omit close_ticket to send the result back for a ticket-level decision.",
                                  execution_state="not_run")
            if wait_for is not None:
                raise ToolProblem("finish_conflict", "Cannot wait for evidence and close at the same time.",
                                  "Use wait_for or close_ticket, or omit both to return the current work.",
                                  execution_state="not_run")
            self.board.check_closure(self.item, self.pending)
        refs = self.board.references(evidence_refs) if evidence_refs is not None else ()
        self.observed = list(dict.fromkeys([*self.observed, *refs]))
        return self._terminal("complete", summary, wait_for=wait_for, keep_context=keep_context,
                              close_ticket=close_ticket)

    def report_dependency(self, question, missing, evidence_refs=None):
        self._active()
        _required_text(question, "Dependency question")
        _required_text(missing, "Missing prerequisite")
        refs = self.observed if evidence_refs is None else evidence_refs
        return self.board.report_dependency(self.item, self.runtime._redact(question.strip())[:1200],
                                            self.runtime._redact(missing.strip())[:1200], refs)

    def ask_user(self, question, missing=None):
        self.report_dependency(question, missing or question)
        return self._terminal("complete", "已记录内部依赖，等待复核。")

    def read_dependencies(self, offset=0):
        self._active()
        if type(offset) is not int or not 0 <= offset < 2**31:
            raise ToolProblem("dependency_offset", "Invalid offset.", "Start at 0 and follow next_offset.")
        states = dependencies(self.runtime.store, ticket_id=self.ticket_id, input_cut=self.input_cut)
        assigned = self.item["context"].get("dependency_answers", ())
        directed = []
        for state in states:
            recipient = state.pop("response_recipient")
            if state["status"] == "answered" and (recipient == self.work_id or state["id"] in assigned):
                directed.append(state)
            else:
                for key in ("answer", "advice", "turn_id"):
                    state.pop(key, None)
        # Answers explicitly assigned to this worker travel with the first page.
        addressed = {state["id"] for state in directed}
        others = [state for state in reversed(states) if state["id"] not in addressed]
        size = 12
        commands = self.board.approval_offers(offset, size + 1)
        page = list(reversed(others[offset:offset + size]))
        return {"dependencies": (directed if offset == 0 else []) + page,
                "command_approvals": commands[:size],
                "next_offset": offset + size if len(others) > offset + size or len(commands) > size else None}

    def resolve_dependency(self, dependency_id, decision, reason, question=None, options=None, fallback=None):
        self._active()
        _required_text(dependency_id, "Dependency ID")
        _required_text(reason, "Decision basis")
        if decision not in {"resolved", "abandoned", "require_user"}:
            raise ValueError("Invalid dependency decision")
        fields = {}
        for key, value in (("question", question), ("fallback", fallback)):
            if value is not None:
                _required_text(value, key)
                fields[key] = self.runtime._redact(value.strip())[:1200]
        if options is not None:
            if (not isinstance(options, list) or len(options) > 6
                    or any(not isinstance(option, str) or not option.strip() for option in options)):
                raise ValueError("Dependency options must contain up to six nonempty strings")
            fields["options"] = [self.runtime._redact(option.strip())[:300] for option in options]
        return self.board.decide_dependency(self.item, dependency_id, decision,
                                            self.runtime._redact(reason.strip())[:1200], fields)

    def withdraw_approval(self, action_id, reason):
        self._active()
        _required_text(action_id, "Original action ID")
        _required_text(reason, "Withdrawal reason")
        decision = self.board.withdraw_approval(self.item, action_id, self.runtime._redact(reason.strip())[:1200])
        if decision["withdrawn"] and action_id in self.pending:
            self.pending.remove(action_id)
        return decision

    def _publish(self, run):
        if run["id"] not in self.observed:
            self.observed.append(run["id"])
        return super()._publish(run)

    def run_eval(self, paired_with=None, remeasure=False):
        with self.board.evaluation:
            self._write_access()
            run = self.runtime.evaluator.evaluate(self.ticket_id, paired_with=paired_with, remeasure=remeasure,
                                                  cancel=self._interrupted, work_claim=self.claim)
            return self._publish(run)

    def run_probe(self, through_stage=None, files=None):
        from .eval import Probe
        with self.board.evaluation:
            self._write_access()
            stage = next(reversed(self.contract.stages)) if through_stage is None else through_stage
            probe = Probe(stage, {} if files is None else files)
            return self._publish(self.runtime.evaluator.evaluate(
                self.ticket_id, probe=probe, cancel=self._interrupted, work_claim=self.claim))

    def remeasure_baseline(self, use_draft=False):
        with self.board.evaluation:
            self._write_access()
            if not self._ticket()["baseline_run_id"]:
                if use_draft:
                    raise ToolProblem("original_required", "The approved original has not been measured yet.",
                                      "Omit use_draft to retry the original. Use run_eval for later candidates.")
                detail = self.board.service.decision_detail(self.ticket_id)
                spent = detail["consumed"]
                if missing := evaluation_shortfall(detail["budget"], spent["evals"], spent["physical_runs"], 1):
                    raise ToolProblem("evaluation_budget_exhausted", "No funded baseline attempt remains.",
                                      "Inspect the failed run with read_run. Another measurement needs more budget.",
                                      shortfall=missing, execution_state="not_run")
                self.reserve_repair()
                try:
                    self.runtime.evaluator.prepare(self.ticket_id, self._interrupted)
                except BaselineUnavailable as error:
                    return self._publish(error.run)
                return self._publish(self.runtime.store.run(self._ticket()["baseline_run_id"]))
            return self._publish(self.runtime.evaluator.remeasure_baseline(
                self.ticket_id, cancel=self._interrupted, use_draft=use_draft,
                reserve_repair=self.reserve_repair, work_claim=self.claim))

    def deliver(self, summary, run_id=None):
        with self.board.evaluation:
            self._write_access()
            return super().deliver(summary, run_id)

    def _facts(self, detail):
        context = self.item["context"]
        actual = source_identity(manifest(self.root))
        runs = detail["runs"]
        latest = self.runtime.store.latest_draft_run_id(self.ticket_id, actual)
        baseline = self._run_summary(self.runtime.store.run(detail["baseline_run_id"]))
        ids = [detail["champion_run_id"], latest, *context["refs"]]
        observations = [self._run_summary(self.runtime.store.run(run_id)) for run_id in dict.fromkeys(ids)
                        if run_id and run_id != detail["baseline_run_id"]]
        records = {"work_id": self.work_id, "role": self.role, "assignment": self.item["brief"],
                   "read_only": self.read_only,
                   "can_conclude": context.get("can_conclude", False), "reply_to": context.get("reply_to") or "ticket",
                   "ticket_id": self.ticket_id, "input_cut": self.input_cut, "draft_hash": actual,
                   "draft_run_id": latest, "baseline_run_id": detail["baseline_run_id"],
                   "champion_run_id": detail["champion_run_id"], "assessment": detail["assessment"],
                   "budget": detail["budget"], "consumed": detail["consumed"],
                   "contract": research_contract(self.contract.as_dict()), "observations": observations,
                   "baseline": baseline, "run_count": detail["consumed"]["evals"]}
        if baseline is None and runs:
            records["baseline_failure"] = self._run_summary(self.runtime.store.run(runs[-1]["id"]))
            records["baseline_status"] = ("Not established. Read the failed run for details. "
                "Only remeasure_baseline can retry the frozen original, at evaluation and repair cost.")
        if detail["timing"].get("remaining_seconds") is not None:
            records["remaining_seconds"] = int(detail["timing"]["remaining_seconds"])
        project = self.runtime.store.project(detail["project_id"])
        records["project"] = project["name"]
        records["workspace"] = {"location": "private draft", "measured": latest is not None,
                                "initial_source": context["origin_hash"]}
        if champion := next((r for r in runs if r["id"] == detail["champion_run_id"]), None):
            records["workspace"]["matches_champion_source"] = actual == champion["source_hash"]
        if version := self.board.versions.head(self.work_id):
            records["workspace"]["version_id"] = version
            records["workspace"]["matches_version"] = bool(self.runtime.store.one(
                "SELECT 1 FROM source_versions WHERE ticket_id=? AND id=? AND source_hash=?",
                (self.ticket_id, version, actual)))
            if context.get("origin_version_id") != version:
                records["workspace"]["origin_version_id"] = context.get("origin_version_id")
        active = detail.get("work_counts", {})
        if active.get("total", 0) > 1:
            records["shared_work"] = active
        if self.attempt_no == 1 and detail["spec"].get("initial_draft"):
            records["unverified_draft_files"] = sorted(detail["spec"]["initial_draft"])
        if detail["cycles"][-1]["progress"].get("recovered"):
            records["draft_status"] = "Recovered working copy. Verify the latest files against measured evidence."
        if detail["spec"].get("research_note"):
            records["chat_advice"] = self.brief.reference("chat_advice", detail["spec"]["research_note"])
        if origin := material_origin(self.material_snapshot):
            records["materials"] = origin
        if references := detail["spec"].get("official_document_refs"):
            records["official_document_refs"] = references
        if self.item["parent_id"] or context.get("from_work"):
            records["related_work"] = context.get("from_work") or self.item["parent_id"]
        elif context.get("kind") == "initial" and (previous := self.board.previous_drafts()):
            records["prior_drafts"] = {"items": previous[:8], "total": len(previous),
                "usage": "Use read_work for details. To select files, pass from_work without resume. "
                         "The prior sessions and commands have ended."}
        replies = self.runtime.store.query("""SELECT source_id AS work_id,kind AS status FROM work_events WHERE
            ticket_id=? AND recipient_id=? AND operation_key LIKE 'return:%' ORDER BY rowid DESC LIMIT 8""",
            (self.ticket_id, self.work_id))
        if replies:
            records["returned_work"] = replies
        if context.get("kind") == "review":
            if context.get("from_work"):
                records["workspace"]["from_work"] = context["from_work"]
            if context.get("refs"):
                records["review_run_ids"] = context["refs"]
            returned = self.runtime.store.query(
                """SELECT id,status,CASE WHEN status='failed' THEN json_extract(result,'$.summary') END AS failure
                   FROM work_items WHERE ticket_id=? AND input_cut=? AND status IN
                   ('finished','failed','blocked','waiting') ORDER BY updated_at DESC LIMIT 8""",
                (self.ticket_id, self.input_cut))
            records["returns"] = [row["id"] for row in returned]
            failures = [{"work_id": row["id"], "summary": brief(row["failure"] or "", redact=self.runtime._redact, limit=180)}
                        for row in returned if row["status"] == "failed"]
            if failures:
                records["failed_returns"] = failures
                active = self.runtime.store.query("""SELECT id,role,status,brief FROM work_items
                    WHERE ticket_id=? AND input_cut=? AND id<>? AND status IN ('running','queued','suspended')
                    ORDER BY updated_at DESC LIMIT 8""", (self.ticket_id, self.input_cut, self.work_id))
                if active:
                    records["in_flight"] = [{"work_id": row["id"], "role": row["role"], "status": row["status"],
                        "brief": brief(row["brief"], redact=self.runtime._redact, limit=120)} for row in active]
        if context.get("dependency_tools"):
            for key, rows in self.read_dependencies().items():
                if rows:
                    records["dependencies_next_offset" if key == "next_offset" else key] = rows
        if self.role == "planner" and (progress := planner_progress(self.board, self.item, detail)):
            records["recent_work"] = progress
        return self.brief.present(records)

    @staticmethod
    def _claim_marker(item):
        return [item[key] for key in ("ticket_id", "id", "session_id", "input_cut", "generation")]

    @staticmethod
    def _closed_work_group(rows):
        if not rows or rows[-1]["role"] != "tool" or not rows[-1]["group_no"]:
            return None
        last = rows[-1]
        group = [row for row in rows if (row["turn_id"], row["group_no"]) == (last["turn_id"], last["group_no"])]
        first, *results = group
        marker = first["meta"].get("work_claim")
        if (first["role"] != "assistant" or not isinstance(first["content"], dict) or
                not isinstance(marker, list) or len(marker) != 5):
            return None
        opening = next((row for row in reversed(rows) if row["turn_id"] == first["turn_id"] and row["role"] == "user"), None)
        if not opening or (opening["meta"].get("work_id"), opening["meta"].get("work_input_cut")) != (marker[1], marker[3]):
            return None
        calls = [call["id"] for call in first["content"].get("tool_calls", ())]
        if not calls or len(calls) != len(set(calls)) or len(calls) != len(results):
            return None
        terminal = None
        for call, row in zip(calls, results):
            body = row["content"]
            if (row["role"] != "tool" or row["meta"].get("work_claim") != marker or
                    row["meta"].get("pending_action") or not isinstance(body, dict) or body.get("tool_call_id") != call):
                return None
            try:
                value = json.loads(body["content"])
            except (KeyError, TypeError, ValueError):
                return None
            if terminal is not None:
                if (body.get("tool_status") != "skipped" or not isinstance(value, dict)
                        or value.get("execution_state") != "not_run"):
                    return None
            elif body.get("tool_status") != "succeeded":
                return None
            elif isinstance(value, dict):
                if value.get("terminal"):
                    terminal = value["terminal"], row["meta"].get("work_terminal")
                if value.get("receipt_id") and value.get("status") in {"pending", "running", "unknown"}:
                    return None
        return marker, terminal

    @staticmethod
    def _unsettled_claim(board, item, marker):
        context = item["context"]
        if (context.get("resume") or context.get("reply_to") or item["result"].get("pending") or
                marker[:4] != WorkAgent._claim_marker(item)[:4]):
            return False
        return not board.store.one("""SELECT 1 FROM work_events WHERE ticket_id=? AND
            (operation_key=? OR (recipient_id=? AND operation_key GLOB 'return:*'
                                AND (claimed_at IS NULL OR claimed_at>=?)))
            UNION ALL SELECT 1 FROM actions WHERE origin=? AND status IN ('pending','running','unknown') LIMIT 1""",
            (board.ticket_id, f"return:{item['id']}:{marker[4]}", item["id"], item["updated_at"], "work:" + item["id"]))

    @staticmethod
    def _result(runtime, reply, runs, source_hash):
        summary = runtime._redact(reply.get("summary") or reply.get("content") or "")
        if not summary.strip():
            raise EvaluationBlocked("No outcome was returned for the delegation")
        # A free-form update cannot request a wait, close a ticket or accept a delivery.
        fallback = "stalled" if reply.get("status") == "paused" else "report"
        return {"outcome": reply.get("outcome", fallback), "summary": summary,
                "source_hash": source_hash, "runs": runs, "keep_context": reply.get("keep_context", True),
                **{key: reply[key] for key in ("run_id", "stop_reason", "wait_for", "missing", "close_ticket")
                   if reply.get(key)}}

    @staticmethod
    def recovered_result(board, item):
        """Reconstruct a proven return from a closed tool group before its claim is reassigned."""
        if (item["ticket_id"] != board.ticket_id or item["input_cut"] != board.cut or
                item["attempt_no"] != board.attempt_no or item["status"] != "running" or not board.authorized()):
            return None
        if not board.store.one("""SELECT 1 FROM cycles WHERE ticket_id=? AND attempt_no=? AND cut=?
                AND status='running' AND json_type(progress,'$.recovered')='true'""",
                (board.ticket_id, board.attempt_no, board.cut)):
            return None
        scope = f"work:{board.ticket_id}:{item['session_id']}"
        try:
            group = WorkAgent._closed_work_group(board.store.recent_dialogue(scope))
            if not group:
                return None
            marker, terminal = group
            if not terminal or marker != WorkAgent._claim_marker(item) or not WorkAgent._unsettled_claim(board, item, marker):
                return None
            reply, checkpoint = terminal
            status = {"complete": "completed", "blocked": "blocked", "deliver": "delivered"}
            if (not isinstance(reply, dict) or not checkpoint or reply.get("outcome") not in status
                    or status[reply["outcome"]] != reply.get("status")):
                return None
            frozen_hash = checkpoint["source_hash"]
            if frozen_hash != source_identity(manifest(board.root(item["id"]))):
                return None
            runs = board.references(checkpoint["runs"])
            return WorkAgent._result(board.runtime, reply, list(runs), frozen_hash)
        except (OSError, ValueError, KeyError, TypeError, EvaluationBlocked):
            return None

    def _instructions(self, detail, *, external=False):
        self.brief = TicketBrief(self.ticket_id, self.input_cut, detail["goal"], self._inputs())
        messages = self.brief.messages()
        from .session_compact import work_dialogue
        prior = work_dialogue(self.runtime.store, self.scope)
        for row in prior:
            if row["role"] == "user":
                self.brief.restore(row["meta"])
        prior_messages = transcript(prior)
        # A fresh CLI thread owns its conversation and compaction. Give it
        # the current facts and references, never a provider's signed replay.
        if not external:
            messages.extend(prior_messages)
        opening = next((r for r in reversed(prior) if r["role"] == "user"), None)
        same = opening and opening["meta"].get("work_id") == self.work_id
        same_cut = same and opening["meta"].get("work_input_cut", self.input_cut) == self.input_cut
        directed = same_cut and self.runtime.store.one("""SELECT 1 FROM work_events
            WHERE ticket_id=? AND recipient_id=? AND claimed_at=?
              AND (kind='dependency_answer' OR operation_key GLOB 'return:*') LIMIT 1""",
            (self.ticket_id, self.work_id, self.item["updated_at"]))
        if not external and same_cut and not directed and prior[-1]["role"] == "user":
            # Another worker may have reserved the slice's final call first.
            messages[-1]["required"] = True
            return messages, opening["turn_id"], 0
        if (not external and same_cut and not directed and prior_messages and prior_messages[-1]["role"] == "tool" and
                prior_messages[-1]["locator"] == f"{self.scope}/messages/{prior[-1]['id']}"):
            interruption = self.item["result"].get("interruption")
            sliced = (interruption in {"model_call_limit", "scheduler_yield", "work_rotation"}
                      or (interruption in {"transient", "output_incomplete"} and
                          (self.item["result"].get("model_retry") or
                           detail["cycles"][-1]["progress"].get("wait_reason") == "model_unavailable")))
            closed = self._closed_work_group(prior) if not sliced else None
            recovered = (closed is not None and closed[1] is None and closed[0][4] < self.generation and
                         any(cycle["cut"] == self.input_cut and cycle["progress"].get("recovered")
                             for cycle in detail["cycles"]) and
                         self._unsettled_claim(self.board, self.item, closed[0]))
            if sliced or recovered:
                next(m for m in reversed(messages) if m["role"] == "user")["required"] = True
                return messages, opening["turn_id"], prior[-1]["group_no"]
        facts = self._facts(detail)
        if same:
            facts["resumed"] = True
            if external and prior_messages:
                from .codex_work import last_receipt
                facts["last_record"] = prior_messages[-1].get("locator")
                if receipt := last_receipt(prior_messages):
                    facts["last_receipt"] = receipt
                facts["prior_work"] = {k: self.item["result"][k] for k in ("summary", "runs", "outcome")
                                       if self.item["result"].get(k)}
            if reason := self.item["result"].get("interruption"):
                facts["last_interruption"] = reason
            if prior and prior[-1]["role"] != "user" and (
                    not prior_messages or prior_messages[-1]["locator"] != f"{self.scope}/messages/{prior[-1]['id']}"):
                facts["interruption"] = ("An operation may have been interrupted. Inspect existing receipts, "
                                         "files and runs before repeating any external effect.")
        facts.update(self.runtime.work_execution.receipt_facts(self.item))
        opening_text = "Recorded inputs for this cycle:\n" if self.role == "coder" else ""
        current = self.runtime.store.add_message(self.scope, "user", opening_text + encode(facts),
            meta={"work_id": self.work_id, "work_input_cut": self.input_cut, **self.brief.metadata()})
        messages.append({**transcript([current])[0], "required": True})
        return messages, current["turn_id"], 0

    def run(self):
        self._active()
        detail = self.board.service.focused_detail(self.ticket_id)
        if not detail["assessment"].get("continue_research"):
            self.save_stage = None
        prompt = ("You are the Planner. " + PLANNER if self.role == "planner"
                  else "You are the Coder. " + CODER_PROMPT) + WORKSPACE
        if self.item["context"].get("dependency_tools"):
            prompt += DEPENDENCY_GUIDANCE
        self.model_id = self.runtime.role_model(self.role, detail["spec"])
        self.model_revision = self.runtime._model_revision(self.model_id)
        external = self.runtime.uses_codex(self.model_id)
        messages, turn_id, previous_group = self._instructions(detail, external=external)
        loop = self._agent(self.scope, messages, prompt=prompt, purpose="ticket_" + self.role,
                           ticket_id=self.ticket_id, cancel=self._interrupted, turn_id=turn_id,
                           reserve_model_call=self.reserve_model_call, deadline_at=self.deadline_at,
                           prefix=self.skill_prefix())
        loop.group_no = previous_group
        record = loop.record
        marker = self._claim_marker(self.item)
        terminal_hash = None

        def record_claim(role, message, meta=None):
            nonlocal terminal_hash
            meta = {**(meta or {}), "work_claim": marker}
            if role == "tool" and message.get("tool_status") == "succeeded":
                value = json.loads(message["content"])
                if isinstance(value, dict) and value.get("terminal"):
                    try:
                        terminal_hash = source_identity(manifest(self.root))
                    except (OSError, ValueError):
                        pass
                    else:
                        meta["work_terminal"] = {"source_hash": terminal_hash, "runs": self.observed}
            recorded = record(role, message, meta)
            if role == "assistant" and recorded is not False:
                live.observe(message)
            return recorded

        loop.record = record_claim
        beginning = len(messages)
        yielded = False
        try:
            identity = (self.input_cut, self.session_id, self.model_id, self.model_revision)
            with self.runtime._condition:
                parked = self.board.service._private_work.get(self.ticket_id, {}).pop(self.work_id, None)
            private = (parked[2] if parked and parked[:2] == (identity, self.generation)
                       else PrivateEnvironmentExchange())
            with WorkActivity(self.board, self.item) as live:
                options = dict(model_id=self.model_id, private_exchange=private,
                               after_group=lambda: self.board.yield_after_group(self))
                if external:
                    from .codex_work import run_codex
                    reply = run_codex(self, loop, live, options)
                else:
                    reply = loop.run(**options)
            if reply["status"] == "interrupted" or self._interrupted():
                raise InterruptedError("Work interrupted")
            return self._result(self.runtime, reply, self.observed, terminal_hash or source_identity(manifest(self.root)))
        except (FairYield, WorkYield):
            yielded = True
            if private.active:
                with self.runtime._condition:
                    if not self.cancel() and not self.runtime._closed:
                        exchanges = self.board.service._private_work.setdefault(self.ticket_id, {})
                        exchanges[self.work_id] = (identity, self.generation + 1, private)
            raise
        except ProviderError:
            self.provider_retry_checkpoint = next((message["locator"] for message in reversed(messages)
                                                   if message["role"] == "tool" and message.get("locator")), None)
            raise
        finally:
            self.activity = self._activity(messages[beginning:]) if len(messages) > beginning else None
            close_execution(self)
            if not yielded:
                loop.close()
