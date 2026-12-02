"""Background long-term user memory extraction, LLM auto-memory, and cross-chat recall."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from backend.providers import gemini_provider, openai_compat

if TYPE_CHECKING:
    from backend.db import Database
    from backend.providers.base import ModelInfo

# Explicit remember commands (Bengali + English)
_EXPLICIT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?:মনে\s*রাখ(?:বে|ো|বেন|ুন)?|মনে\s*রেখো|ভুলো\s*না(?:\s*যে)?|মেমোরিতে\s*(?:রাখ(?:ো|ুন)?|সেভ\s*কর(?:ো|ুন)?))"
            r"[\s:,-]*(?:যে\s+)?(.{4,240})",
            re.IGNORECASE,
        ),
        "explicit",
    ),
    (
        re.compile(
            r"(?:remember\s+that|remember\s*:|don'?t\s+forget(?:\s+that)?|save\s+to\s+memory\s*:?|keep\s+in\s+mind(?:\s+that)?)"
            r"\s*(.{4,240})",
            re.IGNORECASE,
        ),
        "explicit",
    ),
]

# Implicit durable user facts (name, profession, project, tech stack, location, preferences)
_PROFILE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(আমার\s+(?:নাম|পেশা|কাজ|প্রজেক্ট|পছন্দ|লক্ষ্য|বাসা|শহর|দেশ)\s+[^\n।.!?]{2,90})",
            re.IGNORECASE,
        ),
        "profile",
    ),
    (
        re.compile(
            r"(?:^|[.!?।\n]\s*)(my\s+(?:name|role|job|project|goal|stack|favorite\s+\w+)\s+is\s+[^\n.!?]{2,90}|call\s+me\s+[^\n.!?]{2,50})",
            re.IGNORECASE,
        ),
        "profile",
    ),
    (
        re.compile(
            r"(আমি\s+(?:একজন\s+)?[^\n।.!?]{3,100}?(?:কাজ\s*করি|তৈরি\s*করছি|বানাচ্ছি|ব্যবহার\s*করি|পছন্দ\s*করি|শিখছি|পড়ি|পড়াশোনা\s*করি|ডেভেলপার|ইঞ্জিনিয়ার|ছাত্র|শিক্ষার্থী|থাকি))",
            re.IGNORECASE,
        ),
        "profile",
    ),
    (
        re.compile(
            r"(?:^|[.!?।\n]\s*)(i\s+(?:am\s+a|am\s+building|am\s+working\s+on|work\s+as|live\s+in|study|prefer|use)\s+[^\n.!?]{3,100})",
            re.IGNORECASE,
        ),
        "profile",
    ),
    (
        re.compile(
            r"(সবসময়\s+[^\n।.!?]{4,120}(?:উত্তর|কথা|লিখ|বল)[^\n।.!?]{0,40})",
            re.IGNORECASE,
        ),
        "preference",
    ),
    (
        re.compile(
            r"(?:^|[.!?।\n]\s*)(always\s+(?:reply|respond|answer|speak|write|use)\s+[^\n.!?]{3,120})",
            re.IGNORECASE,
        ),
        "preference",
    ),
]

_JSON_ARRAY_RE = re.compile(r"\[[\s\S]*\]")


def _clean_memory_snippet(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    cleaned = cleaned.strip(" \"'.,।;:-")
    return cleaned[:240]


def extract_memories_fast(user_text: str) -> list[tuple[str, str]]:
    """Deterministically extract explicit or high-confidence personal memories (0ms)."""
    text = (user_text or "").strip()
    if len(text) < 5:
        return []

    found: list[tuple[str, str]] = []
    seen_lower: set[str] = set()

    for pat, cat in _EXPLICIT_PATTERNS:
        m = pat.search(text)
        if m:
            snippet = _clean_memory_snippet(m.group(1))
            if len(snippet) >= 4 and snippet.lower() not in seen_lower:
                seen_lower.add(snippet.lower())
                found.append((snippet, cat))

    for pat, cat in _PROFILE_PATTERNS:
        m = pat.search(text)
        if m:
            snippet = _clean_memory_snippet(m.group(1))
            if len(snippet) >= 5 and snippet.lower() not in seen_lower:
                if any(snippet.lower() in ex for ex in seen_lower):
                    continue
                seen_lower.add(snippet.lower())
                found.append((snippet, cat))

    return found[:3]


def format_memory_prompt(memories: list[dict[str, Any]]) -> str:
    """Format persisted user memories into a concise system prompt block."""
    if not memories:
        return ""
    lines = [
        "Background User Memory (long-term facts & preferences you remember about the user across all sessions — apply them naturally):"
    ]
    for mem in memories[:45]:
        content = str(mem.get("content", "")).strip()
        if content:
            lines.append(f"- {content}")
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def format_cross_chat_digest(recent_chats: list[dict[str, Any]]) -> str:
    """Format recent past conversations so the assistant recalls prior discussions."""
    if not recent_chats:
        return ""
    lines = [
        "Recent Previous Conversations with this User (use this context whenever the user refers to earlier chats, projects, or topics):"
    ]
    total_chars = 0
    for chat in recent_chats[:8]:
        title = str(chat.get("title") or "Chat").strip()
        turns = chat.get("turns") or []
        summary_parts: list[str] = []
        for t in turns[-2:]:
            role_tag = "User" if t.get("role") == "user" else "AI"
            snip = str(t.get("snippet") or "").strip()
            if snip:
                summary_parts.append(f"{role_tag}: {snip}")
        if not summary_parts:
            continue
        entry = f"- [{title}] " + " | ".join(summary_parts)
        if total_chars + len(entry) > 2200:
            break
        lines.append(entry)
        total_chars += len(entry)

    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def build_system_instruction(
    base_prompt: str,
    memories: list[dict[str, Any]] | None = None,
    *,
    recent_chats: list[dict[str, Any]] | None = None,
    memory_enabled: bool = True,
) -> str:
    """Combine base system prompt with long-term memories and recent cross-chat context."""
    parts = [base_prompt.strip()] if (base_prompt or "").strip() else []
    if memory_enabled:
        if memories:
            mem_block = format_memory_prompt(memories)
            if mem_block:
                parts.append(mem_block)
        if recent_chats:
            chat_block = format_cross_chat_digest(recent_chats)
            if chat_block:
                parts.append(chat_block)
    return "\n\n".join(parts)


async def extract_memories_background(
    db: Database,
    connected_items: list[tuple[ModelInfo, dict[str, Any]]],
    user_text: str,
    assistant_text: str,
) -> list[dict[str, Any]]:
    """Non-blocking background LLM extractor for durable personal/project facts.

    Runs silently after a chat turn completes; never raises exceptions.
    """
    clean_user = (user_text or "").strip()
    if len(clean_user) < 18 or not connected_items:
        return []

    # Pick the fastest available free model so quota/latency impact is tiny
    ordered = sorted(connected_items, key=lambda it: -it[0].speed_rank)
    model, secret = ordered[0]

    existing = [m["content"] for m in db.list_memories(limit=25)]
    existing_str = "\n".join(f"- {x}" for x in existing) if existing else "(none)"

    extractor_sys = (
        "You extract ONLY durable, long-term facts worth remembering about the user across future chats "
        "(e.g., user's name, profession, ongoing projects, tech stack, language/style preferences, goals). "
        "Ignore one-off trivia, generic coding questions with no personal/project context, or facts already listed. "
        "Output ONLY a valid JSON array of 0 to 2 short strings (in the user's language, max 120 chars each), e.g. [] or [\"ইউজার একটি FastAPI প্রজেক্টে কাজ করছেন\"]."
    )
    extractor_prompt = (
        f"Already known memories:\n{existing_str}\n\n"
        f"User message:\n{clean_user[:900]}\n\n"
        f"Assistant reply:\n{(assistant_text or '')[:500]}\n\n"
        "Return JSON array only:"
    )

    try:
        chunks: list[str] = []
        if model.provider_id == "gemini":
            async for ch in gemini_provider.stream_chat(
                api_key=secret["api_key"],
                model_id=model.id,
                messages=[{"role": "user", "content": extractor_prompt}],
                system_instruction=extractor_sys,
            ):
                chunks.append(ch)
        else:
            async for ch in openai_compat.stream_chat(
                provider_id=model.provider_id,
                api_key=secret["api_key"],
                base_url=secret["base_url"],
                model_id=model.id,
                messages=[{"role": "user", "content": extractor_prompt}],
                system_instruction=extractor_sys,
            ):
                chunks.append(ch)

        raw = "".join(chunks).strip()
        match = _JSON_ARRAY_RE.search(raw)
        if not match:
            return []
        arr = json.loads(match.group(0))
        if not isinstance(arr, list):
            return []

        saved: list[dict[str, Any]] = []
        for item in arr[:2]:
            if isinstance(item, str):
                cleaned = _clean_memory_snippet(item)
                if len(cleaned) >= 6:
                    saved.append(db.add_memory(cleaned, category="auto"))
        return saved
    except Exception:
        return []
