"""The SSRF guards.

``fetch_page`` takes a URL that ultimately came from a language model. These
tests are the reason that is safe, so they are written as attacks rather than
as coverage: each one is a specific bypass that a naive implementation permits.
"""

from __future__ import annotations

import pytest

from src.fetch import UrlRejectedError, check_url, is_domain_allowed, is_public_address

ALLOWED = ("docs.python.org", "developer.mozilla.org", "react.dev")


# ---------------------------------------------------------------------------
# Domain matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "docs.python.org",
        "DOCS.PYTHON.ORG",
        "docs.python.org.",  # a fully-qualified name with the root dot
        "cdn.docs.python.org",  # a subdomain of an allowed domain
        "react.dev",
    ],
)
def test_allowed_hosts_are_accepted(host: str) -> None:
    assert is_domain_allowed(host, ALLOWED) is True


@pytest.mark.parametrize(
    ("host", "attack"),
    [
        ("docs.python.org.attacker.com", "suffix confusion: a naive endswith accepts this"),
        ("notdocs.python.org", "prefix confusion: the label boundary is missing"),
        ("evil.com", "not on the list at all"),
        ("python.org", "parent domain of an allowed subdomain is not itself allowed"),
        ("react.dev.evil.co", "suffix confusion again, on a short domain"),
        ("", "empty host"),
        ("docs.python.org.evil", "trailing label swap"),
    ],
)
def test_lookalike_hosts_are_rejected(host: str, attack: str) -> None:
    assert is_domain_allowed(host, ALLOWED) is False, attack


# ---------------------------------------------------------------------------
# Address classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "what"),
    [
        ("127.0.0.1", "loopback"),
        ("10.0.0.5", "private class A"),
        ("192.168.1.1", "private class C"),
        ("172.16.0.1", "private class B"),
        ("169.254.169.254", "cloud instance metadata service"),
        ("0.0.0.0", "unspecified"),
        ("::1", "IPv6 loopback"),
        ("fe80::1", "IPv6 link-local"),
        ("fc00::1", "IPv6 unique-local"),
        ("::ffff:127.0.0.1", "loopback wearing an IPv6 hat"),
        ("::ffff:169.254.169.254", "metadata service, IPv4-mapped"),
        ("224.0.0.1", "multicast"),
        ("not-an-address", "unparseable"),
    ],
)
def test_non_public_addresses_are_rejected(address: str, what: str) -> None:
    assert is_public_address(address) is False, what


@pytest.mark.parametrize("address", ["8.8.8.8", "151.101.1.140", "2606:4700::1111"])
def test_public_addresses_are_accepted(address: str) -> None:
    assert is_public_address(address) is True


# ---------------------------------------------------------------------------
# check_url, end to end
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("file:///etc/passwd", "scheme_not_allowed"),
        ("file://C:/Windows/win.ini", "scheme_not_allowed"),
        ("gopher://docs.python.org/", "scheme_not_allowed"),
        ("ftp://docs.python.org/x", "scheme_not_allowed"),
        # A literal IP can never be on a domain allowlist, and accepting one
        # would make every other guard pointless.
        ("http://169.254.169.254/latest/meta-data/", "domain_not_allowed"),
        ("http://127.0.0.1:5432/", "domain_not_allowed"),
        ("http://[::1]:8000/", "domain_not_allowed"),
        ("https://evil.com/docs.python.org", "domain_not_allowed"),
        ("https://docs.python.org.attacker.com/x", "domain_not_allowed"),
        ("https:///nohost", "invalid_url"),
    ],
)
async def test_check_url_refuses_hostile_urls(url: str, code: str) -> None:
    with pytest.raises(UrlRejectedError) as exc_info:
        await check_url(url)
    assert exc_info.value.code == code


async def test_credentials_and_fragment_are_stripped_from_an_accepted_url(monkeypatch) -> None:
    """``user:pass@`` in a URL is a classic parser-confusion vector.

    The host used for the allowlist check is the real one either way, but the
    normalized URL must not carry credentials onward into a request.
    """
    from src import fetch

    async def fake_resolve(host: str) -> tuple[str, ...]:
        assert host == "docs.python.org"
        return ("151.101.1.223",)

    monkeypatch.setattr(fetch, "resolve_host", fake_resolve)

    checked = await fetch.check_url("https://user:pass@docs.python.org/3/tutorial/#section")

    assert checked.host == "docs.python.org"
    assert "user" not in checked.url
    assert "#" not in checked.url
    assert checked.url == "https://docs.python.org/3/tutorial/"


async def test_an_allowlisted_name_resolving_inward_is_refused(monkeypatch) -> None:
    """DNS is not trusted just because the name is.

    An allowlisted domain whose A record points at the metadata service is the
    interesting attack, and the domain check alone does not catch it.
    """
    from src import fetch

    async def fake_resolve(host: str) -> tuple[str, ...]:
        return ("169.254.169.254",)

    monkeypatch.setattr(fetch, "resolve_host", fake_resolve)

    with pytest.raises(UrlRejectedError) as exc_info:
        await fetch.check_url("https://docs.python.org/3/")

    assert exc_info.value.code == "address_not_allowed"


async def test_a_host_with_one_bad_address_among_good_ones_is_refused(monkeypatch) -> None:
    """Every resolved address must be public, not just the first one."""
    from src import fetch

    async def fake_resolve(host: str) -> tuple[str, ...]:
        return ("151.101.1.223", "10.0.0.7")

    monkeypatch.setattr(fetch, "resolve_host", fake_resolve)

    with pytest.raises(UrlRejectedError) as exc_info:
        await fetch.check_url("https://docs.python.org/3/")

    assert exc_info.value.code == "address_not_allowed"
