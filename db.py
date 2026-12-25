"""SQLAlchemy async persistence for scored articles.

Supported backends (set DATABASE_URL env var or database.url in config.yaml):
  SQLite (default) : sqlite+aiosqlite:///./data/articles.db
  MySQL            : mysql+aiomysql://user:pass@host/dbname
  PostgreSQL       : postgresql+asyncpg://user:pass@host/dbname
"""

from __future__ import annotations

import html
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    Select,
    Table,
    Text,
    bindparam,
    delete,
    event,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from scorer import to_plain_text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from config import ConfigDict
    from models import ArticleDict, DbArticleRow

logger = logging.getLogger(__name__)

# SQLite caps IN-clause variables at 999 - chunk to stay safe on all backends
DB_CHUNK_SIZE = 500

DEFAULT_DB_PATH = Path(__file__).parent / "data" / "articles.db"
DEFAULT_DB_URL = f"sqlite+aiosqlite:///{DEFAULT_DB_PATH}"

metadata = MetaData()

articles_table = Table(
    "articles",
    metadata,
    Column("id", Text, primary_key=True),
    Column("title", Text, nullable=False),
    Column("url", Text),
    Column("feed_title", Text),
    Column("published", Integer),
    Column("score", Float),
    Column("matched_topics", Text),
    Column("matched_keywords", Text),
    Column("top_topic", Text),
    Column("summary", Text),
    Column("content", Text),
    Column("fetched_at", Integer, nullable=False),
    Column("read_at", Integer),  # NULL = unread; set = soft-deleted (marked as read)
    Index("idx_score", "score"),
    # read_at filters every unread lookup; without this SQLite full-scans the
    # table and walks the overflow pages of the `content` blob.
    Index("idx_read_at", "read_at"),
)

meta_table = Table(
    "meta",
    metadata,
    Column("key", Text, primary_key=True),
    Column("value", Text),
)

bookmarks_table = Table(
    "bookmarks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("bookmarked_at", Integer, nullable=False),
)

pending_sync_table = Table(
    "pending_read_sync",
    metadata,
    Column("id", Text, primary_key=True),
    Column("queued_at", Integer, nullable=False),
)

# Every article ID the incremental refresh has already processed, including the
# ones scored below min_score that never make it into `articles`. Without this,
# the diff `freshrss_ids - <ids in articles>` keeps re-listing them forever, so
# they are re-downloaded and re-scored on every single refresh.
seen_ids_table = Table(
    "seen_ids",
    metadata,
    Column("id", Text, primary_key=True),
    Column("seen_at", Integer, nullable=False),
)

snooze_table = Table(
    "snooze",
    metadata,
    Column("article_id", Text, primary_key=True),
    Column("chat_id", Text, nullable=False),
    Column("snooze_until", Integer, nullable=False),
    Column("title", Text),
    Column("url", Text),
)

users_table = Table(
    "users",
    metadata,
    Column("username", Text, primary_key=True),
    Column("password_hash", Text, nullable=False),
    Column("created_at", Integer, nullable=False),
)

_engine: AsyncEngine | None = None


def set_engine_for_testing(engine: AsyncEngine) -> None:
    """Expose engine injection for tests instead of direct module mutation."""
    global _engine
    _engine = engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("Database not initialised. Call init_db() first.")
    return _engine


async def _run_migrations(conn: AsyncConnection) -> None:
    """Apply additive DDL migrations. Each statement is idempotent - "already exists" errors are expected and swallowed."""
    _MIGRATIONS = [
        ("articles.content column", "ALTER TABLE articles ADD COLUMN content TEXT DEFAULT ''"),
        ("articles.read_at column", "ALTER TABLE articles ADD COLUMN read_at INTEGER"),
        ("idx_read_at index", "CREATE INDEX idx_read_at ON articles (read_at)"),
    ]
    for label, stmt in _MIGRATIONS:
        try:
            await conn.execute(text(stmt))
            logger.info("DB migrated: %s", label)
        except Exception as exc:
            msg = str(exc).lower()
            if "duplicate" not in msg and "already exists" not in msg:
                logger.exception("Migration failed unexpectedly for %s", label)
                raise
            # else: column already exists - expected on every run after first


