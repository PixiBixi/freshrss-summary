"""A password change revokes every other session but keeps the current one."""

from unittest.mock import patch

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

import auth
from app import app
from tests.test_app_routes import authed_client_no_ratelimit, db_engine  # noqa: F401


async def test_password_change_revokes_other_sessions_keeps_current(
    authed_client_no_ratelimit,  # noqa: F811
    db_engine,  # noqa: F811
):
    a = authed_client_no_ratelimit
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as b:
        with patch("app.login_rate_limit", return_value=True):
            r = await b.post("/login", data={"username": "admin", "password": "testpass"})
        assert r.status_code == 303
        assert (await b.get("/api/feeds")).status_code == 200

        resp = await a.post(
            "/api/change-password",
            json={"current_password": "testpass", "new_password": "newpassword123"},
        )
        assert resp.status_code == 200
        assert (await a.get("/api/feeds")).status_code == 200
        assert (await b.get("/api/feeds")).status_code == 401


async def test_session_without_fingerprint_rejected(db_engine):  # noqa: F811
    from db import upsert_user

    await upsert_user("admin", auth.hash_password("testpass"))
    scope = {
        "type": "http",
        "headers": [],
        "session": {"authenticated": True, "username": "admin"},
    }
    with pytest.raises(HTTPException) as exc:
        await auth.require_auth(Request(scope))
    assert exc.value.status_code == 401
