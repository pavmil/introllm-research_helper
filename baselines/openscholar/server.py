"""OpenScholar (AkariAsai/OpenScholar @ 0e9b8fb) as a local evidence provider (T-0007).

Run from this folder: ``uv run python server.py`` (port 8703). The first start downloads the
OpenScholar reranker (OpenSciLM/OpenScholar_Reranker, ~2.2 GB) from Hugging Face. Install the
code with ``make providers-install`` (it clones the repository into ``vendor/``).

What OpenScholar does here: candidate passages -> its trained cross-encoder reranker (with the
citation-count bonus, ``norm_cite``) -> top-8 passages -> its zero-shot answer prompt with
numbered citations. This is the OpenScholar pipeline without the self-feedback loop.

What is changed against the original, and why:
- candidates are abstract chunks of the papers we were given plus an OpenAlex search for the
  question, instead of the peS2o datastore and Semantic Scholar (no keys, no 200 GB index);
- generation uses the configured Ollama or OpenRouter endpoint through a small client with
  the ``client.chat.completions.create`` shape OpenScholar expects;
- ``vllm`` is replaced with an empty module: it is imported at module level but only used when
  the model runs in-process.

Native answer = the OpenScholar answer. Passages = the reranked passages it answered from.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _openrouter
import _service

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor" / "OpenScholar"
RERANKER = os.environ.get("OPENSCHOLAR_RERANKER", "OpenSciLM/OpenScholar_Reranker")
TOP_N = 8
OPENALEX_K = 10
MAX_TOKENS = 1500

NAME = "openscholar"
PORT = 8703
_state: dict[str, Any] = {}


class _Completions:
    def __init__(self, base_url: str, num_ctx: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.remote = _openrouter.enabled(self.base_url)
        self.calls: list[dict[str, Any]] = []
        self.num_ctx = num_ctx

    def create(
        self, *, model: str, messages: list[dict[str, str]], max_tokens: int = 1000, **_: Any
    ) -> types.SimpleNamespace:
        body = {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": "30m",
            "options": {
                "temperature": 0.0,
                "seed": 42,
                "num_predict": max_tokens,
                "num_ctx": self.num_ctx,
            },
        }
        if self.remote:
            data = _openrouter.chat(model, messages, max_tokens, self.calls, timeout=900)
        else:
            response = httpx.post(f"{self.base_url}/api/chat", json=body, timeout=900)
            response.raise_for_status()
            data = response.json()
        content = data.get("message", {}).get("content", "")
        message = types.SimpleNamespace(content=content)
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])


class OllamaChatClient:
    """Duck-typed stand-in for ``openai.OpenAI`` with only what OpenScholar calls."""

    def __init__(self, base_url: str, num_ctx: int) -> None:
        self.chat = types.SimpleNamespace(completions=_Completions(base_url, num_ctx))


def _open_scholar_module() -> Any:
    """Import OpenScholar's module with the vLLM stub and a default S2 key (unused here)."""
    if "module" not in _state:
        if not VENDOR.exists():
            raise RuntimeError(f"{VENDOR} not found: run `make providers-install` first")
        sys.modules.setdefault("vllm", types.ModuleType("vllm"))
        os.environ.setdefault("S2_API_KEY", "")
        sys.path.insert(0, str(VENDOR))
        from src import open_scholar

        _state["module"] = open_scholar
    return _state["module"]


def _reranker() -> Any:
    if "reranker" not in _state:
        from FlagEmbedding import FlagReranker

        _state["reranker"] = FlagReranker(RERANKER, use_fp16=False)
    return _state["reranker"]


def warmup() -> None:
    _open_scholar_module()
    _reranker()


def run(request: dict[str, Any]) -> dict[str, Any]:
    module = _open_scholar_module()
    llm = request["llm"]
    model = llm["model"]
    module.price_per_million.setdefault(model, 0.0)  # its cost table only knows OpenAI models
    module.price_per_million_output.setdefault(model, 0.0)
    ctxs, notes = _candidates(request)
    if not ctxs:
        return {"answer": "", "passages": [], "notes": [*notes, "no candidate passages"]}
    client = OllamaChatClient(llm["base_url"], int(llm.get("num_ctx", 16384)))
    scholar = module.OpenScholar(
        model=None,
        tokenizer=None,
        client=client,
        api_model_name=model,
        use_contexts=True,
        top_n=TOP_N,
        reranker=_reranker(),
        norm_cite=True,
    )
    item = {"input": request["question"], "ctxs": ctxs}
    item, _cost = scholar.run(
        item,
        ranking_ce=True,
        use_feedback=False,
        skip_generation=False,
        posthoc_at=False,
        zero_shot=True,
        max_tokens=MAX_TOKENS,
    )
    ranked = item["ctxs"][:TOP_N]
    scores = item.get("ranked_results", {})
    mapping = item.get("id_mapping", {})
    passages = []
    sources = []
    for rank, ctx in enumerate(ranked):
        score = scores.get(mapping.get(rank))
        passages.append(
            _service.passage(
                ctx["text"],
                title=ctx["title"],
                url=ctx.get("url"),
                paper_id=ctx.get("paper_id"),
                score=float(score) if score is not None else None,
            )
        )
        sources.append(f"[{rank}] [{ctx['title']}]({ctx.get('url') or ''})")
    answer = str(item.get("output", "")).strip()
    if answer:
        answer += "\n\n**Источники OpenScholar**\n\n" + "\n".join(sources)
    notes.insert(0, f"reranked {len(ctxs)} candidate passages")
    return {
        "answer": answer,
        "passages": passages[: int(request.get("max_passages", 20))],
        "notes": notes,
        "calls": client.chat.completions.calls,
    }


def _candidates(request: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Abstract chunks of the given papers plus OpenAlex results for the question."""
    notes: list[str] = []
    given = request.get("papers", [])
    known = {p["paper_id"] for p in given}
    try:
        extra = [
            p
            for p in _service.search_openalex(request["question"], OPENALEX_K)
            if p["paper_id"] not in known
        ]
    except (OSError, ValueError) as exc:
        extra = []
        notes.append(f"OpenAlex search failed: {exc}")
    ctxs = []
    for paper in [*given, *extra]:
        for chunk in _service.chunk_text(paper.get("abstract") or "", 900):
            ctxs.append(
                {
                    "title": paper["title"],
                    "text": chunk,
                    "url": _service.paper_url(paper),
                    "paper_id": paper["paper_id"] if paper["paper_id"] in known else None,
                    "citation_counts": paper.get("cited_by")
                    or None,  # 0 everywhere would divide by 0
                }
            )
    return ctxs, notes


if __name__ == "__main__":
    _service.main(NAME, PORT, run, warmup=warmup)
