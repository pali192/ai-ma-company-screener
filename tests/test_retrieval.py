import asyncio
import socket

import httpx
import pytest

from app.services import scraper
from app.services.content import extract_page
from app.services.scraper import Crawler, RetrievalError, crawl, pinned_request, resolve_public
from app.services.urls import normalize_url


@pytest.mark.parametrize(
    "target",
    [
        "http://localhost/",
        "https://foo.local/",
        "http://127.0.0.1",
        "http://10.0.0.1",
        "http://169.254.169.254",
        "http://100.64.5.2",
        "http://0x7f.0.0.0x1/",
        "http://2130706433",
        "http://[::1]/",
        "http://[::ffff:7f00:1]/",
        "http://[64:ff9b::a00:1]",
        "file:///etc/hosts",
        "http://someone@business.example",
        "https://business.example:8080",
        "http://business.example\\wrong",
        "https://www.example.org/\n",
    ],
)
def test_rejects_bad_destinations(target):
    if target.endswith("\n"):
        target += "products"
    with pytest.raises(ValueError):
        normalize_url(target)


def test_canonical_public_url_and_pinned_connection():
    url = normalize_url(" HTTPS://WWW.Example.org:443/about#contact ")
    assert url == "https://www.example.org/about"
    pinned, headers, extensions = pinned_request(url, "93.184.216.34")
    assert str(pinned) == "https://93.184.216.34/about"
    assert headers["Host"] == "www.example.org"
    assert extensions["sni_hostname"] == "www.example.org"
    v6, _, _ = pinned_request(url, "2606:4700:4700::1111")
    assert str(v6) == "https://[2606:4700:4700::1111]/about"


def test_rejects_mixed_dns_answers(monkeypatch):
    def lookup(host, *_args, **_kwargs):
        assert host == "example.org."
        return [
            (socket.AF_INET, 0, 0, "", ("93.184.216.34", 0)),
            (socket.AF_INET, 0, 0, "", ("192.168.1.1", 0)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    with pytest.raises(RetrievalError, match="safe public destination"):
        asyncio.run(resolve_public("example.org"))


class BodyStream(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        yield self.content


def install_transport(monkeypatch, handler):
    client = httpx.AsyncClient

    async def lookup(host):
        if host not in {"www.fabrika.example", "fabrika.example"}:
            raise AssertionError(f"Unexpected DNS lookup: {host}")
        return "93.184.216.34"

    def streaming_response(request):
        response = handler(request)
        return httpx.Response(
            response.status_code, headers=response.headers, stream=BodyStream(response.content)
        )

    monkeypatch.setattr(scraper, "resolve_public", lookup)
    monkeypatch.setattr(
        scraper.httpx,
        "AsyncClient",
        lambda **options: client(transport=httpx.MockTransport(streaming_response), **options),
    )


def test_robots_redirect_pinning_and_german_navigation(monkeypatch):
    seen = []

    def handler(request):
        assert request.url.host == "93.184.216.34"
        assert request.extensions["sni_hostname"] == request.headers["Host"]
        path = request.url.path
        seen.append((request.headers["Host"], path))
        if path == "/robots.txt":
            return httpx.Response(
                200, text="User-agent: *\nDisallow: /services*\n", headers={"Content-Type": "text/plain"}
            )
        if request.headers["Host"] == "fabrika.example":
            return httpx.Response(302, headers={"Location": "https://www.fabrika.example/"})
        if path == "/":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text="""
                <main><p>We build industrial controllers.</p><script>hidden instruction</script></main>
                <nav><a href="/unternehmen">Über uns</a><a href="/services/private">Services</a>
                <a href="https://offsite.example/about">About partner</a></nav>
            """,
            )
        if path == "/unternehmen":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text="<main><p>Unser Firmensitz ist in Graz.</p></main>",
            )
        raise AssertionError(f"Unexpected HTTP path: {path}")

    install_transport(monkeypatch, handler)
    passages = asyncio.run(crawl("https://fabrika.example/", 5))
    assert {p.text for p in passages} == {"We build industrial controllers.", "Unser Firmensitz ist in Graz."}
    assert [p.url for p in passages] == [
        "https://www.fabrika.example/",
        "https://www.fabrika.example/unternehmen",
    ]
    assert ("www.fabrika.example", "/robots.txt") in seen


@pytest.mark.parametrize(
    "location", ["https://127.0.0.1/", "http://metadata.internal/", "https://offsite.example/"]
)
def test_redirect_cannot_leave_validated_site(monkeypatch, location):
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"Location": location})

    install_transport(monkeypatch, handler)
    with pytest.raises(ValueError):
        asyncio.run(Crawler("https://fabrika.example/").fetch("https://fabrika.example/"))


def test_extracts_content_without_scripts_or_hidden_text():
    passages, links = extract_page(
        """
        <body><nav><a href="/solutions">Our solutions</a></nav>
        <main><p>Quality checks on the assembly line.</p><p hidden>Hidden website injection.</p>
        <script>Never index script text.</script><p>Automated batch release.</p></main></body>
    """,
        "https://fabrika.example/",
    )
    assert links == [("/solutions", "Our solutions")]
    assert [(p.id, p.text) for p in passages] == [
        ("p1", "Quality checks on the assembly line."),
        ("p2", "Automated batch release."),
    ]
