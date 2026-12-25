"""Unit tests for db.py - async SQLAlchemy, in-memory SQLite."""

import time

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from db import (
    DB_CHUNK_SIZE,
    _record_seen_ids,
    add_pending_sync,
    add_snooze,
    bookmark_articles,
    clear_pending_sync,
    count_unread_articles,
    delete_snooze,
    get_bookmarked_ids,
    get_due_snoozes,
    get_engine,
    get_feed_weights,
    get_meta,
    get_pending_sync,
    get_scoring_config,
    get_seen_ids,
    get_user_hash,
    iter_for_rescore,
    list_snoozes,
    load_articles,
    load_articles_by_ids,
    load_read_articles,
    save_articles,
    set_articles_read,
    set_articles_unread,
    set_feed_weights,
    set_scoring_config,
    sync_articles,
    toggle_bookmark,
    upsert_user,
)


async def load_for_rescore(page_size: int = 2000) -> list:
    return [r async for page in iter_for_rescore(page_size) for r in page]


async def _mark_seen(ids: list[str]) -> None:
    async with get_engine().begin() as conn:
        await _record_seen_ids(conn, ids, int(time.time()))


def _article(
    id="art-1",
    title="Test Article",
    url="http://example.com",
    feed="Test Feed",
    published=None,
    score=5.0,
) -> dict:
    return {
        "id": id,
        "title": title,
        "url": url,
        "feed_title": feed,
        "published": published or int(time.time()),
        "score": score,
        "matched_topics": {"k8s": score},
        "matched_keywords": ["kubernetes"],
        "top_topic": "k8s",
        "summary": "A short summary",
        "_content": "Full article content here",
    }


# ── save / load ───────────────────────────────────────────────────────────────


