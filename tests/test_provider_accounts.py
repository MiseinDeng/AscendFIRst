"""Provider account HTTP and prepared-request checks in a disposable workspace."""

import json
import os
from unittest.mock import patch

from ascendfirst.providers import select_effort

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


PROVIDERS = "/api/model-providers"
ENDPOINT = "https://provider.invalid/v1"
FIRST_KEY = "fixture-provider-key-41"
SECOND_KEY = "fixture-provider-key-92"
MESSAGE = [{"role": "user", "content": "Check the selected model."}]


class ProviderAccountTests(WorkspaceCase):
    def body(self, *rows, **changes):
        return {
            "name": "Fixture service",
            "base_url": ENDPOINT,
            "protocol": "openai_compatible",
            "models": [{"id": row, "model": "wire-" + row} if isinstance(row, str) else row for row in rows],
            **changes,
        }

    def update(self, provider, *rows, status=200, **changes):
        shared = {key: provider[key] for key in ("id", "name", "base_url", "protocol", "api_key_env")}
        payload = self.body(*rows, **shared, expected_revision=provider["revision"])
        return self.request("POST", PROVIDERS, {**payload, **changes}, status=status)

    def accounts(self):
        return self.request("GET", PROVIDERS)["providers"]

    def stored_keys(self):
        path = self.root / "state" / "model-secrets.json"
        return [row["api_key"] for row in json.loads(path.read_text(encoding="utf-8")).values()] if path.exists() else []

    def snapshot(self):
        return self.accounts(), self.request("GET", "/api/models"), self.stored_keys()

    def gateway_key(self, model):
        # Exercise the normal registry lookup and dispatch without a model endpoint.
        with patch("ascendfirst.providers._request", return_value={"data": []}) as dispatch:
            self.runtime.providers.list_models({"id": model})
        dispatch.assert_called_once()
        return dispatch.call_args.args[1]

    def wire(self, model, effort=None):
        return self.runtime.providers.prepare("main_chat", select_effort(model, effort), MESSAGE).wire_payload

    def test_one_saved_credential_can_serve_several_models_without_merging_distinct_keys(self):
        self.request("PUT", "/api/settings/advanced", {
            "expected_version": 0, "model_timeout": 71, "protocol_compatibility": "legacy",
        })
        first = self.request("POST", PROVIDERS, self.body(
            "alpha", {"id": "beta", "model": "wire-beta", "timeout_seconds": 35, "max_tokens": 8192}, api_key=FIRST_KEY,
        ))
        self.assertIs(first["api_key_stored"], True)
        self.assertEqual(self.stored_keys(), [FIRST_KEY])
        self.assertNotIn(FIRST_KEY, json.dumps(first))
        self.assertEqual([(row["id"], row["timeout_seconds"]) for row in first["models"]], [("alpha", 71), ("beta", 35)])
        for model in ("alpha", "beta"):
            self.assertEqual(self.gateway_key(model), FIRST_KEY)
            self.assertNotIn("max_completion_tokens", self.wire(model))
        self.assertNotIn("max_tokens", self.wire("alpha"))
        self.assertEqual(self.wire("beta")["max_tokens"], 8192)

        second = self.request("POST", PROVIDERS, self.body("gamma", api_key=SECOND_KEY))
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.gateway_key("gamma"), SECOND_KEY)
        self.assertCountEqual(self.stored_keys(), [FIRST_KEY, SECOND_KEY])
        snapshot = self.snapshot()
        self.request("POST", PROVIDERS, self.body("another", api_key=FIRST_KEY), status=400)
        self.assertEqual(self.snapshot(), snapshot)

    def test_legacy_rows_migrate_together_without_changing_model_ids_or_default(self):
        for model in ("legacy/older", "legacy-current"):
            self.request("POST", "/api/models", {
                "id": model, "model": model, "base_url": ENDPOINT, "api_key": FIRST_KEY,
                "reasoning_effort": "Vendor.High",
            })
        self.request("POST", "/api/models/default", {"id": "legacy-current"})
        self.assertEqual(self.stored_keys(), [FIRST_KEY, FIRST_KEY])
        legacy, = self.accounts()
        migrated = self.update(legacy, "legacy/older", "legacy-current", "new-model")
        self.assertEqual([row["id"] for row in migrated["models"]], ["legacy/older", "legacy-current", "new-model"])
        self.assertEqual([row["id"] for row in migrated["models"] if row["default"]], ["legacy-current"])
        self.assertEqual(self.stored_keys(), [FIRST_KEY])
        self.assertEqual(self.gateway_key("legacy/older"), FIRST_KEY)
        self.assertEqual(self.gateway_key("new-model"), FIRST_KEY)
        self.assertEqual(self.wire("legacy-current")["reasoning_effort"], "Vendor.High")
        self.assertEqual(self.accounts(), [migrated])

    def test_new_endpoint_cannot_reuse_a_saved_key_and_environment_key_is_not_saved(self):
        provider = self.request("POST", PROVIDERS, self.body("alpha", "beta", api_key=FIRST_KEY))
        next_endpoint = "https://other.invalid/v1"
        before = self.snapshot()
        self.update(provider, "alpha", "beta", base_url=next_endpoint, status=400)
        self.assertEqual(self.snapshot(), before)
        cleared = self.update(provider, "alpha", "beta", base_url=next_endpoint, clear_api_key=True)
        self.assertEqual(cleared["base_url"], next_endpoint)
        self.assertFalse(cleared["api_key_stored"])
        self.assertFalse(cleared["api_key_configured"])
        self.assertEqual(self.stored_keys(), [])
        self.assertIsNone(self.gateway_key("alpha"))

        var = "ASCENDFIRST_PROVIDER_ACCOUNT_TEST_KEY"
        env_key = "fixture-environment-provider-key"
        with patch.dict(os.environ, {var: env_key}):
            configured = self.update(cleared, "alpha", "beta", api_key_env=var)
            self.assertIs(configured["api_key_configured"], True)
            self.assertIs(configured["api_key_stored"], False)
            self.assertNotIn(env_key, json.dumps(configured))
            self.assertEqual(self.gateway_key("alpha"), env_key)
            self.assertEqual(self.gateway_key("beta"), env_key)
            self.assertEqual(self.stored_keys(), [])
        with patch.dict(os.environ):
            os.environ.pop(var, None)
            self.assertFalse(self.accounts()[0]["api_key_configured"])
            self.assertIsNone(self.gateway_key("beta"))

    def test_model_route_change_rejects_an_old_env_reference_or_an_alias_with_the_same_value(self):
        old, alias, replacement = ("ASCENDFIRST_TEST_OLD_ENV", "ASCENDFIRST_TEST_ENV_ALIAS", "ASCENDFIRST_TEST_NEW_ENV")
        profile = {"id": "alpha", "model": "wire-alpha", "base_url": ENDPOINT, "api_key_env": old}
        with patch.dict(os.environ, {old: FIRST_KEY, alias: FIRST_KEY, replacement: SECOND_KEY}):
            self.request("POST", "/api/models", profile)
            self.request("POST", "/api/models", {"id": "alpha", "base_url": ENDPOINT + "/", "protocol": "openai"})
            self.assertEqual(self.gateway_key("alpha"), FIRST_KEY)
            before = self.snapshot()
            new_endpoint = {"id": "alpha", "base_url": "https://other.invalid/v1"}
            for change in (new_endpoint, {**new_endpoint, "api_key_env": alias}, {"id": "alpha", "protocol": "anthropic"}):
                self.request("POST", "/api/models", change, status=400)
            with patch.dict(os.environ):
                os.environ.pop(old)
                self.request("POST", "/api/models", new_endpoint, status=400)
            self.assertEqual(self.snapshot(), before)
            self.request("POST", "/api/models", {**new_endpoint, "api_key_env": replacement})
            self.assertEqual(self.gateway_key("alpha"), SECOND_KEY)
            self.assertEqual(self.stored_keys(), [])

    def test_replacing_every_model_cannot_move_the_provider_env_to_another_route(self):
        old, alias = "ASCENDFIRST_TEST_PROVIDER_ENV", "ASCENDFIRST_TEST_PROVIDER_ALIAS"
        next_endpoint = "https://other.invalid/v1"
        with patch.dict(os.environ, {old: FIRST_KEY, alias: FIRST_KEY}):
            provider = self.request("POST", PROVIDERS, self.body("alpha", "beta", api_key_env=old))
            before = self.snapshot()
            for changes in ({}, {"api_key_env": alias}, {"api_key": SECOND_KEY}):
                self.update(provider, "gamma", base_url=next_endpoint, status=400, **changes)
            self.assertEqual(self.snapshot(), before)
            updated = self.update(provider, "gamma", base_url=next_endpoint, api_key_env=None, api_key=SECOND_KEY)
            self.assertIsNone(updated["api_key_env"])
            self.assertEqual(self.gateway_key("gamma"), SECOND_KEY)
            self.assertEqual(self.stored_keys(), [SECOND_KEY])

    def test_probes_block_old_env_on_route_change_and_do_not_inherit_an_implicit_profile(self):
        old = "ASCENDFIRST_TEST_PROBE_ENV"
        with patch.dict(os.environ, {old: FIRST_KEY}):
            self.request("POST", "/api/models", {
                "id": "alpha", "model": "wire-alpha", "base_url": ENDPOINT, "api_key_env": old,
            })
            self.request("POST", "/api/models", {
                "id": "connection-test", "model": "legacy-probe", "base_url": ENDPOINT, "api_key": SECOND_KEY,
            })
            probe = {"base_url": "https://other.invalid/v1", "model": "explicit-probe"}
            reply = {"choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]}
            with patch("ascendfirst.providers._request", side_effect=[{"data": []}, reply]) as dispatch:
                for operation in ("discover", "test"):
                    self.request("POST", f"/api/models/{operation}", {**probe, "id": "alpha"}, status=400)
                dispatch.assert_not_called()
                self.request("POST", "/api/models/discover", {"base_url": ENDPOINT})
                profile, key = dispatch.call_args.args[:2]
                self.assertIsNone(key)
                self.assertNotIn("model", profile)
                self.request("POST", "/api/models/test", {**probe, "api_key": FIRST_KEY})
                profile, key = dispatch.call_args.args[:2]
                self.assertEqual(profile["model"], "explicit-probe")
                self.assertEqual(key, FIRST_KEY)
            self.assertEqual(self.gateway_key("connection-test"), SECOND_KEY)

    def test_invalid_row_and_stale_revision_leave_the_whole_provider_unchanged(self):
        provider = self.request("POST", PROVIDERS, self.body("alpha", "beta", api_key=FIRST_KEY))
        before = self.snapshot()
        self.update(provider, "alpha", {"id": "beta", "model": "wire-beta", "timeout_seconds": 0},
                    api_key=SECOND_KEY, status=400)
        self.assertEqual(self.snapshot(), before)
        current = self.update(provider, "alpha", "replacement", api_key=SECOND_KEY)
        self.assertEqual([row["id"] for row in current["models"]], ["alpha", "replacement"])
        self.assertEqual(self.stored_keys(), [SECOND_KEY])
        changed = self.snapshot()
        self.update(provider, "alpha", "beta", status=409)
        self.request("POST", PROVIDERS + "/delete", {
            "id": provider["id"], "expected_revision": provider["revision"],
        }, status=409)
        self.assertEqual(self.snapshot(), changed)
        self.assertEqual(self.request("POST", PROVIDERS + "/delete", {
            "id": current["id"], "expected_revision": current["revision"],
        }), {"deleted": True})
        self.assertEqual(self.snapshot(), ([], {"models": [], "model_selection": {}}, []))

    def test_effort_selection_shapes_both_protocols_without_changing_the_saved_default(self):
        provider = self.request("POST", PROVIDERS, self.body({
            "id": "alpha", "model": "wire-alpha", "reasoning_efforts": ["low", "Vendor.High"], "reasoning_effort": "low",
        }))
        self.request("POST", PROVIDERS, self.body({
            "id": "beta", "model": "wire-beta", "reasoning_efforts": ["medium", "xhigh"], "reasoning_effort": "medium",
        }, protocol="anthropic"))
        self.assertEqual(self.wire("alpha", "Vendor.High")["reasoning_effort"], "Vendor.High")
        self.assertNotIn("output_config", self.wire("alpha", "Vendor.High"))
        self.assertEqual(self.wire("beta", "xhigh")["output_config"], {"effort": "xhigh"})
        self.assertNotIn("reasoning_effort", self.wire("beta", "xhigh"))
        self.assertEqual(self.wire("alpha")["reasoning_effort"], "low")
        self.assertEqual(self.wire("beta")["output_config"], {"effort": "medium"})
        registry = self.runtime.providers
        revision = registry.profile_revision(select_effort("alpha", "Vendor.High"))
        self.assertNotEqual(revision, registry.profile_revision("alpha"))
        self.assertEqual(self.wire(revision)["reasoning_effort"], "Vendor.High")
        with self.assertRaisesRegex(ValueError, "没有启用"):
            self.wire("alpha", "vendor.high")

        before = self.snapshot()
        for choices, default in ((["-bad"], None), (["high", "high"], None), (["low"], "high"),
                                 ([f"custom-{index}" for index in range(17)], None)):
            with self.subTest(choices=choices, default=default):
                self.update(provider, {
                    "id": "alpha", "model": "wire-alpha", "reasoning_efforts": choices, "reasoning_effort": default,
                }, status=400)
        self.assertEqual(self.snapshot(), before)
        switched = self.update(provider, "alpha", protocol="anthropic")
        self.assertNotIn("reasoning_efforts", switched["models"][0])
        self.assertNotIn("reasoning_effort", switched["models"][0])
        self.assertNotIn("output_config", self.wire("alpha"))
