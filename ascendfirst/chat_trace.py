"""Project durable tool and thinking records without replaying the model transcript."""

import json
import re

from .chat_activity import TIMELINE_NAMES, TIMELINE_TOOLS, TIMELINE_TURNS_PER_PAGE, valid_target


_THOUGHT_BYTES = 16 * 1024
_PAGE_TEXT_BYTES = 128 * 1024
_MAX_PAGE_ITEMS = 100
_ACTION_ID = re.compile(r"[a-f0-9]{32}")

_TURN_VISIBLE = """t.epoch=:epoch AND :epoch=coalesce((SELECT json_extract(value,'$') FROM settings
                         WHERE key='history.epoch:router'),0)
    AND json_extract(t.context,'$.scope')='router' AND t.status<>'pending'
    AND coalesce(json_extract(t.context,'$.origin'),'user') IN ('user','forwarded')
    AND EXISTS (SELECT 1 FROM messages u WHERE u.turn_id=t.id AND u.role='user'
        AND json_extract(u.meta,'$.intake') IS NULL AND json_extract(u.meta,'$.display_only') IS NULL
        AND json_extract(u.meta,'$.private_exchange') IS NULL)"""

_VISIBLE = """json_extract(m.meta,'$.intake') IS NULL AND json_extract(m.meta,'$.kind') IS NULL
    AND json_extract(m.meta,'$.display_only') IS NULL
    AND json_extract(m.meta,'$.legacy_role') IS NULL AND json_extract(m.meta,'$.handoff') IS NULL"""
_PUBLIC = _VISIBLE + " AND json_extract(m.meta,'$.private_exchange') IS NULL"

_COMMENTARY = f"""m.role='assistant' AND m.group_no>0 AND {_VISIBLE} AND json_type(m.body,'$.content')='text'
    AND json_extract(m.body,'$.content')<>'' AND json_type(m.body,'$.tool_calls')='array'
    AND json_array_length(m.body,'$.tool_calls')>0"""

_THOUGHT = f"""m.role='assistant' AND m.group_no>0 AND {_PUBLIC}
    AND json_extract(m.body,'$.wire.provider_family') IN ('openai_compatible','anthropic')
    AND json_type(m.body,'$.reasoning_content')='text' AND trim(json_extract(m.body,'$.reasoning_content'))<>''"""

# The timed projection is written by the main agent after dispatch. These
# reads cannot return an approval, so their full results are only for replay.
_PROJECTED_READ = """json_type(m.meta,'$.chat_step.elapsed_ms')='integer'
    AND json_extract(m.meta,'$.chat_step.name')=json_extract(m.meta,'$.tool_name')
    AND json_extract(m.meta,'$.tool_name') IN ('list_projects','list_files','read_file','search_files','list_tickets')
    AND json_extract(m.meta,'$.chat_step.status') IN ('succeeded','failed')"""

_TOOL = f"""m.role='tool' AND {_PUBLIC} AND json_extract(m.meta,'$.pending_action') IS NULL
    AND json_extract(m.meta,'$.tool_name') IN (SELECT value FROM json_each(:tool_names))
    AND CASE WHEN {_PROJECTED_READ} THEN 1 ELSE json_extract(m.body,'$.tool_status') IN ('succeeded','failed') END"""


def _tools(window, *, include_details=False):
    details = """, CASE WHEN json_type(m.meta,'$.chat_step.elapsed_ms')='integer'
                         THEN json_extract(m.meta,'$.chat_step.elapsed_ms') END AS elapsed_ms""" if include_details else ""
    public_details = """, elapsed_ms, CASE WHEN name='save_file' AND typeof(approval_id)='text'
        AND length(approval_id)=32 THEN approval_id END AS edit_id""" if include_details else ""
    # Older rows use the durable receipt to account for resolved approvals.
    # SQLite inspects its public status fields without returning the receipt.
    return f"""private_groups AS (
        SELECT DISTINCT a.turn_id,a.group_no FROM visible_turns t JOIN messages a ON a.turn_id=t.id
        WHERE a.role='assistant' AND json_extract(a.meta,'$.private_exchange') IS NOT NULL
    ), tool_results AS (
        SELECT m.seq AS id,m.turn_id,
            CASE WHEN json_type(m.meta,'$.chat_step') IS NULL THEN json_extract(m.meta,'$.tool_name')
                 ELSE json_extract(m.meta,'$.chat_step.name') END AS name,
            coalesce(json_extract(m.meta,'$.chat_step.status'),json_extract(m.body,'$.tool_status')) AS status,
            CASE WHEN json_type(m.meta,'$.chat_step.target')='text'
                 THEN substr(json_extract(m.meta,'$.chat_step.target'),1,121) END AS target,
            CASE WHEN {_PROJECTED_READ} THEN NULL
                 WHEN json_valid(json_extract(m.body,'$.content')) THEN json_extract(m.body,'$.content') END AS result
            {details}
        FROM visible_turns t JOIN messages m ON m.turn_id=t.id
        LEFT JOIN private_groups private ON private.turn_id=m.turn_id AND private.group_no=m.group_no
        WHERE ({window}) AND {_TOOL} AND private.turn_id IS NULL
    ), confirmed_tools AS (
        SELECT id,turn_id,name,
            CASE WHEN name='run_command' AND json_extract(result,'$.execution_state')='not_run'
                    THEN 'not_started'
                 WHEN name='run_command' AND json_extract(result,'$.approval.status')='unknown'
                     AND json_extract(result,'$.result.cancelled')=1
                     AND EXISTS (SELECT 1 FROM actions a WHERE a.id=json_extract(tool_results.result,'$.approval.id')
                         AND a.kind='run_command' AND json_extract(a.receipt,'$.cancelled')=1
                         AND json_extract(a.receipt,'$.cleanup_error') IS NULL)
                    THEN 'cancelled'
                 ELSE coalesce(json_extract(result,'$.approval.status'),status) END AS status,target,
            json_extract(result,'$.approval.id') AS approval_id {', elapsed_ms' if include_details else ''}
        FROM tool_results WHERE name IN (SELECT value FROM json_each(:names))
          AND coalesce(json_extract(result,'$.code'),'')<>'invalid_tool_call'
    ), tools AS (
        SELECT id,turn_id,name,status,target {public_details} FROM confirmed_tools r
        WHERE status IN ('succeeded','failed','cancelled','not_started') AND (approval_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM messages a WHERE a.turn_id=r.turn_id AND a.role='tool'
              AND json_extract(a.meta,'$.legacy_role')='approval'
              AND json_extract(a.body,'$.approval.id')=r.approval_id))
    )"""