PLAIN_TEXT_MIGRATION_KEY = "migration_content_plain_text"


async def _migrate_content_to_plain_text() -> None:
    """
    One-shot rewrite of stored articles to plain text (content, summary, title).

    Older releases stored raw HTML, several times the size of the text actually
    scored. Chunked by id with one transaction per chunk so the write lock is
    never held for long. to_plain_text must run once per row, so each chunk commits
    its last id with it and a rerun after a crash resumes from there. Space is
    only given back by `cli.py vacuum`, never run here: it locks the whole DB for
    minutes.
    """
    if await get_meta(PLAIN_TEXT_MIGRATION_KEY, "") != "":
        return
    t = articles_table
    stmt = (
        update(t)
        .where(t.c.id == bindparam("b_id"))
        .values(
            content=bindparam("b_content"),
            summary=bindparam("b_summary"),
            title=bindparam("b_title"),
        )
    )
    cursor_key = f"{PLAIN_TEXT_MIGRATION_KEY}_cursor"
    last_id = await get_meta(cursor_key, "")
    total = 0
    t0 = time.perf_counter()
    while True:
        async with get_engine().begin() as conn:
            rows = (
                await conn.execute(
                    select(t.c.id, t.c.title, t.c.summary, t.c.content)
                    .where(t.c.id > last_id)
                    .order_by(t.c.id)
                    .limit(DB_CHUNK_SIZE)
                )
            ).all()
            if not rows:
                await _set_meta(conn, PLAIN_TEXT_MIGRATION_KEY, str(int(time.time())))
                await conn.execute(delete(meta_table).where(meta_table.c.key == cursor_key))
                break
            params = []
            for id_, title, summary, content in rows:
                plain = to_plain_text(content or "")
                params.append(
                    {
                        "b_id": id_,
                        "b_content": plain,
                        "b_summary": plain[:400] if plain else to_plain_text(summary or ""),
                        "b_title": html.unescape(title or ""),
                    }
                )
            await conn.execute(stmt, params)
            last_id = rows[-1][0]
            await _set_meta(conn, cursor_key, last_id)
        total += len(rows)
    if total:
        logger.info(
            "DB migrated: %d article(s) rewritten to plain text in %.1fs"
            " - run `cli.py vacuum` to reclaim the space",
            total,
            time.perf_counter() - t0,
        )


async def vacuum() -> None:
    """
    Rebuild the DB file to return freed pages to the OS (SQLite VACUUM).

    Takes an exclusive lock for its whole run and needs free disk space about the
    size of the DB: run it by hand, app stopped. PostgreSQL gets VACUUM, MySQL
    OPTIMIZE TABLE.
    """
    engine = get_engine()
    async with engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        if engine.dialect.name == "mysql":
            await conn.exec_driver_sql("OPTIMIZE TABLE articles, seen_ids")
            return
        await conn.exec_driver_sql("VACUUM")
        if engine.dialect.name == "sqlite":
            # VACUUM in WAL mode writes the whole DB to the WAL: truncate it back.
            await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")


def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
    """
    Per-connection SQLite tuning: WAL lets readers run during a refresh or rescore
    write instead of failing on the rollback journal lock, and busy_timeout makes a
    writer wait for the lock instead of raising "database is locked" at once.
    """
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA journal_mode=WAL")  # persistent; no-op on :memory: (stays "memory")
        cur.execute("PRAGMA synchronous=NORMAL")  # safe with WAL, fsync only at checkpoint
        cur.execute("PRAGMA busy_timeout=5000")
    finally:
        cur.close()


async def init_db(url: str = DEFAULT_DB_URL) -> None:
    """Create engine, tables, and run any pending migrations."""
    global _engine

    # Ensure data/ dir exists for SQLite
    if url.startswith("sqlite"):
        DEFAULT_DB_PATH.parent.mkdir(exist_ok=True)

    _engine = create_async_engine(url, echo=False)
    if _engine.dialect.name == "sqlite":
        event.listen(_engine.sync_engine, "connect", _sqlite_pragmas)

    async with _engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await _run_migrations(conn)
        await _seed_seen_ids(conn)
    await _migrate_content_to_plain_text()

    safe_url = url.split("@")[-1] if "@" in url else url
    logger.info("DB ready: %s", safe_url)


