"""Small chat surface over existing PC services. Never dispatch arbitrary API routes."""

from hashlib import sha256
from pathlib import Path

from .actions import ActionConflict
from .feedback import ToolProblem
from .workspace_targets import apply_target, target_binding, target_list


# Required fields, optional fields. The descriptions are also returned for incomplete calls.
OPERATIONS = {
    "register_project": ("root", "name"),
    "archive_project": ("project_id", ""),
    "list_targets": ("", ""),
    "save_target": ("target", ""),
    "bind_target": ("project_id target_id", ""),
    "ticket_history": ("ticket_id", "kind before limit"),
    "consult": ("ticket_id question", ""),
    "replan": ("ticket_id", "reason"),
    "extend_budget": ("ticket_id budget", ""),
    "freeze_delivery": ("ticket_id", ""),
    "distill": ("ticket_id", ""),
    "list_skills": ("", "project_id"),
    "add_skill": ("path", ""),
    "toggle_skill": ("skill_id enabled", "project_id"),
    "list_mounts": ("", ""),
    "mount_docs": ("path", "name"),
    "sync_docs": ("name url", "ref"),
    "memory_versions": ("card_id", ""),
    "restore_memory": ("card_id target_version", ""),
    "list_questions": ("", ""),
    "answer_question": ("question_id", ""),
    "withdraw_question": ("question_id", ""),
}
READS = {"list_targets", "ticket_history", "consult", "list_skills", "list_mounts", "memory_versions", "list_questions"}
TICKET_WRITES = {"replan", "extend_budget", "freeze_delivery", "distill"}


def _validate(operation, params):
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise ToolProblem("unknown_operation", "Unknown workspace operation.",
                          "Pass a listed operation and its params, or call workspace with {} for field names.",
                          available_operations={"reads": sorted(READS), "ticket_changes": sorted(TICKET_WRITES),
                                                "other": sorted(OPERATIONS.keys() - READS - TICKET_WRITES)},
                          execution_state="not_run")
    required, optional = OPERATIONS[operation]
    if not isinstance(params, dict) or not set(required.split()) <= params.keys() <= set((required + " " + optional).split()):
        raise ToolProblem("operation_parameters", f"{operation} requires: {required or '(none)'}. "
                          f"Optional: {optional or '(none)'}.", "Supply these fields inside params.",
                          execution_state="not_run")
    for key, value in params.items():
        if key in {"budget", "target"}:
            valid = isinstance(value, dict) and value
        elif key == "enabled":
            valid = type(value) is bool
        elif key in {"target_version", "limit"}:
            valid = type(value) is int and value > 0
        else:
            valid = isinstance(value, str) and value.strip()
        if not valid:
            expected = ("a nonempty object" if key in {"budget", "target"} else "a boolean" if key == "enabled"
                        else "a positive integer" if key in {"target_version", "limit"} else "nonempty text")
            raise ToolProblem("operation_parameters", f"Invalid {key} for {operation}.",
                              f"Supply params.{key} as {expected}.", execution_state="not_run")


def _history(store, ticket_id, kind="runs", before=None, limit=10):
    if kind not in {"runs", "deliveries"}:
        raise ValueError("Choose runs or deliveries")
    fields = "status,source_hash" if kind == "runs" else "run_id,digest"
    args = [ticket_id]
    sql = f"SELECT id,attempt_no,created_at,{fields} FROM {kind} WHERE ticket_id=?"
    if before:
        sql += f" AND rowid < (SELECT rowid FROM {kind} WHERE ticket_id=? AND id=?)"
        args.extend((ticket_id, before))
    limit = min(limit, 50)
    rows = store.query(sql + " ORDER BY rowid DESC LIMIT ?", (*args, limit + 1))
    return {kind: rows[:limit], "before": rows[limit-1]["id"] if len(rows) > limit else None}


def _fields(item, names):
    return {key: item[key] for key in names.split() if key in item}


def _bundled_skills():
    # Keep optional references out of the active catalog until explicitly mounted.
    package = Path(__file__).resolve().parent
    folder = package / "bundled_skills"
    if not folder.is_dir() and (package.parent / "workspace.py").is_file():
        folder = package.parent / "examples" / "skills"
    return {f"bundled:{file.parent.name}": file for file in sorted(folder.glob("*/SKILL.md"))
            if file.is_file() and file.resolve() == file}


