from fastapi.testclient import TestClient

from app import app, templates
from static_assets import IMMUTABLE_CACHE, static_version


def test_versioned_url_is_immutable_including_304():
    client = TestClient(app)
    response = client.get("/static/js/ui.js?v=abc")
    assert response.headers["cache-control"] == IMMUTABLE_CACHE
    cached = client.get(
        "/static/js/ui.js?v=abc", headers={"if-none-match": response.headers["etag"]}
    )
    assert cached.status_code == 304
    assert cached.headers["cache-control"] == IMMUTABLE_CACHE


def test_unversioned_or_missing_asset_has_no_long_cache():
    client = TestClient(app)
    assert "cache-control" not in client.get("/static/js/ui.js").headers
    assert "cache-control" not in client.get("/static/nope.js?v=abc").headers


def test_templates_reference_the_current_version():
    version = templates.env.globals["static_version"]
    assert f"/static/js/login.js?v={version}" in TestClient(app).get("/login").text


def test_version_changes_with_content(tmp_path):
    asset = tmp_path / "a.js"
    asset.write_text("1")
    before = static_version(tmp_path)
    asset.write_text("2")
    assert static_version(tmp_path) != before
