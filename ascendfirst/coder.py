"""One-off coding delegations and resumable research sessions."""

import json
from hashlib import sha256
from pathlib import Path

from . import calculation, continuation
from .actions import ExecutionGrant
from .agent import (LOCAL_COMMAND, ROUTER_SCOPE, SCRATCH_HELP, AgentLoop, MaterialsTools, ProjectReadTools, atomic_text, edit_content,
                    file_list, file_read, file_search, json_text, tool, web_tools)
from .briefing import (TicketBrief, checked_draft, input_reader_tool, material_origin, research_context,
                       research_scope, ticket_materials)
from .eval import Probe, VERIFIED, manifest, research_contract, safe_path, source_identity
from .feedback import ToolProblem, run_diagnostic
from .history import bounded_wire_text, transcript
from .evidence import run_artifact_preview, ticket_run_reader_tool, ticket_run_view
from .delivery import describe_met
from .providers import ProviderError
from .store import encode, new_id
from .tickets import can_reference_run


CODER_PROMPT = """Carry out the delegation in the workspace provided. Make implementation decisions, verify changes and fix local problems yourself. When the objective, approach or authority needs a decision beyond the delegation, return the question with supporting evidence. Continue other useful work while waiting. Report results, evidence, deliverable paths and remaining uncertainties concisely in the user's language."""
INTAKE_PROMPT = """为用户委托接入工程，确定可写范围、独立校验与运行环境。用 create_ticket 移交原始要求及验收契约，工单负责实现和迭代。若缺少必要的外部条件，向用户说明。"""
TICKET_PROMPT = CODER_PROMPT + """
Use the isolated draft and approved evaluation contract. Plans and earlier interpretations are advice. Deliver a verified champion when ready. During continuous research, delivery saves a stage. Finish when no useful work remains."""


def _required_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")
    return value


class CoderSession:
    """The caller binds the workspace, evidence and accounting for a single agent session."""

    def _agent(self, scope, messages, *, prompt=CODER_PROMPT, purpose="coder", **controls):
        return AgentLoop(self.runtime, scope, prompt, self.schemas(), messages=messages, materials=self,
                         purpose=purpose, model_cancel=self.cancel, **controls)

    def _edits(self):
        return [tool(self.write_file, "Write a permitted file in the assigned workspace.", ("path", "content"),
                     path="string", content="string"),
                tool(self.edit_file, "Replace one unique exact anchor or an inclusive 1-based line range. "
                     "Omit end_line to edit only start_line. A range edit keeps any following line separate.",
                     ("path", "replacement"), path="string", replacement="string", anchor="string",
                     start_line="integer", end_line="integer")]


