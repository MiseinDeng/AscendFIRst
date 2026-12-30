"""Run from the repository root with python -m examples.ticket_handoff."""

from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile

from ascendfirst.runtime import Runtime
from ascendfirst.store import new_id


HERE = Path(__file__).resolve().parent
CONTRACT = {
    "writable": ["span.py"],
    "trusted_execution": ["verify.py"],
    "stages": {"check": {"command": ["{python}", "-B", "{source_dir}/verify.py", "{result_path}"],
                         "verify": True, "timeout": 10}},
    "metrics": [{"name": "visits", "unit": "items", "direction": "min"}],
    "acceptance": {"paired_pairs": 1},
}


def reply(summary, *calls, **options):
    actions = [*calls, ("finish", {"summary": summary, **options})]
    return {"content": "", "tool_calls": [
        {"id": new_id(), "name": name, "arguments": args} for name, args in actions]}


def run(resume):
    """Only model responses are scripted. The two tickets use independent workspaces."""
    sessions, write_history = [], []
    candidate = (HERE / "single_pass.py").read_text(encoding="utf-8")

    def complete(messages, *, purpose, conversation, **kwargs):
        opening = next(m for m in reversed(messages) if m["role"] == "user")
        facts = json.loads(opening["content"].removeprefix("Recorded inputs for this cycle:\n"))
        if purpose == "ticket_coder":
            sessions.append(conversation)
            if facts["assignment"] == "Implement one pass":
                return reply("Draft ready", ("write_file", {"path": "span.py", "content": candidate}))
            write_history.append(any(call["name"] == "write_file" for message in messages
                                     for call in message.get("tool_calls", ())))
            return reply("Checked", ("run_eval", {}))
        returned = facts.get("returned_work", [])
        if len(returned) == 2:
            return reply("Review complete", close_ticket=True)
        task = {"role": "coder", "reply_to": "issuer", "brief": "Implement one pass"}
        if returned:
            # File handoff is identical. Only the choice of conversation changes.
            task.update(brief="Verify the draft", from_work=returned[0]["work_id"], resume=resume)
        return reply("Awaiting result", ("assign_work", task))

    with TemporaryDirectory() as directory, closing(Runtime(Path(directory) / "state")) as app:
        app.providers.complete = complete
        project = Path(directory) / "project"
        project.mkdir()
        for name in ("span.py", "verify.py"):
            copyfile(HERE / name, project / name)
        project_id = app.save_contract(project, CONTRACT)["project"]["id"]
        ticket = app.create_ticket(project_id, "Reduce element visits while preserving the range.", {
            "distill": False, "continue_research": True,
            "budget_grant": {"max_model_calls": 8, "max_evals": 4, "max_cycles": 3},
            "criteria": {"visits": {"metric": "visits", "op": "improve_percent", "value": 25}},
        })
        deadline = time.monotonic() + 30
        while True:
            detail = app.ticket_details(ticket["id"])
            if detail["status"] not in {"running", "queued"} or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        if detail["status"] != "completed" or not detail["last_delivery"]:
            raise RuntimeError(f'{detail["status"]}: {detail["summary"]}')
        delivery = detail["last_delivery"]
        with ZipFile(BytesIO(app.store.read_object(delivery["digest"]))) as archive:
            report = json.loads(archive.read("evaluation.json"))
            source = archive.read("source/span.py").decode("utf-8")
        if (report["champion"]["id"] != delivery["run_id"] or source != candidate
                or delivery["run_id"] != detail["champion_run_id"]
                or report["assessment"]["status"] != "met"
                or (project / "span.py").read_bytes() != (HERE / "span.py").read_bytes()):
            raise RuntimeError("Unexpected source, run, assessment or modified original")
        start = app.store.run(detail["baseline_run_id"])["evidence"]["metrics"]["visits"]
        end = report["champion"]["evidence"]["metrics"]["visits"]
        if len(sessions) != 2 or len(set(sessions)) != (1 if resume else 2) or write_history != [resume]:
            raise RuntimeError("Unexpected session handoff or previous write_file history")
        return len(set(sessions)), write_history[0], start, end


if __name__ == "__main__":
    for resume in (False, True):
        sessions, history, start, end = run(resume)
        print(f"resume={resume!s:<5}  coder sessions={sessions}  prior write_file={history!s:<5}  "
              f"visits={start:g} -> {end:g}  delivery=verified")
