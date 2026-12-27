"""Summarize paired Quality results offline. Package only known experiment files."""

from __future__ import annotations

import json
import re
import statistics
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from . import runner

OUTPUT = Path("experiments/mac_quality")


def _line(label: str, data: list[runner.Record], stage: str) -> str:
    values = [r[stage] for r in data]
    if not values:
        return f"| {label} | 0 | 0 | 0 | — | — | — |"
    times = [float(r["seconds"]) for r in values]
    p95 = statistics.quantiles(times, n=100, method="inclusive")[94] if len(times) > 1 else times[0]
    counts = [len(r["cited_claim_ids"]) for r in values]
    return (
        f"| {label} | {len(data)} | {sum(map(bool, counts))} | {sum(counts)} | "
        f"{statistics.mean(times):.1f} | {statistics.median(times):.1f} | {p95:.1f} |"
    )


def package(root: Path, rows: dict[str, runner.Question]) -> Path:
    runner._check_profile(root, "quality")
    raw = root / "raw"
    done = runner.completed(raw, rows)
    paths = {k: raw / f"{k}.json" for k in rows if k in done}
    records = {k: json.loads(p.read_bytes()) for k, p in paths.items()}
    for record in records.values():
        for stage in ("before", "after"):
            report = record[stage]
            if (report["model"], report["verifier_model"]) != runner.PROFILES["quality"]:
                raise ValueError(f"Unexpected models for {record['id']}")
    failures = [
        p
        for p in sorted(raw.glob("*.failed-*.json"))
        if p.name.partition(".failed-")[0] in rows and re.fullmatch(r".+\.failed-\d+\.json", p.name)
    ]
    lines = [
        "# Fast Quality",
        "",
        f"Готово **{len(done)}/{len(rows)}**. Файлов сбоев {len(failures)}.",
        "",
        "Время в секундах. Ссылки показывают наличие тезисов. Достоверность проверяется отдельно.",
        "",
        "| Выборка | Отчёты | С тезисами | Тезисы | Среднее | P50 | P95 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for group in [*runner.FILES, "Все"]:
        subset = [r for k, r in records.items() if group == "Все" or k.startswith(group + "-")]
        lines.extend(
            [_line(group + " до", subset, "before"), _line(group + " после", subset, "after")]
        )
    lines.append("")
    for action in ("clarify", "insufficient"):
        count = sum(f"Decision: {action}" in r["journal"] for r in records.values())
        lines.append(f"- {action} — {count}")
    warnings = sum(bool(r["after"]["warnings"]) for r in records.values())
    lines.append(f"- Отчётов с предупреждениями — {warnings}")
    lines.append("- Пропуски — " + (", ".join(k for k in rows if k not in done) or "нет"))
    summary = root / "summary.md"
    summary.write_text("\n".join(lines) + "\n")
    archive = root.with_suffix(".zip")
    tmp = archive.with_suffix(".zip.tmp")
    with ZipFile(tmp, "w", compression=ZIP_DEFLATED) as z:
        for path in [
            root / "config.yaml",
            summary,
            root / "revision.txt",
            *paths.values(),
            *failures,
        ]:
            if path.is_file() and not path.is_symlink():
                z.write(path, str(Path(root.name) / path.relative_to(root)))
    tmp.replace(archive)
    return archive


if __name__ == "__main__":
    package(OUTPUT, runner.inputs(Path(sys.argv[1])))
