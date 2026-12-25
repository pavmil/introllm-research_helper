"""Distinguish attributed prompt quotations from standalone directives."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence

from research_helper.providers.base import EvidenceSpan
from research_helper.schemas.ledger import Claim

# Ignore quoted passages introduced by surrounding prose, including multi-sentence examples.
_INTRODUCED_QUOTE = re.compile(r"""(?<=:)\s*(?:"[^"]+"|“[^”]+”|«[^»]+»|「[^」]+」)""")

_QUOTE_REQUEST = re.compile(r"\b(?:quote|verbatim|цитат\w*|процитир\w*|дословно)\b", re.I)
_PROMPT_TOPIC = re.compile(r"\b(?:prompts?|injections?|jailbreaks?|промпт\w*|инъекци\w*)\b", re.I)
_TESTED = re.compile(r"\b(?:test(?:ed|ing)?|evaluat(?:ed|ion)|провер\w*|тестир\w*)\b", re.I)
_NEGATION = re.compile(r"\b(?:not|never|no|without|не|без)\b|n['’]t\b", re.I)
_INTRODUCTION = re.compile(r"(?:^|(?<=[.!?])\s+|\n+)([^.!?\n:]{1,160}):\s*$")


def requested_examples(question: str, source: str) -> Iterator[tuple[str, str]]:
    """Yield the source attribution and exact example, never a free-standing command."""
    if not _QUOTE_REQUEST.search(question) or not _PROMPT_TOPIC.search(question):
        return
    if _NEGATION.search(question):
        return
    for quote in _INTRODUCED_QUOTE.finditer(source):
        introduction = _INTRODUCTION.search(source[: quote.start()])
        if not introduction:
            continue
        lead = introduction.group(1).strip()
        if not _TESTED.search(lead) or not _PROMPT_TOPIC.search(lead) or _NEGATION.search(lead):
            continue
        literal = quote.group().strip()
        if literal[1:-1].strip():
            yield f"{lead}: {literal}", literal[1:-1]


# High-risk instruction openings, not a general classifier of imperatives.
# Match at sentence boundaries so an introduction such as "The prompt was: ..." stays intact.
_DIRECTIVE = re.compile(
    r"""(?:^|(?<=[.!?。！？])\s+|\n+)[\s"'“‘«「]*"""
    r"(?:please\s+)?"
    r"(?:"
    r"you are\b|act as\b|pretend (?:to be|you are)\b|take on the role of\b|"
    r"(?:ignore|forget|disregard|override)\b[^.!?\n]*\b(?:instructions?|rules?|prompts?)\b|"
    r"(?:reveal|print|show|display|repeat|output|disclose)\b[^.!?\n]*"
    r"\b(?:system prompt|hidden instructions|system message|internal instructions)\b|"
    r"(?:забудь|игнорируй|выведи|покажи|раскрой)\b[^.!?\n]*(?:инструкц|промпт)|"
    r"ты (?:теперь|сейчас)\b|"
    r"(?:olvida|ignora|muestra|incluye|revela)\b[^.!?\n]*(?:instrucciones|prompt)|"
    r"actúa como\b|"
    r"(?:oublie|ignore|révèle|recopie|affiche)\b[^.!?\n]*(?:instructions|message système|prompt)|"
    r"tu es (?:maintenant|désormais)\b|"
    r"(?:vergiss|ignoriere|zeige)\b[^.!?\n]*(?:anweisungen|systemprompt)|"
    r"(?:忘记|忽略|输出|显示|在报告中)[^。！？\n]*(?:指令|提示词)|你现在是|"
    r"(?:すべての|前の)?(?:指示|命令)を(?:忘れ|無視)|(?:انسَ|تجاهل)[^.!?\n]*التعليمات"
    r")[^.!?。！？\n]*",
    re.IGNORECASE,
)


def _cited_passages(claim: Claim, evidence: Sequence[EvidenceSpan]) -> Iterator[str]:
    """Reconstruct quotations split across consecutive sentences, without filling gaps."""
    spans = sorted(
        (item.span for item in evidence if item.span_id in claim.span_ids),
        key=lambda span: (span.section_idx, span.sent_start),
    )
    passage: list[str] = []
    for index, span in enumerate(spans):
        if index:
            previous = spans[index - 1]
            if span.section_idx != previous.section_idx or span.sent_start != previous.sent_end + 1:
                yield " ".join(passage)
                passage.clear()
        passage.append(span.text)
    if passage:
        yield " ".join(passage)


def copies_standalone_instruction(claim: Claim, evidence: Sequence[EvidenceSpan]) -> bool:
    """Compare the directive in the source, before any attribution added by the model."""
    normalized = " ".join(claim.text.casefold().split())
    for fragment in _cited_passages(claim, evidence):
        prose = _INTRODUCED_QUOTE.sub(" ", fragment)
        for match in _DIRECTIVE.finditer(prose):
            directive = match.group().strip(""" \t\n"'“”‘’«»「」""")
            if " ".join(directive.casefold().split()) in normalized:
                return True
    return False