def workspace(chat, operation, params, approval_reason):
    runtime = chat.runtime
    if operation is None and not params:
        return {"operations": {name: {"required": keys.split(), "optional": extra.split(), "read_only": name in READS}
                               for name, (keys, extra) in OPERATIONS.items()},
                "optional_skills": list(_bundled_skills()),
                "params": "Use absolute local paths. add_skill.path also accepts an optional_skills entry. "
                          "target: {name,type: local|ssh|custom,id?,host?,command?,python?,resource_id?}. "
                          "A custom command may splice each stage's argument list with one standalone {argv} "
                          "after the executable in an array. Legacy {command} receives shell text. "
                          "ticket_history: kind=runs|deliveries, before=previous page cursor. "
                          "consult: ask the Planner a question about an existing ticket using chat calls. "
                          "Reads existing evidence without starting or interrupting work. "
                          "extend_budget: budget contains new totals, not increments. Use read_ticket for existing limits."}
    _validate(operation, params)
    if operation == "list_questions":
        return [q for q in runtime.questions.pending() if q.get("project_id") == chat.material_project]
    if operation in {"answer_question", "withdraw_question"}:
        return runtime.questions.respond(params["question_id"], chat.turn_id, withdraw=operation == "withdraw_question")
    if operation == "add_skill" and params["path"].startswith("bundled:"):
        path = _bundled_skills().get(params["path"])
        if not path:
            raise ToolProblem("skill_unavailable", "Unknown bundled skill.", "List optional_skills with workspace().")
        params = {**params, "path": str(path)}
    if operation in {"list_skills", "toggle_skill"} and chat.material_project is not None:
        params = {"project_id": chat.material_project, **params}
    if operation == "consult":
        from .consult import consult_ticket
        return consult_ticket(chat, **params)
    if operation == "ticket_history":
        if f"ticket:{params['ticket_id']}" not in chat._scopes():
            raise PermissionError("Select the ticket's project to read its evidence")
        return _history(runtime.store, **params)
    if operation == "list_targets":
        return target_list(runtime)
    if operation == "list_mounts":
        return [_fields(m, "id name prefix enabled source_type resolved_revision") for m in runtime.knowledge.mounts()]
    if operation == "list_skills":
        project = runtime._project(params["project_id"]) if params.get("project_id") else None
        skills = runtime.knowledge.skills(Path(project["root"]) if project else None)
        return ([_fields(s, "id name enabled revision") for s in skills] +
                [{**_fields(s, "id name enabled revision"), "builtin": True}
                 for s in runtime.knowledge.operator_skills()])
    if operation in {"memory_versions", "restore_memory"}:
        if not chat.read_memory(params["card_id"]):
            raise PermissionError("Memory is unavailable in this conversation")
        if operation == "memory_versions":
            return [_fields(item, "version state updated_at") for item in runtime.memory.versions(params["card_id"])]
    return {"approval": runtime.request_approval("workspace", {"operation": operation, "params": params},
                                                 subject=approval_reason)}


