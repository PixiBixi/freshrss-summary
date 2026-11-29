"""Config loading: tolerance to sections left empty in config.yaml."""

import shutil
from pathlib import Path

import pytest

import config as config_module
from config import load_config, load_raw_config, session_https_only

_EXAMPLE = Path(__file__).parent.parent / "config.example.yaml"


@pytest.fixture
def config_path(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)
    for var in ("DATABASE_URL", "SESSION_HTTPS_ONLY", "TELEGRAM_BOT_TOKEN", "FETCH_MAX_UNREAD_IDS"):
        monkeypatch.delenv(var, raising=False)
    return path


def test_max_unread_ids_env_override(config_path, monkeypatch):
    config_path.write_text(
        "freshrss:\n  url: http://x\n  username: u\n  api_password: p\n"
        "fetch:\n  max_unread_ids: 1000\n"
    )
    assert load_config()["fetch"]["max_unread_ids"] == 1000
    monkeypatch.setenv("FETCH_MAX_UNREAD_IDS", "80000")
    assert load_config()["fetch"]["max_unread_ids"] == 80_000


def test_example_config_loads(config_path):
    shutil.copy(_EXAMPLE, config_path)

    cfg = load_config()

    # `database:` holds only comments in the example, which YAML reads as null.
    assert cfg["database"] == {}
    assert cfg.get("database", {}).get("url") is None


def test_null_sections_become_empty_dicts(config_path, monkeypatch):
    config_path.write_text(
        "freshrss:\n  url: http://x\n  username: u\n  api_password: p\n"
        "database:\nserver:\nscheduler:\ntelegram:\nscoring:\nfetch:\nauth:\ntopics:\n"
    )
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///x.db")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")

    cfg = load_config()

    assert cfg["database"] == {"url": "sqlite+aiosqlite:///x.db"}
    assert cfg["telegram"] == {"bot_token": "tok"}
    for section in ("server", "scheduler", "scoring", "fetch", "auth", "topics"):
        assert cfg[section] == {}, section  # type: ignore[literal-required]


def test_null_freshrss_section_reports_missing_fields(config_path):
    config_path.write_text("freshrss:\n")

    with pytest.raises(RuntimeError, match="Missing FreshRSS config"):
        load_config()


def test_raw_config_tolerates_null_sections(config_path):
    config_path.write_text("server:\nauth:\n")

    assert load_raw_config() == {"server": {}, "auth": {}}
    assert session_https_only() is False
    assert config_module.get_secret_key_from_config() is None


def test_get_config_loads_once_and_warns_once(config_path, monkeypatch, caplog):
    for var, value in (("FRESHRSS_URL", "http://x"), ("FRESHRSS_USERNAME", "u")):
        monkeypatch.setenv(var, value)
    monkeypatch.setenv("FRESHRSS_API_PASSWORD", "p")
    config_module.reset_config_cache()

    with caplog.at_level("WARNING", logger="config"):
        first = config_module.get_config()
        second = config_module.get_config()
        load_config()  # an explicit reload does not repeat the warning either

    assert first is second
    assert first["freshrss"]["url"] == "http://x"
    assert sum("config.yaml not found" in r.message for r in caplog.records) == 1


def test_get_config_does_not_cache_a_failure(config_path, monkeypatch):
    for var in ("FRESHRSS_URL", "FRESHRSS_USERNAME", "FRESHRSS_API_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    config_module.reset_config_cache()
    with pytest.raises(RuntimeError):
        config_module.get_config()

    config_path.write_text("freshrss:\n  url: http://x\n  username: u\n  api_password: p\n")
    assert config_module.get_config()["freshrss"]["username"] == "u"


def test_request_time_helpers_read_yaml_once(config_path, monkeypatch):
    for var in ("METRICS_TOKEN", "FORWARDED_ALLOW_IPS", "SESSION_HTTPS_ONLY"):
        monkeypatch.delenv(var, raising=False)
    config_path.write_text("server:\n  metrics_token: tok\n  https_only: true\n")
    calls = []
    real = config_module.load_raw_config
    monkeypatch.setattr(config_module, "load_raw_config", lambda: calls.append(1) or real())

    for _ in range(3):
        assert config_module.metrics_token() == "tok"
    assert config_module.session_https_only() is True
    assert config_module.forwarded_allow_ips() == "127.0.0.1"
    assert len(calls) == 1

    monkeypatch.setenv("METRICS_TOKEN", "env")  # env still wins, read per call
    assert config_module.metrics_token() == "env"