# ---------------------------------------------------------------------------
# Articles
# ---------------------------------------------------------------------------


def _article_to_row(a: dict[str, Any], now: int) -> dict[str, Any]:
    return {
        "id": a["id"],
        "title": a["title"],
        "url": a["url"],
        "feed_title": a["feed_title"],
        "published": a["published"],
        "score": a["score"],
        "matched_topics": json.dumps(a["matched_topics"]),
        "matched_keywords": json.dumps(a["matched_keywords"]),
        "top_topic": a.get("top_topic"),
        "summary": a["summary"],
        # Stored as is: the scorer already ran to_plain_text, a second pass loses text.
        "content": a.get("_content", a["summary"]) or "",
        "fetched_at": now,
    }


async def save_articles(articles: list[ArticleDict], total_fetched: int) -> set[str]:
    """
    Make the unread set match a fresh scored set; purge read articles older than 7 days.

    Unread rows still in the set get their score columns updated in place (one
    executemany): rewriting every row with its content cost a full table rewrite
    per rescore. Unread rows missing from the set (below min_score) are deleted,
    unknown IDs inserted.

    Returns the IDs left out because they were marked read since the caller loaded
    them: mark-read is not serialised with a rescore, and re-inserting them would
    hit the primary key of their read row and roll the whole rescore back.
    """
    now = int(time.time())
    cutoff_read = now - 7 * 86400
    t = articles_table
    incoming = {a["id"]: a for a in articles}
    async with get_engine().begin() as conn:
        previous_unread = {
            r[0] for r in (await conn.execute(select(t.c.id).where(t.c.read_at.is_(None)))).all()
        }
        await conn.execute(delete(t).where(t.c.read_at.is_not(None), t.c.read_at < cutoff_read))
        # Not unread but still present: marked read meanwhile.
        unknown = [i for i in incoming if i not in previous_unread]
        already_read: set[str] = set()
        for i in range(0, len(unknown), DB_CHUNK_SIZE):
            chunk = unknown[i : i + DB_CHUNK_SIZE]
            already_read.update(
                r[0] for r in (await conn.execute(select(t.c.id).where(t.c.id.in_(chunk)))).all()
            )
        dropped = list(previous_unread - incoming.keys())
        for i in range(0, len(dropped), DB_CHUNK_SIZE):
            chunk = dropped[i : i + DB_CHUNK_SIZE]
            await conn.execute(delete(t).where(t.c.id.in_(chunk), t.c.read_at.is_(None)))
        updates = [
            {
                "b_id": a["id"],
                "b_score": a["score"],
                "b_topics": json.dumps(a["matched_topics"]),
                "b_keywords": json.dumps(a["matched_keywords"]),
                "b_top": a.get("top_topic"),
            }
            for a in articles
            if a["id"] in previous_unread
        ]
        if updates:
            await conn.execute(
                update(t)
                # read_at guard: a row marked read since the select keeps its scores.
                .where(t.c.id == bindparam("b_id"), t.c.read_at.is_(None))
                .values(
                    score=bindparam("b_score"),
                    matched_topics=bindparam("b_topics"),
                    matched_keywords=bindparam("b_keywords"),
                    top_topic=bindparam("b_top"),
                ),
                updates,
            )
        rows = [_article_to_row(incoming[i], now) for i in unknown if i not in already_read]
        if rows:
            await conn.execute(insert(t), rows)
        # Dropped below min_score: forgotten so a later refresh can bring them back
        # once the weights change, instead of skipping them forever.
        await _forget_seen_ids(conn, set(dropped))
        await _set_meta(conn, "last_refresh", str(now))
        await _set_meta(conn, "total_fetched", str(total_fetched))
    logger.info(
        "Saved %d articles to DB (%d updated, %d inserted, %d dropped)",
        len(updates) + len(rows),
        len(updates),
        len(rows),
        len(dropped),
    )
    return already_read


