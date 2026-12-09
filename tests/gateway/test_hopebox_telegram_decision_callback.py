"""Hopebox carry: Telegram ``decision:`` taps reach the Decision Cards handler without a bound card.

Decision Cards are mirrored to Telegram from the shared queue, not sent by this adapter's prompt
flow, and are often answered after Telegram stops including the message (or inside a DM topic,
which never includes it). Upstream v1.0.0 fails message-less prompt taps closed; ``decision:``
keeps routing to its handler, which authorizes the caller and resolves the card by id.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter

USER = 12345


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", str(USER))
    a = TelegramAdapter(PlatformConfig(enabled=True, token="t", extra={}))
    a._bot = AsyncMock()
    a._app = MagicMock()
    return a


def _tap(data, user=USER):
    query = AsyncMock(data=data, message=None, inline_message_id=None,
                      from_user=SimpleNamespace(id=user, first_name="Chris"))
    return SimpleNamespace(callback_query=query)


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def handle_action(card_id, action, **kwargs):
        calls.append((card_id, action, kwargs))
        return SimpleNamespace(), {"status": "recorded"}

    monkeypatch.setattr("gateway.decision_cards.handle_action", handle_action)
    return calls


@pytest.mark.asyncio
async def test_message_less_decision_tap_reaches_handler(adapter, recorded):
    await adapter._handle_callback_query(_tap("decision:dc_12345678:yes"), MagicMock())
    assert recorded and recorded[0][:2] == ("dc_12345678", "yes")
    assert recorded[0][2]["actor_platform"] == "telegram"
    assert recorded[0][2]["actor_id"] == str(USER)


@pytest.mark.asyncio
async def test_message_less_decision_tap_from_unlisted_user_is_refused(adapter, recorded):
    tap = _tap("decision:dc_12345678:yes", user=99999)
    await adapter._handle_callback_query(tap, MagicMock())
    assert recorded == []
    tap.callback_query.answer.assert_awaited()
