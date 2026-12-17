"""Optional first-line cue for the public main-chat stream."""

FINAL_LINE = "[[AF_FINAL]]"
ANSWER_PREFIXES = (FINAL_LINE + "\n", FINAL_LINE + "\r\n")
CHAT_PRESENTATION = (
    "\n多步操作时，只在有新进展或下一步值得说明时，用简短自然的话告诉用户，再调用工具。"
    "不要逐项复述工具，也不要展示内部推理。"
    f"本轮调用过工具且确定不再调用时，正式答复的第一行单独写 {FINAL_LINE}，下一行直接给出结果。"
    "工具前的过程说明、无需工具的直接答复都不写这行。"
)


def split_answer_prefix(text):
    """Only a complete, exact first line is reserved. Preserve ordinary Markdown."""
    if isinstance(text, str):
        for prefix in ANSWER_PREFIXES:
            if text.startswith(prefix):
                return prefix, text[len(prefix):]
    return "", text
