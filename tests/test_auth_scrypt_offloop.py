"""scrypt hash/verify must run in a worker thread, not on the event loop."""

import threading
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

import auth
from app import app, cache
from tests.test_app_routes import db_engine  # noqa: F401


async def test_login_verifies_in_worker_thread(db_engine):  # noqa: F811
    from db import upsert_user

    await upsert_user("admin", auth.hash_password("testpass"))
    seen: list[int] = []
    real = auth.verify_password

    def spy(plain, stored):
        seen.append(threading.get_ident())
        return real(plain, stored)

    cache.initialized = True
    try:
        with patch("app.verify_password", spy), patch("app.login_rate_limit", return_value=True):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.post("/login", data={"username": "admin", "password": "testpass"})
    finally:
        cache.initialized = False
    assert resp.status_code == 303
    assert seen
    assert seen[0] != threading.get_ident()
