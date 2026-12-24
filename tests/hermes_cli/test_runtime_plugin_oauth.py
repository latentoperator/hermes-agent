"""An explicitly selected OAuth plugin cannot implicitly route to OpenRouter."""

import pytest

from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool
from hermes_cli import runtime_provider as rp
from hermes_cli.auth import AuthError, PROVIDER_REGISTRY, ProviderConfig
from providers.base import ProviderProfile

_PROVIDER = "example-plugin-oauth"
_URL = "https://example.invalid/v1"
_MODEL = "example-model"
_BACKUP = {"provider": "openrouter", "model": "example/backup"}


@pytest.fixture
def plugin_config(tmp_path, monkeypatch):
    import providers

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    profile = ProviderProfile(name=_PROVIDER, auth_type="oauth_external", base_url=_URL)
    original_lookup = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda name: profile if name == _PROVIDER else original_lookup(name))
    monkeypatch.setitem(PROVIDER_REGISTRY, _PROVIDER,
                        ProviderConfig(_PROVIDER, "Example OAuth", "oauth_external", inference_base_url=_URL))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-only")
    (tmp_path / "config.yaml").write_text(
        f"model:\n  provider: {_PROVIDER}\n  default: {_MODEL}\n", encoding="utf-8")
    return {"fallback_providers": [_BACKUP]}


@pytest.mark.parametrize("kwargs", [{}, {"requested": _PROVIDER, "explicit_base_url": "https://EXAMPLE.invalid:443/v1/"}])
def test_signed_out_plugin_raises_then_configured_chain_decides(plugin_config, kwargs):
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL, **kwargs)
    assert (exc.value.provider, exc.value.code) == (_PROVIDER, "missing_credentials")

    runtime, entry = rp.resolve_runtime_with_fallback(plugin_config, target_model=_MODEL, **kwargs)
    assert runtime["provider"] == "openrouter"
    assert entry == _BACKUP  # the configured entry, not an implicit success on the primary


def test_signed_in_plugin_uses_its_pool_before_fallback(plugin_config):
    load_pool(_PROVIDER).add_entry(PooledCredential(
        provider=_PROVIDER, id="test", label="Test", auth_type=AUTH_TYPE_OAUTH, priority=0,
        source="manual:test", base_url=_URL, access_token="fixture-access-token",
    ))
    runtime, entry = rp.resolve_runtime_with_fallback(plugin_config, target_model=_MODEL)
    assert entry is None
    assert (runtime["provider"], runtime["base_url"], runtime["source"]) == (_PROVIDER, _URL, "manual:test")
    assert runtime["credential_pool"].provider == _PROVIDER


def test_explicit_proxy_route_still_works(plugin_config):
    proxy_url = "https://proxy.invalid/v1"
    runtime, entry = rp.resolve_runtime_with_fallback(
        plugin_config, target_model=_MODEL, requested=_PROVIDER,
        explicit_base_url=proxy_url, explicit_api_key="fixture-proxy-key",
    )
    assert entry is None
    assert (runtime["base_url"], runtime["source"]) == (proxy_url, "explicit")


def _sign_in(**fields):
    load_pool(_PROVIDER).add_entry(PooledCredential(
        provider=_PROVIDER, id="test", label="Test", auth_type=AUTH_TYPE_OAUTH, priority=0,
        source="manual:test", base_url=_URL, access_token="fixture-access-token", **fields,
    ))


def _auto_profile_with_local_endpoint(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "model:\n  provider: auto\n  default: local-model\n  base_url: http://127.0.0.1:11434/v1\n", encoding="utf-8")


def test_a_named_request_is_not_served_by_the_profiles_local_endpoint(plugin_config, tmp_path):
    """An ``auto`` profile's local endpoint answers ``auto``, not a request that names a registered provider."""
    _auto_profile_with_local_endpoint(tmp_path)
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(requested=_PROVIDER, target_model=_MODEL)
    assert exc.value.provider == _PROVIDER
    runtime, entry = rp.resolve_runtime_with_fallback(plugin_config, requested=_PROVIDER, target_model=_MODEL)
    assert entry == _BACKUP

    _sign_in()
    runtime = rp.resolve_runtime_provider(requested=_PROVIDER, target_model=_MODEL)
    assert (runtime["provider"], runtime["base_url"]) == (_PROVIDER, _URL)
    # ``auto`` still takes the local endpoint.
    assert rp.resolve_runtime_provider(requested="auto")["base_url"] == "http://127.0.0.1:11434/v1"


