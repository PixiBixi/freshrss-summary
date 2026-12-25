"""Regressions for leaks and input validation: token in logs, public error text, bad payloads."""

import logging
from unittest.mock import patch

import httpx
import pytest

import telegram_digest
from app import app, cache
from logging_config import LOGGING_CONFIG
from refresh_service import error_event
from telegram_digest import TelegramConfig
from tests.test_app_routes import (  # noqa: F401
    _ARTICLE,
    authed_client_no_ratelimit,
    client,
    db_engine,
)

_TOKEN = "123456:SECRET-TOKEN"


def _refused(request):
    raise httpx.ConnectError(f"cannot reach {request.url}", request=request)


@pytest.mark.parametrize(
    ("handler", "expected"),
    [(lambda r: httpx.Response(401), "HTTPStatusError (HTTP 401)"), (_refused, "ConnectError")],
)
async def test_failed_telegram_calls_keep_token_out_of_logs(caplog, handler, expected):
    caplog.set_level(logging.INFO)
    for name in ("httpx", "httpcore"):
        caplog.set_level(LOGGING_CONFIG["loggers"][name]["level"], logger=name)
    real_client = httpx.AsyncClient

    def client_factory(**kw):
        return real_client(transport=httpx.MockTransport(handler), **kw)

    tg = TelegramConfig(_TOKEN, "42", "sec")
    due = [{"article_id": "a", "title": "t", "url": "https://example.com", "chat_id": "42"}]
    with patch.object(telegram_digest.httpx, "AsyncClient", client_factory):
        await telegram_digest.send_digest(tg, [])
        await telegram_digest.send_snooze_reminders(tg, due)
        await telegram_digest.register_webhook(tg, "https://summary.example.com")

    assert caplog.text.count(expected) == 3
    assert _TOKEN not in caplog.text


def test_long_title_stays_under_telegram_limit():
    assert len(telegram_digest._title("x" * 10_000)) == 200


def test_error_event_hides_internal_urls():
    event = error_event(httpx.ConnectError("http://freshrss.internal/api"))
    assert event["message"] == event["_cache_error"] == "ConnectError"


def test_error_event_keeps_user_facing_config_message(monkeypatch, tmp_path):
    import config

    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "absent.yaml")
    for var in ("FRESHRSS_URL", "FRESHRSS_USERNAME", "FRESHRSS_API_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(RuntimeError) as excinfo:
        config.load_config()
    assert error_event(excinfo.value)["message"].startswith("RuntimeError: Missing FreshRSS config")


async def test_health_hides_db_error(client):  # noqa: F811
    with patch("app.get_engine", side_effect=RuntimeError("postgres://u:pw@db/x")):
        resp = await client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["db"] == "error"


@pytest.mark.parametrize(
    "payload",
    [
        {"topics": {"SRE": "oops"}},
        {"topics": {"SRE": {"weight": "heavy", "keywords": []}}},
        {"topics": {"SRE": {"weight": 1000, "keywords": []}}},
        {"topics": {"SRE": {"keywords": "sre"}}},
        {"topics": {"SRE": {"keywords": [1]}}},
        {"topics": {"": {"keywords": []}}},
        {"topics": {}, "feed_weights": {"Feed": 0.0}},
    ],
)
async def test_put_scoring_rejects_bad_payload(authed_client_no_ratelimit, payload):  # noqa: F811
    resp = await authed_client_no_ratelimit.put("/api/config/scoring", json=payload)
    assert resp.status_code == 422


async def test_put_scoring_defaults_weight(authed_client_no_ratelimit):  # noqa: F811
    keywords = [f"kw{i}" for i in range(500)]
    resp = await authed_client_no_ratelimit.put(
        "/api/config/scoring", json={"topics": {"SRE": {"keywords": keywords}}}
    )
    assert resp.status_code == 200
    stored = (await authed_client_no_ratelimit.get("/api/config/scoring")).json()["topics"]
    assert stored == {"SRE": {"weight": 1.0, "keywords": keywords}}


@pytest.mark.parametrize("body", ["[1]", '"text"', "3", "null", "", "{"])
async def test_webhook_ignores_non_object_body(client, body):  # noqa: F811
    app.state.tg_cfg = TelegramConfig("tok", "42", "sec")
    try:
        resp = await client.post(
            "/telegram/webhook",
            content=body,
            headers={"X-Telegram-Bot-Api-Secret-Token": "sec"},
        )
    finally:
        del app.state.tg_cfg
    assert resp.status_code == 200
    assert resp.json() == {}


async def test_unknown_user_still_runs_scrypt(client):  # noqa: F811
    with (
        patch("app.login_rate_limit", return_value=True),
        patch("app.verify_password", return_value=True) as verify,
    ):
        resp = await client.post("/login", data={"username": "ghost", "password": "x"})
    assert resp.status_code == 401
    verify.assert_called_once()


async def test_articles_stay_score_ordered_after_populate_and_restore(client):  # noqa: F811
    low = dict(_ARTICLE, id="low", score=1.0)
    high = dict(_ARTICLE, id="high", score=9.0)
    mid = dict(_ARTICLE, id="mid", score=5.0)
    cache.populate([low, high], None, 2)
    cache.restore([mid])
    try:
        resp = await client.get("/api/articles")
    finally:
        cache.articles = []
    assert [a["id"] for a in resp.json()["articles"]] == ["high", "mid", "low"]
