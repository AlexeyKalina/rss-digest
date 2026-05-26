from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import feedparser
import httpx

log = logging.getLogger(__name__)

USER_AGENT = "rss-digest/0.1 (+https://github.com/personal/rss-digest)"
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class FetchedItem:
    item_id: str
    feed_url: str
    link: str | None
    title: str
    published_at: str | None
    excerpt: str


@dataclass
class FetchResult:
    feed_name: str
    feed_url: str
    items: list[FetchedItem] = field(default_factory=list)
    error: str | None = None


def _strip_html(text: str) -> str:
    return _TAG_RE.sub("", text or "").strip()


def _derive_item_id(feed_url: str, entry: feedparser.FeedParserDict) -> str:
    raw_id = (
        entry.get("id")
        or entry.get("guid")
        or f"{entry.get('link', '')}|{entry.get('title', '')}"
    )
    return hashlib.sha256(f"{feed_url}|{raw_id}".encode("utf-8")).hexdigest()


def _published_iso(entry: feedparser.FeedParserDict) -> str | None:
    for key in ("published_parsed", "updated_parsed"):
        tm = entry.get(key)
        if tm:
            return datetime(*tm[:6], tzinfo=timezone.utc).isoformat(timespec="seconds")
    return None


def _entry_excerpt(entry: feedparser.FeedParserDict, max_chars: int) -> str:
    candidates: list[str] = []
    if entry.get("summary"):
        candidates.append(entry["summary"])
    content = entry.get("content")
    if content and isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and c.get("value"):
                candidates.append(c["value"])
    text = max(candidates, key=len, default="")
    text = _strip_html(text)
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


async def _fetch_one(
    client: httpx.AsyncClient,
    name: str,
    url: str,
    truncate_chars: int,
) -> FetchResult:
    result = FetchResult(feed_name=name, feed_url=url)
    try:
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
    except Exception as e:
        log.warning("Failed to fetch %s: %s", url, e)
        result.error = f"{type(e).__name__}: {e}"
        return result

    parsed = feedparser.parse(resp.content)
    if parsed.bozo and not parsed.entries:
        result.error = f"parse error: {parsed.bozo_exception}"
        log.warning("Parse error for %s: %s", url, parsed.bozo_exception)
        return result

    for entry in parsed.entries:
        result.items.append(
            FetchedItem(
                item_id=_derive_item_id(url, entry),
                feed_url=url,
                link=entry.get("link"),
                title=_strip_html(entry.get("title", "")) or "(untitled)",
                published_at=_published_iso(entry),
                excerpt=_entry_excerpt(entry, truncate_chars),
            )
        )
    log.info("Fetched %s — %d items", name, len(result.items))
    return result


async def fetch_all(
    feeds: list[tuple[str, str]],
    truncate_chars: int,
    concurrency: int = 4,
    timeout_s: float = 30.0,
) -> list[FetchResult]:
    """feeds: list of (name, url) pairs."""
    sem = asyncio.Semaphore(concurrency)
    timeout = httpx.Timeout(timeout_s, connect=10.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        async def _bounded(name: str, url: str) -> FetchResult:
            async with sem:
                return await _fetch_one(client, name, url, truncate_chars)

        return await asyncio.gather(*[_bounded(n, u) for n, u in feeds])
