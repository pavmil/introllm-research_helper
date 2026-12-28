"""Continue the missing reviews of a Fast batch using arXiv alone."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import time
from datetime import datetime
from multiprocessing.connection import Connection
from pathlib import Path

import yaml

from research_helper.agents.fast.search import Search
from research_helper.config import OllamaSettings
from research_helper.sources import FoundPaper, PaperSource
from research_helper.sources.arxiv import ArxivSource

from . import runner


class _ArxivSearch(Search):
    """Wait for a short arXiv pause instead of spending the next questions on cooldown."""

    def fetch(
        self, source: PaperSource, queries: list[str], limit: int
    ) -> tuple[list[FoundPaper], list[str]]:
        delay = self.resume_at.get(source.name, 0) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        return super().fetch(source, queries, limit)


def _worker(
    inbox: Connection, outbox: Connection, writer: OllamaSettings, judge: OllamaSettings
) -> None:
    runner._serve(inbox, outbox, writer, judge, _ArxivSearch([ArxivSource()]))


def _pending(
    parent: Path, output: Path, rows: dict[str, runner.Question]
) -> dict[str, runner.Question]:
    old = runner.completed(parent / "raw", rows)
    if not old or old == rows.keys():
        raise SystemExit("Expected a partially completed parent batch")
    if old & runner.completed(output / "raw", rows):
        raise SystemExit("Duplicate reviews in the two runs")
    pending = {key: row for key, row in rows.items() if key not in old}
    tag = output / "continuation.json"
    provenance = {
        "parent": parent.name,
        "parent_config_sha256": hashlib.sha256((parent / "config.yaml").read_bytes()).hexdigest(),
        "sources": ["arxiv"],
        "questions": list(pending),
    }
    if tag.exists():
        if json.loads(tag.read_text()) != provenance:
            raise SystemExit("Changed parent or set of pending questions")
    elif (output / "config.yaml").exists() or any((output / "raw").glob("*.json")):
        raise SystemExit("Not a continuation directory")
    else:
        runner.write_once(tag, provenance)
    return pending


def _continue(parent: Path, output: Path, profile: str) -> None:
    config = yaml.safe_load((parent / "config.yaml").read_text())
    writer, judge, digests = runner.models(profile)
    if (
        config["files"] != runner.FILES
        or config["limit_seconds"] != runner.LIMIT
        or config["budget"] != "ui"
        or config["generator"] != writer.model_dump()
        or config["verifier"] != judge.model_dump()
        or config["model_digests"] != digests
    ):
        raise SystemExit("Parent inputs or models changed")
    start = float(config["started"])
    end = start + runner.LIMIT - runner.RESERVE
    if time.time() >= end:
        raise SystemExit("Outside the original deadline")
    rows = runner.inputs(Path.home() / "Downloads")
    pending = _pending(parent, output, rows)
    raw = output / "raw"
    left = len(pending) - len(runner.completed(raw, pending))
    if not left:
        logging.info("No questions left")
        return
    deadline = runner.manifest(output, start, writer, judge, digests)
    if deadline != start + runner.LIMIT:
        raise SystemExit("Changed continuation deadline")
    logging.info(
        "arXiv only · %d/%d pending · deadline %s",
        left,
        len(rows),
        datetime.fromtimestamp(deadline).astimezone(),
    )
    session = runner.Session(writer, judge)
    session._target = _worker
    try:
        count = runner.batch(raw, pending, session.ask, time.monotonic() + deadline - time.time())
        total = len(rows) - len(pending) + count
        logging.info("Combined %d/%d · continuation %d/%d", total, len(rows), count, len(pending))
        if total != len(rows):
            raise SystemExit("Incomplete continuation")
    finally:
        session.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parent", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--profile", choices=runner.PROFILES, default=runner.DEFAULT_PROFILE)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if (
        args.parent.resolve() == args.output.resolve()
        or not (args.parent / "config.yaml").is_file()
    ):
        raise SystemExit("Choose an existing parent and separate output")
    (args.output / "raw").mkdir(parents=True, exist_ok=True)
    with (
        (args.parent / "raw/.run.lock").open("a") as original,
        (args.output / "raw/.run.lock").open("a") as new,
    ):
        for lock in (original, new):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _continue(args.parent, args.output, args.profile)


if __name__ == "__main__":
    main()