async def upsert_articles(articles: list[ArticleDict]) -> set[str]:
    """
    Insert or replace unread articles by id without wiping the full table.

    Read rows are left alone, or an import would bring them back unread. Every ID
    is recorded in seen_ids, same transaction, so the next refresh reconciles it
    with FreshRSS like any fetched article. Returns the IDs skipped as read.
    """
    now = int(time.time())
    ids = [a["id"] for a in articles]
    already_read: set[str] = set()
    async with get_engine().begin() as conn:
        for i in range(0, len(ids), DB_CHUNK_SIZE):
            chunk = ids[i : i + DB_CHUNK_SIZE]
            already_read.update(
                r[0]
                for r in (
                    await conn.execute(
                        select(articles_table.c.id).where(
                            articles_table.c.id.in_(chunk), articles_table.c.read_at.is_not(None)
                        )
                    )
                ).all()
            )
            await conn.execute(
                delete(articles_table).where(
                    articles_table.c.id.in_(chunk), articles_table.c.read_at.is_(None)
                )
            )
        rows = [_article_to_row(a, now) for a in articles if a["id"] not in already_read]
        if rows:
            await conn.execute(insert(articles_table), rows)
        await _record_seen_ids(conn, ids, now)
    return already_read


async def bookmark_articles(ids: list[str]) -> None:
    """Mark a list of article ids as bookmarked, skipping already-bookmarked ones."""
    now = int(time.time())
    async with get_engine().begin() as conn:
        existing = {
            r[0]
            for r in (
                await conn.execute(
                    select(bookmarks_table.c.id).where(bookmarks_table.c.id.in_(ids))
                )
            ).all()
        }
        new_ids = [i for i in ids if i not in existing]
        if new_ids:
            await conn.execute(
                insert(bookmarks_table),
                [{"id": i, "bookmarked_at": now} for i in new_ids],
            )


_UNREAD_COLUMNS = (
    articles_table.c.id,
    articles_table.c.title,
    articles_table.c.url,
    articles_table.c.feed_title,
    articles_table.c.published,
    articles_table.c.score,
    articles_table.c.matched_topics,
    articles_table.c.matched_keywords,
    articles_table.c.top_topic,
    articles_table.c.summary,
)


def _unread_query() -> Select[Any]:
    """Unread articles joined with bookmarks, best score first."""
    return (
        select(*_UNREAD_COLUMNS, bookmarks_table.c.id.is_not(None).label("bookmarked"))
        .select_from(
            articles_table.outerjoin(bookmarks_table, articles_table.c.id == bookmarks_table.c.id)
        )
        .where(articles_table.c.read_at.is_(None))
        .order_by(articles_table.c.score.desc())
    )


def _row_to_article(r: Any) -> ArticleDict:
    return {
        "id": r["id"],
        "title": r["title"],
        "url": r["url"],
        "feed_title": r["feed_title"],
        "published": r["published"],
        "score": r["score"],
        "matched_topics": json.loads(r["matched_topics"] or "{}"),
        "matched_keywords": json.loads(r["matched_keywords"] or "[]"),
        "top_topic": r["top_topic"],
        "summary": r["summary"] or "",
        "bookmarked": bool(r["bookmarked"]),
        "_read": False,
    }


async def load_articles() -> tuple[list[ArticleDict], float | None, int]:
    """Load scored articles from DB for cache warm-up. Excludes raw content."""
    async with get_engine().connect() as conn:
        rows = (await conn.execute(_unread_query())).mappings().all()

        meta = {
            r["key"]: r["value"] for r in (await conn.execute(select(meta_table))).mappings().all()
        }

    articles = [_row_to_article(r) for r in rows]

    last_refresh = float(meta["last_refresh"]) if "last_refresh" in meta else None
    total_fetched = int(meta.get("total_fetched", 0))
    return articles, last_refresh, total_fetched


