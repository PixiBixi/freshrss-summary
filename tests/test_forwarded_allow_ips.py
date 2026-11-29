"""uvicorn must not trust X-Forwarded-For from arbitrary clients by default."""

from config import forwarded_allow_ips


def test_default_is_loopback(monkeypatch):
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    assert forwarded_allow_ips() == "127.0.0.1"


def test_env_override(monkeypatch):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "172.18.0.0/16")
    assert forwarded_allow_ips() == "172.18.0.0/16"
