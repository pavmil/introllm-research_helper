"""Пересчитать результаты SciStorm по сохранённым оценкам."""

import argparse
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from statistics import mean
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
INPUTS = ROOT / "eval" / "scistorm_v31"
RUN = ROOT / "experiments" / "2026-12-21_scistorm"
RUN_SHA256 = "f7e9ac6a268cba1a8a49e9c4c07086305cafa81d0771a3be857ffa3185d6dd7c"
Rows = dict[str, dict[str, Any]]
Counts = dict[str, tuple[int, int]]


def read_rows(path: Path) -> dict[str, dict[str, Any]]:
    rows = {}
    for line in path.read_bytes().splitlines():
        row = json.loads(line)
        key = row["id"]
        if key in rows:
            raise ValueError(f"{path.name} — повтор вопроса {key}")
        rows[key] = row
    return rows


def read_scores() -> Rows:
    questions = (INPUTS / "01_comparison_100.yaml").read_text(encoding="utf-8-sig")
    ids = [
        line.removeprefix("- id: ") for line in questions.splitlines() if line.startswith("- id: ")
    ]
    rubric = read_rows(INPUTS / "rubric.jsonl")
    scores = read_rows(RUN / "scores.jsonl")
    if len(ids) != 100 or len(set(ids)) != 100:
        raise ValueError("Ожидались 100 разных вопросов")
    if not set(ids) == rubric.keys() == scores.keys():
        raise ValueError("Ожидались одни и те же 100 вопросов во всех трёх файлах")

    for key in ids:
        row = scores[key]
        points = row["points"]
        if not points or points.keys() != rubric[key]["points"].keys():
            raise ValueError(f"{key} — проверьте состав критериев")
        if not all(value in (0, 0.5, 1) for value in points.values()):
            raise ValueError(f"{key} — балл за критерий вне диапазона")
        if not 0 <= row["supported_facts"] <= row["facts"]:
            raise ValueError(f"{key} — проверьте количество фактов")
    return scores


def calculate() -> dict[str, int | float]:
    scores = read_scores()
    facts = sum(row["facts"] for row in scores.values())
    supported = sum(row["supported_facts"] for row in scores.values())
    completeness = [mean(row["points"].values()) for row in scores.values()]
    if not facts:
        raise ValueError("Нет фактов для расчёта CSR")
    return {
        "questions": len(scores),
        "facts": facts,
        "supported_facts": supported,
        "csr": supported / facts,
        "confirmed_completeness": mean(completeness),
    }


def read_originals(archive: Path, scores: Rows) -> Rows:
    """Проверить, что все 100 ответов относятся к тому же прогону."""
    digest = hashlib.sha256()
    answers = {}
    for key in sorted(scores):
        if not (key.startswith("val-") and len(key) == 7 and key[4:].isdigit()):
            raise ValueError(f"Некорректный ID вопроса {key}")
        file = archive / "results" / "01_comparison_100" / key / "result.json"
        data = file.read_bytes()
        digest.update(key.encode() + hashlib.sha256(data).digest())
        answers[key] = json.loads(data)
    if digest.hexdigest() != RUN_SHA256:
        raise ValueError("Исходные ответы отличаются от прогона 21.12.2026")
    return answers


def read_run(path: Path, chosen: str | None) -> tuple[Path, Rows]:
    """Читаем только сохранённые ответы основной выборки."""
    single = path.is_file()
    folder = path.parent if single else path
    if single and folder.name.startswith("val-"):
        folder = folder.parent
    if (folder / "results").is_dir():
        folder = folder / "results"
    if (folder / "01_comparison_100").is_dir():
        folder = folder / "01_comparison_100"
    root = folder.parent if folder.name == "01_comparison_100" else folder
    if root.name == "results":
        root = root.parent
    files = [path] if single else sorted(folder.glob("val-*/result.json"))
    answers = {}
    for file in files:
        key = file.parent.name
        if single and not key.startswith("val-") and chosen:
            key = chosen
        if chosen is None or chosen == key:
            answer = json.loads(file.read_bytes())
            if answer.get("halted") or not key.startswith("val-"):
                raise ValueError(f"{key} — нужен завершённый ответ val-XXX")
            answers[key] = answer
    if not answers:
        raise ValueError("Нет ответов. Проверьте путь к прогону и --id")
    return root / "sources", answers


def run_audit(
    field: str,
    label: str,
    audit: Callable[[Path, Rows], Counts],
    local: Callable[[Path, Rows], Rows],
) -> None:
    """Без параметров складываем счётчики. С исходниками сверяем каждый ID."""
    parser = argparse.ArgumentParser(
        description="Без параметров — архивная сводка. С --input — локальная проверка без LLM.",
        allow_abbrev=False,
    )
    parser.add_argument("--input", type=Path, help="Свой прогон или val-XXX/result.json")
    parser.add_argument("--id", help="Один вопрос своего прогона")
    parser.add_argument("--report", type=Path, help="Сохранить подробности в новый файл JSON")
    parser.add_argument("--archive", type=Path, help="Каталог выгрузки с папкой results")
    parser.add_argument("--data", type=Path, help="Каталог results-174 с данными проверки")
    args = parser.parse_args()
    if args.input and (args.archive or args.data):
        parser.error("Укажите либо --input, либо архивные --archive и --data")
    if (args.id or args.report) and not args.input:
        parser.error("Для --id и --report нужен --input")
    if bool(args.archive) != bool(args.data):
        parser.error("Для сверки укажите вместе --archive и --data")
    try:
        if args.input:
            result = local(*read_run(args.input, args.id))
            if args.report:
                with args.report.open("x", encoding="utf-8") as file:
                    json.dump(result, file, ensure_ascii=False, indent=2)
            return
        scores = read_scores()
        counts = {}
        for key, row in scores.items():
            good, total = row[field]["matched"], row[field]["total"]
            if type(good) is not int or type(total) is not int or not 0 <= good <= total:
                raise ValueError(f"{key} — некорректные счётчики {field}")
            counts[key] = good, total
        mode = "Сводка по сохранённым счётчикам"
        if args.archive:
            actual = audit(args.data, read_originals(args.archive, scores))
            if actual.keys() != counts.keys():
                raise ValueError("Разные наборы вопросов")
            for key, pair in actual.items():
                if pair != counts[key]:
                    raise ValueError(f"{key} — расходятся {field}: {pair} и {counts[key]}")
            mode = "Сверено по исходным данным"
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as error:
        raise SystemExit(f"Проверка остановлена. {error}") from error
    matched = sum(pair[0] for pair in counts.values())
    total = sum(pair[1] for pair in counts.values())
    answers = sum(pair[1] > 0 for pair in counts.values())
    sys.stdout.write(f"{mode}. Ответов с данными — {answers} из {len(scores)}.\n")
    sys.stdout.write(f"{label} — {matched}/{total}\n")


def main() -> None:
    result = calculate()
    if result != json.loads((RUN / "results.json").read_bytes()):
        raise SystemExit("Пересчёт отличается от results.json")
    csr = f"{result['csr']:.2%}".replace(".", ",")
    coverage = f"{result['confirmed_completeness']:.2%}".replace(".", ",")
    sys.stdout.write(
        f"Вопросов — {result['questions']}\n"
        f"Подтверждённость фактов (CSR) — {csr}\n"
        f"Подтверждённая полнота — {coverage}\n"
    )


if __name__ == "__main__":
    main()
