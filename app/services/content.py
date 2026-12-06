from bs4 import BeautifulSoup

from app.schemas import Passage

MAX_PASSAGES_PER_PAGE = 70


def extract_page(html: str, url: str, start: int = 0) -> tuple[list[Passage], list[tuple[str, str]]]:
    soup = BeautifulSoup(html, "html.parser")
    for element in soup.select(
        "script, style, noscript, template, iframe, svg, [hidden], [aria-hidden=true]"
    ):
        element.decompose()
    links = [(anchor["href"], anchor.get_text(" ", strip=True)) for anchor in soup.select("a[href]")][:300]
    for element in soup.select("nav, footer, aside"):
        element.decompose()
    main = soup.find("main") or soup.body or soup
    lines = main.get_text("\n", strip=True).splitlines()
    passages = []
    for line in lines:
        line = " ".join(line.split())
        if len(line) < 8:
            continue
        chunks = [line[i : i + 900] for i in range(0, min(len(line), 3600), 900)]
        for chunk in chunks:
            if len(chunk) >= 8:
                passages.append(Passage(id=f"p{start + len(passages) + 1}", url=url, text=chunk))
        if len(passages) >= MAX_PASSAGES_PER_PAGE:
            return passages[:MAX_PASSAGES_PER_PAGE], links
    return passages, links