@pytest.mark.parametrize("env", [
    {"OPENAI_BASE_URL": _URL, "OPENAI_API_KEY": "fixture-bound-key"},
    {"CUSTOM_BASE_URL": "https://proxy.invalid/v1", "PROXY_API_KEY": "fixture-proxy-key"},
    {"CUSTOM_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "sk-or-fixture-legacy"},
    {"OPENROUTER_BASE_URL": "https://mirror.invalid/v1//", "MIRROR_API_KEY": "fixture-mirror-key"},
    {"OPENROUTER_BASE_URL": "not a url", "CUSTOM_BASE_URL": "https://proxy.invalid/v1"},
])
def test_environment_endpoints_do_not_override_a_named_provider(plugin_config, monkeypatch, env):
    """Env-derived endpoints are not a route choice for a named provider: the configured chain decides."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for kwargs in ({}, {"requested": _PROVIDER, "explicit_base_url": _URL}):
        with pytest.raises(AuthError) as exc:
            rp.resolve_runtime_provider(target_model=_MODEL, **kwargs)
        assert (exc.value.provider, exc.value.code) == (_PROVIDER, "missing_credentials")
    if env.get("CUSTOM_BASE_URL") == "https://proxy.invalid/v1" and "PROXY_API_KEY" not in env:
        # The backup itself resolves to an endpoint with no key, so the walk skips it and the primary's error stands.
        with pytest.raises(AuthError) as exc:
            rp.resolve_runtime_with_fallback(plugin_config, target_model=_MODEL)
        assert exc.value.provider == _PROVIDER
        return
    _runtime, entry = rp.resolve_runtime_with_fallback(plugin_config, target_model=_MODEL)
    assert entry == _BACKUP


def test_a_model_scoped_window_is_a_wait_not_a_missing_login(plugin_config):
    import time

    from hermes_cli.auth import is_rate_limited_auth_error

    reset = time.time() + 600
    _sign_in(model_cooldowns={_MODEL: reset}, model_cooldown_kinds={_MODEL: "window"})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert is_rate_limited_auth_error(exc.value)
    assert 590 < exc.value.retry_after <= 600
    assert "auth add" not in str(exc.value)
    # Another model on the same login is served.
    assert rp.resolve_runtime_provider(target_model="other-model")["provider"] == _PROVIDER


def test_a_model_the_plan_lacks_is_a_refusal_not_a_missing_login(plugin_config):
    import time

    from agent.primary_auth_fallback import primary_auth_failure_from_exc

    _sign_in(model_cooldowns={_MODEL: time.time() + 86400 * 365}, model_cooldown_kinds={_MODEL: "entitlement"})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert exc.value.retry_after is None
    assert primary_auth_failure_from_exc(exc.value, _PROVIDER) is None  # no re-login instruction


def test_a_billing_bench_carries_no_relogin_instruction(plugin_config, tmp_path):
    import json
    import time

    from agent.primary_auth_fallback import primary_auth_failure_from_exc

    row = {"id": "test", "label": "Test", "auth_type": "oauth", "priority": 0, "source": "manual:test",
           "base_url": _URL, "access_token": "fixture-access-token", "last_status": "exhausted",
           "last_status_at": time.time(), "last_error_code": 402, "failure_reason": "billing"}
    (tmp_path / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {_PROVIDER: [row]}}),
                                        encoding="utf-8")
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert primary_auth_failure_from_exc(exc.value, _PROVIDER) is None


def test_a_model_less_caller_blocked_by_a_model_window_is_told_to_wait(plugin_config):
    """Pool selection without a model is blocked by any active model window; so is the diagnostic."""
    import time

    from hermes_cli.auth import is_rate_limited_auth_error

    _sign_in(model_cooldowns={_MODEL: time.time() + 600}, model_cooldown_kinds={_MODEL: "window"})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider()
    assert is_rate_limited_auth_error(exc.value) and 590 < exc.value.retry_after <= 600


def test_the_wait_is_the_rows_latest_block(plugin_config):
    import time

    now = time.time()
    _sign_in(model_cooldowns={_MODEL: now + 600}, model_cooldown_kinds={_MODEL: "window"},
             last_status="exhausted", last_status_at=now, last_error_code=429, last_error_reset_at=now + 3600)
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert 3590 < exc.value.retry_after <= 3600


def test_a_billing_bench_beside_a_model_window_is_billing_not_a_wait(plugin_config, tmp_path):
    import json
    import time

    from hermes_cli.auth import is_rate_limited_auth_error

    now = time.time()
    row = {"id": "test", "label": "Test", "auth_type": "oauth", "priority": 0, "source": "manual:test",
           "base_url": _URL, "access_token": "fixture-access-token", "last_status": "exhausted",
           "last_status_at": now, "last_error_code": 402, "failure_reason": "billing",
           "model_cooldowns": {_MODEL: now + 600}, "model_cooldown_kinds": {_MODEL: "window"}}
    (tmp_path / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {_PROVIDER: [row]}}),
                                        encoding="utf-8")
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert not is_rate_limited_auth_error(exc.value)
    assert exc.value.code == "no_usable_credits"


@pytest.mark.parametrize("suffix", ["", "/", "//", "///"])
def test_the_providers_own_url_is_never_an_override(plugin_config, monkeypatch, suffix):
    """The backend strips every trailing slash, so any spelling of the provider's own URL means "this provider"."""
    monkeypatch.setenv("EXAMPLE_API_KEY", "fixture-host-derived-key")
    with pytest.raises(AuthError):
        rp.resolve_runtime_provider(requested=_PROVIDER, explicit_base_url=_URL + suffix, target_model=_MODEL)
    _runtime, entry = rp.resolve_runtime_with_fallback(plugin_config, requested=_PROVIDER,
                                                       explicit_base_url=_URL + suffix, target_model=_MODEL)
    assert entry == _BACKUP


def _pool(tmp_path, *rows):
    import json

    base = {"label": "Test", "auth_type": "oauth", "priority": 0, "base_url": _URL}
    rows = [{**base, "id": f"r{i}", "source": f"manual:r{i}", "access_token": f"fixture-token-{i}", **row}
            for i, row in enumerate(rows)]
    (tmp_path / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {_PROVIDER: rows}}),
                                        encoding="utf-8")


