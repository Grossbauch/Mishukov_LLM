"""Public methodology lookup. The only tool argument is a short teacher-visible query."""

import html
import os
import re
from urllib.parse import urlsplit

import httpx
from langchain_core.tools import tool


class SearchError(Exception):
    pass


def provider():
    return "Brave Search" if os.getenv("BRAVE_SEARCH_API_KEY", "").strip() else "Википедия"


def clean(text):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", "", text)).split())


def results(rows):
    hits = []
    for title, url, snippet in rows:
        title, snippet = clean(title), clean(snippet)
        address = urlsplit(url)
        if address.scheme != "https" or not address.hostname or address.username or not title or not snippet:
            continue
        if any(item["url"] == url for item in hits):
            continue
        hits.append({"title": title[:140], "url": url, "snippet": snippet[:550]})
        if len(hits) == 3:
            break
    return hits


@tool
def web_search(query: str) -> list[dict]:
    """Find definitions of a public teaching method. Never send personal data or assignments."""
    query = " ".join(query.split())
    if not 2 <= len(query) <= 140 or re.search(r"@|://|\d{7,}", query):
        raise SearchError("Укажите только название методики и тему, от 2 до 140 символов, без контактов и ссылок.")
    key = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
    try:
        with httpx.Client(timeout=10, headers={"User-Agent": "TeachingAssistant/1.0 (educational lookup)"}) as client:
            if key:
                response = client.get(
                    "https://api.search.brave.com/res/v1/web/search",
                    headers={"X-Subscription-Token": key},
                    params={"q": query, "count": 5, "safesearch": "strict"},
                )
                rows = response.raise_for_status().json().get("web", {}).get("results", [])
                return results((r["title"], r["url"], r.get("description", "")) for r in rows)
            lang = "ru" if re.search("[а-яё]", query, re.I) else "en"
            host = f"https://{lang}.wikipedia.org"
            response = client.get(host + "/w/api.php", params={
                "action": "query", "list": "search", "srsearch": query, "srlimit": 5,
                "format": "json", "utf8": 1,
            })
            rows = response.raise_for_status().json()["query"]["search"]
            return results((r["title"], f"{host}/?curid={int(r['pageid'])}", r["snippet"]) for r in rows)
    except httpx.HTTPStatusError as exc:
        raise SearchError(f"{provider()} вернул HTTP {exc.response.status_code}. Источники не изменены.") from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise SearchError(f"Не удалось получить данные из сервиса «{provider()}». Источники не изменены.") from None
