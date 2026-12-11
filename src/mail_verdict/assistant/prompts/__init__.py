"""
The assistant's system prompt: system.md first, then every other Markdown
file beside it in name order (one per area of knowledge: mail, calendar,
setup, ...), joined. It is the same text for every call of every chat --
nothing about the person, the date or the chat goes in here, so the
provider's prompt cache holds it.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

_DIR = Path(__file__).parent


@cache
def system_prompt() -> str:
    """The assistant's system prompt."""
    others = sorted(p for p in _DIR.glob("*.md") if p.name != "system.md")
    parts = [(_DIR / "system.md").read_text()] + [p.read_text() for p in others]
    return "\n\n".join(part.strip() for part in parts) + "\n"
