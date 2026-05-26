from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field


@dataclass
class DigestItem:
    title: str
    link: str | None
    summary: str
    feed_name: str
    raw_topic: str


@dataclass
class TopicSection:
    bucket: str
    items: list[DigestItem] = field(default_factory=list)


@dataclass
class Digest:
    sections: list[TopicSection]
    total_items: int
    total_feeds: int
    errors: list[str] = field(default_factory=list)


def build_digest(
    kept: list[DigestItem],
    topic_mapping: dict[str, str],
    feed_count: int,
    errors: list[str],
) -> Digest:
    grouped: dict[str, list[DigestItem]] = defaultdict(list)
    for item in kept:
        bucket = topic_mapping.get(item.raw_topic, item.raw_topic or "other")
        grouped[bucket].append(item)

    sections = [
        TopicSection(bucket=bucket, items=items)
        for bucket, items in sorted(
            grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])
        )
    ]

    return Digest(
        sections=sections,
        total_items=len(kept),
        total_feeds=feed_count,
        errors=errors,
    )
