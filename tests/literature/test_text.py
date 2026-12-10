import pytest

from growbridge.literature.text import ContentError, extract_text
from literature.pdf_support import tiny_pdf


def test_html_keeps_the_article_and_drops_script_style_and_navigation():
    html = (
        b"<html><nav>Menu</nav><script>evil()</script><style>p{}</style>"
        b"<main><p>Tomato seedlings grow best at 22 \xc2\xb0C.</p></main><footer>x</footer></html>"
    )
    out = extract_text(html, "text/html", 10_000, "utf-8")
    assert "Tomato seedlings grow best at 22 °C." in out.text
    assert "Menu" not in out.text and "evil" not in out.text and "x" not in out.text.split()
    assert out.truncated is False


def test_the_declared_charset_decodes_the_page():
    out = extract_text(b"<p>caf\xe9</p>", "text/html", 100, "latin-1")
    assert "café" in out.text


def test_plain_text_is_kept():
    out = extract_text(b"Leaves need light.", "text/plain", 100)
    assert out.text == "Leaves need light."


def test_pdf_text_is_extracted():
    out = extract_text(tiny_pdf(["Optimum temperature 24 C"]), "application/pdf", 10_000)
    assert "Optimum temperature 24 C" in out.text


def test_text_beyond_the_limit_is_cut_and_marked():
    out = extract_text(b"abcdefghijklmnopqrstuvwxyz", "text/plain", 10)
    assert len(out.text) == 10 and out.truncated is True


def test_an_image_is_refused():
    with pytest.raises(ContentError) as info:
        extract_text(b"\x89PNG", "image/png", 100)
    assert info.value.reason == "content_type_not_allowed"


def test_a_page_with_only_scripts_has_no_readable_text():
    with pytest.raises(ContentError) as info:
        extract_text(b"<html><script>x()</script></html>", "text/html", 100, "utf-8")
    assert info.value.reason == "no_readable_text"


def test_a_broken_pdf_is_unreadable():
    with pytest.raises(ContentError) as info:
        extract_text(b"%PDF-1.4 garbage", "application/pdf", 100)
    assert info.value.reason == "pdf_unreadable"
