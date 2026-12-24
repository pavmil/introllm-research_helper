"""Run the configured SciStorm backend. Without --run, only list questions."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
INPUTS = ROOT / "eval" / "scistorm_v31"
SUITE = Path("results") / "01_comparison_100"


def questions() -> dict[str, str]:
    """Read the two-line records from the fixed English question set."""
    lines = (INPUTS / "01_comparison_100.yaml").read_text(encoding="utf-8-sig").splitlines()
    result = {}
    for first, second in zip(lines[::2], lines[1::2], strict=True):
        if not re.fullmatch(r"- id: val-[0-9]{3}", first) or not second.startswith("  question: "):
            raise ValueError("Неверный формат файла вопросов")
        key = first[6:]
        text = json.loads(second.removeprefix("  question: "))
        if key in result or not isinstance(text, str) or not text.strip():
            raise ValueError(f"{key} — повтор ID или пустой вопрос")
        result[key] = text
    if len(result) != 100:
        raise ValueError("Ожидалось 100 вопросов")
    return result


def main() -> None:
    """Preview questions, or explicitly run and save one ResearchResult per ID."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("folder", type=Path, help="Отдельный каталог для нового прогона")
    select = parser.add_mutually_exclusive_group(required=True)
    select.add_argument("--id", help="Один вопрос, например val-011")
    select.add_argument("--all", action="store_true", help="Все 100 вопросов")
    parser.add_argument("--run", action="store_true", help="Обратиться к настроенному SciStorm")
    parser.add_argument("--resume", action="store_true", help="Пропустить уже сохранённые ответы")
    args = parser.parse_args()
    if args.resume and not (args.all and args.run):
        parser.error("--resume применяется вместе с --all --run")
    items = questions()
    if args.id is not None:
        if args.id not in items:
            parser.error("ID не входит в основную сотню")
        items = {args.id: items[args.id]}
    if not args.run:
        for key, question in items.items():
            sys.stdout.write(f"{key}  {question}\n")
        return

    if not (ROOT / "src/research_helper").is_dir():
        parser.error("Нужен репозиторий SciStorm с настроенным окружением")
    folder = args.folder.resolve()
    # The backend uses paths relative to the repository. Never silently call OpenRouter.
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT / "src"))
    os.environ["GRADIO_ANALYTICS_ENABLED"] = "False"
    os.environ.pop("OPENROUTER_API_KEY", None)
    from research_helper.agents.pipeline import ResearchSettings
    from research_helper.config import load_budget
    from research_helper.controller import LoopGuard
    from research_helper.ui.backend import default_backend

    backend = default_backend()
    settings = ResearchSettings()
    budget = load_budget("ui")
    targets = {k: folder / SUITE / k / "result.json" for k in items}
    for key, path in targets.items():
        if not path.exists():
            continue
        if not args.resume:
            parser.error(f"Результат уже есть. Укажите новую папку. {path}")
        old = json.loads(path.read_bytes())
        if (
            old.get("question") != items[key]
            or old.get("halted")
            or old.get("model") != backend.default_model
            or not old.get("report_markdown")
            or (old.get("verifier_model") or old["model"])
            != (backend.verifier_model or backend.default_model)
            or old.get("settings") != settings.model_dump(mode="json")
        ):
            parser.error(f"{key} — изменились вопрос или настройки. Выберите новую папку.")
    for key, question in items.items():
        path = targets[key]
        if args.resume and path.exists():
            continue
        sys.stdout.write(f"{key} · {backend.default_model}\n")
        sys.stdout.flush()
        # Like the UI, budget each question separately. The backend guards its own LLM calls.
        guard = LoopGuard(budget)
        guard.check_step("scistorm.run", {"id": key})
        result = backend.run(question, settings, backend.default_model, lambda *_: None)
        if result.question != question or result.halted or not result.report_markdown.strip():
            raise ValueError(f"{key} — нет завершённого ответа. Исправьте причину перед --resume.")
        payload = result.model_dump_json(indent=2)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as file:
            file.write(payload)
        sys.stdout.write(f"Сохранено {path}\n")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, ImportError) as error:
        raise SystemExit(str(error)) from error
