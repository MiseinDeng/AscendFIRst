"""Describe one already-read profiling table using only its reported row values."""

from collections import defaultdict
import csv
import math
import re
from statistics import median


MAX_REPORT_BYTES = 2_000_000
MAX_INLINE_CHARS = 24_000
MAX_DISPLAY_GROUPS = 20


_DELIMITERS = {"csv": ",", "tsv": "\t", "semicolon": ";"}
_UNITS = {"s": "s", "ms": "ms", "us": "us", "μs": "us", "ns": "ns"}
_UNIT_SUFFIX = re.compile(r"(?:\(([^()]*)\)|\[([^\[\]]*)\]|[ _-]+(ns|us|μs|ms|s))$", re.I)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?", re.I)
_ALIGNMENT = re.compile(r":?-{3,}:?")
_MISSING = {"", "-", "--", "n/a", "na", "null", "none", "nan"}
_NAMES = (
    ("op name", "operator name", "kernel", "kernel name", "task name", "算子名称"),
    ("core id", "core", "block id", "sub block id"),
    ("name", "task", "operator", "op", "task id"),
    ("op type", "operator type", "task type"),
)
_DURATIONS = (
    ("task duration",),
    ("duration", "elapsed", "elapsed time", "latency", "execution time", "耗时", "执行时间"),
    ("aic time", "aiv time", "aicore time", "core time", "block time"),
)
_LIMITATIONS = (
    "Coverage describes the supplied table. Capture completeness, launch identity, inputs, cache and replay conditions are unknown.",
    "Groups use the selected label exactly as reported after trimming. A label can recur across launches, devices or input shapes.",
    "Sums add the selected row values, which may overlap. They cannot establish wall-clock time, bottlenecks or acceptance.",
)


def _key(value):
    return " ".join(re.sub(r"[_-]+", " ", value.casefold()).split())


def _duration_header(value):
    match = _UNIT_SUFFIX.search(value.casefold())
    if match is None:
        return _key(value), None
    suffix = next(part for part in match.groups() if part is not None)
    return _key(value[:match.start()]), suffix.strip()


def _pipe_row(line):
    cells = re.split(r"(?<!\\)\|", line.strip())
    if len(cells) > 1 and cells[0] == "":
        cells = cells[1:]
    if len(cells) > 1 and cells[-1] == "":
        cells = cells[:-1]
    return [cell.strip().replace(r"\|", "|") for cell in cells]


def _headers(line):
    for style, delimiter in _DELIMITERS.items():
        try:
            cells = next(csv.reader([line], delimiter=delimiter, skipinitialspace=True, strict=True))
        except csv.Error:
            continue
        if len(cells) >= 2:
            yield style, [cell.strip() for cell in cells]
    if "|" in line:
        cells = _pipe_row(line)
        if len(cells) >= 2:
            yield "pipe", [cell.strip("`").strip() for cell in cells]


def _column_candidates(headers, requested, aliases, *, duration=False):
    if requested is not None:
        exact = [index for index, header in enumerate(headers) if header == requested.strip()]
        return exact or [index for index, header in enumerate(headers) if _key(header) == _key(requested)]
    keys = [_duration_header(header)[0] if duration else _key(header) for header in headers]
    for tier in aliases:
        matching = [index for index, key in enumerate(keys) if key in tier]
        if matching:
            return matching
    return []


def _find_table(lines, name, duration):
    candidates = []
    for style, headers in _headers(lines[0]):
        names = _column_candidates(headers, name, _NAMES)
        durations = _column_candidates(headers, duration, _DURATIONS, duration=True)
        score = bool(names) + bool(durations)
        if style == "pipe" and len(lines) > 1:
            alignment = _pipe_row(lines[1])
            if len(alignment) == len(headers) and all(_ALIGNMENT.fullmatch(cell) for cell in alignment):
                score += 1
        candidates.append((score, style, headers, names, durations))
    if not candidates:
        return _issue("unknown_format", "Supply one CSV, TSV, semicolon-delimited or pipe table with a header.")
    best = max(candidate[0] for candidate in candidates)
    choices = [candidate for candidate in candidates if candidate[0] == best]
    if len(choices) != 1:
        return _issue("ambiguous_format", "Supply a single table with one clear delimiter and header.")
    _, style, headers, names, durations = choices[0]
    table = {"format": style, "columns": headers}
    for field, matches in (("name", names), ("duration", durations)):
        if len(matches) != 1:
            reason = "ambiguous" if matches else "missing"
            return _issue(
                f"{reason}_{field}_column",
                f"Specify the exact {field} column from the header. Duplicate labels need distinct names.",
                **table, candidates=[headers[index] for index in matches],
            )
    if names[0] == durations[0]:
        return _issue("same_column", "Choose different name and duration columns.", **table)
    return style, headers, names[0], durations[0]


def _records(style, lines, width):
    if style == "pipe":
        for index, line in enumerate(lines):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            row = _pipe_row(line)
            if index == 0 and len(row) == width and all(_ALIGNMENT.fullmatch(cell) for cell in row):
                continue
            yield row
        return
    reader = csv.reader(lines, delimiter=_DELIMITERS[style], skipinitialspace=True, strict=True)
    while reader.line_num < len(lines):
        raw_line = lines[reader.line_num]
        try:
            row = next(reader)
        except csv.Error:
            yield None
            continue
        if raw_line.strip() and not raw_line.lstrip().startswith("#"):
            yield row


