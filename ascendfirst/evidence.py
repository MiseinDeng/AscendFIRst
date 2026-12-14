"""Read a frozen run without consulting the current project, draft or champion."""

import hashlib
import json

from .feedback import ToolProblem
from .history import log_text, model_log


def run_artifacts(run, spec):
    manifest = run["manifest"]
    items = manifest.get("artifacts", ())
    files = {f"{item['sample']}/{item['stage']}/{item['name']}": item for item in items}
    # The model authored inline commands. Private launcher arguments from a saved
    # project are not part of the research view. Never substitute the live contract.
    grant = spec.get("execution_grant", {})
    if (spec.get("contract_source") == "inline" and grant.get("contract_digest")
            and grant["contract_digest"] == manifest.get("contract_digest")):
        stages = grant["contract"]["stages"]
        for item in items:
            name = item["stage"]
            if item["name"] == "stdout" and name in stages:
                stage = stages[name]
                recipe = dict(stage) if isinstance(stage, dict) else {"command": stage}
                recipe.pop("script", None)  # separate, verbatim artifact
                key = f"{item['sample']}/{name}/command.json"
                files[key] = {"template": recipe}
    return files


def run_view(store, run, spec, contract, *, redact, artifact=None, offset=0, query=None):
    """Both agents see the same frozen observations and the same author files."""
    files = run_artifacts(run, spec)
    sources = run["manifest"].get("source", {})
    identity = {"run_id": run["id"], "source_hash": run["source_hash"]}
    if isinstance(artifact, str) and artifact.startswith("source/"):
        name = artifact[len("source/"):]
        if name in sources and contract.allows(name):
            files[artifact] = sources[name]
    if not isinstance(artifact, str) or artifact not in files:
        if artifact is not None:
            offset, query = 0, None
        if type(offset) is not int or offset < 0 or (query is not None and not isinstance(query, str)):
            raise ValueError("Supply a nonnegative index offset and a text filter")
        needle = (query or "").casefold()
        paths = [f"source/{name}" for name in sources if contract.allows(name)
                 and needle in f"source/{name}".casefold()]
        keys = [path for path in files if needle in path.casefold()]
        end = offset + 30
        index = {**identity, "artifacts": keys[offset:end], "source_files": paths[offset:end],
                 "source_count": len(paths), "next_offset": end if max(len(keys), len(paths)) > end else None}
        if artifact is not None:
            raise ToolProblem("artifact_unavailable", "This file is unavailable for the recorded run.",
                              "Use an exact artifact or source_files key for this run_id.", **index)
        return index
    return {**identity, **artifact_page(store, files, artifact, root=contract.root, redact=redact,
                                       offset=offset, query=query)}


def artifact_page(store, files, artifact, *, root=None, redact, offset=0, query=None):
    if type(offset) is not int or offset < 0 or (query is not None and (not isinstance(query, str) or not query)):
        raise ValueError("Supply a nonnegative character offset and a nonempty search string")
    if not isinstance(artifact, str) or artifact not in files:
        raise ToolProblem("artifact_unavailable", "This file is unavailable for the recorded run.",
                          "Copy an exact key. Omit artifact to list keys.", artifacts=list(files)[:12])
    obj = files[artifact]
    if "template" in obj:
        text = json.dumps(obj["template"], ensure_ascii=False, indent=2)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    else:
        digest = obj["hash"]
        text = log_text(store.read_object(digest))
    text = model_log(redact(text), root)
    page = {"artifact": artifact, "total_chars": len(text), "hash": digest}
    if query is not None:
        position = text.find(query, offset)
        if position < 0:
            return {**page, "match": None, "next_offset": None}
        page.update(match=position, line=text.count("\n", 0, position) + 1)
        offset = max(0, position - 600)
        next_offset = position + len(query)
    else:
        next_offset = offset + 2400
    return {**page, "offset": offset, "content": text[offset:offset + 2400],
            "next_offset": next_offset if next_offset < len(text) else None}
