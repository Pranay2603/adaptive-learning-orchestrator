"""HTML to readable text.

Real documentation pages are mostly navigation, and they nest noise inside
noise. These tests are shaped like the pages that actually broke the extractor,
not like tidy fixtures.
"""

from __future__ import annotations

from src.extract import extract_text


def test_the_title_comes_from_the_title_tag() -> None:
    html = "<html><head><title>Closures</title></head><body><p>x</p></body></html>"
    title, _ = extract_text(html)
    assert title == "Closures"


def test_the_title_falls_back_to_the_first_heading() -> None:
    title, _ = extract_text("<html><body><h1>Ownership</h1><p>text</p></body></html>")
    assert title == "Ownership"


def test_navigation_and_chrome_are_stripped() -> None:
    html = """
    <html><body>
      <nav>Index | Modules | Search</nav>
      <div class="sidebar">Sidebar links</div>
      <main><p>A closure captures its enclosing scope.</p></main>
      <footer>Copyright 2026</footer>
    </body></html>
    """
    _, text = extract_text(html)

    assert "closure captures" in text
    assert "Index" not in text
    assert "Sidebar" not in text
    assert "Copyright" not in text


def test_nested_noise_does_not_crash_the_extractor() -> None:
    """The rustdoc shape, which is what actually broke this.

    ``find_all`` snapshots the tree; decomposing an outer element detaches its
    descendants and bs4 nulls their ``attrs``. Iterating on without re-checking
    raises ``AttributeError`` on the next element in the snapshot, and the whole
    page is lost -- which the caller only sees as an unexplained tool error.
    """
    html = """
    <html><body>
      <div class="sidebar">
        <nav class="navbar">
          <div class="toc"><a id="breadcrumb-1">Link</a></div>
          <ul><li class="nav-item"><span role="navigation">More</span></li></ul>
        </nav>
      </div>
      <main><p>Ownership means each value has a single owner.</p></main>
    </body></html>
    """
    _, text = extract_text(html)

    assert "single owner" in text
    assert "Link" not in text


def test_code_blocks_survive_and_are_fenced() -> None:
    """For a technical curriculum the code *is* the content."""
    html = """
    <html><body><main>
      <p>A function factory:</p>
      <pre>def outer():
    x = 1
    def inner():
        return x
    return inner</pre>
    </main></body></html>
    """
    _, text = extract_text(html)

    assert "```" in text
    assert "def inner():" in text


def test_an_empty_main_falls_through_to_the_body() -> None:
    """A layout shell is not the content. Keep looking."""
    body_text = "Generators suspend a function at yield and resume it later. " * 5
    html = f"<html><body><main></main><div><p>{body_text}</p></div></body></html>"

    _, text = extract_text(html)

    assert "Generators suspend" in text


def test_non_html_content_is_passed_through() -> None:
    _, text = extract_text("# Heading\n\nSome markdown.", content_type="text/markdown")
    assert text == "# Heading\n\nSome markdown."


def test_a_fragment_without_a_body_still_extracts() -> None:
    _, text = extract_text("<p>Just a fragment.</p>")
    assert "Just a fragment." in text


def test_blank_lines_are_collapsed() -> None:
    html = "<html><body><main><p>One</p><p>Two</p><p>Three</p></main></body></html>"
    _, text = extract_text(html)

    assert "\n\n\n" not in text
    assert text.strip() == text
