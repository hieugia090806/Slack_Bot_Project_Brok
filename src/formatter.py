# SUMMARY: Slack Delivery Zone Block Kit formatter for rich cards and citations.
"""AIRA Layer 4 presentation: render generated answers and source metadata in Block Kit."""

from __future__ import annotations

import re
from typing import Any

_MAX_SECTION_CHARS = 2500
_MAX_SOURCES = 5


def _escape_mrkdwn(text: str) -> str:
    """Escape characters that have special meaning in Slack mrkdwn text/labels."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _source_badge(source: str) -> str:
    """Render a clickable Slack link when a source has an absolute web URL."""
    value = source.strip()
    slack_link = re.fullmatch(r"<([^>|]+)\|([^>]+)>", value)
    if slack_link:
        url, label = slack_link.groups()
    else:
        match = re.fullmatch(r"(.+?)\s*\((https?://[^)]+)\)", value)
        if match:
            label, url = match.groups()
        elif value.startswith(("https://", "http://")):
            url, label = value, value
        else:
            return f"📄 {_escape_mrkdwn(value)}"
    if url.startswith(("https://", "http://")):
        return f"<{url}|📄 {_escape_mrkdwn(label)}>"
    return f"📄 {_escape_mrkdwn(label)}"


def build_slack_blocks(answer: str, sources: list[dict]) -> list[dict]:
    """Create a compact Block Kit card with an answer and citation badges."""
    blocks: list[dict] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (answer or "I could not generate an answer.")[:_MAX_SECTION_CHARS],
            },
        }
    ]
    if sources:
        blocks.append({"type": "header", "text": {"type": "plain_text", "text": "Sources"}})
        for source in sources[:_MAX_SOURCES]:
            title = _escape_mrkdwn(source.get("title", "Untitled"))
            url = str(source.get("url", "")).strip()
            space = _escape_mrkdwn(source.get("space", "Confluence"))
            citation = f"• *Source:* {title} (Space: `{space}`)"
            if url.startswith(("https://", "http://")):
                citation = f"• *Source:* <{url}|{title}> (Space: `{space}`)"
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": citation}})
    return blocks[:50]


def build_thread_reply_payload(
    channel: str,
    thread_ts: str,
    answer: str,
    sources: list[dict] | None = None,
) -> dict[str, Any]:
    """Build a chat.postMessage payload anchored to the original thread timestamp."""
    safe_answer = answer or "I could not generate an answer."
    return {
        "channel": channel,
        "thread_ts": thread_ts,
        "text": safe_answer,
        "blocks": build_slack_blocks(safe_answer, sources or []),
    }
