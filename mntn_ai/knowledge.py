"""MNTN AI's API-key-free knowledge lookup and persistent memory.

Uses Japanese Wikipedia's public search/summary endpoints. Only Wikipedia URLs
are fetched; arbitrary user-provided URLs are never requested.
"""
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from database import connect

_TABLE_READY = False
_USER_AGENT = "MNTN-AI-Knowledge/0.1 (Discord bot; educational lookup)"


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
    term = re.sub(r"\s+", " ", term)
    return term[:100].strip(" ？?、。！!")


def _request_json(url):
    request = Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def lookup_wikipedia(term):
    """Return a concise Japanese Wikipedia summary, or None if no useful page exists."""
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
    if not title:
        return None
    summary_url = "https://ja.wikipedia.org/api/rest_v1/page/summary/" + quote(title.replace(" ", "_"))
    page = _request_json(summary_url)
    summary = re.sub(r"\s+", " ", str(page.get("extract") or "")).strip()
    if not summary or page.get("type") == "disambiguation":
        return None
    return {
        "term": term,
        "title": str(page.get("title") or title),
        "summary": summary[:1800],
        "source_url": str(page.get("content_urls", {}).get("desktop", {}).get("page") or
                          "https://ja.wikipedia.org/wiki/" + quote(title.replace(" ", "_"))),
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
    if not row:
        return None
    return {"title": row[0], "summary": row[1], "source_url": row[2], "cached": True}


def remember_knowledge(item):
    _ensure_table()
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
                item["term"].casefold(), item["title"], item["summary"],
                item["source_url"], datetime.now(timezone.utc).isoformat(),
            ))


def learn_term(term):
    """Read saved knowledge first; otherwise research and persist it."""
    cached = get_knowledge(term)
    if cached:
        return cached
    item = lookup_wikipedia(term)
    if item:
        remember_knowledge(item)
        item["cached"] = False
    return item


def extract_term(message):
    """Recognize explicit requests for a word/concept explanation."""
    text = re.sub(r"\s+", " ", message).strip()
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