class Coder(CoderSession, ProjectReadTools):
    def __init__(self, runtime, *, caller_role, project_id=None, root=None, origin="main", material_snapshot=None,
                 can_read_delegated_chat=True, cancel=None):
        if caller_role not in ("main_chat", "side_chat"):
            raise PermissionError("This caller cannot delegate a general Coder")
        if (caller_role == "side_chat") != origin.startswith("side:"):
            raise PermissionError("Delegation must retain its original conversation authority")
        if caller_role == "side_chat" and material_snapshot is None:
            material_snapshot = {"version": 1, "skills": [], "mounts": []}
        super().__init__(runtime, project_id, material_snapshot)
        if root is not None:
            if caller_role != "main_chat" or self.material_root is not None and self.material_root != root:
                raise PermissionError("The investigation must use its bound project directory")
            self.material_root = root
        if material_snapshot is None:
            # An explicitly supplied directory does not register a project or authorize project Skills.
            self.material_snapshot = runtime.knowledge.capture(self.material_root if project_id is not None else None)
        self.caller_role = caller_role
        self.origin = origin
        self.source_fallback = project_id is None and self.material_root not in (None, runtime.default_workspace)
        self.can_read_delegated_chat = caller_role == "main_chat" and can_read_delegated_chat
        self.cancel = cancel or (lambda: False)
        self.references = ()

    def _check_material_project(self):
        if self.material_project is None:
            return
        project = self.runtime.store.project(self.material_project)
        if project is None or project["archived"] or Path(project["root"]) != self.material_root:
            raise PermissionError("This Coder's project was archived or its directory changed")

    def _knowledge(self):
        self._check_material_project()
        return super()._knowledge()

    def _file(self, kind, path, **kwargs):
        self._check_material_project()
        if self.caller_role == "main_chat":
            root = self.material_root or self.runtime.default_root()
            return self.runtime.read_project(kind, root, path, strict=True, workspace="copy",
                                             source_fallback=self.source_fallback, **kwargs)
        return super()._file(kind, path, **kwargs)

    def _edit(self, path, **change):
        if self.caller_role != "main_chat":
            raise PermissionError("This delegated Coder has read-only access")
        self._check_material_project()
        return self.runtime.edit_copy(self.material_root or self.runtime.default_root(), path, **change)

    def write_file(self, path, content):
        return self._edit(path, content=content)

    def edit_file(self, path, replacement, anchor=None, start_line=None, end_line=None):
        return self._edit(path, replacement=replacement, anchor=anchor, start_line=start_line, end_line=end_line)

    def run_command(self, command, timeout=60, workspace="copy", approval_reason="", runner_path=None, runner_content=None):
        if self.caller_role != "main_chat":
            raise PermissionError("This delegated Coder has read-only access")
        self._check_material_project()
        if self.material_root is None and workspace not in ("copy", "scratch"):
            raise ValueError("Use the default workspace without a project directory.")
        args = {"root": str(self.material_root or self.runtime.default_root()), "command": command, "timeout": timeout,
                "workspace": workspace, "runner_path": runner_path, "runner_content": runner_content}
        return {"approval": self.runtime.request_approval(
            "run_command", args, role="general_coder", caller_role=self.caller_role,
            scope={"project_id": self.material_project}, origin=self.origin, subject=approval_reason)}

    def read_reference(self, reference, cursor=None):
        if reference not in self.references:
            raise ToolProblem("reference_unavailable", "Reference was not delegated to this Coder.",
                              "Copy one exact ID from the supplied references.")
        self._check_material_project()
        if reference.startswith("router/messages/"):
            if not self.can_read_delegated_chat:
                raise PermissionError("The original conversation did not delegate messages from this project")
            return self.runtime.search.delegated_message(
                reference, self.material_project, cursor=cursor,
                active_refs=lambda refs: self.runtime.memory.active_refs(refs, self._scopes()))
        if cursor is not None:
            raise ToolProblem("invalid_cursor", "Only message references have cursors.",
                              "Omit cursor for file, knowledge and memory references.")
        if reference.startswith(("skills/", "docs/")):
            return self.read_knowledge(reference)
        card = self.read_memory(reference)
        if card is not None:
            return card
        if self.runtime.store.one("SELECT 1 FROM memory WHERE id=?", (reference,)):
            raise ToolProblem("reference_unavailable", "The delegated memory is no longer available in this scope.",
                              "Use an active reference from the authorized catalog.")
        return self.read_file(reference)

    def schemas(self):
        scratch = self.caller_role == "main_chat" and self.material_root is None
        schemas = [*self.file_tools(scratch=scratch), *self.reference_tools(history=False)]
        if self.caller_role == "main_chat":
            schemas.extend(self.official_tools())
        if self.references:
            schemas.append(tool(self.read_reference, "Open an explicitly delegated ID. Use the returned cursor to page.",
                                ("reference",), reference="string", cursor="object"))
        if getattr(self, "brief", None) and (self.brief.paged or self.brief.fields):
            schemas.append(input_reader_tool(self.brief.read_ticket_input))
        if self.caller_role == "main_chat":
            command = ("Run a local host command in the persistent default workspace." if scratch
                       else "Local command in this copy by default. fresh clones the original.")
            schemas.extend([*self._edits(),
                            tool(self.run_command, command + SCRATCH_HELP, ("command",),
                                 workspace={"type": "string", "enum": ["copy", "scratch"] if scratch
                                            else ["copy", "fresh", "project", "scratch"]},
                                 command=LOCAL_COMMAND, timeout="number", runner_path="string", runner_content="string",
                                 approval_reason="string")])
            schemas.extend(web_tools(self.runtime, self.cancel))
        return schemas

    def prepare_ticket(self, chat, epoch):
        """Use the original turn's authority, but retain setup traces outside chat replay."""
        request = chat.intake
        originals = chat._user_originals(self.material_project, None, request["message_ids"])
        goal = "\n\n".join(item["content"] for item in originals)
        binding = {key: request[key] for key in ("project_id", "message_ids", "options", "draft_from_copy") if request.get(key)}
        loop = AgentLoop(self.runtime, ROUTER_SCOPE, INTAKE_PROMPT, chat.schemas(intake=True),
                         original_goal=goal, prefix=[{"role": "system", "content": "Request defaults " + json_text(binding)}],
                         turn_id=chat.turn_id, epoch=epoch, cancel=self.cancel, model_cancel=self.cancel,
                         purpose="project_intake", materials=chat, stop_on_approval=not chat.continue_on_approval)
        try:
            model_id = chat.coder_model
            if self.runtime.uses_codex(model_id):
                from .codex_work import run_assist
                return run_assist(self, loop, model_id, chat.chat_calls)
            return loop.run(model_id=model_id, chat_calls=chat.chat_calls)
        finally:
            loop.close()

    def run(self, goal, model_id=None, *, references=(), chat_calls=None, source_turn_id=None):
        _required_text(goal, "Delegated goal")
        if not isinstance(references, (tuple, list)) or any(not isinstance(item, str) for item in references):
            raise ValueError("Delegation references must be source ID strings")
        self.references = tuple(dict.fromkeys(references))
        scope = f"{self.origin}/coder:{new_id()}"
        self.brief = TicketBrief(scope, 0, goal, ())
        messages = (self.brief.messages() if self.brief.paged else
                    [{"role": "user", "content": goal, "required": True}])
        if source_turn_id is not None and self.can_read_delegated_chat:
            self._check_material_project()
            originals = self.runtime.store.handoff_messages(self.material_project, turn_id=source_turn_id, limit=1)
            if originals and originals[0]["turn_id"] == source_turn_id:
                original = originals[0]
                text = original["content"]
                source = f"{ROUTER_SCOPE}/messages/{original['id']}"
                if bounded_wire_text(text, 1536) != text:
                    reference = json_text(self.brief.reference("original_user_request", text))
                    start = bounded_wire_text(text, 384)
                    end = bounded_wire_text(text[::-1], 640)[::-1]
                    text = ("Read the full request before acting. Use read_ticket_input with this field and its "
                            f"next_offset: {reference}\nBeginning of request:\n{start}\nEnd of request:\n{end}")
                messages[0]["content"] += (f"\n\nOriginal user request ({source}). Apply its requirements and "
                                           f"task-specific exceptions to the delegated work:\n{text}")
        if self.references:
            encoded = json_text(self.references)
            if bounded_wire_text(encoded, 1536) == encoded:
                listing = encoded
            else:
                listing = json_text(self.brief.reference("references", encoded=encoded))
            messages.append({"role": "user", "content": "Supplied references: " + listing})
        loop = self._agent(scope, messages, cancel=self.cancel, stop_on_approval=True)
        try:
            if self.runtime.uses_codex(model_id):
                from .codex_work import run_assist
                reply = run_assist(self, loop, model_id, chat_calls)
            else:
                reply = loop.run(model_id=model_id, chat_calls=chat_calls)
        finally:
            loop.close()
        result = {"status": reply["status"], "content": reply.get("content", "")}
        if self.caller_role == "main_chat" and self.material_root is not None:
            result["workspace"] = "copy"
        elif self.caller_role == "main_chat" and (loop.copy_files or reply["status"] == "approval_required"):
            result["workspace"] = "default"
            result["delivery"] = ("Saved in the persistent default workspace. "
                                  "Publish with save_file(root=existing destination, path=relative path, "
                                  "from_copy=source path).")
        if loop.copy_files:
            result["copy_files"] = list(loop.copy_files)[-12:]
            result["copy_file_count"] = len(loop.copy_files)
        if reply["status"] == "approval_required":
            result.update(action_id=reply["action_id"],
                          approval=next(a for a in reply["approvals"] if a["id"] == reply["action_id"]))
            if reply.get("deferred_commands"):
                result["deferred_commands"] = reply["deferred_commands"]
        return result


