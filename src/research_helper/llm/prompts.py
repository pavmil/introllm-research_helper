"""Versioned prompt files from ``prompts/`` (prompts/README.md).

A prompt file is a Markdown header (purpose, output schema, changes) and a template, separated
by a line ``---8<---``. The template has a ``## system`` and a ``## user`` part and uses
``$name`` placeholders (``string.Template``), so braces in inserted paper text are harmless.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from string import Template

from research_helper.errors import ConfigError
from research_helper.llm.client import ChatMessage

DEFAULT_PROMPTS_DIR = Path("prompts")
_CUT = "---8<---"
_SYSTEM = "## system"
_USER = "## user"


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    """File stem with version, e.g. ``mvp/expert.v1`` — written into traces."""
    system: Template
    user: Template

    def render(self, **values: str) -> list[ChatMessage]:
        """Fill placeholders; a missing value is a programming error and raises ``KeyError``."""
        return [
            ChatMessage(role="system", content=self.system.substitute(values).strip()),
            ChatMessage(role="user", content=self.user.substitute(values).strip()),
        ]


def load_prompt(name: str, prompts_dir: Path = DEFAULT_PROMPTS_DIR) -> PromptTemplate:
    """Load ``prompts/<name>.md``; raises ``ConfigError`` if it is missing or malformed."""
    path = prompts_dir / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"prompt file not found: {path}") from exc
    if _CUT not in text:
        raise ConfigError(f"prompt {path} has no {_CUT!r} line between header and template")
    body = text.split(_CUT, 1)[1]
    if _SYSTEM not in body or _USER not in body:
        raise ConfigError(f"prompt {path} needs '{_SYSTEM}' and '{_USER}' sections")
    system_part, user_part = body.split(_USER, 1)
    system_part = system_part.split(_SYSTEM, 1)[1]
    return PromptTemplate(name=name, system=Template(system_part), user=Template(user_part))
