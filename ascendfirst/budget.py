"""One execution grant. Time and explicitly supplied quantity limits are cumulative."""

from datetime import datetime, timezone
from math import isfinite


PER_CYCLE = {"max_model_calls_per_cycle", "max_repairs_per_cycle"}
ORDINARY_LIMITS = {"max_cycles": None, "max_evals": None}
TOTALS = {"max_cycles", "max_evals", "max_physical_runs", "max_model_calls", "max_seconds"}
DEFAULT_PAIRS = 3


def physical_limit(evals, pairs):
    """One initial observation, then a single run or both arms of each pair."""
    return 1 + (evals - 1) * max(1, 2 * pairs) if evals else 0


def pair_capacity(configured, criteria):
    """A relative objective can require the evaluator's default baseline comparison."""
    return configured or (DEFAULT_PAIRS if any(term.get("op") == "improve_percent"
                                               for term in criteria.values()) else 0)


def timed(limits):
    return "max_seconds" in limits or "deadline_at" in limits


def execution_budget(request, *, pairs=0, defaults=None, continuous=False):
    if not isinstance(request, dict):
        raise ValueError("A ticket budget must be an object")
    unknown = request.keys() - TOTALS - PER_CYCLE - {"deadline_at"}
    if unknown:
        raise ValueError("Unsupported ticket budget fields: " + ", ".join(sorted(unknown)))
    limits = {}
    ordinary = not continuous and not timed(request)
    for key, value in (defaults or {}).items():
        if value is not None and (key in PER_CYCLE or ordinary and key in ORDINARY_LIMITS):
            limits[key] = value
    limits.update(request)
    for name, value in limits.items():
        if name in {"max_seconds", "deadline_at"}:
            if type(value) not in (int, float) or not isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number of seconds")
            # The deadline must be representable by the clock used in the public receipt.
            try:
                datetime.fromtimestamp(value + (datetime.now(timezone.utc).timestamp()
                                                 if name == "max_seconds" else 0), timezone.utc)
            except (OverflowError, OSError, ValueError):
                raise ValueError(f"{name} is outside the supported clock range") from None
        elif type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a nonnegative integer")
    if "max_evals" in limits:
        limits.setdefault("max_physical_runs", physical_limit(limits["max_evals"], pairs))
    return limits


def fits(requested, cap, *, extended=False):
    """A quantity limit can narrow an open allowance, never remove an explicit bound."""
    if (cap.keys() & (TOTALS | PER_CYCLE | {"deadline_at"})) - requested.keys():
        return False
    optional = PER_CYCLE | (TOTALS | {"deadline_at"} if extended else TOTALS - {"max_seconds"})
    return all(v <= cap[k] if k in cap else k in optional for k, v in requested.items())


def allowance(defaults, policy, request):
    """Duration is an opt-in alternative to the short grant on the same turn."""
    cap = {**defaults, **policy}
    if not timed(request):
        cap.pop("max_seconds", None)
        cap.pop("deadline_at", None)
    return cap


def budget_ceiling(contract, policy, *, pairs=0):
    """Keep every explicit limit when workspace and project scopes overlap."""
    keys = (contract.keys() | policy.keys()) & (TOTALS | PER_CYCLE | {"deadline_at"})
    limits = {key: min(source[key] for source in (contract, policy) if key in source) for key in keys}
    if "max_evals" in limits:
        limits.setdefault("max_physical_runs", physical_limit(limits["max_evals"], pairs))
    return limits


def limit_reached(limits, key, used):
    return key in limits and used >= limits[key]


def evaluation_shortfall(budget, evaluations, runs, planned_runs):
    requested = {"max_evals": evaluations + 1, "max_physical_runs": runs + planned_runs}
    return {key: total - budget[key] for key, total in requested.items() if key in budget and total > budget[key]}


def remaining_budget(cap, issued):
    """Subtract whole allocations. A paused ticket still owns its unused capacity."""
    available = dict(cap)
    for grant in issued:
        for key in TOTALS & available.keys():
            # Switching modes cannot create fresh authority for an unbounded counter.
            available[key] = max(0, available[key] - grant.get(key, available[key]))
    return available