class TicketCoder(CoderSession, MaterialsTools):
    root = None
    deadline_at = None

    def __init__(self, runtime, ticket_id, cancel=None, *, attempt_no=None, input_cut=None, plan=None,
                 max_model_calls=None, draft=None, reserve_model_call=None, reserve_repair=None, save_stage=None):
        self.runtime = runtime
        self.ticket_id = ticket_id
        self.cancel = cancel or (lambda: False)
        self.attempt_no = attempt_no
        self.input_cut = input_cut
        self.plan = {} if plan is None else plan
        self.max_model_calls = max_model_calls
        self.draft = draft
        self.reserve_model_call = reserve_model_call
        self.reserve_repair = reserve_repair
        self.save_stage = save_stage
        self.root = None

    def _ticket(self):
        return self.runtime.ticket(self.ticket_id)

    @staticmethod
    def _sliced_turn(detail, previous):
        """A scheduling slice ends after the tools, before their consumer has spoken."""
        cycles = detail.get("cycles", ())
        if not cycles or not previous or previous[-1]["role"] != "tool":
            return None
        progress = cycles[-1]["progress"]
        if progress.get("scheduler_yield") or progress.get("wait_reason") == "model_unavailable":
            return next((row for row in reversed(previous) if row["role"] == "user"), None)
        if len(cycles) < 2:
            return None
        last, current = cycles[-2:]
        prior = last["progress"]
        if (current["progress"].get("resumed_from_attempt") != last["attempt_no"]
                or last["cut"] != current["cut"] or prior.get("outcome") != "continue"
                or prior.get("interruption") != "model_call_limit" or current["progress"].get("recovered")):
            return None
        return next((row for row in reversed(previous) if row["role"] == "user"), None)

    @staticmethod
    def _activity(messages):
        """Compare actual tool work across slices without recording another copy of it."""
        activity = []
        continuation_calls = set()
        for message in messages:
            if message["role"] == "tool" and message.get("tool_call_id") not in continuation_calls:
                result = message.get("content")
                if receipt := message.get("ticket_receipt"):
                    # An immutable run or delivery can be returned many times
                    # with different remaining budgets and message locations.
                    result = {k: v for k, v in receipt.items() if k != "locator"}
                activity.append((message.get("tool_status"), result))
            for call in message.get("tool_calls") or ():
                if call["name"] == "continue_cycle":
                    continuation_calls.add(call["id"])
                else:
                    activity.append((call["name"], call["arguments"]))
        return sha256(encode(activity).encode()).hexdigest()

    def _interrupted(self):
        if self.cancel():
            return True
        ticket = self.runtime.store.ticket(self.ticket_id)
        if ticket is None or ticket["attempt_no"] != self.attempt_no or ticket["status"] != "running":
            return True
        if self.input_cut is None:
            return False
        cycle = self.runtime.store.one("SELECT cut FROM cycles WHERE ticket_id=? AND attempt_no=?",
                                       (self.ticket_id, self.attempt_no))
        return cycle is None or cycle["cut"] != self.input_cut

    def _active(self):
        if self._interrupted():
            raise InterruptedError("The coding attempt is no longer active")
        return self._ticket()

    def _inputs(self):
        service = getattr(self.runtime, "tickets_service", None)
        if service is not None:
            return service.inputs(self.ticket_id, cut=self.input_cut)
        rows = self.runtime.store.query("SELECT ticket_id,seq,kind,body FROM inputs WHERE ticket_id=? AND seq<=? ORDER BY seq",
                                        (self.ticket_id, self.input_cut))
        return [{**row, "body": json.loads(row["body"])} for row in rows]

    @staticmethod
    def _run_summary(run):
        if run is None:
            return None
        evidence = run["evidence"]
        fields = ("id", "attempt_no", "parent_run_id", "ref_run_id", "source_hash", "status", "units")
        observed = {key: evidence[key] for key in ("verified", "metrics", "status", "measurement_issues",
                    "promotion_issues", "promoted", "probe") if key in evidence}
        if paired := evidence.get("paired"):
            observed["paired"] = {k: paired[k] for k in ("reference_run_id", "median_improvement_percent",
                                  "paired_improvements", "mixed_directions", "confidence_interval_95", "metric") if k in paired}
        if problem := run_diagnostic(run, include_stderr=True):
            observed["diagnostic"] = problem
            observed["error"] = problem["error"]
        result = {**{field: run.get(field) for field in fields}, "evidence": observed}
        if units := run.get("manifest", {}).get("measurement", {}).get("metric_units"):
            result["metric_units"] = units
        if version := run.get("manifest", {}).get("version_id"):
            result["version_id"] = version
        return result

    def _publish(self, run):
        reused = run.get("reused", False)
        if not reused:
            self.runtime.store.index_run(run)
            self.runtime.events.emit("run.recorded", run, self.ticket_id)
        detail = self.runtime.tickets_service.decision_detail(self.ticket_id)
        verdict = detail["assessment"]
        result = {**self._run_summary(run), "assessment": verdict, "consumed": detail["consumed"],
                  "reused": reused, "physical_runs_added": 0 if reused else run["units"]}
        if requested := run.get("requested_version_id"):
            result["requested_version_id"] = requested
        if run["manifest"].get("artifacts"):
            result["artifact_index"] = run_artifact_preview(run, detail["spec"], redact=self.runtime._redact)
        if problem := result["evidence"].get("diagnostic"):
            result.update(problem)
        if verdict["status"] == "met" and not verdict["continue_research"] and run["id"] == detail["champion_run_id"]:
            summary = describe_met(verdict)
            result.update(self._terminal("deliver", summary, run_id=run["id"]))
        return result

    def run(self):
        initial = self._ticket()
        if self.attempt_no is None:
            self.attempt_no = initial["attempt_no"]
        self._active()
        source = self.draft if self.draft is not None else self.runtime.evaluator.prepare(
            self.ticket_id, cancel=self._interrupted)
        ticket = self._active()
        self.root = checked_draft(self.runtime.store, self.ticket_id, self.attempt_no, source)
        self.contract = self.runtime.evaluator.contract(self.ticket_id)
        spec = ticket.get("spec") or ticket["options"]
        self.grant = ExecutionGrant.from_dict(spec["execution_grant"])
        self.deadline_at = self.runtime.store.ticket_deadline(ticket)
        self.material_root = self.contract.root
        self.material_project = ticket["project_id"]
        self.material_snapshot = ticket_materials(self.runtime, ticket)
        baseline = self.runtime.store.run(ticket["baseline_run_id"])
        if baseline is None:
            raise ValueError("An exact baseline result is required before TicketCoder starts")
        if not initial["baseline_run_id"]:
            self._publish(baseline)
        if self.input_cut is None:
            cycle = self.runtime.store.one("SELECT cut FROM cycles WHERE ticket_id=? AND attempt_no=?",
                                           (self.ticket_id, self.attempt_no))
            self.input_cut = cycle["cut"] if cycle else 0
        inputs = self._inputs()
        controller = getattr(self.runtime, "tickets_service", None)
        draft_hash = source_identity(manifest(self.root))
        detail = controller.decision_detail(self.ticket_id, draft_hash=draft_hash) if controller is not None else {}
        if not detail.get("assessment", {}).get("continue_research"):
            self.save_stage = None
        self.brief = TicketBrief(self.ticket_id, self.input_cut, ticket["goal"], inputs)
        instructions = self.brief.messages()
        scope = research_scope(self.ticket_id, inputs)
        from .session_compact import work_dialogue
        previous = work_dialogue(self.runtime.store, scope)
        instructions.extend(transcript(previous))
        continued = self._sliced_turn(detail, previous)
        orientation = research_context(detail, inputs, draft_hash,
                                       calculation=calculation.available()) if detail.get("cycles") else {}
        records = {**orientation, "plan": self.plan, "ticket_id": self.ticket_id,
                   "attempt_no": self.attempt_no, "input_cut": self.input_cut,
                   "assessment": detail.get("assessment"),
                   "budget": detail.get("budget", self.grant.budget_grant),
                   "consumed": detail.get("consumed", {}), "contract": research_contract(self.contract.as_dict()),
                   "contract_source": spec.get("contract_source", "file"),
                   "baseline": self._run_summary(baseline),
                   "champion": self._run_summary(self.runtime.store.run(ticket["champion_run_id"])),
                   "recent_runs": [self._run_summary(run) for run in self.runtime.store.runs(self.ticket_id, limit=8)]}
        if origin := material_origin(self.material_snapshot):
            records["materials"] = origin
        turns = self.max_model_calls
        if self.attempt_no == 1 and spec.get("initial_draft"):
            records["unverified_draft_files"] = sorted(spec["initial_draft"])
        if detail.get("cycles"):
            progress = detail["cycles"][-1]["progress"]
            # The planner and coder draw from the same cycle. Reservation still
            # checks the live budget and input cut at every model call.
            if turns is not None:
                turns -= progress.get("model_calls", 0)
            if "max_model_calls" in records["budget"]:
                remaining = max(0, records["budget"]["max_model_calls"] - records["consumed"]["model_calls"])
                turns = remaining if turns is None else min(turns, remaining)
            consultation = detail["cycles"][-1]["plan"]
            if consultation.get("attempt_no"):
                if self.plan:
                    records["advice_from_attempt"] = consultation["attempt_no"]
                else:
                    records["consultation"] = {k: consultation[k] for k in ("attempt_no", "status", "reason")}
            if "resumed_from_attempt" in progress:
                records["resumed_from_attempt"] = progress["resumed_from_attempt"]
            if "resumed_from_attempt" in progress or progress.get("recovered"):
                records["draft_status"] = "Recovered working copy. Its edits may differ from the last measured source."
        present = self.brief.present(records)
        if continued is not None and instructions[-1]["role"] == "tool":
            current = continued
            self.brief.restore(current.get("meta", {}))
            opening = next(row for row in reversed(instructions) if row["role"] == "user")
            opening["required"] = True
        else:
            current = self.runtime.store.add_message(scope, "user", "Recorded inputs for this cycle:\n" + encode(present),
                                                     meta=self.brief.metadata())
            instructions.append({**transcript([current])[0], "required": True})
        beginning = len(instructions)
        loop = self._agent(scope, instructions, prompt=TICKET_PROMPT, ticket_id=self.ticket_id,
                           cancel=self._interrupted, prefix=self.skill_prefix(), purpose="ticket_coder",
                           turn_id=current["turn_id"], reserve_model_call=self.reserve_model_call,
                           deadline_at=self.deadline_at)
        if continued is not None:
            loop.group_no = previous[-1]["group_no"]
        ongoing = (records.get("assessment") or {}).get("continue_research")
        track_continuation = not ongoing and continuation.ordinary_without_cycle_limit(ticket, records["budget"])
        try:
            result = loop.run(model_id=self.runtime.role_model("coder", spec), max_turns=turns,
                              after_group=getattr(controller, "yield_if_ready", None))
            if result.get("stop_reason") == "turn_limit":
                return {"outcome": "continue", "resume_draft": True, "interruption": "model_call_limit",
                        "activity": self._activity(instructions[beginning:]),
                        "summary": "The previous cycle used its model calls. The draft and recorded runs are retained."}
        except ProviderError as error:
            # A completed tool group can leave real edits behind. Start a fresh, funded
            # cycle from those files instead of dropping native reasoning from a live one.
            at_output_limit = error.category == "output_incomplete" and error.code in {"length", "max_tokens"}
            if ((at_output_limit or error.category in {"input_overflow", "request_too_large"})
                    and any(row["role"] == "tool" for row in instructions[beginning:])):
                reason = "Coder reached the output limit." if at_output_limit else "Coder context full."
                activity = {"activity": self._activity(instructions[beginning:])} if track_continuation else {}
                return {"outcome": "continue", "resume_draft": True, "interruption": error.category,
                        "summary": f"{reason} Continue from the isolated draft and recorded evidence.", **activity}
            raise
        history = instructions[-1]["locator"]
        outcome = result.get("outcome")
        if outcome is None:
            if result["status"] == "interrupted":
                outcome = "paused"
            elif result["status"] == "completed" and result.get("content", "").strip():
                assessment = detail.get("assessment") or {}
                if assessment.get("continue_research") or assessment.get("criteria"):
                    # A progress message is not a decision to abandon a funded objective.
                    activity = {"activity": self._activity(instructions[beginning:])} if track_continuation else {}
                    return {"outcome": "continue", "resume_draft": True, "summary": result["content"], "history": history,
                            **activity}
                outcome = "complete"
            else:
                outcome = "blocked"
        summary = result.get("summary") or result.get("content") or "No structured research outcome was recorded."
        if outcome == "continue" and track_continuation:
            result["activity"] = self._activity(instructions[beginning:])
        fields = ("reason", "evidence_refs", "unresolved", "run_id", "resume_draft", "missing", "activity")
        return {"outcome": outcome, "summary": summary, "content": summary, "status": result["status"], "history": history,
                **{field: result[field] for field in fields if field in result}}

    def schemas(self):
        scope = {"type": "string", "enum": ["author", "knowledge"]}
        string_array = {"type": "array", "items": {"type": "string"}}
        return [
            tool(self.list_files, "List current draft files or fixed read-only material.", cache=True,
                 path="string", limit="integer", offset="integer", scope=scope),
            tool(self.read_file, "Read a draft or fixed knowledge file. Run artifacts belong to read_run.", ("path",), True,
                 path="string", start_line="integer", end_line="integer", scope=scope),
            tool(self.search_files, "Search draft sources or fixed knowledge.", ("query",), True,
                 query="string", path="string", limit="integer", scope=scope),
            *self._edits(),
            *calculation.draft_tools(self.root, cancel=self._interrupted, deadline_at=self.deadline_at),
            tool(self.run_eval, "Evaluate this draft. remeasure=true requests a new measurement instead of reuse.",
                 paired_with={"type": "string", "enum": ["baseline", "champion"]}, remeasure="boolean"),
            tool(self.run_probe, "One diagnostic on a copy. Optionally supply temporary whole files keyed by writable "
                 "path or stop after an approved stage. Costs one evaluation. Never changes draft or selection. "
                 "Use read_run for logs.", through_stage="string", files="object"),
             tool(self.remeasure_baseline, "Retry a failed or incomplete baseline from its fixed source or a permitted repair draft.",
                 use_draft="boolean"),
            ticket_run_reader_tool(self.read_run),
            input_reader_tool(self.read_ticket_input),
            tool(self.memory, "Search authorized cards. Use read with a card ID, memory/MEMORY.md for the private "
                 "index, or memory/project-rules for repository instructions.", ("action",),
                 action={"type": "string", "enum": ["search", "read"]}, query="string", card_id="string"),
            tool(self.search_materials, "Search authorized records in this ticket's fixed material scope.", ("queries",),
                 True, queries={"type": ["string", "array"], "items": {"type": "string"}}, limit="integer"),
            *self.official_tools(),
            self.skill_tool(),
            tool(self.request_plan, "Consult the planner on an open question with this draft and cited runs.",
                 ("reason", "evidence_refs", "unresolved"), reason="string", evidence_refs=string_array, unresolved="string"),
            tool(self.continue_cycle, "Carry this draft and a short note into the next funded cycle.", ("summary",),
                 summary="string"),
            tool(self.deliver, "Freeze the current verified champion. Optional run_id must match champion_run_id.", ("summary",),
                 summary="string", run_id="string"),
            tool(self.ask_user, "Pause for a user decision. missing identifies the external input or authority "
                 "unavailable within this ticket.", ("question",), question="string", missing="string"),
            tool(self.finish, "Conclude this line of work. Explain the findings and their limits.", ("summary",), summary="string"),
        ]

    @staticmethod
    def _knowledge_scope(scope):
        if scope not in ("author", "knowledge"):
            raise ValueError("Scope must be author or knowledge")
        return scope == "knowledge"

    def list_files(self, path=".", limit=100, scope="author", offset=0):
        if not self._knowledge_scope(scope):
            return file_list(self.root, path, limit, offset)
        return self.list_knowledge(path, limit, offset)

    def read_file(self, path, start_line=1, end_line=None, scope="author"):
        knowledge = self._knowledge_scope(scope)
        try:
            if knowledge:
                return self.read_knowledge(path, start_line, end_line)
            return file_read(self.root, path, start_line, end_line)
        except (FileNotFoundError, KeyError):
            raise ToolProblem("file_unavailable", "This file is not available in the selected scope.",
                              "Use list_files in the same scope. For a recorded artifact use read_run "
                              "with its run_id and artifact key.", scope=scope, execution_state="not_run") from None

    def search_files(self, query, path=".", limit=30, scope="author"):
        if self._knowledge_scope(scope):
            return self.search_knowledge(query, limit, path=path)
        return file_search(self.root, query, path, limit, cancel=self._interrupted)

    def _writable_path(self, path):
        ticket = self._active()
        if ticket["baseline_run_id"] is None and ticket["spec"].get("work_protocol") != 2:
            raise RuntimeError("The evaluator must record a baseline before editing")
        logical = Path(path)
        if logical.is_absolute() or ".." in logical.parts:
            raise ValueError("An edit requires a relative draft path")
        file = safe_path(self.root, path)
        relative = file.relative_to(self.root).as_posix()
        if (file != self.root / logical or relative in self.grant.trusted_execution_manifest or
                not self.contract.allows(relative)):
            raise ToolProblem("protected_file", f"The evaluation contract does not allow editing {path}",
                              "Choose a writable file outside trusted execution paths.", writable=self.contract.writable)
        return file

    def edit_file(self, path, replacement, anchor=None, start_line=None, end_line=None):
        with self.runtime._condition:
            file = self._writable_path(path)
            previous = file.read_bytes().decode("utf-8")
            updated = edit_content(previous, replacement, anchor, start_line, end_line)
            if previous != updated:
                atomic_text(file, updated)
        return {"path": path, "changed": previous != updated}

    def write_file(self, path, content):
        if not isinstance(content, str):
            raise ValueError("File content must be text")
        with self.runtime._condition:
            file = self._writable_path(path)
            changed = not file.is_file() or file.read_bytes() != content.encode("utf-8")
            if changed:
                atomic_text(file, content)
        return {"path": path, "changed": changed}


    def run_eval(self, paired_with=None, remeasure=False):
        self._active()
        return self._publish(self.runtime.evaluator.evaluate(self.ticket_id, paired_with=paired_with,
                                                             cancel=self._interrupted, remeasure=remeasure))

    def run_probe(self, through_stage=None, files=None):
        self._active()
        last = next(reversed(self.contract.stages)) if through_stage is None else through_stage
        probe = Probe(last, {} if files is None else files)
        return self._publish(self.runtime.evaluator.evaluate(self.ticket_id, probe=probe, cancel=self._interrupted))

    def remeasure_baseline(self, use_draft=False):
        self._active()
        result = self.runtime.evaluator.remeasure_baseline(
            self.ticket_id, cancel=self._interrupted, use_draft=use_draft, reserve_repair=self.reserve_repair)
        return self._publish(result)

    def _run(self, run_id):
        run = self.runtime.store.run(run_id)
        if run is None or run["ticket_id"] != self.ticket_id:
            raise KeyError(run_id)
        return run

    def read_ticket_input(self, seq=None, offset=0, field=None, query=None):
        self._active()
        return self.brief.read_ticket_input(seq=seq, offset=offset, field=field, query=query)

    def read_run(self, run_id=None, artifact=None, offset=0, query=None, **filters):
        return ticket_run_view(self.runtime, self.ticket_id, run_id, artifact, offset, query, **filters)

    def memory(self, action, query="", card_id=None):
        if action == "search":
            return self.search_memory(query)
        if action == "read" and card_id:
            return self.read_memory(card_id)
        raise ValueError("TicketCoder has read-only shared memory access")

    @staticmethod
    def _terminal(outcome, summary, **details):
        _required_text(summary, "Research outcome summary")
        statuses = {"complete": "completed", "blocked": "blocked", "deliver": "delivered"}
        return {"terminal": {"status": statuses.get(outcome, "paused"), "outcome": outcome,
                             "content": summary, "summary": summary, **details}}

    def request_plan(self, reason, evidence_refs, unresolved):
        _required_text(reason, "Planning reason")
        _required_text(unresolved, "Unresolved question")
        if not isinstance(evidence_refs, list) or not evidence_refs or any(not isinstance(item, str) for item in evidence_refs):
            raise ValueError("A planning request needs recorded run IDs from this ticket")
        refs = list(dict.fromkeys(evidence_refs))
        for run_id in refs:
            run = self._run(run_id)
            if not can_reference_run(run):
                raise ValueError("This run cannot be cited in a planning request")
        service = self.runtime.tickets_service
        prior = service.previous_consultation(service.detail(self.ticket_id), refs, unresolved, self.root)
        if prior:
            return {"status": "already_answered" if prior.get("result") else "consultation_incomplete",
                    "attempt_no": prior["attempt_no"], "consultation_status": prior["status"],
                    "advice": prior.get("result")}
        return self._terminal("request_plan", unresolved, reason=reason, evidence_refs=refs, unresolved=unresolved)

    def continue_cycle(self, summary):
        return self._terminal("continue", summary, resume_draft=True)

    def deliver(self, summary, run_id=None):
        _required_text(summary, "Research outcome summary")
        ticket = self._active()
        chosen = ticket["champion_run_id"]
        if run_id is not None and run_id != chosen:
            raise ToolProblem("not_current_champion", "The requested run is not the current champion.",
                              "Check champion_run_id before delivering. Omit run_id to freeze the current champion.",
                              execution_state="not_run", champion_run_id=chosen)
        if not chosen:
            raise ToolProblem("no_verified_champion", "There is no verified champion to deliver.",
                              "Read this ticket's run evidence and assessment.", execution_state="not_run")
        run = self._run(chosen)
        if run["status"] != VERIFIED or run["evidence"].get("verified") is not True:
            raise ToolProblem("no_verified_champion", "This champion has not been independently verified.",
                              "Check its verification evidence with read_run.", execution_state="not_run",
                              champion_run_id=chosen)
        stage = self.save_stage(chosen, summary) if self.save_stage else None
        if stage:
            return {"status": "stage_available", "run_id": chosen, "delivery_id": stage["id"],
                    "assessment": stage["manifest"]["assessment"]}
        return self._terminal("deliver", summary, run_id=chosen)

    def ask_user(self, question, missing=None):
        if not isinstance(missing, str) or not missing.strip():
            detail = self.runtime.tickets_service.decision_detail(self.ticket_id)
            raise ToolProblem("missing_blocker", "The question does not identify an external dependency.",
                              "This ticket already authorizes work within its contract and remaining budget.",
                              budget=detail["budget"], consumed=detail["consumed"], assessment=detail["assessment"])
        return self._terminal("blocked", question, unresolved=question, missing=missing.strip())

    def finish(self, summary):
        return self._terminal("complete", summary)
