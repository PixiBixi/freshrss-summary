"""Telegram digest sender for FreshRSS Summary."""

from __future__ import annotations

import html
import logging
import math
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import httpx

from models import ArticleDict, SnoozeReminderDict

logger = logging.getLogger(__name__)


@dataclass
class TelegramConfig:
    bot_token: str
    chat_id: str
    webhook_secret: str = field(default="")

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TelegramConfig:
        """Build from a raw config dict. Returns empty-string fields if keys are missing."""
        return cls(
            bot_token=d.get("bot_token", ""),
            chat_id=d.get("chat_id", ""),
            webhook_secret=d.get("webhook_secret", ""),
        )

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)


# ── French date helpers ────────────────────────────────────────────────────
_WEEKDAYS_FR = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
_MONTHS_FR = [
    "",
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
]

_TELEGRAM_MAX_LEN = 4096
_TITLE_MAX_LEN = 200


def _title(text: str) -> str:
    """Escaped title, truncated: one line over 4096 chars makes Telegram reject the message."""
    if len(text) > _TITLE_MAX_LEN:
        text = text[: _TITLE_MAX_LEN - 3] + "..."
    return html.escape(text, quote=False)


def _describe_error(exc: Exception) -> str:
    """Loggable form of a send failure: httpx messages and tracebacks carry the token URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} (HTTP {exc.response.status_code})"
    return type(exc).__name__


def _link(url: str, escaped_title: str) -> str:
    """HTML anchor for Telegram; non-http(s) URLs are dropped and the href is escaped."""
    if urllib.parse.urlparse(url).scheme.lower() not in ("http", "https"):
        return escaped_title
    return f'<a href="{html.escape(url, quote=True)}">{escaped_title}</a>'


def _split_message(text: str, max_len: int = _TELEGRAM_MAX_LEN) -> list[str]:
    """Split a message into chunks of at most max_len chars, breaking at newlines."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    lines = text.split("\n")
    current: list[str] = []
    current_len = 0
    for line in lines:
        needed = len(line) + (1 if current else 0)
        if current and current_len + needed > max_len:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += needed
    if current:
        chunks.append("\n".join(current))
    return chunks


def build_digest(articles: list[ArticleDict]) -> str:
    """
    Build an HTML-formatted Telegram digest from cache articles.

    Filters to last 24h, keeps top 20% by score (minimum 1).
    Returns a ready-to-send HTML string.
    """
    cutoff = time.time() - 86400
    today = [a for a in articles if (a.get("published") or 0) >= cutoff]

    if not today:
        return "📡 Aucun article pertinent dans les dernières 24h."

    today.sort(key=lambda a: a["score"], reverse=True)
    n = max(1, math.ceil(len(today) * 0.2))
    top = today[:n]

    dt = time.localtime()
    weekday = _WEEKDAYS_FR[dt.tm_wday]
    date_str = f"{weekday} {dt.tm_mday} {_MONTHS_FR[dt.tm_mon]}"

    lines: list[str] = [f"📡 <b>FreshRSS Digest</b> - {date_str}", ""]
    for a in top:
        title = _title(a["title"])
        score = int(a["score"])
        url = a["url"]
        lines.append(f"<code>{score:>4}↑</code> {_link(url, title)}")

    article_word = "article" if len(top) == 1 else "articles"
    lines.extend(["", f"{len(top)} {article_word} · top 20% du jour"])
    return "\n".join(lines)


