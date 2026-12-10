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
