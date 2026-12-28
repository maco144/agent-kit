"""Claude model facts that change what agent-kit sends, kept apart from the SDK import."""

from __future__ import annotations

import re

# Models with preserved thinking: a thinking block is valid only while system, tools and every
# earlier message stay as they were when it was produced. Opus 5.6, Sonnet 5.6, Fable 5.2 and the
# Mythos 5.x models answer a changed prefix with a 400; the others may. All of them take
# server-side compaction (compact_20260112). See
# https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks
PREFIX_CHECKED_MODELS = (
    "claude-opus-5-6",
    "claude-opus-5-5",
    "claude-sonnet-5-6",
    "claude-sonnet-5-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-mythos-5-2",
    "claude-mythos-5-1",
    "claude-haiku-5-5",
)

COMPACTION_MIN_TRIGGER_TOKENS = 50_000  # the API rejects a lower compact_20260112 trigger
COMPACTION_MIN_MAX_TOKENS = 16_000  # max_tokens also caps the summary; below this it can be cut off


def checks_thinking_prefix(model: str) -> bool:
    """True for a model with preserved thinking: a bare id, or a platform id with a prefix or a version suffix.

    A context-window tag such as ``[1m]`` and a ``-latest`` alias count too, as in ``price_key``.
    """
    model = re.sub(r"\[[^\]]*\]$", "", model)
    return any(
        re.search(rf"(^|\.){re.escape(m)}($|@|-v\d|-\d{{8}}|-latest$)", model) for m in PREFIX_CHECKED_MODELS
    )
