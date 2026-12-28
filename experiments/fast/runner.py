"""One local fast review or the three original sets under a shared 10-hour deadline."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import multiprocessing as mp
import shutil
import statistics
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel

from research_helper.agents.fast.profiles import PROFILES as PROFILES
from research_helper.agents.fast.review import RECOVERY, review
from research_helper.agents.fast.search import Search, build_search
from research_helper.agents.pipeline import ResearchResult
from research_helper.config import OllamaSettings, load_budget, load_models_config
from research_helper.controller import LoopGuard
from research_helper.errors import AgentHaltError
from research_helper.llm.client import OllamaClient

DEFAULT_PROFILE = "balanced"
OUTPUTS = {
    "quality": Path("experiments/mac_quality"),
    "balanced": Path("experiments/fast_balanced"),
}
LIMIT = 10 * 3600
RESERVE = 90  # Worker teardown, writing results and final summary.
FILES = {
    "03_pilot_50": "a677cb996b42e59e84b86700a0de58286a069c9645e9ab1ed72226c2fdeed515",
    "02_behavior_24": "a932d03890cc5e370724cd7c162fc60137941322345164cd9676af1cda1485b5",
    "01_comparison_100": "767df3e48245bfa21554affa52950f7eef752670f3b26e4eb354649cf1defb21",
}
Record = dict[str, Any]


class Question(BaseModel):
    id: str
    question: str


def inputs(folder: Path) -> dict[str, Question]:
    """Fail before inference if any of the original questions changed."""
    questions = {}
    for name, digest in FILES.items():
        data = (folder / f"{name}.yaml").read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise SystemExit(f"Wrong checksum for {name}.yaml")
        for index, row in enumerate(yaml.safe_load(data), 1):
            questions[f"{name}-{index:03d}"] = Question.model_validate(row)
    if len(questions) != 174 or len({q.id for q in questions.values()}) != 174:
        raise SystemExit("Expected 174 distinct question IDs")
    return questions


def _settings(profile: str) -> tuple[OllamaSettings, OllamaSettings]:
    """Resolve local roles without querying Ollama or changing the full pipeline."""
    cfg = load_models_config()
    writer_tag, verifier_tag = PROFILES[profile]
    writer = cfg.ollama.model_copy(update={"model": writer_tag})
    if cfg.ollama_verifier is None:
        raise SystemExit(f"{profile} requires ollama_verifier in configs/models.yaml")
    judge = cfg.ollama_verifier.model_copy(update={"model": verifier_tag})
    if not all(
        s.base_url in ("http://localhost:11434", "http://127.0.0.1:11434") for s in (writer, judge)
    ):
        raise SystemExit("Local Ollama only")
    return writer, judge


def models(profile: str = DEFAULT_PROFILE) -> tuple[OllamaSettings, OllamaSettings, dict[str, str]]:
    """Check only the selected model tags. Never silently substitute another model."""
    writer, judge = _settings(profile)
    try:
        with httpx.Client(trust_env=False) as client:
            reply = client.get(writer.base_url + "/api/tags", timeout=8)
            reply.raise_for_status()
        tags = {m["name"]: m["digest"] for m in reply.json()["models"]}
    except httpx.HTTPError as exc:
        raise SystemExit("Cannot connect to local Ollama. Start Ollama and try again.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemExit("Invalid response from local Ollama /api/tags") from exc
    missing = sorted(set(PROFILES[profile]) - tags.keys())
    if missing:
        raise SystemExit(f"{profile}: missing local Ollama models: {', '.join(missing)}")
    return writer, judge, {name: tags[name] for name in (writer.model, judge.model)}


def _check_profile(root: Path, profile: str) -> None:
    """Check custom output paths before counting or resuming any records, even offline."""
    path = root / "config.yaml"
    if not path.exists():
        if any((root / "raw").glob("*.json")):
            raise SystemExit("Results without a manifest. Use a new --output directory.")
        return
    config = yaml.safe_load(path.read_text())
    saved = (config["generator"]["model"], config["verifier"]["model"])
    if saved != PROFILES[profile]:
        raise SystemExit(f"Model mismatch in {root}. Select the correct --profile or --output.")


def worker(
    inbox: Connection, outbox: Connection, writer: OllamaSettings, judge: OllamaSettings
) -> None:
    """Keep clients and search cache warm. Only the parent writes results."""
    search = build_search(quality=(writer.model, judge.model) == PROFILES["quality"])
    _serve(inbox, outbox, writer, judge, search)


def _serve(
    inbox: Connection,
    outbox: Connection,
    writer: OllamaSettings,
    judge: OllamaSettings,
    search: Search,
) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Both roles are restricted to localhost. Do not send local prompts through a proxy.
    with (
        httpx.Client(base_url=writer.base_url, trust_env=False) as local,
        httpx.Client(base_url=judge.base_url, trust_env=False) as verifier_http,
    ):
        _answer_questions(
            inbox,
            outbox,
            search,
            OllamaClient(writer, http=local),
            OllamaClient(judge, http=verifier_http),
        )


def _answer_questions(
    inbox: Connection,
    outbox: Connection,
    search: Search,
    generator: OllamaClient,
    verifier: OllamaClient,
) -> None:
    while inbox.poll(None):
        try:
            row, seconds = inbox.recv()
        except EOFError:
            return
        guard = LoopGuard(load_budget("ui").model_copy(update={"max_wall_seconds": seconds}))
        try:
            guard.check_step("fast_question", row.id)
        except AgentHaltError:
            outbox.send(None)
            continue
        journal: list[str] = []
        before, after, reached = review(
            row.question,
            generator,
            verifier,
            search,
            guard,
            recovery_seconds=RECOVERY,
            on_progress=journal.append,
        )
        outbox.send(
            {
                **row.model_dump(),
                "critic_reached": reached,
                "before": before.model_dump(mode="json"),
                "after": after.model_dump(mode="json"),
                "journal": journal,
            }
        )


class Session:
    """Enforce timeouts from outside blocking HTTP calls, never signal the Ollama daemon."""

    def __init__(self, writer: OllamaSettings, judge: OllamaSettings) -> None:
        self.settings = writer, judge
        self._target = worker
        self.process: mp.process.BaseProcess | None = None
        self.tx: Connection | None = None
        self.rx: Connection | None = None

    def close(self) -> None:
        if self.tx:
            self.tx.close()
            self.tx = None
        if self.rx:
            self.rx.close()
            self.rx = None
        if self.process:
            self.process.terminate()
            self.process.join(1)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(1)
            self.process = None

    def ask(self, row: Question, seconds: float) -> Record | None:
        end = time.monotonic() + seconds
        if self.process is None:
            ctx = mp.get_context("spawn")
            inbox, self.tx = ctx.Pipe(duplex=False)
            self.rx, outbox = ctx.Pipe(duplex=False)
            self.process = ctx.Process(
                target=self._target, args=(inbox, outbox, *self.settings), daemon=True
            )
            self.process.start()
            inbox.close()
            outbox.close()
        if self.tx is None or self.rx is None:
            raise RuntimeError("Missing worker pipe")
        self.tx.send((row, seconds))
        if self.rx.poll(max(0, end - time.monotonic())):
            answer: Record = self.rx.recv()
            return answer
        self.close()
        return None


def write_once(path: Path, data: Record) -> None:
    """Publish a complete file under the experiment lock."""
    if path.exists():
        raise FileExistsError(path)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False))
    temp.replace(path)


def completed(raw: Path, rows: dict[str, Question]) -> set[str]:
    done = set()
    for key, row in rows.items():
        path = raw / f"{key}.json"
        if not path.exists():
            continue
        record = json.loads(path.read_text())
        if record["id"] != row.id or record["question"] != row.question:
            raise ValueError(f"Question mismatch: {key}")
        for stage in ("before", "after"):
            result = ResearchResult.model_validate(record[stage])
            if (
                result.halted
                or not result.report_markdown
                or result.question != row.question.strip()
            ):
                raise ValueError(f"Invalid checkpoint: {key}")
        done.add(key)
    return done


def batch(
    raw: Path,
    rows: dict[str, Question],
    ask: Callable[[Question, float], Record | None],
    end: float,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Use saved time for subsequent questions. Failed attempts never count as reviews."""
    done = completed(raw, rows)
    pending = [key for key in rows if key not in done]
    started = clock()
    failures = 0
    outer = LoopGuard(load_budget("ui").model_copy(update={"max_wall_seconds": LIMIT}), clock=clock)
    for index, key in enumerate(pending):
        remaining = end - clock() - RESERVE
        left = len(pending) - index
        if remaining <= 0:
            break
        seconds = min(360.0, remaining / left)
        if seconds < 1:
            break
        logging.info("%s · %.1f s available", key, seconds)
        try:
            outer.check_step("batch_question", key)
        except AgentHaltError:
            break
        record = ask(rows[key], seconds)
        if (
            record is None
            or record["after"]["halted"]
            or (not record["after"]["papers"] and record["after"]["warnings"])
        ):
            failed = raw / f"{key}.failed-{time.time_ns()}.json"
            write_once(failed, record or {**rows[key].model_dump(), "halted": "timeout"})
            logging.warning("Incomplete: %s", failed.name)
            failures += 1
            if failures >= 3:
                logging.error("Three consecutive failures. Inspect diagnostics before resuming.")
                break
        else:
            failures = 0
            write_once(raw / f"{key}.json", record)
            done.add(key)
            outer.record_progress()
            report = record["after"]
            logging.info(
                "Cited claims: %d · warnings: %d",
                len(report["cited_claim_ids"]),
                len(report["warnings"]),
            )
        avg = (clock() - started) / (index + 1)
        logging.info(
            "Completed %d/%d · mean %.1f s · projected remaining %.2f h",
            len(done),
            len(rows),
            avg,
            avg * (left - 1) / 3600,
        )
    return len(done)


