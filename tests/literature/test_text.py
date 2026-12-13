import pypdf
import pytest

from growbridge.literature import text
from growbridge.literature.text import ContentError, extract_text
from literature.pdf_support import pdf_pages, tiny_pdf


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


def test_a_form_keeps_its_text_because_some_pages_wrap_the_whole_body_in_one():
    html = b"<html><body><form><p>Sow lettuce at 18 C.</p></form></body></html>"
    out = extract_text(html, "text/html", 1000, "utf-8")
    assert "Sow lettuce at 18 C." in out.text


def test_pdf_whitespace_does_not_count_towards_the_limit():
    blank = " " * 40
    pdf = pdf_pages([["alpha", blank, blank, blank], ["beta gamma"]])
    out = extract_text(pdf, "application/pdf", 50)
    assert "beta gamma" in out.text and out.truncated is False


def test_pdf_pages_left_unread_at_the_limit_mark_the_text_truncated(monkeypatch):
    # The blank second page's separator takes the count past the limit, so the page loop stops
    # before the third page, yet the text kept is not longer than the limit (the separator is
    # tidied away): only the pages left unread can mark it truncated.
    read = []
    original = pypdf.PageObject.extract_text

    def counted(page, *args, **kwargs):
        read.append(page)
        return original(page, *args, **kwargs)

    monkeypatch.setattr(pypdf.PageObject, "extract_text", counted)
    out = extract_text(pdf_pages([["abcdefghij"], [], ["klm"]]), "application/pdf", 10)
    assert len(read) == 2 and out.text == "abcdefghij" and out.truncated is True


def test_pdf_pages_beyond_the_page_cap_mark_the_text_truncated(monkeypatch):
    monkeypatch.setattr(text, "MAX_PDF_PAGES", 1)
    out = extract_text(pdf_pages([["first page"], ["second page"]]), "application/pdf", 10_000)
    assert out.text == "first page" and out.truncated is True