def _issue(code, message, **details):
    return {"status": "needs_input", "error": code, "message": message, **details}


def _group(name, row_count, samples):
    try:
        total = math.fsum(samples)
    except OverflowError:
        total = None
    midpoint = median(samples)
    if not math.isfinite(midpoint):
        ordered = sorted(samples)
        upper = len(ordered) // 2
        midpoint = ordered[upper - 1] / 2 + ordered[upper] / 2
    return {"name": name, "rows": row_count, "samples": len(samples), "median": midpoint, "sum": total}


def analyze_profile(text, *, name=None, duration=None, unit=None, limit=8):
    """Summarize one table by label, using finite nonnegative samples in the source unit.

    Spell column overrides as they appear in the header. The unit override supplies a
    missing header unit. Limit controls display only, with groups ranked by row sum.
    Coverage counts records in the supplied table and does not describe the full run.
    """
    if not isinstance(text, str):
        return _issue("invalid_text", "Supply the decoded contents of a profiling table.")
    for field, value in (("name", name), ("duration", duration), ("unit", unit)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return _issue(f"invalid_{field}", f"Supply a nonempty string for {field}.")
    if type(limit) is not int or limit < 1:
        return _issue("invalid_limit", "Supply a positive integer for limit.")
    requested_unit = None if unit is None else _UNITS.get(unit.strip().casefold())
    if unit is not None and requested_unit is None:
        return _issue("invalid_unit", "Use s, ms, us or ns as the unit.")

    lines = text.lstrip("\ufeff").splitlines(keepends=True)
    header_index = next(
        (index for index, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")),
        len(lines),
    )
    lines = lines[header_index:]
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
        while lines and not lines[-1].strip():
            lines.pop()
        if lines and lines[-1].strip() == "```":
            lines.pop()
    if not lines:
        return _issue("empty_table", "Supply a header and the available profiling rows.")

    table = _find_table(lines, name, duration)
    if isinstance(table, dict):
        return table
    style, headers, name_index, duration_index = table
    result = {"format": style, "columns": headers, "name_column": headers[name_index],
              "duration_column": headers[duration_index]}
    _, header_unit = _duration_header(headers[duration_index])
    source_unit = _UNITS.get(header_unit)
    if header_unit is not None and source_unit is None:
        return _issue("unsupported_unit", "Choose a duration column with a supported time unit.", **result,
                      header_unit=header_unit)
    if source_unit and requested_unit and source_unit != requested_unit:
        return _issue("unit_conflict", "Use the duration column's declared unit or omit unit.", **result,
                      header_unit=source_unit)
    source_unit = source_unit or requested_unit
    if source_unit is None:
        return _issue("missing_unit", "Specify the duration unit as s, ms, us or ns.", **result)

    coverage = dict(rows=0, valid_duration_rows=0, grouped_samples=0, missing_name_rows=0,
                    missing_duration_rows=0, invalid_duration_rows=0, malformed_rows=0)
    samples = defaultdict(list)
    group_rows = defaultdict(int)
    header_keys = [_key(column) for column in headers]
    for row in _records(style, lines[1:], len(headers)):
        coverage["rows"] += 1
        if row is None or len(row) != len(headers):
            coverage["malformed_rows"] += 1
            continue
        if [_key(cell) for cell in row] == header_keys:
            return _issue("repeated_header", "Supply one report table at a time.", **result)
        label = row[name_index].strip()
        missing_name = label.casefold() in _MISSING
        if missing_name:
            coverage["missing_name_rows"] += 1
        else:
            group_rows[label] += 1
        raw_value = row[duration_index].strip().casefold()
        if raw_value in _MISSING:
            coverage["missing_duration_rows"] += 1
            continue
        value = float(raw_value) if _NUMBER.fullmatch(raw_value) else math.nan
        if not math.isfinite(value) or value < 0:
            coverage["invalid_duration_rows"] += 1
            continue
        coverage["valid_duration_rows"] += 1
        if not missing_name:
            samples[label].append(value)
            coverage["grouped_samples"] += 1

    groups = [_group(label, group_rows[label], values) for label, values in samples.items()]
    groups.sort(key=lambda group: (-(math.inf if group["sum"] is None else group["sum"]), group["name"]))
    limitations = list(_LIMITATIONS)
    if any(group["sum"] is None for group in groups):
        limitations.append("A group sum exceeded the numeric range and is reported as null.")
    if not groups:
        limitations.append("The supplied rows contain no usable labeled duration samples.")
    if len(groups) < len(group_rows):
        limitations.append("Some labels have rows without any usable durations.")
    complete = len(limitations) == len(_LIMITATIONS) and coverage["rows"] == coverage["grouped_samples"]
    return {
        "status": "ok" if complete else "partial",
        **result,
        "unit": source_unit,
        "unit_source": "header" if header_unit is not None else "explicit",
        "coverage": coverage,
        "label_count": len(group_rows),
        "group_count": len(groups),
        "omitted_groups": max(0, len(groups) - limit),
        "groups": groups[:limit],
        "limitations": limitations,
    }
