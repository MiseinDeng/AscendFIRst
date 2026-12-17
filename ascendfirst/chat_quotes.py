"""Verbatim selections from visible main-chat text, separate from user instructions."""

import json

from .history import source_kind


MAX_QUOTES = 16
MAX_QUOTE_UNITS = 16_384


class QuoteError(ValueError):
    def __init__(self, code, message, index=None):
        super().__init__(message)
        self.code = code
        self.index = index


def _units(text):
    # Match JavaScript String.slice and selection offsets, including emoji.
    return len(text.encode("utf-16-le")) // 2


def quote_selections(value):
    """Validate and canonicalize the client intent before the idempotency check."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_QUOTES:
        raise QuoteError("invalid_quotes", f"quotes 应为数组，一次最多引用 {MAX_QUOTES} 段。")
    selections, total = [], 0
    for index, item in enumerate(value):
        if not isinstance(item, dict) or item.keys() - {"message_id", "text", "start", "end"}:
            raise QuoteError("invalid_quote", "引用只接受 message_id、text 和可选的 start、end。", index)
        seq, text = item.get("message_id"), item.get("text")
        if type(seq) is not int or not 0 < seq < 2**63:
            raise QuoteError("invalid_quote", "message_id 必须是原消息的正整数编号。", index)
        if not isinstance(text, str) or not text.strip() or "\0" in text:
            raise QuoteError("invalid_quote", "text 应为选中的非空原文。", index)
        try:
            units = _units(text)
        except UnicodeEncodeError:
            raise QuoteError("invalid_quote", "引用包含不完整的字符，请重新选择。", index) from None
        total += units
        if total > MAX_QUOTE_UNITS:
            raise QuoteError("quotes_too_long", f"本次引用合计超过 {MAX_QUOTE_UNITS} 个 UTF-16 单元，请缩短选区。", index)
        selection = {"message_id": seq, "text": text}
        if "start" in item or "end" in item:
            start, end = item.get("start"), item.get("end")
            if (type(start) is not int or start < 0 or "end" in item and
                    (type(end) is not int or end != start + units)):
                raise QuoteError("invalid_quote_range", "请按原文的 UTF-16 位置指定 start，end 为选区后一位。", index)
            selection.update(start=start, end=start + units)
        selections.append(selection)
    return selections


def _sources(db, epoch, ids, redact):
    # Read the display body only. A message may also hold native wire blocks,
    # internal tool arguments and other data that never appears in the chat.
    rows = db.execute("""SELECT m.seq,m.role,m.meta,
                          CASE WHEN json_type(m.body)='text' THEN json_extract(m.body,'$')
                               WHEN m.role='assistant' AND json_type(m.body,'$.content')='text'
                               THEN json_extract(m.body,'$.content') END AS text
                          FROM messages m JOIN turns t ON t.id=m.turn_id
                          WHERE m.seq IN (SELECT value FROM json_each(?)) AND m.role IN ('user','assistant')
                            AND t.epoch=? AND json_extract(t.context,'$.scope')='router'
                            AND coalesce(json_extract(t.context,'$.origin'),'user') IN ('user','forwarded')""",
                      (json.dumps(sorted(ids)), epoch))
    result = {}
    for seq, role, metadata, text in rows:
        meta = json.loads(metadata)
        if (source_kind(role, meta) != "history" or meta.get("intake") is not None or meta.get("handoff")
                or not isinstance(text, str) or not text):
            continue
        result[seq] = role, redact(text) if redact else text
    return result


def bind_quotes(db, epoch, selections, redact):
    """Resolve only at acceptance. Queued inputs and replays use the same verified excerpts."""
    sources = _sources(db, epoch, {s["message_id"] for s in selections}, redact)
    result = []
    for index, selection in enumerate(selections):
        seq, text = selection["message_id"], selection["text"]
        if seq not in sources:
            raise QuoteError("quote_unavailable", "当前对话中找不到这条可引用的消息，请重新选择。", index)
        role, source = sources[seq]
        if "start" in selection:
            start, end = selection["start"], selection["end"]
            matches = source.encode("utf-16-le")[start * 2:end * 2] == text.encode("utf-16-le")
        else:
            position = source.find(text)
            if position >= 0 and source.find(text, position + 1) >= 0:
                raise QuoteError("quote_ambiguous", "原文中有多处相同内容，请传入选区的 start。", index)
            matches = position >= 0
            start = _units(source[:position]) if matches else 0
            end = start + _units(text)
        if not matches:
            raise QuoteError("quote_mismatch", "引用与消息原文不符，请按消息的 content 字段重新选择。", index)
        result.append({"message_id": seq, "role": role, "text": text, "start": start, "end": end,
                       "locator": f"router/messages/{seq}"})
    return result
