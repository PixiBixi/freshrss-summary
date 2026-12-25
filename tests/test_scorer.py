"""Unit tests for scorer.py - pure functions, no I/O."""

import time

import pytest

from models import Article
from scorer import (
    TopicConfig,
    _strip_html,
    analyze_favorites,
    build_topics,
    score_article,
    score_articles,
    to_plain_text,
)


def make_article(**kwargs) -> Article:
    defaults = dict(
        id="art-1",
        title="Test Article",
        url="https://example.com",
        content="",
        summary="",
        feed_title="Test Feed",
        published=1_000_000,
    )
    defaults.update(kwargs)
    return Article(**defaults)


def make_topic(name: str, keywords: list[str], weight: float = 1.0) -> TopicConfig:
    return TopicConfig(name=name, keywords=keywords, weight=weight)


# ── _strip_html ─────────────────────────────────────────────────────────────


class TestStripHtml:
    def test_removes_tags(self):
        assert _strip_html("<p>Hello <b>world</b></p>") == " Hello  world  "

    def test_empty_string(self):
        assert _strip_html("") == ""

    def test_no_tags(self):
        assert _strip_html("plain text") == "plain text"

    def test_self_closing_tags(self):
        result = _strip_html("line1<br/>line2")
        assert "line1" in result
        assert "line2" in result
        assert "<" not in result

    def test_attribute_containing_lt_is_one_tag(self):
        assert _strip_html('x<a title="a<b">y</a> 1 < 2') == "x y  1 < 2"


# ── to_plain_text ───────────────────────────────────────────────────────────

_HTML_SAMPLES = [
    "<p>Hello <b>world</b></p>",
    '<div class="post"><h1>GKE &amp; Argo&nbsp;CD</h1>\n\n<p>Use <code>kubectl</code> &lt;3</p></div>',
    "<p>Escaped markup: &lt;script&gt;alert(1)&lt;/script&gt; and &amp;lt;b&amp;gt;</p>",
    "a < b and c > d, AT&amp;T &#8217;s site <i>reliability</i>",
    "<ul><li>site</li><li>reliability</li></ul><br/>engineering&#x2026;",
    "plain text, nothing to strip",
    "",
]


class TestToPlainText:
    def test_drops_tags_decodes_entities_collapses_whitespace(self):
        assert to_plain_text("<p>GKE &amp; Argo&nbsp;CD</p>\n\n<b>x</b>") == "GKE & Argo CD x"

    def test_escaped_code_is_kept(self):
        raw = "<p>if a &lt; b and c &gt; d then List&lt;String&gt; x</p>"
        assert to_plain_text(raw) == "if a < b and c > d then List<String> x"

    def test_entities_decoded_once(self):
        assert to_plain_text("&amp;lt;b&amp;gt;") == "&lt;b&gt;"

    @pytest.mark.parametrize(
        "raw",
        ["&lt; " * 100_000, "<" * 100_000, "<a " * 100_000, "<>" * 100_000, "><" * 100_000],
        ids=["escaped", "lt-run", "open-tags", "empty-tags", "gt-lt"],
    )
    def test_linear_on_adversarial_input(self, raw):
        """Generous bound: linear is a few ms, the quadratic version took over 10 s."""
        t0 = time.perf_counter()
        to_plain_text(raw)
        assert time.perf_counter() - t0 < 1.0

    def test_oversized_numeric_entity_does_not_raise(self):
        """html.unescape hits CPython's int digit limit and raises ValueError."""
        assert to_plain_text("a &#" + "1" * 5000 + "; &amp; b") == "a \ufffd & b"

    @pytest.mark.parametrize("raw", _HTML_SAMPLES)
    def test_scoring_identical_for_raw_and_stored_text(self, raw):
        """The DB stores `_content`, scored as is by a rescore: it must match the ingest score."""
        topics = [
            make_topic("SRE", ["site reliability", "reliability", "argo cd"], weight=1.5),
            make_topic("K8s", ["gke", "kubectl", "at&t", "script"]),
        ]
        from_raw = score_article(make_article(title="GKE &amp; SRE", content=raw), topics)
        stored = from_raw.to_dict()["_content"]
        from_db = score_article(
            make_article(title="GKE &amp; SRE", content=stored), topics, content_is_plain=True
        )
        assert from_db.to_dict() == from_raw.to_dict()

    def test_entities_decoded_before_keyword_matching(self):
        topic = make_topic("SRE", ["argo cd", "at&t"])
        art = make_article(title="AT&amp;T", content="<p>Argo&nbsp;CD</p>")
        assert score_article(art, [topic], title_weight=1).matched_keywords == ["argo cd", "at&t"]


# ── TopicConfig ──────────────────────────────────────────────────────────────