def _names():
    return {"tool_names": json.dumps(TIMELINE_TOOLS), "names": json.dumps(TIMELINE_NAMES)}


def summaries(store, epoch, turn_ids, *, after=None, through=None):
    """Return cumulative counts for the visible groups of requested and newly changed turns."""
    ids = set(turn_ids)
    if not ids and after is None:
        return []
    window = ":through IS NULL OR m.seq<=:through"
    rows = store.query(f"""WITH requested AS (
        SELECT value AS id FROM json_each(:turn_ids)
    ), changed AS (
        SELECT DISTINCT m.turn_id AS id FROM messages m NOT INDEXED JOIN turns t ON t.id=m.turn_id
        WHERE :after IS NOT NULL AND m.seq>:after AND ({window}) AND {_TURN_VISIBLE}
          AND m.turn_id NOT IN (SELECT id FROM requested)
          AND (({_TOOL}) OR ({_THOUGHT}) OR ({_COMMENTARY}))
        ORDER BY id DESC LIMIT :remaining
    ), selected AS (
        SELECT id FROM requested UNION ALL SELECT id FROM changed
    ), visible_turns AS (
        SELECT t.id, CASE WHEN t.status='interrupted' AND json_extract(t.context,'$.user_stopped')=1
          THEN NOT EXISTS (SELECT 1 FROM turns successor WHERE successor.epoch=t.epoch
                     AND json_extract(successor.context,'$.scope')='router'
                     AND json_extract(successor.context,'$.steer_from')=t.id) ELSE 0 END AS stopped
        FROM selected s JOIN turns t ON t.id=s.id WHERE {_TURN_VISIBLE}
    ), {_tools(window)}, signals AS (
        SELECT id,turn_id,'tool' AS kind,name,status,target FROM tools
        UNION ALL
        SELECT m.seq,m.turn_id,'thought',NULL,NULL,NULL FROM visible_turns t JOIN messages m ON m.turn_id=t.id
            WHERE ({window}) AND {_THOUGHT}
        UNION ALL
        -- Scrubbed commentary can still be visible. Only its public position groups the trace.
        SELECT m.seq,m.turn_id,'boundary',NULL,NULL,NULL FROM visible_turns t JOIN messages m ON m.turn_id=t.id
            WHERE ({window}) AND {_COMMENTARY}
    ), grouped AS (
        SELECT *, coalesce(max(CASE WHEN kind='boundary' THEN id END) OVER (
            PARTITION BY turn_id ORDER BY id RANGE BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0) AS after_id,
          min(CASE WHEN kind='boundary' THEN id END) OVER (
            PARTITION BY turn_id ORDER BY id RANGE BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS through_id
        FROM signals
    ), totals AS (
        SELECT turn_id,after_id,through_id,name,max(id) AS last_id,min(id) AS first_id,
            sum(CASE WHEN status='succeeded' THEN 1 ELSE 0 END) AS succeeded,
            sum(CASE WHEN status IN ('failed','not_started') THEN 1 ELSE 0 END) AS failed,
            sum(kind='thought') AS thoughts,
            min(CASE WHEN status='succeeded' THEN target END) AS target,
            max(CASE WHEN status='succeeded' THEN target END) AS max_target,
            count(CASE WHEN status='succeeded' THEN target END) AS target_count
        FROM grouped WHERE kind<>'boundary' GROUP BY turn_id,after_id,through_id,name
    ) SELECT t.id AS turn_id,t.stopped,g.after_id,g.through_id,g.name,g.last_id,g.succeeded,g.failed,g.thoughts,
        CASE WHEN g.target_count=g.succeeded AND g.target=g.max_target THEN g.target END AS target
      FROM visible_turns t LEFT JOIN totals g ON g.turn_id=t.id
      WHERE g.last_id IS NOT NULL OR t.stopped OR t.id IN (SELECT id FROM requested WHERE :after IS NOT NULL)
      ORDER BY t.id,g.after_id,g.first_id""", {
        **_names(), "epoch": epoch, "turn_ids": json.dumps(sorted(ids)), "after": after, "through": through,
        "remaining": max(0, TIMELINE_TURNS_PER_PAGE - len(ids)),
    })

    turns = {}
    groups = {}
    for row in rows:
        turn_id = row["turn_id"]
        turn = turns.setdefault(turn_id, {"turn_id": turn_id, "groups": []})
        if row["stopped"]:
            turn["stopped"] = True
        if row["last_id"] is None:
            continue
        key = turn_id, row["after_id"]
        if key not in groups:
            group = {"after": row["after_id"], "last_id": row["last_id"], "steps": [], "thoughts": 0}
            if row["through_id"] is not None:
                group["through"] = row["through_id"]
            groups[key] = group
            turn["groups"].append(group)
        group = groups[key]
        group["last_id"] = max(group["last_id"], row["last_id"])
        group["thoughts"] += row["thoughts"]
        if row["name"]:
            step = {field: row[field] for field in ("name", "succeeded", "failed")}
            if valid_target(row["name"], row["target"]):
                step["target"] = row["target"]
            group["steps"].append(step)
    return list(turns.values())