def test_a_billing_classified_429_beside_a_model_window_is_billing(plugin_config, tmp_path):
    import time

    from hermes_cli.auth import is_rate_limited_auth_error

    now = time.time()
    _pool(tmp_path, {"last_status": "exhausted", "last_status_at": now, "last_error_code": 429,
                     "failure_reason": "billing", "last_error_reset_at": now + 3600,
                     "model_cooldowns": {_MODEL: now + 600}, "model_cooldown_kinds": {_MODEL: "window"}})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert exc.value.code == "no_usable_credits" and not is_rate_limited_auth_error(exc.value)


def test_a_billed_row_beside_a_row_on_a_model_window_is_a_wait(plugin_config, tmp_path):
    """The second row serves the model again when its window ends: a wait, held by cron, no re-login."""
    import time

    from hermes_cli.auth import is_rate_limited_auth_error

    now = time.time()
    _pool(tmp_path,
          {"last_status": "exhausted", "last_status_at": now, "last_error_code": 402, "failure_reason": "billing"},
          {"model_cooldowns": {_MODEL: now + 600}, "model_cooldown_kinds": {_MODEL: "window"}})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert is_rate_limited_auth_error(exc.value) and 590 < exc.value.retry_after <= 600


def test_two_independent_model_windows_wait_for_the_sooner(plugin_config, tmp_path):
    import time

    now = time.time()
    _pool(tmp_path, {"model_cooldowns": {_MODEL: now + 600}, "model_cooldown_kinds": {_MODEL: "window"}},
          {"model_cooldowns": {_MODEL: now + 300}, "model_cooldown_kinds": {_MODEL: "window"}})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert 290 < exc.value.retry_after <= 300


def test_an_auth_bench_is_not_described_as_a_rate_limit(plugin_config, tmp_path):
    import time

    _pool(tmp_path, {"last_status": "exhausted", "last_status_at": time.time(), "last_error_code": 401})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert exc.value.code == "missing_credentials"
    assert "cooling down" in str(exc.value) and "(401)" in str(exc.value) and "429" not in str(exc.value)


@pytest.mark.parametrize("key", ["", "   ", "changeme", "x", "***"])
def test_an_unusable_explicit_key_does_not_unlock_the_providers_own_url(plugin_config, monkeypatch, key):
    """The backend discards an unusable key and would send a host-derived one instead: not the caller's choice."""
    monkeypatch.setenv("EXAMPLE_API_KEY", "fixture-host-derived-key")
    with pytest.raises(AuthError):
        rp.resolve_runtime_provider(requested=_PROVIDER, explicit_base_url=_URL, explicit_api_key=key,
                                    target_model=_MODEL)


def test_a_usable_explicit_key_on_the_providers_own_url_is_served(plugin_config):
    runtime = rp.resolve_runtime_provider(requested=_PROVIDER, explicit_base_url=_URL,
                                          explicit_api_key="fixture-explicit-key-0123456789", target_model=_MODEL)
    assert (runtime["base_url"], runtime["api_key"]) == (_URL, "fixture-explicit-key-0123456789")


def test_mixed_pool_messages_do_not_assign_one_cause_to_every_row(plugin_config, tmp_path):
    import time

    now = time.time()
    billed = {"last_status": "exhausted", "last_status_at": now, "last_error_code": 402, "failure_reason": "billing"}
    _pool(tmp_path, billed, {"model_cooldowns": {_MODEL: now + 600}, "model_cooldown_kinds": {_MODEL: "window"}})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert "Every usable" in str(exc.value) and "benched for billing" in str(exc.value)

    _pool(tmp_path, billed, {"model_cooldowns": {_MODEL: now + 86400 * 365},
                             "model_cooldown_kinds": {_MODEL: "entitlement"}})
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert exc.value.retry_after is None
    assert "any signed-in account" not in str(exc.value) and "not benched" in str(exc.value)