class TestTopicConfig:
    def test_pattern_compiled(self):
        t = make_topic("k8s", ["kubernetes", "kubectl"])
        assert t.pattern is not None
        assert t.pattern.findall("kubernetes is cool") == ["kubernetes"]

    def test_no_keywords_no_pattern(self):
        t = make_topic("empty", [])
        assert t.pattern is None

    def test_word_boundary(self):
        t = make_topic("k8s", ["go"])
        # "go" inside "google" should not match (word boundary)
        assert t.pattern.findall("google cloud") == []
        assert t.pattern.findall("go programming") == ["go"]


# ── build_topics ─────────────────────────────────────────────────────────────


class TestBuildTopics:
    def test_builds_from_config(self):
        topics_cfg = {
            "Kubernetes": {"keywords": ["kubernetes", "kubectl"], "weight": 2.0},
            "Terraform": {"keywords": ["terraform"], "weight": 1.5},
        }
        topics = build_topics(topics_cfg)
        assert len(topics) == 2
        assert {t.name for t in topics} == {"Kubernetes", "Terraform"}

    def test_keywords_lowercased(self):
        topics_cfg = {"SRE": {"keywords": ["Prometheus", "Grafana"]}}
        topics = build_topics(topics_cfg)
        assert topics[0].keywords == ["prometheus", "grafana"]

    def test_weight_default(self):
        topics_cfg = {"X": {"keywords": ["x"]}}
        topics = build_topics(topics_cfg)
        assert topics[0].weight == 1.0

    def test_empty_config(self):
        assert build_topics({}) == []


# ── score_article ─────────────────────────────────────────────────────────────


class TestScoreArticle:
    def test_no_match(self):
        article = make_article(title="Nothing relevant", content="some random text")
        topic = make_topic("k8s", ["kubernetes"])
        result = score_article(article, [topic])
        assert result.score == 0
        assert result.matched_topics == {}
        assert result.matched_keywords == []

    def test_title_match_weighted(self):
        article = make_article(title="kubernetes tutorial", content="")
        topic = make_topic("k8s", ["kubernetes"], weight=1.0)
        result = score_article(article, [topic], title_weight=3)
        # 1 title match × 3 = 3 hits × weight 1.0 = 3.0
        assert result.score == 3.0
        assert "k8s" in result.matched_topics
        assert "kubernetes" in result.matched_keywords

    def test_content_match(self):
        article = make_article(title="intro", content="<p>kubernetes is great</p>")
        topic = make_topic("k8s", ["kubernetes"], weight=2.0)
        result = score_article(article, [topic], title_weight=3)
        # 0 title + 1 content = 1 hit × weight 2.0 = 2.0
        assert result.score == 2.0

    def test_html_stripped_before_matching(self):
        article = make_article(title="test", content="<div>kubernetes</div>")
        topic = make_topic("k8s", ["kubernetes"])
        result = score_article(article, [topic])
        assert result.score > 0

    def test_multiple_keywords_same_topic(self):
        article = make_article(title="kubernetes kubectl demo", content="")
        topic = make_topic("k8s", ["kubernetes", "kubectl"], weight=1.0)
        result = score_article(article, [topic], title_weight=3)
        # 2 title matches × 3 = 6 hits
        assert result.score == 6.0
        assert set(result.matched_keywords) == {"kubernetes", "kubectl"}

    def test_multiple_topics(self):
        article = make_article(title="kubernetes terraform", content="argocd")
        topics = [
            make_topic("k8s", ["kubernetes"], weight=1.0),
            make_topic("tf", ["terraform"], weight=2.0),
            make_topic("cd", ["argocd"], weight=1.5),
        ]
        result = score_article(article, topics, title_weight=3)
        assert "k8s" in result.matched_topics
        assert "tf" in result.matched_topics
        assert "cd" in result.matched_topics
        assert result.score > 0

    def test_top_topic_is_highest_scorer(self):
        # "kubernetes" twice in title → k8s wins
        article = make_article(title="kubernetes kubernetes", content="terraform")
        topics = [
            make_topic("k8s", ["kubernetes"], weight=1.0),
            make_topic("tf", ["terraform"], weight=1.0),
        ]
        result = score_article(article, topics, title_weight=3)
        assert result.top_topic == "k8s"

    def test_top_topic_none_when_no_match(self):
        article = make_article(title="nothing")
        result = score_article(article, [make_topic("k8s", ["kubernetes"])])
        assert result.top_topic is None

    def test_no_topics(self):
        article = make_article(title="kubernetes")
        result = score_article(article, [])
        assert result.score == 0


# ── score_articles ────────────────────────────────────────────────────────────