def details(store, epoch, turn_id, after, through, *, before=None, since=None, limit=48):
    """Read the newest visible items in a real commentary group, oldest first."""
    if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_ITEMS:
        raise ValueError("Invalid trace page size")
    window = "m.seq>:cursor AND (t.ends_at IS NULL OR m.seq<=t.ends_at) AND (:before IS NULL OR m.seq<:before)"
    rows = store.query(f"""WITH commentary AS (
        SELECT m.seq AS id FROM messages m WHERE m.turn_id=:turn_id AND m.seq>=:after AND {_COMMENTARY}
    ), bounds AS (
        SELECT min(CASE WHEN id>:after THEN id END) AS ends_at FROM commentary
        HAVING :after=0 OR min(id)=:after
    ), visible_turns AS (
        SELECT t.id,b.ends_at FROM turns t CROSS JOIN bounds b
        WHERE t.id=:turn_id AND {_TURN_VISIBLE} AND (:through IS NULL OR :through=b.ends_at)
    ), {_tools(window, include_details=True)}, newest AS (
        SELECT id,'tool' AS kind,name,status,target,elapsed_ms,edit_id FROM tools
        UNION ALL
        SELECT m.seq,'thought',NULL,NULL,NULL,NULL,NULL FROM visible_turns t JOIN messages m ON m.turn_id=t.id
            WHERE ({window}) AND {_THOUGHT}
        ORDER BY id DESC LIMIT :lookahead
    ) SELECT n.*, CASE WHEN kind='thought'
        THEN substr(CAST(json_extract(m.body,'$.reasoning_content') AS BLOB),1,:thought_limit) END AS text
        FROM visible_turns t LEFT JOIN newest n ON 1 LEFT JOIN messages m ON m.seq=n.id ORDER BY n.id DESC""", {
        **_names(), "epoch": epoch, "turn_id": turn_id, "after": after, "through": through, "before": before,
        "cursor": max(after, since or 0), "lookahead": limit + 1, "thought_limit": _THOUGHT_BYTES + 1,
    })
    if not rows:
        return None

    items = []
    remaining = _PAGE_TEXT_BYTES
    more = len(rows) > limit
    for row in rows[:limit]:
        if row["id"] is None:
            break
        if row["kind"] == "thought":
            text = row["text"]
            take = min(len(text), _THOUGHT_BYTES)
            if take > remaining:
                more = True
                break
            items.append({"id": row["id"], "kind": "thought", "text": text[:take].decode("utf-8", "ignore"),
                          "truncated": len(text) > take})
            remaining -= take
        else:
            item = {key: row[key] for key in ("id", "kind", "name", "status")}
            if (row["status"] == "succeeded" or row["name"] in {"run_command", "terminal"}) and valid_target(
                    row["name"], row["target"]):
                item["target"] = row["target"]
            if type(row["elapsed_ms"]) is int and row["elapsed_ms"] >= 0:
                item["elapsed_ms"] = row["elapsed_ms"]
            if row["status"] == "succeeded" and isinstance(row["edit_id"], str) and _ACTION_ID.fullmatch(row["edit_id"]):
                item["edit_id"] = row["edit_id"]
            items.append(item)
    return {"turn_id": turn_id, "items": list(reversed(items)), "more": more}
