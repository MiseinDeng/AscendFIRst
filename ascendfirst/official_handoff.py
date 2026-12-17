"""Carry selected workspace documents into an approved ticket's existing history."""

from .feedback import ToolProblem
from .knowledge import _OFFICIAL_REFS
from .official_docs import REFERENCE


MAX_REFERENCES = 8


def reference_selection(references):
    if (not isinstance(references, (list, tuple)) or len(references) > MAX_REFERENCES or
            any(not isinstance(ref, str) or not REFERENCE.fullmatch(ref) for ref in references)):
        raise ToolProblem("invalid_official_references", "Invalid official document references for this ticket.",
                          f"Choose up to {MAX_REFERENCES} references from list_official_docs in main chat.",
                          execution_state="not_run")
    return list(dict.fromkeys(references))


def selected_documents(knowledge, references, *, db=None):
    history = knowledge.store.get_setting(_OFFICIAL_REFS + "workspace", {}, db=db)
    selected = {}
    for ref in references:
        if ref not in history:
            raise ToolProblem("official_reference_unavailable", "An official document is outside main chat's saved history.",
                              "Use list_official_docs in main chat and select an available reference.",
                              execution_state="not_run")
        try:
            snapshot = knowledge.official.read(ref, max_lines=1)
        except (KeyError, OSError, TypeError, ValueError):
            raise ToolProblem("official_snapshot_unavailable", "A selected official document is missing or failed its contents check.",
                              "Find the original again and select a reference that can be read offline.",
                              execution_state="not_run") from None
        # Copy publisher metadata from the checked snapshot. Search text, workspace
        # context and excerpts are unnecessary for indexing the selected original.
        fields = ("reference", "title", "source_url", "source_sha256", "document_version", "version_channel",
                  "product_scope", "source_kind", "source_revision", "source_path", "evidence_kind", "excerpt_only")
        selected[ref] = {"query": "", **{key: snapshot[key] for key in fields if key in snapshot}}
    return selected


def register_documents(store, ticket_id, documents, *, db):
    store.set_setting(_OFFICIAL_REFS + ticket_id, documents, db=db)
