"""The webhook only acts on updates from the configured chat."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app import app
from telegram_digest import TelegramConfig
from tests.test_app_routes import client, db_engine  # noqa: F401


@pytest.fixture
def tg():
    app.state.tg_cfg = TelegramConfig("tok", "42", "sec")
    yield
    del app.state.tg_cfg


async def _post(client, chat_id):  # noqa: F811
    with (
        patch("app.send_digest", new=AsyncMock()) as sd,
        patch("app._all_articles_for_digest", new=AsyncMock(return_value=[])),
    ):
        resp = await client.post(
            "/telegram/webhook",
            json={"message": {"text": "/digest", "chat": {"id": chat_id}}},
            headers={"X-Telegram-Bot-Api-Secret-Token": "sec"},
        )
        await asyncio.sleep(0.05)
    return resp, sd


async def test_configured_chat_triggers_digest(client, tg):  # noqa: F811
    resp, sd = await _post(client, 42)
    assert resp.status_code == 200
    sd.assert_called_once()


async def test_other_chat_ignored_with_200(client, tg):  # noqa: F811
    resp, sd = await _post(client, 999)
    assert resp.status_code == 200
    sd.assert_not_called()
