"""/metrics accepts a bearer token (METRICS_TOKEN) or a session, else 401."""

from tests.test_app_routes import authed_client_no_ratelimit, client, db_engine  # noqa: F401


async def test_bearer_token_accepted(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("METRICS_TOKEN", "s3cret-token")
    resp = await client.get("/metrics", headers={"Authorization": "Bearer s3cret-token"})
    assert resp.status_code == 200


async def test_wrong_token_rejected(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("METRICS_TOKEN", "s3cret-token")
    resp = await client.get("/metrics", headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401


async def test_empty_bearer_rejected_when_no_token_configured(client, monkeypatch):  # noqa: F811
    monkeypatch.delenv("METRICS_TOKEN", raising=False)
    resp = await client.get("/metrics", headers={"Authorization": "Bearer "})
    assert resp.status_code == 401


async def test_no_credentials_rejected(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("METRICS_TOKEN", "s3cret-token")
    assert (await client.get("/metrics")).status_code == 401


async def test_session_still_works_with_token_configured(
    authed_client_no_ratelimit,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv("METRICS_TOKEN", "s3cret-token")
    assert (await authed_client_no_ratelimit.get("/metrics")).status_code == 200
