"""HTML to readable text.

Documentation pages are mostly navigation. A naive ``get_text()`` on
docs.python.org returns the sidebar, the version switcher and the footer before
it reaches a sentence about the topic -- which then gets chunked, embedded and
retrieved as if it were teaching material.

So: strip the non-content elements, then prefer a recognised main-content
container over the whole body, and only fall back to ``<body>`` when a page has
no discernible structure.

Code blocks are kept and fenced. For a technical curriculum the code *is* the
content, and flattening it into prose loses the one thing a worked example
needs.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

#: Removed outright. Their text is never teaching material.
_STRIP_TAGS = (
    "script",
    "style",
    "noscript",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "svg",
    "iframe",
    "template",
    "button",
)

#: Tried in order. The first hit wins, so the most specific selector is first.
_MAIN_SELECTORS = (
    "main",
    "[role=main]",
    "article",
    "div.document",  # Sphinx
    "div.body",  # Sphinx
    "div.md-content",  # MkDocs Material
    "div.theme-doc-markdown",  # Docusaurus
    "div#content",
    "div.content",
)

#: Class/id fragments that mark chrome inside an otherwise-good container.
_NOISE_PATTERN = re.compile(
    r"(sidebar|navbar|nav-|breadcrumb|toc\b|table-of-contents|footer|header|"
    r"cookie|banner|advert|related-|edit-this-page|feedback|skip-link)",
    re.IGNORECASE,
)

_BLANK_LINES = re.compile(r"\n{3,}")
_TRAILING_SPACE = re.compile(r"[ \t]+\n")


def _is_live(element: object) -> bool:
    """Whether a snapshotted element is still attached to the tree.

    ``find_all`` returns a list, and decomposing one element detaches its whole
    subtree -- bs4 sets ``attrs`` to None on the descendants. Every later
    iteration over that snapshot would then blow up on an attribute access, so
    each element is re-checked before it is touched. Real documentation nests
    noise inside noise constantly (a ``nav`` inside a ``sidebar`` div), which is
    why this is the common case rather than the edge case.
    """
    return (
        isinstance(element, Tag)
        and not getattr(element, "decomposed", False)
        and element.attrs is not None
    )


def _attribute_text(element: Tag, name: str) -> str:
    """Read one attribute as a string.

    ``class`` comes back as a list from a multi-valued parser and as a plain
    string otherwise, and the difference is not worth caring about here.
    """
    value = element.attrs.get(name)
    if value is None:
        return ""
    if isinstance(value, list):
        return " ".join(str(item) for item in value)
    return str(value)


def _drop_noise(root: Tag) -> None:
    for tag_name in _STRIP_TAGS:
        for element in root.find_all(tag_name):
            if _is_live(element):
                element.decompose()

    for element in root.find_all(True):
        if not _is_live(element):
            continue
        identifiers = " ".join(_attribute_text(element, name) for name in ("class", "id", "role"))
        if identifiers.strip() and _NOISE_PATTERN.search(identifiers):
            element.decompose()


def _fence_code(root: Tag) -> None:
    """Wrap ``<pre>`` blocks in markdown fences before the text is flattened."""
    for pre in root.find_all("pre"):
        if not _is_live(pre):
            continue
        code = pre.get_text("\n").strip("\n")
        if not code:
            pre.decompose()
            continue
        pre.string = f"\n```\n{code}\n```\n"


def _select_main(soup: BeautifulSoup) -> Tag:
    for selector in _MAIN_SELECTORS:
        found = soup.select_one(selector)
        # A "main" container with almost no text is a layout shell, not the
        # content; keep looking rather than returning an empty page.
        if isinstance(found, Tag) and len(found.get_text(strip=True)) > 200:
            return found
    # A fragment with no <body> is still worth extracting from, and
    # BeautifulSoup itself is Tag-compatible for that purpose.
    body = soup.body
    return body if isinstance(body, Tag) else soup


def _collapse(text: str) -> str:
    text = _TRAILING_SPACE.sub("\n", text)
    text = _BLANK_LINES.sub("\n\n", text)
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


def extract_text(html: str, *, content_type: str = "text/html") -> tuple[str, str]:
    """Return ``(title, cleaned_text)``.

    Non-HTML text formats are passed through with only whitespace collapsing --
    a markdown or reStructuredText page is already the content.
    """
    if content_type and not content_type.startswith(("text/html", "application/xhtml")):
        return "", _collapse(html)

    soup = BeautifulSoup(html, "html.parser")

    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    if not title:
        heading = soup.find("h1")
        if heading is not None:
            title = heading.get_text(" ", strip=True)

    main = _select_main(soup)
    _drop_noise(main)
    _fence_code(main)

    # Newline separator rather than space: it preserves the block structure that
    # the chunker later splits on.
    return title, _collapse(main.get_text("\n"))
