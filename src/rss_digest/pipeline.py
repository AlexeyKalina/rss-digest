from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

from .config import AppConfig, Secrets
from .digest import DigestItem, build_digest
from .feeds import FetchResult, FetchedItem, fetch_all
from .llm import LLM, ItemDecision
from .mail import send_email
from .render import render_digest_html
from .storage import Storage, utcnow_iso

log = logging.getLogger(__name__)


@dataclass
class PipelineResult:
    digest_html: str
    subject: str
    kept_count: int
    dropped_count: int
    sent: bool
    errors: list[str]
    stats: dict


def _items_to_llm_payload(items: list[FetchedItem]) -> list[dict]:
    return [
        {"id": it.item_id, "title": it.title, "excerpt": it.excerpt}
        for it in items
    ]


def _bootstrap_new_feed(
    storage: Storage,
    feed: FetchResult,
    keep_recent: int,
) -> list[FetchedItem]:
    """For a brand-new feed, mark all but the N most-recent items as already-seen.
    Returns the items that should still be considered new (the recent ones)."""
    storage.register_feed(feed.feed_url, feed.feed_name)

    sorted_items = sorted(
        feed.items,
        key=lambda it: it.published_at or "",
        reverse=True,
    )
    recent = sorted_items[:keep_recent]
    historical = sorted_items[keep_recent:]

    # Insert all so we record their IDs.
    rows = [
        {
            "item_id": it.item_id,
            "feed_url": it.feed_url,
            "link": it.link,
            "title": it.title,
            "published_at": it.published_at,
            "first_seen_at": utcnow_iso(),
        }
        for it in sorted_items
    ]
    storage.insert_items(rows)

    # Mark historical as seen-without-sending so they never enter a digest.
    storage.mark_seen_without_sending([it.item_id for it in historical])

    log.info(
        "Bootstrapped %s: %d items total, kept %d recent, marked %d historical",
        feed.feed_name,
        len(sorted_items),
        len(recent),
        len(historical),
    )
    return recent


def _process_feed_for_new(
    storage: Storage,
    feed: FetchResult,
    keep_recent: int,
) -> list[FetchedItem]:
    """Returns the list of unseen items for this feed, inserting their rows in SQLite."""
    if not storage.is_known_feed(feed.feed_url):
        return _bootstrap_new_feed(storage, feed, keep_recent)

    storage.register_feed(feed.feed_url, feed.feed_name)  # idempotent

    ids = [it.item_id for it in feed.items]
    known = storage.known_item_ids(feed.feed_url, ids)
    new_items = [it for it in feed.items if it.item_id not in known]
    if not new_items:
        return []

    rows = [
        {
            "item_id": it.item_id,
            "feed_url": it.feed_url,
            "link": it.link,
            "title": it.title,
            "published_at": it.published_at,
            "first_seen_at": utcnow_iso(),
        }
        for it in new_items
    ]
    storage.insert_items(rows)
    return new_items


