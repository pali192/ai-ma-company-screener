import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urljoin, urlsplit

import httpx
from protego import Protego

from app.schemas import Passage
from app.services.content import extract_page
from app.services.urls import normalize_url, public_ip, site_key

USER_AGENT = "DealScreenAI"
REDIRECTS = {301, 302, 303, 307, 308}
PAGE_BYTES = 800_000
ROBOTS_BYTES = 100_000
NAVIGATION = re.compile(
    r"(?<!\w)(about|company|companies|unternehmen|über uns|ueber[- ]uns|produkte?|products?|"
    r"solutions?|lösungen|loesungen|leistungen|services?|dienstleistungen|industries|branchen)(?!\w)",
    re.IGNORECASE,
)


class RetrievalError(ValueError):
    pass


async def resolve_public(hostname: str) -> str:
    try:
        return public_ip(str(ipaddress.ip_address(hostname)))
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        answers = await asyncio.wait_for(loop.getaddrinfo(hostname + ".", None, type=socket.SOCK_STREAM), 4)
        addresses = list(dict.fromkeys(public_ip(answer[4][0]) for answer in answers))
        if not addresses:
            raise ValueError("No public addresses")
        return addresses[0]
    except (OSError, ValueError, TimeoutError) as error:
        raise RetrievalError("Website DNS could not be resolved to a safe public destination") from error


def pinned_request(url: str, address: str) -> tuple[httpx.URL, dict, dict]:
    parts = urlsplit(url)
    hostname = parts.hostname
    pinned = httpx.URL(url).copy_with(host=public_ip(address))
    headers = {"Host": parts.netloc, "User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    return pinned, headers, {"sni_hostname": hostname}


@dataclass
class Fetched:
    url: str
    status: int
    text: str


class Crawler:
    def __init__(self, website: str):
        self.site = site_key(website)
        self.policies: dict[str, Protego] = {}
        self.last_request = 0.0
        self.delay = 0.35

    async def robots(self, url: str) -> Protego:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.policies:
            target = origin + "/robots.txt"
            response = await self.fetch(target, robots_request=True)
            if response.status >= 400 and response.status not in {404, 410}:
                raise RetrievalError("The website restricts crawler access")
            policy = Protego.parse(response.text)
            delay = policy.crawl_delay(USER_AGENT)
            request_rate = policy.request_rate(USER_AGENT)
            if request_rate and request_rate.requests:
                delay = max(delay or 0, request_rate.seconds / request_rate.requests)
            if delay and delay > 10:
                raise RetrievalError("The site requires a crawl delay beyond the retrieval limit")
            self.delay = max(self.delay, delay or 0)
            self.policies[origin] = policy
        return self.policies[origin]

    async def fetch(self, target: str, *, robots_request: bool = False) -> Fetched:
        for _ in range(5):
            url = str(httpx.URL(normalize_url(target)))
            if site_key(url) != self.site:
                raise RetrievalError("A redirect left the company website")
            if not robots_request:
                policy = await self.robots(url)
                if not policy.can_fetch(url, USER_AGENT):
                    raise RetrievalError("robots.txt disallows this page")
            address = await resolve_public(urlsplit(url).hostname)
            pinned, headers, extensions = pinned_request(url, address)
            await asyncio.sleep(max(0, self.delay - (monotonic() - self.last_request)))
            self.last_request = monotonic()
            try:
                # A fresh pool prevents connections for different SNI hosts sharing a pinned IP.
                async with (
                    asyncio.timeout(12),
                    httpx.AsyncClient(
                        trust_env=False, follow_redirects=False, timeout=httpx.Timeout(6, connect=4)
                    ) as client,
                    client.stream("GET", pinned, headers=headers, extensions=extensions) as response,
                ):
                    status = response.status_code
                    if status in REDIRECTS:
                        location = response.headers.get("location")
                        if not location:
                            raise RetrievalError("The website returned an invalid redirect")
                        target = urljoin(url, location)
                        if url.startswith("https:") and not target.startswith("https:"):
                            raise RetrievalError("The website attempted an insecure redirect")
                        continue
                    if status >= 400:
                        return Fetched(url, status, "")
                    if status != 200:
                        raise RetrievalError("The website did not return a readable page")
                    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if not robots_request and kind not in {"text/html", "application/xhtml+xml"}:
                        raise RetrievalError("The website did not return HTML")
                    if robots_request and kind not in {"text/plain", ""}:
                        raise RetrievalError("The site's robots policy could not be read")
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise RetrievalError("The website returned an unsupported encoding")
                    limit = ROBOTS_BYTES if robots_request else PAGE_BYTES
                    body = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=16384):
                        body.extend(chunk)
                        if len(body) > limit:
                            raise RetrievalError("The website response exceeded the size limit")
                    try:
                        decoded = body.decode(response.charset_encoding or "utf-8", errors="replace")
                    except LookupError:
                        decoded = body.decode("utf-8", errors="replace")
                    return Fetched(url, status, decoded)
            except (httpx.HTTPError, TimeoutError) as error:
                raise RetrievalError("Website connection failed or timed out") from error
        raise RetrievalError("The website exceeded the redirect limit")


def is_access_challenge(html: str) -> bool:
    return bool(
        re.search(
            r"(?is)<title[^>]*>\s*(just a moment|access denied|attention required|verify you|sign in|log in)"
            r"|<input[^>]+type\s*=\s*[\x22\x27]?password|(?:class|id)=[\x22\x27](?:g-recaptcha|cf-challenge)",
            html,
        )
    )


async def crawl(website: str, max_pages: int) -> list[Passage]:
    website = normalize_url(website)
    crawler = Crawler(website)
    passages = []
    try:
        async with asyncio.timeout(70):
            homepage = await crawler.fetch(website)
            if homepage.status != 200 or is_access_challenge(homepage.text):
                raise RetrievalError(f"Homepage unavailable or restricted (HTTP {homepage.status})")
            found, links = extract_page(homepage.text, homepage.url)
            passages.extend(found)
            candidates = {}
            for href, label in links:
                try:
                    candidate = normalize_url(urljoin(homepage.url, href))
                except ValueError:
                    continue
                path = urlsplit(candidate).path
                if (
                    candidate == homepage.url
                    or candidate in candidates
                    or site_key(candidate) != crawler.site
                    or not NAVIGATION.search(path.replace("-", " ") + " " + label)
                ):
                    continue
                candidates[candidate] = path.count("/")
            for candidate in sorted(candidates, key=candidates.get)[: max_pages - 1]:
                try:
                    page = await crawler.fetch(candidate)
                except ValueError:
                    continue
                if page.status == 200 and not is_access_challenge(page.text):
                    found, _ = extract_page(page.text, page.url, len(passages))
                    passages.extend(found)
    except TimeoutError as error:
        if not passages:
            raise RetrievalError("Company website retrieval timed out") from error
    if not passages:
        raise RetrievalError("No readable company information was found")
    return passages
