"""Article scoring by topic relevance."""

import html
import re
from dataclasses import dataclass, field
from typing import Any

from models import Article, ArticleDict


@dataclass
class TopicConfig:
    name: str
    keywords: list[str]
    weight: float = 1.0
    pattern: re.Pattern | None = field(default=None, init=False, repr=False)
    lowered_keywords: list[str] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self):
        if self.keywords:
            # Single compiled regex with capturing group - one findall() per topic per text
            pat = r"\b(" + "|".join(re.escape(kw) for kw in self.keywords) + r")\b"
            self.pattern = re.compile(pat)
            self.lowered_keywords = [kw.lower() for kw in self.keywords]

    def may_match(self, *texts: str) -> bool:
        """
        Whether any keyword occurs as a plain substring of `texts`.

        A cheap gate before the regex: `\\bKW\\b` can only match where `KW` occurs,
        so a topic whose keywords are all absent cannot match and its two findall()
        passes over ~10 kB of article text can be skipped outright. Deliberately
        over-inclusive - it never skips a topic the regex would have matched.
        """
        return any(kw in text for text in texts for kw in self.lowered_keywords)


@dataclass
class ScoredArticle:
    article: Article
    score: float
    matched_topics: dict[str, float]  # topic_name -> contribution score
    matched_keywords: list[str]
    feed_weight: float = 1.0
    _stripped_content: str = field(default="", repr=False)

    @property
    def top_topic(self) -> str | None:
        if not self.matched_topics:
            return None
        return max(self.matched_topics, key=lambda t: self.matched_topics[t])

    def to_dict(self) -> ArticleDict:
        stripped = self._stripped_content
        return {
            "id": self.article.id,
            "title": self.article.title,
            "url": self.article.url,
            "feed_title": self.article.feed_title,
            "published": self.article.published,
            "score": round(self.score, 2),
            "matched_topics": {k: round(v, 2) for k, v in self.matched_topics.items()},
            "matched_keywords": self.matched_keywords[:10],
            "top_topic": self.top_topic,
            "feed_weight": round(self.feed_weight, 2),
            "summary": stripped[:400],
            "_content": stripped,  # full text, stored in DB for rescore - not sent to frontend
        }


def build_topics(topics: dict[str, Any]) -> list[TopicConfig]:
    result = []
    for name, cfg in topics.items():
        result.append(
            TopicConfig(
                name=name,
                keywords=[kw.lower() for kw in cfg.get("keywords", [])],
                weight=float(cfg.get("weight", 1.0)),
            )
        )
    return result


def score_article(
    article: Article,
    topics: list[TopicConfig],
    title_weight: int = 3,
    feed_weights: dict[str, float] | None = None,
    content_is_plain: bool = False,
) -> ScoredArticle:
    """
    Score one article. `content_is_plain` is for text read back from the DB, already
    through to_plain_text: a second pass would drop decoded code such as `List<T>`.
    """
    # Not redundant: `cli.py import --file` feeds titles that are still escaped.
    title_lower = unescape_entities(article.title).lower()
    stripped_content = article.content if content_is_plain else to_plain_text(article.content)
    content_lower = stripped_content.lower()

    matched_topics: dict[str, float] = {}
    all_keywords: set[str] = set()

    for topic in topics:
        if topic.pattern is None or not topic.may_match(title_lower, content_lower):
            continue
        title_matches = topic.pattern.findall(title_lower)
        content_matches = topic.pattern.findall(content_lower)
        hits = len(title_matches) * title_weight + len(content_matches)
        if hits > 0:
            matched_topics[topic.name] = hits * topic.weight
            all_keywords.update(title_matches)
            all_keywords.update(content_matches)

    feed_weight = (feed_weights or {}).get(article.feed_title, 1.0)
    total_score = sum(matched_topics.values()) * feed_weight

    return ScoredArticle(
        article=article,
        score=total_score,
        matched_topics=matched_topics,
        matched_keywords=sorted(all_keywords),
        feed_weight=feed_weight,
        _stripped_content=stripped_content,
    )