async def sync_articles(
    new_articles: list[ArticleDict],
    removed_ids: set[str],
    total_fetched: int,
    processed_ids: list[str] | None = None,
) -> int:
    """
    Incremental sync: insert new articles, mark removed as read, purge stale.

    Also records `processed_ids` and forgets `removed_ids` in seen_ids, in the same
    transaction: recording an ID whose article then failed to persist would hide
    it from every later refresh. Returns the refresh timestamp written to meta.
    """
    now = int(time.time())
    cutoff_read = now - 7 * 86400

    async with get_engine().begin() as conn:
        await _record_seen_ids(conn, processed_ids or [], now)
        await _forget_seen_ids(conn, removed_ids)
        if removed_ids:
            removed_list = list(removed_ids)
            for i in range(0, len(removed_list), DB_CHUNK_SIZE):
                chunk = removed_list[i : i + DB_CHUNK_SIZE]
                await conn.execute(
                    update(articles_table)
                    .where(
                        articles_table.c.id.in_(chunk),
                        articles_table.c.read_at.is_(None),
                    )
                    .values(read_at=now)
                )

        await conn.execute(
            delete(articles_table).where(
                articles_table.c.read_at.is_not(None),
                articles_table.c.read_at < cutoff_read,
            )
        )

        if new_articles:
            new_ids = [a["id"] for a in new_articles]
            for i in range(0, len(new_ids), DB_CHUNK_SIZE):
                chunk = new_ids[i : i + DB_CHUNK_SIZE]
                await conn.execute(delete(articles_table).where(articles_table.c.id.in_(chunk)))
            await conn.execute(
                insert(articles_table),
                [_article_to_row(a, now) for a in new_articles],
            )

        await _set_meta(conn, "last_refresh", str(now))
        await _set_meta(conn, "total_fetched", str(total_fetched))

    logger.info(
        "Incremental sync: +%d new, -%d removed (%d total unread in FreshRSS)",
        len(new_articles),
        len(removed_ids),
        total_fetched,
    )
    return now


async def count_unread_articles() -> int:
    async with get_engine().connect() as conn:
        return int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(articles_table)
                    .where(articles_table.c.read_at.is_(None))
                )
            ).scalar_one()
        )


async def iter_for_rescore(page_size: int = 2000) -> AsyncIterator[list[DbArticleRow]]:
    """
    Unread articles with their content, one page at a time (keyset on id).

    Loading the whole unread set at once held every article's text in memory for
    the length of a rescore; a page is released once its worker is done with it.
    """
    t = articles_table
    last_id = ""
    while True:
        async with get_engine().connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(
                            t.c.id, t.c.title, t.c.url, t.c.feed_title, t.c.published, t.c.content
                        )
                        .where(t.c.read_at.is_(None), t.c.id > last_id)
                        .order_by(t.c.id)
                        .limit(page_size)
                    )
                )
                .mappings()
                .all()
            )
        if not rows:
            return
        last_id = rows[-1]["id"]
        yield [
            {
                "id": r["id"],
                "title": r["title"],
                "url": r["url"],
                "feed_title": r["feed_title"],
                "published": r["published"],
                "content": r["content"] or "",
            }
            for r in rows
        ]


async def get_scoring_config() -> dict[str, Any] | None:
    """Return scoring topics config from DB, or None if not yet persisted."""
    async with get_engine().connect() as conn:
        row = (
            await conn.execute(
                select(meta_table.c.value).where(meta_table.c.key == "scoring_config")
            )
        ).first()
    return json.loads(row[0]) if row else None


