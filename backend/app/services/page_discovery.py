import re
from urllib.parse import urlsplit, urlunsplit

DISCOVER_LINKS = """() => Array.from(document.querySelectorAll('a[href]')).slice(0, 500).map(a => ({
    url: a.href,
    text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 180),
    nav: !!a.closest('nav, [role=navigation], header'),
    article: !!a.closest('article'),
    headline: !!a.closest('h1,h2,h3,h4') || !!a.querySelector('h1,h2,h3,h4'),
    card: !!a.closest('[class*=story], [class*=news-card], [class*=article-card]')
}))"""

PAGE_TYPE = """() => {
    const types = Array.from(document.querySelectorAll('meta[property="og:type"]')).map(m => m.content);
    const json = Array.from(document.querySelectorAll('script[type="application/ld+json"]')).slice(0, 10)
        .map(s => s.textContent.slice(0, 20000)).join(' ');
    if (types.includes('article') || document.querySelector('meta[property="article:published_time"]') ||
        /"@type"\\s*:\\s*"(?:NewsArticle|Article|BlogPosting)"/i.test(json)) return 'article';
    if (/"@type"\\s*:\\s*"(?:CollectionPage|ItemList)"/i.test(json) || document.querySelectorAll('main article').length >= 3) return 'category';
    if (document.querySelector('main article h1, article h1') && document.querySelectorAll('main article').length <= 1) return 'article';
    return 'unknown';
}"""


def normalize_url(raw):
    url = urlsplit(raw)
    host = (url.hostname or "").lower().rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    port = url.port
    if port and not (url.scheme == "http" and port == 80 or url.scheme == "https" and port == 443):
        host += f":{port}"
    return urlunsplit((url.scheme.lower(), host, url.path or "/", url.query, ""))


def homepage_url(raw):
    url = urlsplit(normalize_url(raw))
    return urlunsplit((url.scheme, url.netloc, "/", "", ""))


def publisher_host(host):
    host = (host or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def same_publisher(raw, homepage):
    try:
        url = urlsplit(raw)
        home = urlsplit(homepage)
        return (url.scheme in ("http", "https") and not url.username and not url.password
                and publisher_host(url.hostname) == publisher_host(home.hostname)
                and url.port == home.port)
    except ValueError:
        return False


def rank_candidates(links, homepage):
    candidates = []
    seen = {normalize_url(homepage)}
    excluded = re.compile(r"(?:login|signup|account|contact|about|privacy|terms|search|logout|subscribe|যোগাযোগ|গোপনীয়)", re.I)
    for link in links:
        raw = link.get("url", "")
        if not same_publisher(raw, homepage):
            continue
        try:
            url = normalize_url(raw)
        except ValueError:
            continue
        path = urlsplit(url).path
        text = link.get("text", "")[:180]
        if url in seen or excluded.search(path) or excluded.search(text) or re.search(r"\.(pdf|zip|jpg|png|mp4|exe|docx?)$", path, re.I):
            continue
        seen.add(url)
        # Navigation wins over long text: a long section label is not an article.
        if link.get("nav"):
            kind, score = "category", 6
        elif link.get("article") or link.get("headline") or link.get("card"):
            kind = "article"
            score = 6 if link.get("article") else 5 if link.get("headline") else 4
        elif len(path.strip("/").split("/")) >= 2 and len(text) >= 20:
            kind, score = "article", 2
        elif path != "/" and text and len(text) <= 50:
            kind, score = "category", 1
        else:
            kind, score = "unknown", 0
        candidates.append({"candidate_id": f"c{len(candidates) + 1}", "url": url, "text": text,
                           "kind": kind, "score": score,
                           "hints": [key for key in ("nav", "article", "headline", "card") if link.get(key)]})
    # Score the observed links before limiting them. Large section menus must not
    # consume the whole candidate budget and hide article links later in the DOM.
    selected = []
    for kind, limit in (("article", 30), ("category", 20), ("unknown", 10)):
        group = sorted([c for c in candidates if c["kind"] == kind], key=lambda c: -c["score"])
        selected.extend(group[:limit])
    selected_ids = {c["candidate_id"] for c in selected}
    for candidate in candidates:
        if len(selected) >= 60:
            break
        if candidate["candidate_id"] not in selected_ids:
            selected.append(candidate)
    return selected
