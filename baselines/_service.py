"""Shared plumbing for the external-provider services (T-0007).

Each external system (STORM, PaperQA2, OpenScholar) runs in its own uv environment because their
dependencies conflict with ours and with each other. ``server.py`` in its folder wraps it as a
tiny local HTTP service:

- ``GET /health`` -> ``{"status": "ok", "provider": name}``;
- ``POST /run`` with a ``ProviderRequest`` JSON -> ``ProviderReply`` JSON
  (see ``research_helper.providers.base`` for both shapes).

This module is stdlib-only so every environment can import it, and so it is tested from the main
environment. One run at a time per service: the models are local and share one GPU.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("provider")

Json = dict[str, Any]
RunFn = Callable[[Json], Json]
"""Takes a ProviderRequest dict, returns ``{"answer", "passages", "notes"}``."""

USER_AGENT = "introllm-research-helper/0.1 (research prototype)"
OPENALEX_WORKS = "https://api.openalex.org/works"
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")


def make_server(
    name: str, run: RunFn, host: str = "127.0.0.1", port: int = 0
) -> ThreadingHTTPServer:
    """An HTTP server for one provider; ``port=0`` picks a free port (used in tests)."""
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.rstrip("/") == "/health":
                self._send(HTTPStatus.OK, {"status": "ok", "provider": name, "busy": lock.locked()})
            else:
                self._send(HTTPStatus.NOT_FOUND, {"error": f"unknown path {self.path}"})

        def do_POST(self) -> None:
            if self.path.rstrip("/") != "/run":
                self._send(HTTPStatus.NOT_FOUND, {"error": f"unknown path {self.path}"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                request = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(request, dict) or not request.get("question"):
                    raise ValueError("request must be a JSON object with a 'question'")
            except ValueError as exc:
                self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            started = time.monotonic()
            with lock:
                logger.info("run started: %s", request["question"][:120])
                try:
                    result = run(request)
                except Exception as exc:  # service boundary: report the failure to the caller
                    if os.getenv("SCISTORM_LLM_MODE") == "openrouter":
                        logger.error("Remote run failed: %s", type(exc).__name__)
                        self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__})
                        return
                    logger.exception("run failed")
                    self._send(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"}
                    )
                    return
            seconds = time.monotonic() - started
            logger.info(
                "run finished in %.1fs, %d passages", seconds, len(result.get("passages", []))
            )
            self._send(
                HTTPStatus.OK,
                {
                    "provider": name,
                    "answer": result.get("answer", ""),
                    "passages": result.get("passages", []),
                    "notes": result.get("notes", []),
                    "calls": result.get("calls", []),
                    "seconds": round(seconds, 2),
                },
            )

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug(format, *args)

        def _send(self, status: HTTPStatus, body: Json) -> None:
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return ThreadingHTTPServer((host, port), Handler)


def main(
    name: str, default_port: int, run: RunFn, warmup: Callable[[], None] | None = None
) -> None:
    """CLI entry point shared by every ``server.py``."""
    parser = argparse.ArgumentParser(description=f"{name} evidence provider for SciStorm")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if warmup is not None:
        logger.info("%s: warming up", name)
        warmup()
    server = make_server(name, run, args.host, args.port)
    logger.info("%s: listening on http://%s:%d", name, args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("%s: stopped", name)
    finally:
        server.server_close()


# ------------------------------------------------------------------ helpers shared by services


def passage(
    text: str,
    *,
    title: str = "",
    url: str | None = None,
    paper_id: str | None = None,
    score: float | None = None,
) -> Json:
    """One ``ProviderPassage`` as a dict."""
    return {"title": title, "text": text, "url": url, "paper_id": paper_id, "score": score}


def chunk_text(text: str, max_chars: int = 700) -> list[str]:
    """Sentence-aligned chunks of at most ``max_chars``; a longer sentence stays whole."""
    chunks: list[str] = []
    current = ""
    for sentence in _SENTENCE_END.split(" ".join(text.split())):
        if current and len(current) + 1 + len(sentence) > max_chars:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        chunks.append(current)
    return chunks


def abstract_from_inverted_index(index: dict[str, list[int]] | None) -> str:
    if not index:
        return ""
    positions = sorted((pos, word) for word, places in index.items() for pos in places)
    return " ".join(word for _, word in positions)


def paper_url(paper: Json) -> str:
    """A stable URL for a ProviderPaper dict (used as the source key by STORM)."""
    return str(paper.get("url") or f"https://openalex.org/{paper['paper_id']}")


def search_openalex(
    query: str,
    k: int,
    *,
    timeout: float = 30.0,
    fetch: Callable[[str, float], bytes] | None = None,
) -> list[Json]:
    """OpenAlex works with abstracts as ProviderPaper-like dicts (``paper_id`` is the W-id)."""
    params = urllib.parse.urlencode(
        {
            "search": query,
            "filter": "has_abstract:true",
            "per-page": max(1, min(k, 25)),
            "select": "id,display_name,publication_year,doi,cited_by_count,abstract_inverted_index",
        }
    )
    raw = (fetch or _fetch)(f"{OPENALEX_WORKS}?{params}", timeout)
    works = json.loads(raw).get("results", [])
    papers = []
    for work in works:
        abstract = abstract_from_inverted_index(work.get("abstract_inverted_index"))
        title = (work.get("display_name") or "").strip()
        if not abstract or not title:
            continue
        paper_id = str(work["id"]).rsplit("/", 1)[-1]
        papers.append(
            {
                "paper_id": paper_id,
                "title": title,
                "abstract": abstract,
                "year": work.get("publication_year"),
                "url": work.get("doi") or f"https://openalex.org/{paper_id}",
                "cited_by": work.get("cited_by_count"),
            }
        )
    return papers


def _fetch(url: str, timeout: float) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310 - https only
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https only
        data: bytes = response.read()
    return data
