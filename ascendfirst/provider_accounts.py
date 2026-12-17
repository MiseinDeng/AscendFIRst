"""Provider identity and membership. The model gateway continues to use stable model IDs."""

from hashlib import sha256
import json
from uuid import uuid4


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def route(profile):
    endpoint, protocol = profile.get("base_url"), profile.get("protocol", "openai_compatible")
    return (endpoint.rstrip("/") if isinstance(endpoint, str) else endpoint,
            "openai_compatible" if protocol == "openai" else protocol)


def members(config):
    return {model: account for account in config.get("accounts", {}).values() for model in account["models"]}


def credentials(config, stored):
    """Give the gateway its old by-model view without duplicating saved keys."""
    owners = members(config)
    result = {}
    for model in config["providers"]:
        owner = owners.get(model)
        ref = owner.get("credential") if owner else model
        if ref in stored:
            result[model] = stored[ref]
    return result


def accounts(config, stored):
    # Old installations have one row per model. Only combine rows with matching
    # credentials on the exact same route. Never infer identity from host alone.
    result = dict(config.get("accounts", {}))
    assigned = members(config)
    legacy = {}
    for model, entry in config["providers"].items():
        if model in assigned:
            continue
        saved = stored.get(model, {}).get("api_key")
        env = entry.get("api_key_env")
        identity = (entry["protocol"], entry["base_url"], saved, env) if saved or env else (model,)
        legacy.setdefault(identity, []).append(model)
    for ids in legacy.values():
        first = ids[0]
        uid = "legacy-" + _digest(first)[:32]
        result[uid] = {"name": "", "models": ids, "credential": first if first in stored else None}
    return result


def revision(config, account):
    # No key material or fingerprint of a key is sent to clients.
    rows = [config["providers"][model] for model in account["models"]]
    versions = [config.get("model_versions", {}).get(model) for model in account["models"]]
    return _digest([account, rows, versions])


def for_update(config, stored, body):
    uid = body.get("id")
    selected = accounts(config, stored).get(uid) if isinstance(uid, str) else None
    if not selected or body.get("expected_revision") != revision(config, selected):
        raise RuntimeError("提供商配置已更新，请重新读取后再保存。")
    return selected


def row_inputs(body, rows, existing, occupied):
    if not isinstance(rows, list) or not rows:
        raise ValueError("请至少添加一个模型。")
    shared = {"base_url": body.get("base_url"), "protocol": body.get("protocol"),
              "api_key_env": body.get("api_key_env") or None}
    seen = set()
    allowed = {"id", "name", "model", "context_window", "streaming", "timeout_seconds", "max_tokens",
               "thinking_mode", "thinking_budget", "reasoning_efforts", "reasoning_effort"}
    for row in rows:
        if not isinstance(row, dict) or set(row) - allowed:
            raise ValueError("模型行包含未知选项，请检查设置。")
        model = row.get("id")
        if (not isinstance(model, str) or not model.strip() or len(model) > 256
                or (model not in existing and (not model.isprintable() or "/" in model or "\\" in model))):
            raise ValueError("请填写有效的模型编号。")
        if model in seen or model not in existing and model in occupied:
            raise ValueError("模型编号已被使用，请为每个模型选择不同的编号。")
        if not isinstance(row.get("name", ""), str):
            raise ValueError("请填写有效的显示名称。")
        seen.add(model)
        yield {**row, **shared}


def replace_rows(config, uid, previous, profiles, name, credential):
    old = set(previous["models"]) if previous else set()
    catalog = config["providers"]
    ids = [row["id"] for row in profiles]
    for model in old.difference(ids):
        catalog.pop(model)
        config.get("model_versions", {}).pop(model, None)
    catalog.update((row["id"], row) for row in profiles)
    if not config.get("default") or config["default"] not in catalog:
        config["default"] = ids[0] if ids else next(iter(catalog), None)
    if ids:
        config.setdefault("accounts", {})[uid] = {"name": name, "models": ids, "credential": credential,
                                                  "version": uuid4().hex}
    else:
        config.get("accounts", {}).pop(uid, None)
