"""T-0026. Bounded arXiv-only experiment, with automatic recovery of missing files once."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import statistics
import time
from datetime import datetime
from multiprocessing.connection import Connection
from pathlib import Path

from research_helper.config import OllamaSettings
from research_helper.sources import FoundPaper

from . import runner
from .lean_search import FocusedArxiv, LeanSearch, corpus

ROOT = Path("experiments/2026-12-27_fast_lean_balanced")
PREVIOUS = [
    Path("experiments/2026-12-25_fast_balanced"),
    Path("experiments/2026-12-25_fast_v2_balanced"),
]
START = datetime.fromisoformat("2026-12-27T05:06:00+03:00").timestamp()
DEADLINE = START + runner.LIMIT
CACHE = ROOT / "cache/arxiv.json"


def _worker(
    inbox: Connection, outbox: Connection, writer: OllamaSettings, judge: OllamaSettings
) -> None:
    papers = [FoundPaper.model_validate(p) for p in json.loads(CACHE.read_text())]
    runner._serve(inbox, outbox, writer, judge, LeanSearch(FocusedArxiv(), papers))


def _reserve(root: Path, now: float, deadline: float) -> int:
    if now >= deadline - runner.RESERVE:
        raise SystemExit("Time limit reached")
    for number in (1, 2):
        file = root / f"attempt-{number}.json"
        if not file.exists():
            with file.open("x") as stream:
                json.dump({"start": now, "deadline": deadline}, stream)
            return number
    raise SystemExit("Both attempts already used")


def _freeze() -> None:
    CACHE.parent.mkdir(exist_ok=True)
    tag = ROOT / "lean.json"
    if not tag.exists():
        if (ROOT / "config.yaml").exists() or any((ROOT / "raw").glob("*.json")):
            raise SystemExit("Unidentified experiment directory")
        papers = corpus(PREVIOUS)
        with CACHE.open("x") as stream:
            json.dump([p.model_dump(mode="json") for p in papers], stream, ensure_ascii=False)
        runner.write_once(
            tag,
            {
                "source": "arxiv",
                "profile": "balanced",
                "deadline": DEADLINE,
                "abstracts": len(papers),
                "sha256": hashlib.sha256(CACHE.read_bytes()).hexdigest(),
            },
        )
    meta = json.loads(tag.read_text())
    if (
        meta["deadline"] != DEADLINE
        or meta["sha256"] != hashlib.sha256(CACHE.read_bytes()).hexdigest()
    ):
        raise SystemExit("Changed corpus or deadline")


def _metrics(records: list[runner.Record], stage: str) -> str:
    reports = [r[stage] for r in records]
    if not reports:
        return "— | — | — | — | — | —"
    times = [float(r["seconds"]) for r in reports]
    p95 = statistics.quantiles(times, n=100, method="inclusive")[94] if len(times) > 1 else times[0]
    cited = sum(bool(r["cited_claim_ids"]) for r in reports)
    claims = sum(len(r["cited_claim_ids"]) for r in reports)
    return (
        f"{len(records)} | {cited} | {claims} | {statistics.mean(times):.1f} | "
        f"{statistics.median(times):.1f} | {p95:.1f}"
    )


def _summary(rows: dict[str, runner.Question]) -> int:
    raw = ROOT / "raw"
    done = runner.completed(raw, rows)
    data = {k: json.loads((raw / f"{k}.json").read_text()) for k in rows if k in done}
    lines = [
        "# Fast · arXiv · Qwen3 8B и GPT-OSS 20B",
        "",
        f"Готово **{len(done)} из {len(rows)}**. "
        f"Стартов {len(list(ROOT.glob('attempt-*.json')))} из 2. "
        f"Обновлено {datetime.now().astimezone():%d.%m.%Y %H:%M:%S %Z}.",
        "",
        "Время приведено в секундах. Число ссылок не измеряет достоверность.",
        "",
        "| Выборка | Ответов | Со ссылками | Тезисов | Среднее | Медиана | P95 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name in [*runner.FILES, "Все"]:
        subset = [v for k, v in data.items() if name == "Все" or k.startswith(name)]
        lines.extend(
            [
                f"| {name} до критика | {_metrics(subset, 'before')} |",
                f"| {name} после | {_metrics(subset, 'after')} |",
            ]
        )
    for previous in PREVIOUS:
        keys = sorted(done & runner.completed(previous / "raw", rows))
        old = [json.loads((previous / "raw" / f"{k}.json").read_text()) for k in keys]
        lines.extend(
            [
                f"| {previous.name} | {_metrics(old, 'after')} |",
                f"| Новый на тех же вопросах | {_metrics([data[k] for k in keys], 'after')} |",
            ]
        )
    gained = lost = clarifications = insufficient = warnings = recovery = 0
    for entry in data.values():
        before, after = entry["before"], entry["after"]
        gained += bool(set(after["cited_claim_ids"]) - set(before["cited_claim_ids"]))
        lost += bool(set(before["cited_claim_ids"]) - set(after["cited_claim_ids"]))
        clarifications += "Decision: clarify" in entry["journal"]
        insufficient += "Decision: insufficient" in entry["journal"]
        warnings += any(w.startswith("arxiv:") for w in after["warnings"])
        recovery += any(t["step"] == "fast_recovery" for t in after["traces"])
    lines.extend(
        [
            "",
            f"Уточнений {clarifications}, объяснений нехватки данных {insufficient}.",
            f"Повторов {recovery}. Добавились тезисы в {gained} ответах, утеряны в {lost}.",
            f"Предупреждения arXiv в {warnings} отчётах. "
            f"Сбоев {len(list(raw.glob('*.failed-*.json')))}.",
            "",
            "В новом поиске доступны API и общий кеш аннотаций arXiv из предыдущих запусков. "
            "До и после критика используется одна начальная выдача.",
            "",
            "Остались " + (", ".join(sorted(set(rows) - done)) or "0"),
            "",
        ]
    )
    tmp = ROOT / "summary.tmp"
    tmp.write_text("\n".join(lines))
    tmp.replace(ROOT / "summary.md")
    return len(done)


def _attempt(rows: dict[str, runner.Question]) -> tuple[int, int]:
    writer, judge, digests = runner.models("balanced")
    _freeze()
    if runner.manifest(ROOT, START, writer, judge, digests) != DEADLINE:
        raise SystemExit("Wrong deadline")
    number = _reserve(ROOT, time.time(), DEADLINE)
    logging.info("Attempt %d/2 · arXiv · deadline %s", number, datetime.fromtimestamp(DEADLINE))
    session = runner.Session(writer, judge)
    session._target = _worker
    consecutive = 0
    processed = 0

    def ask(row: runner.Question, seconds: float) -> runner.Record | None:
        nonlocal consecutive, processed
        if processed == 1 or (processed and processed % 10 == 0):
            _summary(rows)
        processed += 1
        result = session.ask(row, seconds)
        if (
            result is None
            or result["after"]["halted"]
            or (not result["after"]["papers"] and result["after"]["warnings"])
        ):
            consecutive += 1
        else:
            consecutive = 0
        return result

    try:
        runner.batch(ROOT / "raw", rows, ask, time.monotonic() + (DEADLINE - time.time()))
    finally:
        session.close()
        count = _summary(rows)
    if consecutive >= 3:
        raise SystemExit("Three consecutive failures. See raw diagnostics.")
    return number, count


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    raw = ROOT / "raw"
    raw.mkdir(exist_ok=True, parents=True)
    with (raw / ".run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rows = runner.inputs(Path.home() / "Downloads")
        if runner.completed(raw, rows) == rows.keys():
            logging.info("Already complete")
            return
        number, count = _attempt(rows)
        if number == 1 and count < len(rows) and DEADLINE - time.time() > runner.RESERVE + 360:
            logging.info("Waiting before the one allowed retry of missing questions")
            time.sleep(120)
            _, count = _attempt(rows)
        if count != len(rows):
            raise SystemExit(f"Incomplete: {count}/{len(rows)}")
        logging.info("Completed %d/%d", count, len(rows))


if __name__ == "__main__":
    main()