def score_articles(
    articles: list[Article],
    topics: list[TopicConfig],
    title_weight: int = 3,
    min_score: float = 1.0,
    feed_weights: dict[str, float] | None = None,
) -> list[ScoredArticle]:
    scored = []
    for article in articles:
        result = score_article(article, topics, title_weight, feed_weights=feed_weights)
        if result.score >= min_score:
            scored.append(result)

    scored.sort(key=lambda a: a.score, reverse=True)
    return scored


def analyze_favorites(
    starred: list[Article],
    topics: list[TopicConfig],
    title_weight: int = 3,
    feed_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    Analyze starred articles to suggest weight adjustments.

    Strategy: if a topic appears in X% of starred articles, boost its weight
    by 0.5 * X (e.g. 60% hit rate → weight * 1.30). We never penalize topics
    with zero hits - absence of stars doesn't mean disinterest.

    Returns:
        total_starred  : number of starred articles analyzed
        top_keywords   : list of (keyword, count) sorted by frequency
        suggestions    : dict topic_name → {current, suggested, starred_count, starred_rate}
    """
    if not starred:
        return {"total_starred": 0, "top_keywords": [], "suggestions": {}}

    total = len(starred)
    topic_hits: dict[str, int] = {}
    keyword_freq: dict[str, int] = {}

    for article in starred:
        scored = score_article(article, topics, title_weight, feed_weights=feed_weights)
        for topic_name in scored.matched_topics:
            topic_hits[topic_name] = topic_hits.get(topic_name, 0) + 1
        for kw in scored.matched_keywords:
            keyword_freq[kw] = keyword_freq.get(kw, 0) + 1

    suggestions = {}
    for topic in topics:
        hit_count = topic_hits.get(topic.name, 0)
        hit_rate = hit_count / total
        suggested = round(topic.weight * (1 + 0.5 * hit_rate), 2) if hit_rate > 0 else topic.weight
        suggestions[topic.name] = {
            "current": topic.weight,
            "suggested": suggested,
            "starred_count": hit_count,
            "starred_rate": round(hit_rate * 100, 1),
        }

    return {
        "total_starred": total,
        "top_keywords": sorted(keyword_freq.items(), key=lambda x: -x[1]),
        "suggestions": suggestions,
    }


_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    """Remove HTML tags from text."""
    if not text:
        return ""
    # Nothing after the last ">" can be a tag. Without this cut, each "<" of an
    # unclosed run scans to the end of the text: quadratic, on feed-controlled input.
    end = text.rfind(">") + 1
    return _TAG_RE.sub(" ", text[:end]) + text[end:]


# Far longer than any valid code point, far below CPython's 4300-digit int limit.
_OVERSIZED_CHARREF_RE = re.compile(r"&#[0-9]{100,};?")


def unescape_entities(text: str) -> str:
    """html.unescape that survives a numeric entity too long for int()."""
    try:
        return html.unescape(text)
    except ValueError:
        # Same replacement character as html.unescape gives any out-of-range entity.
        return html.unescape(_OVERSIZED_CHARREF_RE.sub("\ufffd", text))


def to_plain_text(text: str) -> str:
    """
    HTML to the plain text that is scored and stored: tags dropped, entities
    decoded, whitespace collapsed.

    Single pass, NOT idempotent: run it once at ingestion, never on stored text.
    Decoded `&lt;` is content, a second pass would strip it as a tag.
    """
    if not text:
        return ""
    return " ".join(unescape_entities(_strip_html(text)).split())


DEFAULT_TOPICS: dict[str, Any] = {
    "SRE": {
        "weight": 1.5,
        "keywords": [
            "sre",
            "site reliability",
            "slo",
            "sla",
            "error budget",
            "toil",
            "incident",
            "postmortem",
            "runbook",
            "on-call",
            "oncall",
            "pagerduty",
            "chaos engineering",
            "mttr",
            "mttd",
            "capacity planning",
        ],
    },
    "Kubernetes": {
        "weight": 1.5,
        "keywords": [
            "kubernetes",
            "k8s",
            "kubectl",
            "helm",
            "kustomize",
            "pod",
            "deployment",
            "statefulset",
            "daemonset",
            "container runtime",
            "cri",
            "cni",
            "csi",
            "crd",
            "operator",
            "karpenter",
            "cluster api",
            "vcluster",
            "gateway api",
            "talos",
            "kairos",
            "k3s",
            "rke2",
            "rancher",
            "containerd",
        ],
    },
    "GKE": {
        "weight": 2.0,
        "keywords": [
            "gke",
            "google kubernetes engine",
            "google cloud",
            "gcp",
            "autopilot",
            "workload identity",
            "binary authorization",
            "cloud run",
            "artifact registry",
            "cloud armor",
            "cloud nat",
            "cloud build",
            "cloud deploy",
            "gke enterprise",
            "anthos",
        ],
    },
    "GitOps": {
        "weight": 1.5,
        "keywords": [
            "argocd",
            "argo cd",
            "argo rollouts",
            "argo workflows",
            "gitops",
            "applicationset",
            "sync wave",
            "flux",
            "fluxcd",
        ],
    },
    "Terraform": {
        "weight": 1.3,
        "keywords": [
            "terraform",
            "opentofu",
            "tofu",
            "hcl",
            "tfstate",
            "terragrunt",
            "atlantis",
            "infrastructure as code",
            "iac",
            "pulumi",
            "crossplane",
            "spacelift",
        ],
    },
    "Immutable OS": {
        "weight": 1.4,
        "keywords": [
            "immutable",
            "ostree",
            "bootc",
            "rpm-ostree",
            "flatcar",
            "coreos",
            "fedora coreos",
            "talos",
            "kairos",
            "nixos",
            "butane",
            "sysext",
        ],
    },
    "Platform Engineering": {
        "weight": 1.2,
        "keywords": [
            "platform engineering",
            "internal developer platform",
            "backstage",
            "developer experience",
            "devex",
            "golden path",
            "crossplane",
            "self-service",
            "developer portal",
        ],
    },
    "Observability": {
        "weight": 1.1,
        "keywords": [
            "prometheus",
            "grafana",
            "alertmanager",
            "loki",
            "tempo",
            "mimir",
            "thanos",
            "opentelemetry",
            "otel",
            "tracing",
            "jaeger",
            "pyroscope",
            "monitoring",
            "observability",
            "ebpf",
            "fluent bit",
            "victoria metrics",
            "datadog",
        ],
    },
    "Security": {
        "weight": 1.1,
        "keywords": [
            "cve",
            "vulnerability",
            "rbac",
            "iam",
            "secrets management",
            "vault",
            "trivy",
            "falco",
            "supply chain",
            "sbom",
            "zero trust",
            "opa",
            "gatekeeper",
            "kyverno",
            "external secrets",
            "cert-manager",
            "cosign",
            "sigstore",
            "slsa",
            "kubescape",
        ],
    },
    "CI/CD": {
        "weight": 1.0,
        "keywords": [
            "ci/cd",
            "github actions",
            "gitlab ci",
            "tekton",
            "pipeline",
            "continuous integration",
            "continuous deployment",
            "dora metrics",
            "progressive delivery",
            "canary",
            "blue-green",
            "feature flag",
            "dagger",
        ],
    },
    "Networking": {
        "weight": 1.0,
        "keywords": [
            "service mesh",
            "istio",
            "cilium",
            "calico",
            "envoy",
            "linkerd",
            "ingress",
            "gateway api",
            "ebpf",
            "network policy",
            "metallb",
            "external-dns",
            "coredns",
            "traefik",
            "bgp",
        ],
    },
    "FinOps": {
        "weight": 1.2,
        "keywords": [
            "finops",
            "cost optimization",
            "rightsizing",
            "committed use",
            "spot vm",
            "preemptible",
            "reserved instance",
            "cloud cost",
            "kubecost",
            "opencost",
            "cost allocation",
            "showback",
            "chargeback",
        ],
    },
}