class TestScoreArticles:
    def test_min_score_filter(self):
        articles = [
            make_article(id="match", title="kubernetes"),
            make_article(id="no-match", title="nothing"),
        ]
        topic = make_topic("k8s", ["kubernetes"], weight=1.0)
        result = score_articles(articles, [topic], title_weight=3, min_score=1.0)
        assert len(result) == 1
        assert result[0].article.id == "match"

    def test_sorted_by_score_desc(self):
        articles = [
            make_article(id="low", title="kubernetes"),
            make_article(id="high", title="kubernetes kubernetes"),
        ]
        topic = make_topic("k8s", ["kubernetes"])
        result = score_articles(articles, [topic], title_weight=3, min_score=0)
        assert result[0].article.id == "high"

    def test_empty_articles(self):
        assert score_articles([], [make_topic("k8s", ["kubernetes"])]) == []

    def test_no_topics_all_score_zero(self):
        articles = [make_article(title="kubernetes")]
        result = score_articles(articles, [], min_score=0)
        assert len(result) == 1
        assert result[0].score == 0


# ── ScoredArticle.to_dict ─────────────────────────────────────────────────────


class TestToDict:
    def test_structure(self):
        article = make_article(
            id="x",
            title="k8s article",
            url="http://x.com",
            content="kubernetes is cool",
            feed_title="Feed",
        )
        topic = make_topic("k8s", ["kubernetes"])
        d = score_article(article, [topic]).to_dict()

        for key in (
            "id",
            "title",
            "url",
            "feed_title",
            "published",
            "score",
            "matched_topics",
            "matched_keywords",
            "top_topic",
            "summary",
            "_content",
        ):
            assert key in d, f"Missing key: {key}"

    def test_keywords_capped_at_10(self):
        many_kw = [f"kw{i}" for i in range(15)]
        topic = make_topic("t", many_kw)
        content = " ".join(many_kw)
        article = make_article(content=content)
        d = score_article(article, [topic]).to_dict()
        assert len(d["matched_keywords"]) <= 10

    def test_summary_capped_at_400(self):
        long_content = "kubernetes " * 100
        article = make_article(content=long_content)
        topic = make_topic("k8s", ["kubernetes"])
        d = score_article(article, [topic]).to_dict()
        assert len(d["summary"]) <= 400

    def test_score_rounded(self):
        article = make_article(title="kubernetes", content="kubernetes")
        topic = make_topic("k8s", ["kubernetes"], weight=1.333)
        d = score_article(article, [topic], title_weight=3).to_dict()
        # score should be rounded to 2 decimal places
        assert d["score"] == round(d["score"], 2)


# ── TestFeedWeights ───────────────────────────────────────────────────────────


class TestFeedWeights:
    def test_multiplier_applied_to_score(self):
        # 1 title match × title_weight 3 = 3.0, then × 0.5 = 1.5
        article = make_article(title="kubernetes", feed_title="Hacker News")
        topic = make_topic("k8s", ["kubernetes"], weight=1.0)
        result = score_article(article, [topic], title_weight=3, feed_weights={"Hacker News": 0.5})
        assert result.score == pytest.approx(1.5)

    def test_feed_weight_stored_on_result(self):
        article = make_article(title="kubernetes", feed_title="Hacker News")
        topic = make_topic("k8s", ["kubernetes"])
        result = score_article(article, [topic], feed_weights={"Hacker News": 2.0})
        assert result.feed_weight == pytest.approx(2.0)

    def test_unknown_feed_defaults_to_1(self):
        article = make_article(title="kubernetes", feed_title="Unknown Feed")
        topic = make_topic("k8s", ["kubernetes"], weight=1.0)
        result = score_article(article, [topic], title_weight=3, feed_weights={"Other Feed": 0.5})
        assert result.score == pytest.approx(3.0)
        assert result.feed_weight == pytest.approx(1.0)

    def test_none_feed_weights_defaults_to_1(self):
        article = make_article(title="kubernetes", feed_title="Any Feed")
        topic = make_topic("k8s", ["kubernetes"], weight=1.0)
        result = score_article(article, [topic], title_weight=3, feed_weights=None)
        assert result.score == pytest.approx(3.0)
        assert result.feed_weight == pytest.approx(1.0)

    def test_to_dict_includes_feed_weight(self):
        article = make_article(title="kubernetes", feed_title="Hacker News")
        topic = make_topic("k8s", ["kubernetes"])
        d = score_article(article, [topic], feed_weights={"Hacker News": 1.5}).to_dict()
        assert "feed_weight" in d
        assert d["feed_weight"] == pytest.approx(1.5)

    def test_score_articles_forwards_feed_weights(self):
        articles = [make_article(id="a", title="kubernetes", feed_title="HN")]
        topic = make_topic("k8s", ["kubernetes"], weight=1.0)
        result = score_articles(
            articles, [topic], title_weight=3, min_score=0, feed_weights={"HN": 0.5}
        )
        assert result[0].score == pytest.approx(1.5)


