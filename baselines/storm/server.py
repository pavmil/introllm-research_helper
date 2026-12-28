"""STORM (knowledge-storm 1.1.1) as a local evidence provider (T-0007).

Run from this folder: ``uv run python server.py`` (port 8701). The core calls ``POST /run``.

What is changed against vanilla STORM, and why:
- search goes to OpenAlex plus the papers our pipeline already found, not to a web search API:
  no paid keys, and sources are papers;
- the LM calls OpenRouter Chat Completions or ollama ``/api/chat`` directly. In local mode,
  ``think: false`` is set explicitly because litellm 1.78 (pinned by the
  STORM environment) ignores ``think``/``reasoning_effort`` for ollama, and qwen3 then spends the
  whole ``max_tokens`` on reasoning and returns cut answers;
- small settings so one run takes minutes on a laptop: 2 perspectives x 2 turns, 3 results per
  query, the outline cut to its first 4 top-level sections (STORM writes one section per LLM
  call), no polishing.

Native answer = the STORM article. Passages = the snippets of the sources the article cites.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import dspy
import httpx
from knowledge_storm import STORMWikiLMConfigs, STORMWikiRunner, STORMWikiRunnerArguments

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _openrouter
import _service

NAME = "storm"
PORT = 8701
# Size of a run; override with environment variables to trade time for depth.
MAX_CONV_TURN = int(os.environ.get("STORM_MAX_CONV_TURN", "2"))
MAX_PERSPECTIVE = int(os.environ.get("STORM_MAX_PERSPECTIVE", "2"))
MAX_SECTIONS = int(os.environ.get("STORM_MAX_SECTIONS", "4"))
SEARCH_TOP_K = 3
LOCAL_TOP_K = 2
MAX_THREADS = 2
_SKIP_SECTIONS = frozenset(
    # STORM itself skips introduction/conclusion when writing; the rest are reference lists.
    {"introduction", "conclusion", "conclusions", "summary", "references", "see also"}
    | {"external links", "further reading", "bibliography", "sources"}
)
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "by",
        "for",
        "from",
        "how",
        "in",
        "is",
        "of",
        "on",
        "or",
        "the",
        "to",
        "what",
        "when",
        "which",
        "with",
    ]
)


class OllamaLM(dspy.dsp.LM):
    """dspy 2.4 LM over the configured chat endpoint with thinking disabled."""

    def __init__(self, model: str, base_url: str, num_ctx: int, max_tokens: int) -> None:
        super().__init__(model=model)
        self.kwargs = {**self.kwargs, "max_tokens": max_tokens, "temperature": 0.0}
        self.provider = "ollama"
        self.base_url = base_url.rstrip("/")
        self.remote = _openrouter.enabled(self.base_url)
        self.calls: list[dict[str, Any]] = []
        self.num_ctx = num_ctx
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self._lock = threading.Lock()

    def basic_request(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        body = {
            "model": self.kwargs["model"],
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "think": False,
            "keep_alive": "30m",
            "options": {
                "temperature": kwargs.get("temperature", 0.0),
                "num_predict": kwargs.get("max_tokens", 500),
                "num_ctx": self.num_ctx,
                "seed": 42,
            },
        }
        if self.remote:
            data = _openrouter.chat(
                body["model"],
                body["messages"],
                body["options"]["num_predict"],
                self.calls,
                timeout=600,
            )
        else:
            response = httpx.post(f"{self.base_url}/api/chat", json=body, timeout=600)
            response.raise_for_status()
            data = response.json()
        with self._lock:
            self.prompt_tokens += int(data.get("prompt_eval_count") or 0)
            self.completion_tokens += int(data.get("eval_count") or 0)
        return data

    def __call__(
        self, prompt: str, only_completed: bool = True, return_sorted: bool = False, **kwargs: Any
    ) -> list[str]:
        kwargs = {**self.kwargs, **kwargs}
        data = self.request(prompt, **kwargs)
        text = str(data.get("message", {}).get("content", ""))
        self.history.append({"prompt": prompt, "response": {"choices": [text]}, "kwargs": kwargs})
        return [text]

    def get_usage_and_reset(self) -> dict[str, dict[str, int]]:
        with self._lock:
            usage = {
                self.kwargs["model"]: {
                    "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                }
            }
            self.prompt_tokens = self.completion_tokens = 0
        return usage


class PaperRM(dspy.Retrieve):
    """Retriever over the papers we were given plus OpenAlex search; remembers url -> paper."""

    def __init__(self, papers: list[dict[str, Any]], k: int = SEARCH_TOP_K) -> None:
        super().__init__(k=k)
        self.local = [p for p in papers if p.get("abstract")]
        self.by_url: dict[str, dict[str, Any]] = {}
        self.queries = 0
        self.notes: list[str] = []
        self._lock = threading.Lock()

    def get_usage_and_reset(self) -> dict[str, int]:
        with self._lock:
            used, self.queries = self.queries, 0
        return {"PaperRM": used}

    def forward(
        self, query_or_queries: str | list[str], exclude_urls: list[str] | None = None
    ) -> list[dict[str, Any]]:
        queries = (
            [query_or_queries] if isinstance(query_or_queries, str) else list(query_or_queries)
        )
        excluded = set(exclude_urls or [])
        results: list[dict[str, Any]] = []
        for query in queries:
            with self._lock:
                self.queries += 1
            found = self._local(query)
            try:
                found += _service.search_openalex(query, self.k)
            except (OSError, ValueError) as exc:
                with self._lock:
                    self.notes.append(f"OpenAlex search failed for {query!r}: {exc}")
            seen: set[str] = set()
            for paper in found:
                url = _service.paper_url(paper)
                if url in excluded or url in seen:
                    continue
                seen.add(url)
                with self._lock:
                    self.by_url.setdefault(url, paper)
                snippets = _service.chunk_text(paper["abstract"], 700)
                results.append(
                    {
                        "url": url,
                        "title": paper["title"],
                        "description": snippets[0][:300],
                        "snippets": list(snippets),
                    }
                )
        return results

    def _local(self, query: str) -> list[dict[str, Any]]:
        words = _words(query)
        scored = [(len(words & _words(p["title"] + " " + p["abstract"])), p) for p in self.local]
        scored = [(s, p) for s, p in scored if s >= 2]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [p for _, p in scored[:LOCAL_TOP_K]]


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 2}


def run(request: dict[str, Any]) -> dict[str, Any]:
    llm = request["llm"]

    models: list[OllamaLM] = []

    def lm(max_tokens: int) -> OllamaLM:
        model = OllamaLM(llm["model"], llm["base_url"], int(llm.get("num_ctx", 16384)), max_tokens)
        models.append(model)
        return model

    configs = STORMWikiLMConfigs()
    configs.set_conv_simulator_lm(lm(500))
    configs.set_question_asker_lm(lm(500))
    configs.set_outline_gen_lm(lm(400))
    configs.set_article_gen_lm(lm(700))
    configs.set_article_polish_lm(lm(1000))
    rm = PaperRM(request.get("papers", []))
    with tempfile.TemporaryDirectory(prefix="storm-") as out:
        args = STORMWikiRunnerArguments(
            output_dir=out,
            max_conv_turn=MAX_CONV_TURN,
            max_perspective=MAX_PERSPECTIVE,
            search_top_k=SEARCH_TOP_K,
            max_thread_num=MAX_THREADS,
        )
        runner = STORMWikiRunner(args, configs, rm)
        topic = request["question"]
        runner.run(topic=topic, do_generate_article=False, do_polish_article=False)
        folder = Path(runner.article_output_dir)
        outline = folder / "storm_gen_outline.txt"
        outline.write_text(trim_outline(_read(outline), MAX_SECTIONS), encoding="utf-8")
        runner.run(
            topic=topic,
            do_research=False,
            do_generate_outline=False,
            do_generate_article=True,
            do_polish_article=False,
        )
        article = _read(folder / "storm_gen_article.txt")
        references = json.loads(_read(folder / "url_to_info.json") or "{}")
    passages, sources = _passages(references, rm.by_url, int(request.get("max_passages", 20)))
    answer = article.strip()
    if sources:
        answer += "\n\n**Источники STORM**\n\n" + "\n".join(sources)
    return {
        "answer": answer,
        "passages": passages,
        "notes": rm.notes,
        "calls": [call for model in models for call in model.calls],
    }


def trim_outline(outline: str, max_sections: int) -> str:
    """Keep the first ``max_sections`` top-level sections (with their subsections)."""
    kept: list[str] = []
    sections = 0
    keep = False
    for line in outline.splitlines():
        if line.startswith("# "):
            title = line[2:].strip().lower()
            keep = title not in _SKIP_SECTIONS and sections < max_sections
            sections += keep
        if keep:
            kept.append(line)
    return "\n".join(kept) + "\n"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _passages(
    references: dict[str, Any], by_url: dict[str, dict[str, Any]], limit: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """Snippets of the cited sources, in citation order, plus a numbered source list."""
    index: dict[str, int] = references.get("url_to_unified_index", {})
    infos: dict[str, dict[str, Any]] = references.get("url_to_info", {})
    passages: list[dict[str, Any]] = []
    sources: list[str] = []
    for url in sorted(infos, key=lambda u: index.get(u, 10**6)):
        info = infos[url]
        paper = by_url.get(url, {})
        title = paper.get("title") or info.get("title", "")
        sources.append(f"[{index.get(url, '?')}] [{title}]({url})")
        for snippet in info.get("snippets", []):
            if snippet.strip() and len(passages) < limit:
                passages.append(
                    _service.passage(snippet, title=title, url=url, paper_id=paper.get("paper_id"))
                )
    return passages, sources


if __name__ == "__main__":
    _service.main(NAME, PORT, run)
