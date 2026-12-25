from spidy.extract import (canonical_url, detect_kind, extract_feed, extract_list,
                           extract_number, norm_text)

RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>Test</title>
<item><title>Rates held</title><link>https://example.com/a?utm_source=x</link>
<guid>item-1</guid></item>
<item><title>Oil rises</title><link>https://example.com/b</link><guid>item-2</guid></item>
</channel></rss>"""


def test_feed_extract_and_canonical_url():
    ex = extract_feed(RSS)
    assert len(ex.items) == 2
    assert ex.items[0].link == "https://example.com/a"


def test_norm_strips_tickers():
    assert "views" not in norm_text("Story  2,314 views  Updated 3 minutes ago ").lower()


def test_list_with_recipe():
    html = '<div><article><h2><a href="/n1">Headline one here today</a></h2></article>' \
           '<article><h2><a href="/n2">Headline two here today</a></h2></article></div>'
    recipe = {"item_selector": "article", "title_selector": "h2 a", "link_selector": "h2 a"}
    ex = extract_list(html, recipe, "https://example.com/news")
    assert len(ex.items) == 2
    assert ex.items[0].link == "https://example.com/n1"


def test_number():
    ex = extract_number('<span id="p">$1,234.50</span>', {"number_selector": "#p"})
    assert ex.number == 1234.5


def test_detect_kind_feed():
    assert detect_kind(RSS) == "feed"
