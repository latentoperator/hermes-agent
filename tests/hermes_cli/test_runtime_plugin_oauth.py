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


def test_an_endpoint_bound_to_its_own_env_key_is_served(plugin_config, monkeypatch):
    """``OPENAI_BASE_URL`` binding ``OPENAI_API_KEY`` to the requested URL is a deliberate credential, not OpenRouter."""
    monkeypatch.setenv("OPENAI_BASE_URL", _URL)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-bound-key")
    runtime = rp.resolve_runtime_provider(requested=_PROVIDER, explicit_base_url=_URL, target_model=_MODEL)
    assert (runtime["base_url"], runtime["api_key"]) == (_URL, "fixture-bound-key")


def test_a_custom_base_url_proxy_with_its_host_key_is_served(plugin_config, monkeypatch):
    monkeypatch.setenv("CUSTOM_BASE_URL", "https://proxy.invalid/v1")
    monkeypatch.setenv("PROXY_API_KEY", "fixture-proxy-key")
    runtime = rp.resolve_runtime_provider(target_model=_MODEL)
    assert (runtime["base_url"], runtime["api_key"]) == ("https://proxy.invalid/v1", "fixture-proxy-key")


def test_an_openrouter_mirror_is_still_openrouter(plugin_config, monkeypatch):
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://mirror.invalid/v1")
    monkeypatch.setenv("MIRROR_API_KEY", "fixture-mirror-key")
    with pytest.raises(AuthError) as exc:
        rp.resolve_runtime_provider(target_model=_MODEL)
    assert exc.value.code == "missing_credentials"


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