def _revision() -> str:
    """Save the checked-out revision. The manifest also hashes uncommitted code."""
    git = shutil.which("git")
    if not git:
        return "unknown"
    try:
        return subprocess.check_output(  # noqa: S603 - fixed Git arguments, no user input
            [git, "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
            cwd=Path(__file__).resolve().parent,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def manifest(
    root: Path, start: float, writer: OllamaSettings, judge: OllamaSettings, digests: dict[str, str]
) -> float:
    """Refuse to mix revisions and keep the original deadline across restarts."""
    path = root / "config.yaml"
    files = [
        *Path("src/research_helper").rglob("*.py"),
        *Path("prompts").rglob("*.md"),
        *Path("experiments/fast").glob("*.py"),
        Path("configs/budgets.yaml"),
        Path("configs/models.yaml"),
        Path("uv.lock"),
    ]
    previous = yaml.safe_load(path.read_text()) if path.exists() else None
    data: Record = {
        "date": datetime.fromtimestamp(start).astimezone().isoformat()
        if not previous
        else previous["date"],
        "started": previous["started"] if previous else start,
        "budget": "ui",
        "limit_seconds": LIMIT,
        "base_commit": _revision(),
        "external_baselines": [],
        "files": FILES,
        "generator": writer.model_dump(),
        "verifier": judge.model_dump(),
        "model_digests": digests,
        "code": {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)},
    }
    if previous is None:
        with path.open("x") as stream:
            yaml.safe_dump(data, stream, sort_keys=False)
    elif data != previous:
        raise SystemExit("Run inputs changed. Use a new --output directory.")
    return float(data["started"]) + LIMIT


def _show_status(raw: Path, rows: dict[str, Question]) -> None:
    """Report completed checkpoints without opening a connection to Ollama."""
    done = completed(raw, rows)
    cited = clarifications = recovery = 0
    times = []
    for key in done:
        report = json.loads((raw / f"{key}.json").read_text())["after"]
        cited += bool(report["cited_claim_ids"])
        clarifications += report["report_markdown"].startswith(
            ("## Уточнение\n", "## Clarification\n")
        )
        recovery += any(t["step"] == "fast_recovery" for t in report.get("traces", []))
        times.append(float(report.get("seconds", 0)))
    if times:
        p95 = (
            statistics.quantiles(times, n=100, method="inclusive")[94]
            if len(times) > 1
            else times[0]
        )
        logging.info(
            "Completed reviews: mean %.1fs · median %.1fs · p95 %.1fs · "
            "recovery %d · clarification %d",
            statistics.mean(times),
            statistics.median(times),
            p95,
            recovery,
            clarifications,
        )
    logging.info(
        "Total %d/%d · with citations %d · without citations %d",
        len(done),
        len(rows),
        cited,
        len(done) - cited,
    )
    for name in FILES:
        logging.info(
            "%s: %d/%d",
            name,
            sum(k.startswith(name) for k in done),
            sum(k.startswith(name) for k in rows),
        )


def main() -> None:
    wall = time.time()
    parser = argparse.ArgumentParser(prog="python -m experiments.fast", description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--question", help="Review one question without writing batch files")
    mode.add_argument("--batch", action="store_true", help="Start or resume all three sets")
    mode.add_argument("--status", action="store_true", help="Read checkpoints offline")
    parser.add_argument(
        "--inputs",
        type=Path,
        default=Path.home() / "Downloads",
        help="Directory with the three YAML files",
    )
    parser.add_argument("--output", type=Path, help="Override the profile output directory")
    parser.add_argument(
        "--profile",
        choices=tuple(PROFILES),
        default=DEFAULT_PROFILE,
        help="Local model profile (default: %(default)s)",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.info("Fast %s · generator %s · verifier %s", args.profile, *PROFILES[args.profile])
    if args.output is None:
        args.output = OUTPUTS[args.profile]
    if args.batch and (args.output / "lean.json").exists():
        raise SystemExit("Archived Lean run. Choose a new --output directory.")
    if args.batch and (args.output / "continuation.json").exists():
        raise SystemExit("Use experiments.fast.continuation for this output.")
    if args.question is None:
        _check_profile(args.output, args.profile)
    rows = {} if args.question is not None else inputs(args.inputs)
    raw = args.output / "raw"
    if args.status:
        _show_status(raw, rows)
        return
    writer, judge, digests = models(args.profile)
    session = Session(writer, judge)
    try:
        if args.question is not None:
            reply = session.ask(Question(id="one", question=args.question), 360)
            if not reply:
                raise SystemExit("Timeout")
            logging.info("%s", reply["after"]["report_markdown"])
            logging.info("Review time: %.1f s", reply["after"]["seconds"])
            if reply["after"]["halted"]:
                raise SystemExit("Incomplete review")
            return
        raw.mkdir(exist_ok=True, parents=True)
        with (raw / ".run.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deadline = manifest(args.output, wall, writer, judge, digests)
            end = time.monotonic() + max(0, deadline - time.time())
            count = batch(raw, rows, session.ask, end)
            if count != len(rows):
                raise SystemExit(f"Incomplete: {count}/{len(rows)}")
            logging.info(
                "Completed %d/%d in %.2f h",
                count,
                len(rows),
                (time.time() - deadline + LIMIT) / 3600,
            )
    finally:
        session.close()