async def send_message(tg_cfg: TelegramConfig, text: str) -> None:
    """Send one or more Telegram messages (splits at 4096 chars)."""
    url = f"https://api.telegram.org/bot{tg_cfg.bot_token}/sendMessage"
    chunks = _split_message(text)
    async with httpx.AsyncClient(timeout=10) as client:
        for chunk in chunks:
            r = await client.post(
                url,
                json={
                    "chat_id": tg_cfg.chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            r.raise_for_status()


async def send_digest(tg_cfg: TelegramConfig, articles: list[ArticleDict]) -> None:
    """Build and send the digest. Called by scheduler and webhook handler."""
    if not tg_cfg.is_configured():
        logger.warning("Telegram digest: bot_token or chat_id missing, skipping")
        return
    text = build_digest(articles)
    try:
        await send_message(tg_cfg, text)
        logger.info("Telegram digest sent (%d chars)", len(text))
    except Exception as exc:
        logger.error("Telegram digest send failed: %s", _describe_error(exc))


async def check_trending(
    tg_cfg: TelegramConfig, articles: list[ArticleDict], alerted: set[tuple[str, int]]
) -> set[tuple[str, int]]:
    """
    Alert if a topic has ≥3 articles in the last 2h and ≥2x more than the prior 2h window.
    Returns updated alerted set (keyed on (topic, 2h-bucket) to avoid duplicate alerts).
    """
    if not tg_cfg.is_configured():
        return alerted

    now = time.time()
    recent_cutoff = now - 2 * 3600
    prior_cutoff = now - 4 * 3600
    hour_bucket = int(now) // 7200  # changes every 2 hours

    topic_recent: dict[str, int] = {}
    topic_prior: dict[str, int] = {}
    for a in articles:
        pub = a.get("published") or 0
        for topic in a.get("matched_topics", {}):
            if pub >= recent_cutoff:
                topic_recent[topic] = topic_recent.get(topic, 0) + 1
            elif pub >= prior_cutoff:
                topic_prior[topic] = topic_prior.get(topic, 0) + 1

    new_alerted = set(alerted)
    alerts: list[tuple[str, int, int]] = []
    for topic, recent in sorted(topic_recent.items(), key=lambda x: -x[1]):
        key = (topic, hour_bucket)
        if key in alerted:
            continue
        prior = topic_prior.get(topic, 0)
        if recent >= 3 and (prior == 0 or recent >= prior * 2):
            alerts.append((topic, recent, prior))
            new_alerted.add(key)

    if alerts:
        lines = ["📈 <b>Trending topics</b>", ""]
        for topic, recent, prior in alerts:
            vs = f"vs {prior}" if prior else "sans activité récente"
            lines.append(f"· <b>{html.escape(topic, quote=False)}</b>  +{recent} articles ({vs})")
        try:
            await send_message(tg_cfg, "\n".join(lines))
            logger.info("Trending alert sent: %s", [t for t, _, _ in alerts])
        except Exception as exc:
            logger.error("Trending alert send failed: %s", _describe_error(exc))

    return new_alerted


async def send_snooze_reminders(tg_cfg: TelegramConfig, due: list[SnoozeReminderDict]) -> list[str]:
    """Send Telegram reminders for due snooze entries. Returns article_ids sent successfully."""
    if not tg_cfg.is_configured() or not due:
        return []
    sent: list[str] = []
    for s in due:
        try:
            title = _title(s["title"])
            url = s["url"]
            text = f"⏰ <b>Rappel</b>\n{_link(url, title)}"
            snooze_cfg = TelegramConfig(
                bot_token=tg_cfg.bot_token,
                chat_id=s.get("chat_id") or tg_cfg.chat_id,
            )
            await send_message(snooze_cfg, text)
            sent.append(s["article_id"])
            logger.info("Snooze reminder sent: %s", s["article_id"])
        except Exception as exc:
            logger.error("Snooze reminder failed for %s: %s", s["article_id"], _describe_error(exc))
    return sent


async def register_webhook(tg_cfg: TelegramConfig, public_url: str) -> None:
    """Call Telegram setWebhook on startup. Logs errors, never raises."""
    if not tg_cfg.bot_token:
        return
    webhook_url = f"{public_url.rstrip('/')}/telegram/webhook"
    payload: dict[str, Any] = {
        "url": webhook_url,
        "allowed_updates": ["message"],
    }
    if tg_cfg.webhook_secret:
        payload["secret_token"] = tg_cfg.webhook_secret
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{tg_cfg.bot_token}/setWebhook",
                json=payload,
            )
            r.raise_for_status()
        logger.info("Telegram webhook registered: %s", webhook_url)
    except Exception as exc:
        logger.error("Telegram webhook registration failed: %s", _describe_error(exc))
