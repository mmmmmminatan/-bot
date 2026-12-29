"""MNTN AI semantic knowledge lookup and persistent memory.

Uses public Japanese Wikipedia endpoints; no paid LLM API is required.
Stored records include a definition, categories, and related page titles.
"""
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from database import connect

_TABLE_READY = False
_USER_AGENT = "MNTN-AI-Knowledge/0.2 (Discord bot; educational lookup)"


def _ensure_table():
    global _TABLE_READY
    if _TABLE_READY:
        return
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mntn_ai_knowledge (
                    term TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
    _TABLE_READY = True


def _normalize_term(term):
    term = re.sub(r"^[「『\"']|[」』\"']$", "", term.strip())
    term = re.sub(r"\\s+", " ", term)
    return term[:100].strip(" ？?、。！!")


def _request_json(url):
    request = Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def lookup_wikipedia(term):
    """Build a small semantic record from a Japanese Wikipedia page."""
    term = _normalize_term(term)
    if not term:
        return None
    search_url = "https://ja.wikipedia.org/w/api.php?" + urlencode({
        "action": "query", "list": "search", "srsearch": term,
        "srlimit": 1, "format": "json",
    })
    result = _request_json(search_url)
    hits = result.get("query", {}).get("search", [])
    if not hits:
        return None
    title = hits[0].get("title", "")
    pageid = hits[0].get("pageid")
    if not title or pageid is None:
        return None
    summary_url = "https://ja.wikipedia.org/api/rest_v1/page/summary/" + quote(title.replace(" ", "_"))
    page = _request_json(summary_url)
    definition = re.sub(r"\\s+", " ", str(page.get("extract") or "")).strip()
    if not definition or page.get("type") == "disambiguation":
        return None

    detail_url = "https://ja.wikipedia.org/w/api.php?" + urlencode({
        "action": "query", "pageids": pageid, "prop": "categories|links",
        "cllimit": 20, "clshow": "!hidden", "pllimit": 20,
        "format": "json",
    })
    detail = _request_json(detail_url).get("query", {}).get("pages", {}).get(str(pageid), {})
    categories = [
        item.get("title", "").removeprefix("Category:")
        for item in detail.get("categories", [])
        if item.get("title")
    ][:12]
    related = [
        item.get("title", "") for item in detail.get("links", [])
        if item.get("title") and item.get("title") != title
    ][:12]
    source = str(page.get("content_urls", {}).get("desktop", {}).get("page") or
                 "https://ja.wikipedia.org/wiki/" + quote(title.replace(" ", "_")))
    return {
        "term": term,
        "title": str(page.get("title") or title),
        "definition": definition[:1800],
        "categories": categories,
        "related": related,
        "source_url": source,
        "cached": False,
    }


def _decode_record(title, stored, source_url, cached=True):
    # Older rows stored a plain summary string; continue to read them.
    try:
        data = json.loads(stored)
        if not isinstance(data, dict) or "definition" not in data:
            raise ValueError("legacy record")
    except (ValueError, TypeError):
        data = {"definition": stored, "categories": [], "related": []}
    return {
        "title": title,
        "definition": data.get("definition", ""),
        "categories": data.get("categories", [])[:12],
        "related": data.get("related", [])[:12],
        "source_url": source_url,
        "cached": cached,
    }


def get_knowledge(term):
    term = _normalize_term(term)
    if not term:
        return None
    _ensure_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT title, summary, source_url FROM mntn_ai_knowledge WHERE term = %s",
                (term.casefold(),),
            )
            row = cursor.fetchone()
    return _decode_record(row[0], row[1], row[2]) if row else None


def remember_knowledge(item):
    _ensure_table()
    stored = json.dumps({
        "definition": item["definition"],
        "categories": item.get("categories", []),
        "related": item.get("related", []),
    }, ensure_ascii=False)
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO mntn_ai_knowledge (term, title, summary, source_url, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (term) DO UPDATE SET
                    title = EXCLUDED.title,
                    summary = EXCLUDED.summary,
                    source_url = EXCLUDED.source_url,
                    updated_at = EXCLUDED.updated_at
            """, (
                item["term"].casefold(), item["title"], stored,
                item["source_url"], datetime.now(timezone.utc).isoformat(),
            ))


def learn_term(term):
    """Read saved semantic knowledge first; otherwise research and persist it."""
    cached = get_knowledge(term)
    if cached:
        return cached
    item = lookup_wikipedia(term)
    if item:
        remember_knowledge(item)
    return item


def extract_term(message):
    """Recognize explicit requests for a word/concept explanation."""
    text = re.sub(r"\\s+", " ", message).strip()
    patterns = (
        r"^(.{1,80}?)(?:って何|とは何|とは|の意味(?:は|を教えて)?|ってどういう意味)[?？]?$",
        r"^(?:教えて|説明して)[：: ]*(.{1,80})$",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            term = _normalize_term(match.group(1))
            if term and len(term) <= 80:
                return term
    return None
