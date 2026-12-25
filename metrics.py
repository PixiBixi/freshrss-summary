"""Prometheus metrics subsystem for FreshRSS Summary."""

from __future__ import annotations

from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    GCCollector,
    Histogram,
    PlatformCollector,
    ProcessCollector,
    generate_latest,
)

__all__ = ["CONTENT_TYPE_LATEST", "REGISTRY", "_update_prom_cache", "generate_latest"]

# Own registry so that re-importing this module cannot collide on metric names.
REGISTRY = CollectorRegistry()
# The default registry ships these: keep process_* and python_* on /metrics.
ProcessCollector(registry=REGISTRY)
PlatformCollector(registry=REGISTRY)
GCCollector(registry=REGISTRY)

articles_total = Gauge("freshrss_articles_total", "Articles currently in cache", registry=REGISTRY)
last_refresh_ts = Gauge(
    "freshrss_last_refresh_timestamp_seconds",
    "Unix timestamp of last successful refresh",
    registry=REGISTRY,
)
refreshes = Counter(
    "freshrss_refreshes_total", "Successful refreshes since startup", registry=REGISTRY
)
refresh_dur = Histogram(
    "freshrss_refresh_duration_seconds",
    "Refresh duration in seconds",
    buckets=[2, 5, 15, 30, 60, 120, 300],
    registry=REGISTRY,
)
topic_articles = Gauge(
    "freshrss_articles_by_topic", "Articles per topic in cache", ["topic"], registry=REGISTRY
)
rescores = Counter("freshrss_rescores_total", "Rescore runs since startup", registry=REGISTRY)
rescore_dur = Histogram(
    "freshrss_rescore_duration_seconds",
    "Scoring phase of a rescore, in seconds",
    # A rescore is minutes-scale on a small host and seconds-scale on a big one;
    # the buckets have to span both to stay readable.
    buckets=[1, 5, 10, 20, 30, 60, 120, 300],
    registry=REGISTRY,
)
rescore_articles = Histogram(
    "freshrss_rescore_articles",
    "Articles processed per rescore",
    buckets=[100, 500, 1000, 5000, 10000, 25000, 50000],
    registry=REGISTRY,
)
rescore_workers = Gauge(
    "freshrss_rescore_workers", "Worker processes used by the last rescore", registry=REGISTRY
)


def _update_prom_cache(articles: list[dict[str, Any]], last_refresh: float | None) -> None:
    """Sync the cache gauges. Called at scrape time only."""
    articles_total.set(len(articles))
    if last_refresh:
        last_refresh_ts.set(last_refresh)
    topic_counts: dict[str, int] = {}
    for a in articles:
        for t in a.get("matched_topics", {}):
            topic_counts[t] = topic_counts.get(t, 0) + 1
    # A topic left with no article must disappear, not keep its last count forever.
    topic_articles.clear()
    for topic, count in topic_counts.items():
        topic_articles.labels(topic=topic).set(count)
