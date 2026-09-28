from fellowship_curator.ui.format import rich_text


def test_rich_text_links_urls_and_keeps_breaks() -> None:
    text = "Fun & games.\n\nListed by Block Club: https://example.org/a?b=1&c=2."
    assert rich_text(text) == (
        "Fun &amp; games.<br><br>Listed by Block Club: "
        "<a href='https://example.org/a?b=1&amp;c=2'>https://example.org/a?b=1&amp;c=2</a>."
    )


def test_rich_text_escapes_markup() -> None:
    assert rich_text("<b>x</b>") == "&lt;b&gt;x&lt;/b&gt;"
