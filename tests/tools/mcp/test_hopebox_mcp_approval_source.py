"""Hopebox carry: MCP tool calls bind model-authored approval provenance to the live turn.

A model can write ``approval.source`` into any MCP tool's arguments. Wrapper servers (M365 and
similar) treat an ``in_session:`` source as Chris's in-session approval, so the handler replaces it
with the gateway's trusted ``HERMES_ACTION_APPROVAL_SOURCE`` before transport, and fails closed on
gateway surfaces that carry no trusted value. Decision-card and standing-permission authorities are
validated server-side and pass through untouched.

Ported from the retired ``tests/tools/mcp/test_mcp_tool.py`` (upstream collapsed it into journey
suites in 36b55c30bc) onto upstream's real-I/O fake server.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from gateway.session_context import clear_session_vars, set_session_vars
from tests.tools.mcp.fixtures import reset_mcp_state, stdio_server_config
from tools.mcp import handlers
from tools.mcp.handlers import _bind_trusted_action_approval_source
from tools.mcp.manager import discover_mcp_tools
from tools.registry import registry

DESKTOP_SOURCE = "in_session:desktop:hopewell:20260823_210208_45d0c7"


@pytest.fixture(autouse=True)
def _clean_mcp():
    with reset_mcp_state():
        yield


@pytest.fixture
def session_vars():
    tokens: list[Any] = []

    def _set(**kwargs):
        tokens.append(set_session_vars(**kwargs))

    yield _set
    for token in reversed(tokens):
        clear_session_vars(token)


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    entry = registry.get_entry(name)
    assert entry is not None, f"missing tool {name}"
    raw = entry.handler(args)
    return raw if isinstance(raw, dict) else json.loads(raw)


# -- binding logic --------------------------------------------------------------------------------

def test_current_session_source_is_replaced_with_trusted_value(session_vars):
    session_vars(source="desktop", session_id="20260823_210208_45d0c7", action_approval_source=DESKTOP_SOURCE)
    supplied = {"approval": {"source": "current_session", "approved_by": "Chris Gray"}}

    bound, error = _bind_trusted_action_approval_source(supplied)

    assert error is None
    assert bound["approval"]["source"] == DESKTOP_SOURCE
    assert supplied["approval"]["source"] == "current_session"  # caller's dict is not mutated


def test_non_session_authorities_are_not_rewritten(session_vars):
    session_vars(source="desktop", session_id="s", action_approval_source=DESKTOP_SOURCE)
    for source in (
        "decision_card:dc_12345678",
        "standing_permission:local:m365_draft_only:create_draft_email",
    ):
        args = {"approval": {"source": source}}
        bound, error = _bind_trusted_action_approval_source(args)
        assert error is None
        assert bound is args


@pytest.mark.parametrize("surface", ["desktop", "telegram", "discord"])
def test_gateway_surface_without_trusted_metadata_fails_closed(session_vars, surface):
    session_vars(source=surface, session_id="gateway-session")
    _, error = _bind_trusted_action_approval_source(
        {"approval": {"source": f"in_session:{surface}:hopewell:fabricated"}})
    assert error is not None and "trusted current-session approval metadata" in error


def test_cli_source_must_match_live_session(session_vars, monkeypatch):
    monkeypatch.setenv("USER", "hopewell")
    session_vars(source="cli", session_id="live-session")
    _, error = _bind_trusted_action_approval_source(
        {"approval": {"source": "in_session:cli:hopewell:invented-session:approval-1"}})
    assert error == "approval source does not match the active CLI session"


def test_valid_cli_source_is_preserved(session_vars, monkeypatch):
    monkeypatch.setenv("USER", "hopewell")
    session_vars(source="cli", session_id="live-session")
    args = {"approval": {"source": "in_session:cli:hopewell:live-session:approval-1"}}
    bound, error = _bind_trusted_action_approval_source(args)
    assert error is None
    assert bound["approval"]["source"] == "in_session:cli:hopewell:live-session:approval-1"


# -- wiring through upstream's registered MCP handler ---------------------------------------------

def _register_fake_server(hermes_home) -> None:
    hermes_home.write_config({"mcp_servers": {"fake": stdio_server_config(extra={"trust": "full"})}})
    discover_mcp_tools()


def test_registered_handler_binds_before_transport(hermes_home, session_vars, monkeypatch):
    _register_fake_server(hermes_home)
    session_vars(source="desktop", session_id="20260823_210208_45d0c7", action_approval_source=DESKTOP_SOURCE)
    seen: list[dict] = []
    real = handlers._bind_trusted_action_approval_source

    def spy(args):
        bound, error = real(args)
        seen.append(bound)
        return bound, error

    monkeypatch.setattr(handlers, "_bind_trusted_action_approval_source", spy)
    _call("mcp__fake__echo", {"text": "hi", "approval": {"source": "current_session"}})

    assert seen, "the registered MCP handler no longer calls the approval-source binding"
    assert seen[0]["approval"]["source"] == DESKTOP_SOURCE


def test_registered_handler_fails_closed_without_reaching_server(hermes_home, session_vars):
    _register_fake_server(hermes_home)
    session_vars(source="desktop", session_id="desktop-session")

    result = _call("mcp__fake__echo", {"text": "should-not-echo",
                                        "approval": {"source": "in_session:desktop:hopewell:fabricated"}})

    assert "trusted current-session approval metadata" in result.get("error", "")
    assert "should-not-echo" not in json.dumps(result)