async def get_or_seed_scoring_config(
    cfg: ConfigDict, default_topics: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return scoring topics from DB if present; otherwise seed from cfg and return it.

    Provides DB-first precedence so both app.py and cli.py agree on active topics.
    """
    stored = await get_scoring_config()
    if stored is not None:
        return stored
    topics = cfg.get("topics") or default_topics or {}
    await set_scoring_config(topics)
    return topics


async def set_scoring_config(topics: dict[str, Any]) -> None:
    """Persist scoring topics config to DB."""
    async with get_engine().begin() as conn:
        await _set_meta(conn, "scoring_config", json.dumps(topics, ensure_ascii=False))


async def get_feed_weights() -> dict[str, float]:
    """Return feed weight multipliers from DB, or {} if not set."""
    async with get_engine().connect() as conn:
        row = (
            await conn.execute(select(meta_table.c.value).where(meta_table.c.key == "feed_weights"))
        ).first()
    return json.loads(row[0]) if row else {}


async def set_feed_weights(weights: dict[str, float]) -> None:
    """Persist feed weight multipliers to DB."""
    async with get_engine().begin() as conn:
        await _set_meta(conn, "feed_weights", json.dumps(weights, ensure_ascii=False))


async def get_all_feed_titles() -> list[str]:
    """Return all distinct feed titles from the articles table, sorted."""
    async with get_engine().connect() as conn:
        rows = await conn.execute(
            select(articles_table.c.feed_title).distinct().order_by(articles_table.c.feed_title)
        )
    return [r[0] for r in rows if r[0]]


async def get_seen_ids() -> set[str]:
    """Return every article ID the incremental refresh has already processed."""
    async with get_engine().connect() as conn:
        rows = (await conn.execute(select(seen_ids_table.c.id))).all()
    return {r[0] for r in rows}


async def record_seen_ids(ids: list[str]) -> None:
    """Mark article IDs as processed, whatever their score."""
    if not ids:
        return
    async with get_engine().begin() as conn:
        await _record_seen_ids(conn, ids, int(time.time()))


async def _record_seen_ids(conn: AsyncConnection, ids: list[str], now: int) -> None:
    unique = list(dict.fromkeys(ids))
    for i in range(0, len(unique), DB_CHUNK_SIZE):
        chunk = unique[i : i + DB_CHUNK_SIZE]
        existing = {
            r[0]
            for r in (
                await conn.execute(
                    select(seen_ids_table.c.id).where(seen_ids_table.c.id.in_(chunk))
                )
            ).all()
        }
        fresh = [{"id": i_, "seen_at": now} for i_ in chunk if i_ not in existing]
        if fresh:
            await conn.execute(insert(seen_ids_table), fresh)


async def forget_seen_ids(ids: set[str]) -> None:
    """
    Drop seen IDs that FreshRSS no longer reports as unread.

    Keeps the table bounded to the size of the upstream unread set instead of
    growing forever. Callers pass the `removed_ids` the refresh already computed.
    """
    if not ids:
        return
    async with get_engine().begin() as conn:
        await _forget_seen_ids(conn, ids)


async def _forget_seen_ids(conn: AsyncConnection, ids: set[str]) -> None:
    stale = list(ids)
    for i in range(0, len(stale), DB_CHUNK_SIZE):
        chunk = stale[i : i + DB_CHUNK_SIZE]
        await conn.execute(delete(seen_ids_table).where(seen_ids_table.c.id.in_(chunk)))


async def _seed_seen_ids(conn: AsyncConnection) -> None:
    """
    Backfill seen_ids from the articles already stored, once.

    Without this, the first refresh after upgrading would see an empty seen_ids,
    treat every unread article as new, and re-download the whole backlog.
    Articles scored below min_score were never stored, so they are re-fetched
    once - then recorded, and never again.
    """
    already = (await conn.execute(select(seen_ids_table.c.id).limit(1))).first()
    if already:
        return
    rows = (
        await conn.execute(
            select(articles_table.c.id, articles_table.c.fetched_at).where(
                articles_table.c.read_at.is_(None)
            )
        )
    ).all()
    if not rows:
        return
    await conn.execute(
        insert(seen_ids_table),
        [{"id": r[0], "seen_at": r[1]} for r in rows],
    )
    logger.info("Seeded seen_ids with %d article(s) already known", len(rows))


async def get_or_create_secret_key() -> str:
    """
    Return the persisted session signing key, generating one on first run.

    Stored in `meta` so the key survives restarts and is shared by every replica
    pointing at the same database.
    """
    async with get_engine().begin() as conn:
        row = (
            await conn.execute(
                select(meta_table.c.value).where(meta_table.c.key == "session_secret_key")
            )
        ).first()
        if row and row[0]:
            return str(row[0])
        key = secrets.token_hex(32)
        await _set_meta(conn, "session_secret_key", key)
    return key


async def get_meta(key: str, default: str = "0") -> str:
    async with get_engine().connect() as conn:
        row = (
            await conn.execute(select(meta_table.c.value).where(meta_table.c.key == key))
        ).first()
    return row[0] if row else default


async def set_articles_read(ids: list[str]) -> None:
    """Soft-delete articles by setting read_at. Also removes associated bookmarks."""
    if not ids:
        return
    now = int(time.time())
    async with get_engine().begin() as conn:
        for i in range(0, len(ids), DB_CHUNK_SIZE):
            chunk = ids[i : i + DB_CHUNK_SIZE]
            await conn.execute(
                update(articles_table).where(articles_table.c.id.in_(chunk)).values(read_at=now)
            )
            await conn.execute(delete(bookmarks_table).where(bookmarks_table.c.id.in_(chunk)))
    logger.info("Marked %d articles as read in DB", len(ids))


async def set_articles_unread(ids: list[str]) -> None:
    """Undo set_articles_read: clear read_at. Bookmarks removed on read are not restored."""
    if not ids:
        return
    async with get_engine().begin() as conn:
        for i in range(0, len(ids), DB_CHUNK_SIZE):
            chunk = ids[i : i + DB_CHUNK_SIZE]
            await conn.execute(
                update(articles_table).where(articles_table.c.id.in_(chunk)).values(read_at=None)
            )
    logger.info("Marked %d articles as unread in DB", len(ids))


async def load_articles_by_ids(ids: list[str]) -> list[ArticleDict]:
    """Load the unread articles among `ids` (same shape as load_articles)."""
    if not ids:
        return []
    out: list[ArticleDict] = []
    async with get_engine().connect() as conn:
        for i in range(0, len(ids), DB_CHUNK_SIZE):
            chunk = ids[i : i + DB_CHUNK_SIZE]
            rows = (
                (await conn.execute(_unread_query().where(articles_table.c.id.in_(chunk))))
                .mappings()
                .all()
            )
            out.extend(_row_to_article(r) for r in rows)
    return out


async def load_read_articles(days: int = 7) -> list[ArticleDict]:
    """Load articles marked as read (for 'show read' toggle)."""
    async with get_engine().connect() as conn:
        # Display columns only: `content` is the bulk of every row and unused here.
        q = select(*_UNREAD_COLUMNS).where(articles_table.c.read_at.is_not(None))
        if days > 0:
            cutoff = int(time.time()) - days * 86400
            q = q.where(articles_table.c.read_at >= cutoff)
        rows = (await conn.execute(q)).mappings().all()
    return [
        {
            "id": r["id"],
            "title": r["title"],
            "url": r["url"],
            "feed_title": r["feed_title"],
            "published": r["published"],
            "score": r["score"],
            "matched_topics": json.loads(r["matched_topics"] or "{}"),
            "matched_keywords": json.loads(r["matched_keywords"] or "[]"),
            "top_topic": r["top_topic"],
            "summary": r["summary"] or "",
            "bookmarked": False,
            "_read": True,
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Bookmarks
# ---------------------------------------------------------------------------


async def toggle_bookmark(article_id: str) -> bool:
    """Toggle bookmark for an article. Returns True if now bookmarked."""
    async with get_engine().begin() as conn:
        existing = (
            await conn.execute(
                select(bookmarks_table.c.id).where(bookmarks_table.c.id == article_id)
            )
        ).first()
        if existing:
            await conn.execute(delete(bookmarks_table).where(bookmarks_table.c.id == article_id))
            return False
        await conn.execute(
            insert(bookmarks_table).values(id=article_id, bookmarked_at=int(time.time()))
        )
        return True


async def get_bookmarked_ids() -> set[str]:
    async with get_engine().connect() as conn:
        rows = (await conn.execute(select(bookmarks_table.c.id))).all()
    return {r[0] for r in rows}


# ---------------------------------------------------------------------------
# Users / auth
# ---------------------------------------------------------------------------


async def has_users() -> bool:
    async with get_engine().connect() as conn:
        row = (await conn.execute(select(users_table.c.username).limit(1))).first()
    return row is not None


async def get_user_hash(username: str) -> str | None:
    async with get_engine().connect() as conn:
        row = (
            await conn.execute(
                select(users_table.c.password_hash).where(users_table.c.username == username)
            )
        ).first()
    return row[0] if row else None


async def set_user_password(username: str, password_hash: str) -> None:
    """Update the password hash for an existing user."""
    async with get_engine().begin() as conn:
        await conn.execute(
            update(users_table)
            .where(users_table.c.username == username)
            .values(password_hash=password_hash)
        )


async def upsert_user(username: str, password_hash: str) -> None:
    async with get_engine().begin() as conn:
        existing = (
            await conn.execute(
                select(users_table.c.username).where(users_table.c.username == username)
            )
        ).first()
        if existing:
            await conn.execute(
                update(users_table)
                .where(users_table.c.username == username)
                .values(password_hash=password_hash)
            )
        else:
            await conn.execute(
                insert(users_table).values(
                    username=username,
                    password_hash=password_hash,
                    created_at=int(time.time()),
                )
            )


# ---------------------------------------------------------------------------
# Pending read sync (outbox - retry when FreshRSS was offline)
# ---------------------------------------------------------------------------


async def add_pending_sync(ids: list[str]) -> None:
    """Queue article IDs for deferred mark-as-read sync to FreshRSS."""
    if not ids:
        return
    now = int(time.time())
    async with get_engine().begin() as conn:
        existing = {
            r[0]
            for r in (
                await conn.execute(
                    select(pending_sync_table.c.id).where(pending_sync_table.c.id.in_(ids))
                )
            ).all()
        }
        new_ids = [i for i in ids if i not in existing]
        if new_ids:
            await conn.execute(
                insert(pending_sync_table),
                [{"id": i, "queued_at": now} for i in new_ids],
            )
    logger.info("Queued %d article(s) for pending FreshRSS sync", len(ids))


async def get_pending_sync() -> list[str]:
    """Return all article IDs pending sync to FreshRSS."""
    async with get_engine().connect() as conn:
        rows = (await conn.execute(select(pending_sync_table.c.id))).all()
    return [r[0] for r in rows]


async def clear_pending_sync(ids: list[str]) -> None:
    """Remove successfully synced article IDs from the outbox."""
    if not ids:
        return
    async with get_engine().begin() as conn:
        for i in range(0, len(ids), DB_CHUNK_SIZE):
            chunk = ids[i : i + DB_CHUNK_SIZE]
            await conn.execute(delete(pending_sync_table).where(pending_sync_table.c.id.in_(chunk)))


# ---------------------------------------------------------------------------
# Snooze reminders
# ---------------------------------------------------------------------------


async def add_snooze(
    article_id: str, chat_id: str, snooze_until: int, title: str, url: str
) -> None:
    """Schedule a Telegram reminder for an article. Overwrites any existing snooze."""
    async with get_engine().begin() as conn:
        await conn.execute(delete(snooze_table).where(snooze_table.c.article_id == article_id))
        await conn.execute(
            insert(snooze_table).values(
                article_id=article_id,
                chat_id=chat_id,
                snooze_until=snooze_until,
                title=title,
                url=url,
            )
        )


async def get_due_snoozes(now: int | None = None) -> list[dict[str, Any]]:
    """Return snooze entries whose reminder time has passed."""
    if now is None:
        now = int(time.time())
    async with get_engine().connect() as conn:
        rows = (
            (await conn.execute(select(snooze_table).where(snooze_table.c.snooze_until <= now)))
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


async def list_snoozes() -> list[dict[str, Any]]:
    """Return all pending snoozes, soonest first."""
    async with get_engine().connect() as conn:
        rows = (
            (
                await conn.execute(
                    select(
                        snooze_table.c.article_id,
                        snooze_table.c.snooze_until,
                        snooze_table.c.title,
                        snooze_table.c.url,
                    ).order_by(snooze_table.c.snooze_until)
                )
            )
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


async def delete_snooze(article_id: str) -> None:
    async with get_engine().begin() as conn:
        await conn.execute(delete(snooze_table).where(snooze_table.c.article_id == article_id))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _set_meta(conn: AsyncConnection, key: str, value: str) -> None:
    """Portable upsert for the meta table (works on SQLite, MySQL, PostgreSQL)."""
    existing = (await conn.execute(select(meta_table.c.key).where(meta_table.c.key == key))).first()
    if existing:
        await conn.execute(update(meta_table).where(meta_table.c.key == key).values(value=value))
    else:
        await conn.execute(insert(meta_table).values(key=key, value=value))
