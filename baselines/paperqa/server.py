"""PaperQA2 (paper-qa 2026.8.12) as a local evidence provider (T-0007).

Run from this folder: ``uv run python server.py`` (port 8702). The core calls ``POST /run``.

PaperQA2 works on full texts, which our core does not have yet: the service downloads the PDFs
of the papers it is given (arXiv and open-access links, cached on disk), falls back to the
abstract when a PDF is unavailable, indexes them with a local ollama embedding model and runs
``Docs.aquery`` (retrieve -> rerank-and-summarise chunks -> answer).

Settings that differ from PaperQA2 defaults, and why:
- every model is a local ollama model (``ollama_chat/...``) with ``think: false``, seed 42 and
  the core's ``num_ctx``;
- ``use_doc_details=False`` (no Crossref/S2 metadata calls: we pass title and citation) and
  ``multimodal=False`` (no image enrichment LLM);
- 1200-character chunks, so a returned passage fits the core's span limit uncut;
- ``evidence_k=8``, ``answer_max_sources=5`` to keep a run within minutes on a laptop.

Native answer = the PaperQA2 answer. Passages = the raw text of the chunks it selected as
evidence, best first (the summaries are LLM-written, so they are not used as evidence).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # no cost-map download at start

import httpx
from paperqa import Docs, Settings
from paperqa.settings import AnswerSettings, ParsingSettings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _service

NAME = "paperqa"
logger = logging.getLogger("provider.paperqa")
PORT = 8702
CHUNK_CHARS = 1200
EVIDENCE_K = 8
ANSWER_MAX_SOURCES = 5
MAX_PDF_BYTES = 40 * 1024 * 1024
ARXIV_INTERVAL_SECONDS = 3.0
CACHE_DIR = Path(os.environ.get("SCISTORM_CACHE", Path.home() / ".cache" / "scistorm")) / "pdfs"
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_last_arxiv_fetch = 0.0


def settings_for(llm: dict[str, Any]) -> Settings:
    model = f"ollama_chat/{llm['model']}"
    router = {
        "name": model,
        "model_list": [
            {
                "model_name": model,
                "litellm_params": {
                    "model": model,
                    "api_base": llm["base_url"],
                    "temperature": 0.0,
                    "seed": 42,
                    # The same context size as the core: a request with another num_ctx makes
                    # ollama reload the model, and while a reload is pending it can hang.
                    "num_ctx": int(llm.get("num_ctx", 16384)),
                    "think": False,
                    "timeout": 600,
                },
            }
        ],
    }
    return Settings(
        llm=model,
        llm_config=router,
        summary_llm=model,
        summary_llm_config=router,
        embedding=f"ollama/{llm['embedding_model']}",
        embedding_config={"kwargs": {"api_base": llm["base_url"], "timeout": 120}},
        temperature=0.0,
        answer=AnswerSettings(
            evidence_k=EVIDENCE_K,
            answer_max_sources=ANSWER_MAX_SOURCES,
            max_concurrent_requests=2,
        ),
        parsing=ParsingSettings(
            use_doc_details=False,
            multimodal=False,
            reader_config={"chunk_chars": CHUNK_CHARS, "overlap": 100},
        ),
    )


def run(request: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(_run(request))


async def _run(request: dict[str, Any]) -> dict[str, Any]:
    settings = settings_for(request["llm"])
    docs = Docs()
    notes: list[str] = []
    titles: dict[str, str] = {}
    urls: dict[str, str | None] = {}
    full_texts = 0
    skipped = 0
    with tempfile.TemporaryDirectory(prefix="paperqa-") as tmp:
        for paper in request.get("papers", []):
            path, note = _document(paper, Path(tmp))
            if path is None:
                skipped += 1  # e.g. a web source another provider found: nothing to read
                continue
            if note:
                notes.append(note)
            docname = paper["paper_id"]
            citation = f"{paper['title']} ({paper.get('year') or 'n.d.'})"
            try:
                added = await docs.aadd(
                    path,
                    citation=citation,
                    docname=docname,
                    title=paper["title"],
                    settings=settings,
                )
            except Exception as exc:  # one bad document must not stop the run
                logger.exception("could not index %s", docname)
                notes.append(f"{docname}: could not index ({type(exc).__name__}: {exc})"[:300])
                continue
            if added:
                titles[docname] = paper["title"]
                urls[docname] = paper.get("url")
                full_texts += path.suffix == ".pdf"
        if not titles:
            return {"answer": "", "passages": [], "notes": [*notes, "no documents indexed"]}
        session = await docs.aquery(request["question"], settings=settings)
    summary = f"indexed {len(titles)} papers, {full_texts} of them as full-text PDF"
    if skipped:
        summary += f"; skipped {skipped} without a PDF or an abstract"
    notes.insert(0, summary)
    passages = []
    contexts = sorted(session.contexts, key=lambda c: c.score, reverse=True)
    for context in contexts[: int(request.get("max_passages", 20))]:
        docname = context.text.doc.docname
        passages.append(
            _service.passage(
                context.text.text,
                title=titles.get(docname, ""),
                url=urls.get(docname),
                paper_id=docname if docname in titles else None,
                score=float(context.score),
            )
        )
    answer = getattr(session, "formatted_answer", "") or session.answer
    return {"answer": answer, "passages": passages, "notes": notes}


def _document(paper: dict[str, Any], tmp: Path) -> tuple[Path | None, str | None]:
    """A PDF (downloaded or cached) or, failing that, the abstract as a text file."""
    url = _pdf_url(paper)
    note = None
    if url:
        try:
            return _cached_pdf(paper["paper_id"], url), None
        except (httpx.HTTPError, OSError, ValueError) as exc:
            note = f"{paper['paper_id']}: PDF unavailable ({exc}); using the abstract"
    abstract = (paper.get("abstract") or "").strip()
    if not abstract:
        return None, note
    path = tmp / f"{_SAFE_NAME.sub('_', paper['paper_id'])}.txt"
    path.write_text(f"{paper['title']}\n\n{abstract}\n", encoding="utf-8")
    return path, note


def _pdf_url(paper: dict[str, Any]) -> str | None:
    if paper.get("arxiv_id"):
        return f"https://arxiv.org/pdf/{paper['arxiv_id']}"
    url = paper.get("pdf_url")
    return url if isinstance(url, str) and url.startswith("https://") else None


def _cached_pdf(paper_id: str, url: str) -> Path:
    global _last_arxiv_fetch
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / f"{_SAFE_NAME.sub('_', paper_id)}.pdf"
    if path.exists() and path.stat().st_size > 0:
        return path
    if "arxiv.org" in url:  # arXiv asks for at most one request every 3 seconds
        wait = _last_arxiv_fetch + ARXIV_INTERVAL_SECONDS - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_arxiv_fetch = time.monotonic()
    headers = {"User-Agent": _service.USER_AGENT}
    with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=60) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            data += chunk
            if len(data) > MAX_PDF_BYTES:
                raise ValueError(f"PDF larger than {MAX_PDF_BYTES // 2**20} MB")
    if not data.startswith(b"%PDF"):
        raise ValueError("response is not a PDF")
    partial = path.with_suffix(".part")
    partial.write_bytes(bytes(data))
    partial.replace(path)
    return path


if __name__ == "__main__":
    _service.main(NAME, PORT, run)