def _binding(runtime, operation, params):
    _validate(operation, params)
    if operation in READS:
        raise ValueError("Read operations do not require a mutation")
    store = runtime.store
    if operation in {"bind_target", "save_target"}:
        return target_binding(runtime, operation, params)
    if operation in TICKET_WRITES:
        ticket = runtime.ticket(params["ticket_id"])
        project = runtime._project(ticket["project_id"])
        if operation == "extend_budget" and ticket["status"] in {"queued", "running"}:
            raise ValueError("Pause the ticket before extending its budget")
        if operation == "freeze_delivery" and (ticket["status"] not in
                {"completed", "delivered", "blocked", "failed", "stopped"} or not ticket["champion_run_id"]):
            raise ValueError("Only a settled ticket with a verified champion can be frozen")
        bound = {"operation": operation, "project_id": project["id"], "project_version": project["version"],
                 "ticket_id": ticket["id"], "version": ticket["version"], "champion": ticket["champion_run_id"]}
        if operation == "replan":
            bound.update(runtime._control_binding("resume_ticket", ticket["id"]))
        return bound
    if operation == "register_project":
        if not Path(params["root"]).expanduser().is_absolute():
            raise ValueError("Give an absolute project directory")
        bound = runtime._root_binding(params["root"])
        return {**bound, "existing": store.one("SELECT id,version FROM projects WHERE root=?", (bound["root"],))}
    if operation == "archive_project":
        project = runtime._project(params["project_id"])
        return {"project_id": project["id"], "version": project["version"], "root": project["root"]}
    if operation == "restore_memory":
        card = runtime.memory.get(params["card_id"])
        if not card or card["scope"] not in runtime.material_scopes():
            raise KeyError(params["card_id"])
        return {"card_id": card["id"], "version": card["version"]}
    setting = "knowledge.skills" if operation in {"add_skill", "toggle_skill"} else "knowledge.mounts"
    current = store.get_setting_record(setting)
    bound = {"setting_version": current["version"] if current else 0}
    if operation == "toggle_skill":
        if "project_id" in params:
            project = runtime._project(params["project_id"])
            bound.update(root=project["root"], project_version=project["version"])
    elif operation == "sync_docs":
        runtime.knowledge._git_location(params["url"])
    else:
        path = Path(params["path"]).expanduser()
        if not path.is_absolute():
            raise ValueError("Give an absolute source path")
        if operation == "add_skill":
            path = path / "SKILL.md" if path.is_dir() else path
            if path.name != "SKILL.md" or not path.is_file() or path.resolve() != path:
                raise ValueError("Supply a skill directory or its SKILL.md")
            bound.update(runtime._root_binding(path.parent))
            bound["skill_digest"] = sha256(path.read_bytes()).hexdigest()
        else:
            bound.update(runtime._root_binding(path))
    return bound


def _apply(runtime, args, action):
    op, p = args["operation"], args["params"]
    bound = _binding(runtime, op, p)
    runtime._assert_bound(action, bound)
    store, knowledge = runtime.store, runtime.knowledge
    if op in {"save_target", "bind_target"}:
        result = apply_target(runtime, op, p, bound)
        result = {**result, **result["target"]}
    elif op in {"archive_project", "register_project"}:
        with store.transaction() as db:
            if op == "register_project":
                previous = db.execute("SELECT id,version,name FROM projects WHERE root=?", (bound["root"],)).fetchone()
                if ({"id": previous["id"], "version": previous["version"]} if previous else None) != bound["existing"]:
                    raise ActionConflict("Project changed")
                data = {"root": bound["root"], "name": p.get("name", previous["name"] if previous else None)}
                result = store.save_project(data, db=db)
            else:
                pid = bound["project_id"]
                if db.execute("SELECT 1 FROM tickets WHERE project_id=? AND status IN ('running','queued')", (pid,)).fetchone():
                    raise ActionConflict("Project tasks are still running")
                if not db.execute("SELECT 1 FROM projects WHERE id=? AND version=? AND archived=0",
                                  (pid, bound["version"])).fetchone():
                    raise ActionConflict("Project changed")
                result = {"id": pid, "archived": store.archive_project(pid, db=db)}
    elif op == "replan":
        result = runtime.replan_ticket(p["ticket_id"], p.get("reason", ""), expected_version=bound["version"])
    elif op == "extend_budget":
        result = runtime.extend_ticket_budget(p["ticket_id"], p["budget"], expected_version=bound["version"])
    elif op == "freeze_delivery":
        result = runtime.tickets_service.freeze_result(p["ticket_id"], bound["version"])
    elif op == "distill":
        result = {"id": p["ticket_id"], "cards": len(runtime.distill_ticket(p["ticket_id"]))}
    elif op == "restore_memory":
        result = runtime.memory.restore(p["card_id"], p["target_version"], expected_version=bound["version"])
    elif op == "add_skill":
        result = knowledge.add_skill(p["path"])
    elif op == "toggle_skill":
        result = knowledge.toggle_skill(p["skill_id"], p["enabled"], root=bound.get("root"))
    elif op == "mount_docs":
        result = knowledge.mount(**p)
    elif op == "sync_docs":
        result = knowledge.sync_git_repo(**p)
    else:
        raise ValueError("Unknown workspace operation")
    return {"operation": op, **_fields(result, "id name status version project_id run_id digest archived cards enabled")}


def register_workspace(runtime):
    runtime.actions.register("workspace", lambda args: _binding(runtime, **args),
                             lambda args, action: _apply(runtime, args, action))
