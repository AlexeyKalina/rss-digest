from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

import anthropic

log = logging.getLogger(__name__)

_FILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "keep": {"type": "boolean"},
                    "summary": {"type": "string"},
                    "topic": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "keep", "summary", "topic", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["decisions"],
    "additionalProperties": False,
}

_MERGE_SCHEMA = {
    "type": "object",
    "properties": {
        "mapping": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "raw": {"type": "string"},
                    "bucket": {"type": "string"},
                },
                "required": ["raw", "bucket"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["mapping"],
    "additionalProperties": False,
}


@dataclass
class ItemDecision:
    item_id: str
    keep: bool
    summary: str
    topic: str
    reason: str


def _filter_system_prompt(interests: str) -> str:
    return (
        "You are filtering RSS feed items for a personal weekly digest.\n\n"
        "User's interests (cached):\n"
        f"{interests}\n\n"
        "For each item, decide whether the user would want to read it given their interests.\n"
        "Be selective. When in doubt, drop. The goal is to surface a small number of high-signal items.\n\n"
        "For each kept item, also write:\n"
        "  - summary: a single sentence (≤ 25 words) describing the core point. No fluff, no 'this article'.\n"
        "  - topic: a 1–3 word lowercase phrase (e.g. 'distributed systems', 'llm tooling', 'postgres').\n"
        "For dropped items, summary and topic can be brief or empty strings.\n"
        "Always include a one-line reason for your keep/drop decision."
    )


class LLM:
    def __init__(self, api_key: str, filter_model: str, topic_model: str):
        self.client = anthropic.Anthropic(api_key=api_key)
        self.filter_model = filter_model
        self.topic_model = topic_model

    def filter_feed_items(
        self,
        interests: str,
        feed_name: str,
        items: list[dict],
    ) -> list[ItemDecision]:
        """items: list of {id, title, excerpt}. Returns one decision per item."""
        if not items:
            return []

        system = [
            {
                "type": "text",
                "text": _filter_system_prompt(interests),
                "cache_control": {"type": "ephemeral"},
            }
        ]

        user_payload = {
            "feed": feed_name,
            "items": items,
        }

        response = self.client.messages.create(
            model=self.filter_model,
            max_tokens=8000,
            system=system,
            messages=[{"role": "user", "content": json.dumps(user_payload)}],
            output_config={
                "format": {
                    "type": "json_schema",
                    "schema": _FILTER_SCHEMA,
                }
            },
        )

        text = next((b.text for b in response.content if b.type == "text"), "")
        data = json.loads(text)
        decisions = [
            ItemDecision(
                item_id=d["id"],
                keep=bool(d["keep"]),
                summary=d.get("summary", "") or "",
                topic=(d.get("topic", "") or "").strip().lower(),
                reason=d.get("reason", "") or "",
            )
            for d in data["decisions"]
        ]

        log.info(
            "[%s] LLM filter: %d kept / %d dropped (cache_read=%d, cache_create=%d, input=%d, output=%d)",
            feed_name,
            sum(1 for d in decisions if d.keep),
            sum(1 for d in decisions if not d.keep),
            response.usage.cache_read_input_tokens or 0,
            response.usage.cache_creation_input_tokens or 0,
            response.usage.input_tokens,
            response.usage.output_tokens,
        )

        titles_by_id = {it["id"]: it.get("title", "(untitled)") for it in items}
        for d in decisions:
            title = titles_by_id.get(d.item_id, "(unknown)")
            if d.keep:
                log.info("[%s]   KEEP  %s  → %s — %s", feed_name, title, d.topic, d.reason)
            else:
                log.info("[%s]   DROP  %s — %s", feed_name, title, d.reason)

        return decisions

    def consolidate_topics(self, raw_topics: list[str]) -> dict[str, str]:
        """Map raw topic strings → consolidated bucket names. Returns {raw: bucket}."""
        unique = sorted({t for t in raw_topics if t})
        if len(unique) <= 1:
            return {t: t for t in unique}

        system = (
            "You merge near-duplicate topic labels into a small set of buckets.\n"
            "Rules:\n"
            "  - Produce 3 to 7 buckets total (fewer is fine if inputs are few).\n"
            "  - Bucket names are 1–3 word lowercase phrases.\n"
            "  - Merge variants: 'ml', 'ML', 'machine learning', 'ai/ml' → one bucket.\n"
            "  - Return a mapping from each raw topic to its bucket name."
        )

        response = self.client.messages.create(
            model=self.topic_model,
            max_tokens=2000,
            system=system,
            messages=[{"role": "user", "content": json.dumps({"topics": unique})}],
            output_config={
                "format": {
                    "type": "json_schema",
                    "schema": _MERGE_SCHEMA,
                }
            },
        )

        text = next((b.text for b in response.content if b.type == "text"), "")
        data = json.loads(text)
        return {
            entry["raw"].strip().lower(): entry["bucket"].strip().lower()
            for entry in data["mapping"]
        }
