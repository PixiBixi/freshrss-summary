import pytest

from freshrss_client import FreshRSSClient


def _item(**overrides) -> dict:
    item = {
        "id": "tag:google.com,2005:reader/item/abc123",
        "title": "T",
        "alternate": [{"type": "text/html", "href": "https://example.com/a"}],
        "summary": {"content": "<p>x</p>"},
        "origin": {"title": "F"},
        "published": 1_700_000_000,
        "categories": [],
    }
    item.update(overrides)
    return item


@pytest.mark.parametrize("href", ["javascript:alert(1)", "data:text/html,x", "//evil.com"])
def test_non_http_url_dropped(href):
    item = _item(alternate=[{"type": "text/html", "href": href}])
    assert FreshRSSClient._parse_item(item).url == ""


def test_http_url_kept():
    assert FreshRSSClient._parse_item(_item()).url == "https://example.com/a"


def test_title_entities_decoded():
    item = _item(title="GKE &amp; Argo&nbsp;CD &#8217;26")
    assert FreshRSSClient._parse_item(item).title == "GKE & Argo\xa0CD \u201926"


def test_oversized_numeric_entity_in_title_does_not_raise():
    item = _item(title="a &#" + "1" * 5000 + ";")
    assert FreshRSSClient._parse_item(item).title == "a \ufffd"