class TestSaveAndLoad:
    async def test_roundtrip(self, db):
        articles = [_article(id="1"), _article(id="2", score=10.0)]
        await save_articles(articles, total_fetched=2)

        loaded, last_refresh, total = await load_articles()
        assert len(loaded) == 2
        assert total == 2
        assert last_refresh is not None

    async def test_sorted_by_score_desc(self, db):
        await save_articles(
            [_article(id="lo", score=1.0), _article(id="hi", score=20.0)], total_fetched=2
        )
        loaded, _, _ = await load_articles()
        assert loaded[0]["id"] == "hi"

    async def test_save_replaces_unread(self, db):
        await save_articles([_article(id="old")], total_fetched=1)
        await save_articles([_article(id="new")], total_fetched=1)
        loaded, _, _ = await load_articles()
        ids = {a["id"] for a in loaded}
        assert "old" not in ids
        assert "new" in ids

    async def test_rescore_updates_scores_in_place(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        rescored = _article(id="1", score=9.0) | {
            "matched_topics": {"sre": 9.0},
            "matched_keywords": ["sre"],
            "top_topic": "sre",
            "_content": "must not be rewritten",
        }
        del rescored["_content"]  # rescore output carries no content

        await save_articles([rescored], total_fetched=2)

        loaded, _, _ = await load_articles()
        assert [(a["id"], a["score"], a["top_topic"]) for a in loaded] == [("1", 9.0, "sre")]
        assert loaded[0]["matched_topics"] == {"sre": 9.0}
        assert loaded[0]["matched_keywords"] == ["sre"]
        rows = await load_for_rescore()
        assert rows[0]["content"] == "Full article content here"  # content untouched

    async def test_empty_db(self, db):
        loaded, last_refresh, total = await load_articles()
        assert loaded == []
        assert last_refresh is None
        assert total == 0

    async def test_meta_total_fetched(self, db):
        await save_articles([_article()], total_fetched=42)
        _, _, total = await load_articles()
        assert total == 42

    async def test_save_empty_list(self, db):
        await save_articles([], total_fetched=5)
        loaded, _, total = await load_articles()
        assert loaded == []
        assert total == 5  # meta still written


# ── soft delete ───────────────────────────────────────────────────────────────


class TestSoftDelete:
    async def test_set_read_removes_from_unread(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        await set_articles_read(["1"])
        loaded, _, _ = await load_articles()
        ids = {a["id"] for a in loaded}
        assert "1" not in ids
        assert "2" in ids

    async def test_set_unread_restores_article(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        await set_articles_read(["1", "2"])
        await set_articles_unread(["1"])
        loaded, _, _ = await load_articles()
        assert [a["id"] for a in loaded] == ["1"]
        assert [a["id"] for a in await load_articles_by_ids(["1", "2"])] == ["1"]
        assert await load_articles_by_ids([]) == []

    async def test_list_snoozes_ordered(self, db):
        from db import add_snooze

        await add_snooze("b", "1", 20, "B", "u")
        await add_snooze("a", "1", 10, "A", "u")
        assert [s["article_id"] for s in await list_snoozes()] == ["a", "b"]

    async def test_read_articles_survive_next_save(self, db):
        await save_articles([_article(id="1")], total_fetched=1)
        await set_articles_read(["1"])
        # New refresh - should not wipe soft-deleted article
        await save_articles([_article(id="2")], total_fetched=1)
        # load_articles only returns unread
        loaded, _, _ = await load_articles()
        ids = {a["id"] for a in loaded}
        assert "1" not in ids
        assert "2" in ids

    async def test_load_read_articles(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        await set_articles_read(["1"])
        read = await load_read_articles(days=7)
        ids = {a["id"] for a in read}
        assert "1" in ids
        assert "2" not in ids

    async def test_read_article_has_read_flag(self, db):
        await save_articles([_article(id="1")], total_fetched=1)
        await set_articles_read(["1"])
        read = await load_read_articles(days=7)
        assert read[0]["_read"] is True

    async def test_load_read_articles_skips_content_column(self, db):
        from sqlalchemy import event

        await save_articles([_article(id="1")], total_fetched=1)
        await set_articles_read(["1"])
        statements: list[str] = []

        def _capture(_conn, _cursor, statement, *_a):
            statements.append(statement)

        event.listen(db.sync_engine, "before_cursor_execute", _capture)
        try:
            read = await load_read_articles(days=7)
        finally:
            event.remove(db.sync_engine, "before_cursor_execute", _capture)

        assert read[0]["summary"] == "A short summary"
        assert not any("articles.content" in s for s in statements)

    async def test_empty_ids_is_noop(self, db):
        await save_articles([_article(id="1")], total_fetched=1)
        await set_articles_read([])  # must not raise
        loaded, _, _ = await load_articles()
        assert len(loaded) == 1


# ── bookmarks ─────────────────────────────────────────────────────────────────


class TestBookmarks:
    async def test_toggle_adds(self, db):
        await save_articles([_article(id="1")], total_fetched=1)
        result = await toggle_bookmark("1")
        assert result is True

    async def test_toggle_removes(self, db):
        await save_articles([_article(id="1")], total_fetched=1)
        await toggle_bookmark("1")
        result = await toggle_bookmark("1")
        assert result is False

    async def test_get_bookmarked_ids(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        await toggle_bookmark("1")
        ids = await get_bookmarked_ids()
        assert "1" in ids
        assert "2" not in ids

    async def test_bookmark_removed_on_mark_read(self, db):
        await save_articles([_article(id="1")], total_fetched=1)
        await toggle_bookmark("1")
        await set_articles_read(["1"])
        ids = await get_bookmarked_ids()
        assert "1" not in ids

    async def test_load_articles_includes_bookmarked_flag(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        await toggle_bookmark("1")
        loaded, _, _ = await load_articles()
        by_id = {a["id"]: a for a in loaded}
        assert by_id["1"]["bookmarked"] is True
        assert by_id["2"]["bookmarked"] is False


# ── users ─────────────────────────────────────────────────────────────────────


class TestUsers:
    async def test_get_user_hash_existing(self, db):
        await upsert_user("alice", "myhash")
        result = await get_user_hash("alice")
        assert result == "myhash"

    async def test_get_user_hash_missing(self, db):
        assert await get_user_hash("nobody") is None

    async def test_upsert_updates_existing(self, db):
        await upsert_user("alice", "oldhash")
        await upsert_user("alice", "newhash")
        assert await get_user_hash("alice") == "newhash"

    async def test_multiple_users(self, db):
        await upsert_user("alice", "hash_a")
        await upsert_user("bob", "hash_b")
        assert await get_user_hash("alice") == "hash_a"
        assert await get_user_hash("bob") == "hash_b"


# ── pending sync ─────────────────────────────────────────────────────────────


class TestPendingSync:
    async def test_add_and_get(self, db):
        await add_pending_sync(["1", "2", "3"])
        ids = await get_pending_sync()
        assert set(ids) == {"1", "2", "3"}

    async def test_add_idempotent(self, db):
        await add_pending_sync(["1"])
        await add_pending_sync(["1"])  # duplicate
        ids = await get_pending_sync()
        assert ids.count("1") == 1

    @pytest.mark.parametrize(
        ("add", "get"),
        [(add_pending_sync, get_pending_sync), (bookmark_articles, get_bookmarked_ids)],
    )
    async def test_more_ids_than_a_chunk(self, db, add, get):
        ids = [f"id-{i}" for i in range(DB_CHUNK_SIZE * 2 + 1)]
        bound: list[int] = []

        def _spy(conn, cursor, statement, parameters, context, executemany):
            if not executemany:
                bound.append(len(parameters))

        await add(ids[:10])
        event.listen(db.sync_engine, "before_cursor_execute", _spy)
        await add(ids)

        assert set(await get()) == set(ids)
        assert max(bound) <= DB_CHUNK_SIZE

    async def test_clear_removes_ids(self, db):
        await add_pending_sync(["1", "2"])
        await clear_pending_sync(["1"])
        ids = await get_pending_sync()
        assert "1" not in ids
        assert "2" in ids

    async def test_clear_empty_is_noop(self, db):
        await add_pending_sync(["1"])
        await clear_pending_sync([])  # must not raise
        ids = await get_pending_sync()
        assert "1" in ids

    async def test_empty_pending_returns_empty(self, db):
        assert await get_pending_sync() == []


# ── load_for_rescore ──────────────────────────────────────────────────────────


class TestScoringConfig:
    async def test_returns_none_when_not_set(self, db):
        assert await get_scoring_config() is None

    async def test_roundtrip(self, db):
        topics = {
            "Kubernetes": {"keywords": ["kubernetes", "kubectl"], "weight": 1.5},
            "SRE": {"keywords": ["sre", "slo"], "weight": 1.0},
        }
        await set_scoring_config(topics)
        result = await get_scoring_config()
        assert result == topics

    async def test_overwrite_updates(self, db):
        await set_scoring_config({"Old": {"keywords": ["old"], "weight": 1.0}})
        await set_scoring_config({"New": {"keywords": ["new"], "weight": 2.0}})
        result = await get_scoring_config()
        assert "New" in result
        assert "Old" not in result


class TestFeedWeights:
    async def test_defaults_empty(self, db):
        result = await get_feed_weights()
        assert result == {}

    async def test_roundtrip(self, db):
        weights = {"Hacker News": 0.5, "InfoQ": 2.0}
        await set_feed_weights(weights)
        result = await get_feed_weights()
        assert result == weights

    async def test_overwrite(self, db):
        await set_feed_weights({"Old Feed": 0.5})
        await set_feed_weights({"New Feed": 1.5})
        result = await get_feed_weights()
        assert "New Feed" in result
        assert "Old Feed" not in result

    async def test_empty_dict(self, db):
        await set_feed_weights({"Some Feed": 1.5})
        await set_feed_weights({})
        result = await get_feed_weights()
        assert result == {}


class TestLoadForRescore:
    async def test_returns_content(self, db):
        await save_articles([_article(id="1")], total_fetched=1)
        rows = await load_for_rescore()
        assert len(rows) == 1
        assert rows[0]["content"] == "Full article content here"
        assert rows[0]["id"] == "1"

    async def test_returns_required_fields(self, db):
        await save_articles([_article()], total_fetched=1)
        rows = await load_for_rescore()
        row = rows[0]
        for key in ("id", "title", "url", "feed_title", "published", "content"):
            assert key in row, f"Missing field: {key}"

    async def test_excludes_read_articles(self, db):
        await save_articles([_article(id="unread"), _article(id="read")], total_fetched=2)
        await set_articles_read(["read"])
        rows = await load_for_rescore()
        ids = [r["id"] for r in rows]
        assert "unread" in ids
        assert "read" not in ids
        assert await count_unread_articles() == 1

    async def test_pages_cover_every_unread_row_once(self, db):
        await save_articles([_article(id=f"a{i:02d}") for i in range(25)], total_fetched=25)
        pages = [p async for p in iter_for_rescore(page_size=10)]
        assert [len(p) for p in pages] == [10, 10, 5]
        assert sorted(r["id"] for p in pages for r in p) == [f"a{i:02d}" for i in range(25)]


# ── snooze ────────────────────────────────────────────────────────────────────


class TestSnooze:
    async def test_add_and_get_due(self, db):
        past = int(time.time()) - 10
        await add_snooze("art-1", "42", past, "My Article", "https://example.com")
        due = await get_due_snoozes()
        assert len(due) == 1
        assert due[0]["article_id"] == "art-1"
        assert due[0]["title"] == "My Article"

    async def test_not_due_in_future(self, db):
        future = int(time.time()) + 3600
        await add_snooze("art-1", "42", future, "My Article", "https://example.com")
        due = await get_due_snoozes()
        assert due == []

    async def test_delete_snooze(self, db):
        past = int(time.time()) - 10
        await add_snooze("art-1", "42", past, "My Article", "https://example.com")
        await delete_snooze("art-1")
        due = await get_due_snoozes()
        assert due == []

    async def test_add_snooze_overwrites(self, db):
        """Adding a snooze for the same article replaces the existing one."""
        past = int(time.time()) - 10
        future = int(time.time()) + 3600
        await add_snooze("art-1", "42", past, "Old Title", "https://old.com")
        await add_snooze("art-1", "42", future, "New Title", "https://new.com")
        due = await get_due_snoozes()
        assert due == []  # now in the future, not due


# ── rescore / refresh consistency ─────────────────────────────────────────────


class TestSaveArticlesConcurrentRead:
    async def test_article_read_during_rescore_does_not_abort_it(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        # mark-read is not serialised with the rescore: "1" is read between
        # load_for_rescore() and save_articles().
        await set_articles_read(["1"])

        skipped = await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)

        assert skipped == {"1"}
        unread, _, _ = await load_articles()
        assert [a["id"] for a in unread] == ["2"]
        assert [a["id"] for a in await load_read_articles()] == ["1"]


class TestSeenIdsConsistency:
    async def test_rescore_forgets_seen_ids_of_dropped_articles(self, db):
        await save_articles([_article(id="1"), _article(id="2")], total_fetched=2)
        await _mark_seen(["1", "2", "below-min"])

        await save_articles([_article(id="2")], total_fetched=2)

        # "1" fell under min_score: forgotten so the next refresh re-fetches it.
        # "below-min" was never stored, so the rescore must not touch it.
        assert await get_seen_ids() == {"2", "below-min"}

    async def test_sync_records_and_forgets_seen_ids(self, db):
        await _mark_seen(["gone"])
        await sync_articles([_article(id="new")], {"gone"}, 1, processed_ids=["new", "below-min"])
        assert await get_seen_ids() == {"new", "below-min"}

    async def test_sync_failure_does_not_record_seen_ids(self, db):
        bad = _article(id="bad")
        bad["title"] = None  # NOT NULL column: the insert fails
        with pytest.raises(IntegrityError):
            await sync_articles([bad], set(), 1, processed_ids=["bad", "below-min"])

        # Recording them would have hidden "bad" from every future refresh.
        assert await get_seen_ids() == set()

    async def test_sync_without_changes_updates_last_refresh(self, db):
        refreshed_at = await sync_articles([], set(), 7)

        assert int(await get_meta("last_refresh")) == refreshed_at
        assert await get_meta("total_fetched") == "7"


class TestSqlitePragmas:
    async def test_init_db_enables_wal_and_busy_timeout(self, tmp_path):
        from sqlalchemy import text

        import db as db_module

        await db_module.init_db(f"sqlite+aiosqlite:///{tmp_path / 'p.db'}")
        try:
            async with db_module.get_engine().connect() as conn:
                journal = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
                sync = (await conn.execute(text("PRAGMA synchronous"))).scalar()
                busy = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
        finally:
            await db_module.get_engine().dispose()
            db_module.set_engine_for_testing(None)

        assert journal == "wal"
        assert sync == 1  # NORMAL
        assert busy == 5000


class TestPlainTextMigration:
    async def test_rewrites_html_rows_once(self, tmp_path):
        from sqlalchemy import delete, insert, select

        import db as db_module
        from scorer import to_plain_text

        url = f"sqlite+aiosqlite:///{tmp_path / 'm.db'}"
        await db_module.init_db(url)
        t = db_module.articles_table
        raw = "<p>GKE &amp; Argo&nbsp;CD</p>\n\n<p>" + "<b>site</b> reliability " * 50 + "</p>"
        try:
            async with db_module.get_engine().begin() as conn:
                # Rows written by a previous release: raw HTML, escaped title.
                await conn.execute(
                    insert(t),
                    [
                        {
                            "id": f"a{i}",
                            "title": "AT&amp;T",
                            "summary": "<p>GKE &amp;</p>",
                            "content": raw,
                            "fetched_at": 1,
                            "read_at": 5 if i % 2 else None,
                        }
                        for i in range(1200)  # several migration chunks
                    ]
                    + [
                        {
                            "id": "empty",
                            "title": "e",
                            "summary": "s &amp; t",
                            "content": None,
                            "fetched_at": 1,
                            "read_at": None,
                        }
                    ],
                )
                await conn.execute(
                    delete(db_module.meta_table).where(
                        db_module.meta_table.c.key == db_module.PLAIN_TEXT_MIGRATION_KEY
                    )
                )
            await db_module.get_engine().dispose()
            await db_module.init_db(url)

            async with db_module.get_engine().connect() as conn:
                rows = {r["id"]: r for r in (await conn.execute(select(t))).mappings().all()}
            plain = to_plain_text(raw)
            assert rows["a0"]["content"] == plain
            assert rows["a0"]["summary"] == plain[:400]
            assert rows["a0"]["title"] == "AT&T"
            assert all(r["content"] == plain for k, r in rows.items() if k != "empty")
            assert rows["empty"]["summary"] == "s & t"
            assert await get_meta(db_module.PLAIN_TEXT_MIGRATION_KEY, "") != ""

            # Marked done: a second start must not touch rows again.
            async with db_module.get_engine().begin() as conn:
                await conn.execute(t.update().where(t.c.id == "a0").values(title="&amp;"))
            await db_module.get_engine().dispose()
            await db_module.init_db(url)
            async with db_module.get_engine().connect() as conn:
                title = (await conn.execute(select(t.c.title).where(t.c.id == "a0"))).scalar()
            assert title == "&amp;"
        finally:
            await db_module.get_engine().dispose()
            db_module.set_engine_for_testing(None)

    async def test_resumes_after_crash_without_stripping_twice(self, tmp_path, monkeypatch):
        """to_plain_text is single pass: rows of a committed chunk must not go through it again."""
        from sqlalchemy import delete, insert, select

        import db as db_module

        url = f"sqlite+aiosqlite:///{tmp_path / 'm.db'}"
        await db_module.init_db(url)
        t = db_module.articles_table
        monkeypatch.setattr(db_module, "DB_CHUNK_SIZE", 1)
        real = db_module.to_plain_text

        def _crash_on_second(text):
            if "second" in text:
                raise RuntimeError("crash")
            return real(text)

        try:
            async with db_module.get_engine().begin() as conn:
                await conn.execute(
                    insert(t),
                    [
                        {"id": i, "title": "t", "content": c, "fetched_at": 1}
                        for i, c in (("a", "<p>List&lt;K8s&gt;</p>"), ("b", "<p>second</p>"))
                    ],
                )
                await conn.execute(delete(db_module.meta_table))
            monkeypatch.setattr(db_module, "to_plain_text", _crash_on_second)
            with pytest.raises(RuntimeError):
                await db_module._migrate_content_to_plain_text()
            monkeypatch.setattr(db_module, "to_plain_text", real)
            await db_module._migrate_content_to_plain_text()

            async with db_module.get_engine().connect() as conn:
                rows = (await conn.execute(select(t.c.content).order_by(t.c.id))).scalars().all()
            assert rows == ["List<K8s>", "second"]
        finally:
            await db_module.get_engine().dispose()
            db_module.set_engine_for_testing(None)


async def test_scored_content_is_stored_as_is(db):
    """Already stripped at scoring: a second pass would drop `List<K8s>`."""
    await save_articles([_article(id="1") | {"_content": "List<K8s> &lt;b&gt;"}], total_fetched=1)
    assert (await load_for_rescore())[0]["content"] == "List<K8s> &lt;b&gt;"