# ── analyze_favorites ─────────────────────────────────────────────────────────


class TestAnalyzeFavorites:
    def test_empty_returns_defaults(self):
        result = analyze_favorites([], [])
        assert result == {"total_starred": 0, "top_keywords": [], "suggestions": {}}

    def test_hit_rate_calculation(self):
        articles = [
            make_article(id="1", title="kubernetes deploy"),
            make_article(id="2", title="kubernetes tutorial"),
            make_article(id="3", title="terraform plan"),
        ]
        topics = [
            make_topic("k8s", ["kubernetes"], weight=1.0),
            make_topic("tf", ["terraform"], weight=1.0),
        ]
        result = analyze_favorites(articles, topics, title_weight=3)

        assert result["total_starred"] == 3
        k8s = result["suggestions"]["k8s"]
        tf = result["suggestions"]["tf"]
        assert k8s["starred_count"] == 2
        assert tf["starred_count"] == 1
        assert k8s["starred_rate"] == pytest.approx(66.7, abs=0.1)

    def test_suggested_weight_increases_with_hits(self):
        articles = [make_article(title="kubernetes") for _ in range(10)]
        topics = [make_topic("k8s", ["kubernetes"], weight=2.0)]
        result = analyze_favorites(articles, topics)
        assert result["suggestions"]["k8s"]["suggested"] > 2.0

    def test_no_hits_weight_unchanged(self):
        articles = [make_article(title="random news")]
        topics = [make_topic("k8s", ["kubernetes"], weight=3.0)]
        result = analyze_favorites(articles, topics)
        assert result["suggestions"]["k8s"]["suggested"] == 3.0

    def test_top_keywords_sorted_by_frequency(self):
        articles = [
            make_article(title="kubernetes kubernetes kubernetes"),
            make_article(title="terraform"),
        ]
        topics = [
            make_topic("k8s", ["kubernetes"]),
            make_topic("tf", ["terraform"]),
        ]
        result = analyze_favorites(articles, topics, title_weight=3)
        keywords = [kw for kw, _ in result["top_keywords"]]
        assert keywords[0] == "kubernetes"


class TestSubstringGate:
    """The substring gate must never change what the regex would have matched.

    `\\bKW\\b` can only match where `KW` occurs as a substring, so skipping a topic
    whose keywords are all absent is safe. This locks that invariant in: a gate
    that ever became under-inclusive would silently drop articles from the feed.
    """

    _TOPICS = [
        TopicConfig(name="K8s", keywords=["kubernetes", "pod", "gke"], weight=2.0),
        TopicConfig(name="Overlap", keywords=["pod security", "gke enterprise"], weight=1.5),
        TopicConfig(name="Absent", keywords=["quantum", "blockchain"], weight=3.0),
    ]

    def _score_without_gate(self, article, topics, title_weight=3):
        """Reference implementation: regex on every topic, no gate."""
        title = article.title.lower()
        content = to_plain_text(article.content).lower()
        out = {}
        for topic in topics:
            if topic.pattern is None:
                continue
            hits = len(topic.pattern.findall(title)) * title_weight + len(
                topic.pattern.findall(content)
            )
            if hits:
                out[topic.name] = hits * topic.weight
        return out

    @pytest.mark.parametrize(
        "title,content",
        [
            ("Kubernetes pod restart", "A pod crashed on gke today"),
            ("GKE enterprise rollout", "pod security policy on gke enterprise"),
            ("Nothing relevant here", "just a cooking recipe with no keywords"),
            ("pod", "pod pod pod"),
            ("", ""),
        ],
    )
    def test_gate_matches_ungated_scoring(self, title, content):
        article = Article(
            id="1",
            title=title,
            url="u",
            content=content,
            summary="",
            feed_title="Feed",
            published=0,
        )
        scored = score_article(article, self._TOPICS)
        assert scored.matched_topics == self._score_without_gate(article, self._TOPICS)

    def test_gate_skips_topics_with_no_keyword_present(self):
        absent = self._TOPICS[2]
        assert not absent.may_match("kubernetes pod", "nothing about physics")

    def test_gate_is_over_inclusive_not_under(self):
        """A substring without word boundaries still opens the gate - then scores 0."""
        topic = TopicConfig(name="T", keywords=["pod"], weight=1.0)
        assert topic.may_match("podcast episode", ""), "substring present → gate opens"
        article = Article(
            id="1",
            title="podcast episode",
            url="u",
            content="",
            summary="",
            feed_title="F",
            published=0,
        )
        assert score_article(article, [topic]).matched_topics == {}, "but \\b rejects it"