def run_pipeline(
    config: AppConfig,
    secrets: Secrets,
    *,
    dry_run: bool = False,
) -> PipelineResult:
    storage = Storage(secrets.rss_digest_db)
    storage.init_schema()
    run_id = storage.start_run()

    stats: dict = {
        "feeds": {},
        "total_new_items": 0,
        "total_kept": 0,
        "total_dropped": 0,
    }
    errors: list[str] = []

    # 1. Fetch all feeds concurrently.
    feed_list = [(f.name, f.url) for f in config.feeds]
    fetch_results: list[FetchResult] = asyncio.run(
        fetch_all(
            feed_list,
            truncate_chars=config.caps.rss_content_truncate_chars,
            concurrency=config.llm.max_concurrent_feeds,
        )
    )

    # 2. For each feed, identify new items and run the LLM filter.
    llm = LLM(
        api_key=secrets.anthropic_api_key,
        filter_model=config.llm.filter_model,
        topic_model=config.llm.topic_model,
    )

    all_decisions: list[tuple[FetchedItem, ItemDecision]] = []

    for feed in fetch_results:
        feed_stats: dict = {"fetched": len(feed.items), "new": 0, "kept": 0, "dropped": 0}
        stats["feeds"][feed.feed_name] = feed_stats

        if feed.error:
            errors.append(f"{feed.feed_name}: {feed.error}")
            continue

        new_items = _process_feed_for_new(
            storage, feed, config.caps.first_run_keep_recent
        )
        feed_stats["new"] = len(new_items)
        if not new_items:
            continue

        capped = new_items[: config.caps.max_items_per_feed_to_llm]
        if len(capped) < len(new_items):
            log.warning(
                "[%s] capped %d → %d items for LLM",
                feed.feed_name,
                len(new_items),
                len(capped),
            )

        try:
            decisions = llm.filter_feed_items(
                config.interests,
                feed.feed_name,
                _items_to_llm_payload(capped),
            )
        except Exception as e:
            log.exception("LLM filter failed for %s", feed.feed_name)
            errors.append(f"{feed.feed_name}: LLM error — sending unfiltered: {e}")
            # Fallback: keep all items unfiltered with empty topic so we still ship them.
            decisions = [
                ItemDecision(
                    item_id=it.item_id,
                    keep=True,
                    summary=it.excerpt[:140],
                    topic="unfiltered",
                    reason="LLM error fallback",
                )
                for it in capped
            ]

        by_id = {it.item_id: it for it in capped}
        for d in decisions:
            it = by_id.get(d.item_id)
            if it is None:
                continue
            all_decisions.append((it, d))

        storage.update_decisions(
            [
                {
                    "item_id": d.item_id,
                    "kept": 1 if d.keep else 0,
                    "summary": d.summary,
                    "topic": d.topic,
                }
                for d in decisions
            ]
        )

        feed_stats["kept"] = sum(1 for d in decisions if d.keep)
        feed_stats["dropped"] = sum(1 for d in decisions if not d.keep)
        stats["total_new_items"] += len(new_items)
        stats["total_kept"] += feed_stats["kept"]
        stats["total_dropped"] += feed_stats["dropped"]

    # 3. Build digest items from kept decisions.
    kept_pairs = [(it, d) for it, d in all_decisions if d.keep]
    raw_topics = [d.topic for _, d in kept_pairs]

    if raw_topics:
        try:
            topic_mapping = llm.consolidate_topics(raw_topics)
        except Exception as e:
            log.exception("Topic consolidation failed")
            errors.append(f"topic consolidation: {e}")
            topic_mapping = {t: t for t in raw_topics}
    else:
        topic_mapping = {}

    feed_name_by_url = {f.feed_url: f.feed_name for f in fetch_results}
    digest_items = [
        DigestItem(
            title=it.title,
            link=it.link,
            summary=d.summary,
            feed_name=feed_name_by_url.get(it.feed_url, it.feed_url),
            raw_topic=d.topic,
        )
        for it, d in kept_pairs
    ]

    digest = build_digest(
        digest_items,
        topic_mapping,
        feed_count=len(fetch_results),
        errors=errors,
    )

    subject = (
        f"RSS digest — {datetime.now().strftime('%Y-%m-%d')} — "
        f"{digest.total_items} item{'s' if digest.total_items != 1 else ''} "
        f"across {len(digest.sections)} topic{'s' if len(digest.sections) != 1 else ''}"
    )
    html = render_digest_html(digest)

    # 4. Send.
    sent = False
    sent_item_ids = [it.item_id for it, _ in kept_pairs]

    if digest.total_items == 0 and not config.caps.send_empty_digest:
        log.info("Empty digest and send_empty_digest=false; skipping email")
    elif dry_run:
        log.info("DRY RUN: would send to %s", secrets.recipient)
    else:
        try:
            send_email(
                sender=secrets.gmail_user,
                app_password=secrets.gmail_app_password,
                recipient=secrets.recipient,
                subject=subject,
                html_body=html,
            )
            sent = True
            storage.mark_sent(sent_item_ids)
        except Exception as e:
            log.exception("SMTP send failed")
            errors.append(f"smtp: {e}")

    status = "ok" if not errors else ("partial" if sent or digest.total_items == 0 else "failed")
    storage.finish_run(run_id, status, stats)
    storage.close()

    return PipelineResult(
        digest_html=html,
        subject=subject,
        kept_count=digest.total_items,
        dropped_count=stats["total_dropped"],
        sent=sent,
        errors=errors,
        stats=stats,
    )
