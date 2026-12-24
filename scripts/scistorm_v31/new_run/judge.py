"""Evaluate saved SciStorm answers. No network access without --allow-paid-api."""

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
import warnings
from collections.abc import Callable, Iterable
from pathlib import Path
from statistics import mean
from typing import Any

if sys.flags.safe_path or __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_scistorm import INPUTS, ROOT, SUITE, questions

VERSION = "scistorm-new-run-v1"
DEFAULTS = {"openai": "gpt-5-mini", "deepseek": "deepseek-v4-pro"}
PROMPTS = Path(__file__).resolve().parent / "prompts"
SPLIT_FILE = "split_facts.v1.md"
JUDGE_FILE = "grade_answer.v1.md"
SPLIT = (PROMPTS / SPLIT_FILE).read_text(encoding="utf-8-sig").strip()
JUDGE = (PROMPTS / JUDGE_FILE).read_text(encoding="utf-8-sig").strip()
# Covers a multi-claim response and reasoning. This is a token cap, not a price cap.
MAX_OUTPUT = 8192
Row = dict[str, Any]


def unique(pairs: list[tuple[str, Any]]) -> Row:
    """Reject duplicate fields rather than silently accepting the last grade."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Повтор поля JSON")
    return result


def digest(obj: Any) -> str:
    """Hash stable JSON for cache identity."""
    raw = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def read(path: Path) -> Row:
    """Read a saved stage, rejecting duplicate fields."""
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def save(path: Path, data: Row) -> None:
    """Create a new UTF-8 output file without overwriting existing results."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    with path.open("x", encoding="utf-8", newline="\n") as file:
        file.write(payload + "\n")


def require(ok: object, message: str) -> None:
    """Stop on an invalid input or response."""
    if not ok:
        raise ValueError(message)


def index(rows: Iterable[Row], key: Callable[[Row], str]) -> Row:
    """Index evidence or claims by unique ID."""
    result = {}
    for row in rows:
        k = key(row)
        require(k not in result, f"Повтор идентификатора {k}")
        result[k] = row
    return result


def rubric() -> tuple[dict[str, str], Row]:
    """Join questions to the fixed, external rubric."""
    raw = (INPUTS / "rubric.jsonl").read_bytes()
    rows = index(
        (json.loads(line, object_pairs_hook=unique) for line in raw.splitlines()), lambda r: r["id"]
    )
    prompts = questions()
    require(prompts.keys() == rows.keys(), "Разные ID вопросов и критериев")
    return prompts, rows


def select_files(path: Path, chosen: str | None, prompts: dict[str, str]) -> dict[str, Path]:
    """Find only supplied answers for known comparison IDs."""
    if chosen is not None and chosen not in prompts:
        raise ValueError("ID не входит в основную сотню")
    if path.is_file():
        k = chosen or path.parent.name
        require(k in prompts, "Для одиночного файла укажите --id val-011 или его реальный ID")
        return {k: path}
    for folder in (path / SUITE, path / SUITE.name, path):
        if folder.is_dir() and any(folder.glob("val-*/result.json")):
            keys = [chosen] if chosen else list(prompts)
            files = {k: folder / k / "result.json" for k in keys}
            result = {k: p for k, p in files.items() if p.is_file()}
            require(result, "Нет result.json для указанного ID")
            return result
    raise ValueError("Ожидался каталог с val-XXX/result.json или отдельный result.json")


def make_task(key: str, path: Path, question: str, points: Row) -> Row:
    """Select published claims and their own evidence, excluding traces and internal judgments."""
    raw = path.read_bytes()
    r = json.loads(raw, object_pairs_hook=unique)
    require(
        not r.get("halted") and r["question"] == question, f"{key} — прерывание или другой вопрос"
    )
    require(
        isinstance(points, dict)
        and points
        and all(
            re.fullmatch(r"kp[0-9]+", p) and isinstance(v, str) and v.strip()
            for p, v in points.items()
        ),
        f"{key} — проверьте критерии",
    )
    claims = index(r["claims"], lambda c: c["claim_id"])
    spans = index(
        (e["span"] for e in r["evidence"]),
        lambda s: "{paper_id}:{section_idx}:{sent_start}-{sent_end}".format(**s),
    )
    papers = index((p["paper"] for p in r["papers"]), lambda p: p["paper_id"])
    cited = r["cited_claim_ids"]
    require(
        isinstance(cited, list) and len(cited) == len(set(cited)), f"{key} — проверьте ID тезисов"
    )
    body = r["report_markdown"].split("\n## Ограничения")[0].split("\n## Источники")[0].strip()
    require(body, f"{key} — нет отчёта")
    published, refs, excerpts = {}, {}, {}
    for cid in cited:
        require(re.fullmatch(r"C[0-9]+", cid), f"{key} — неверный ID тезиса")
        c = claims[cid]
        require(
            c["paper_id"] in papers and c["text"].strip(), f"{key}/{cid} — нет статьи или тезиса"
        )
        links = c["span_ids"]
        require(
            isinstance(links, list) and links and len(set(links)) == len(links),
            f"{key}/{cid} — проверьте ссылки",
        )
        ids = []
        for sid in links:
            span = spans[sid]
            require(
                span["paper_id"] == c["paper_id"] and span["text"].strip(),
                f"{key}/{cid} — пустая цитата или другая статья",
            )
            eid = refs.setdefault(sid, f"E{len(refs) + 1}")
            excerpts[eid] = span["text"]
            ids.append(eid)
        published[cid] = {"text": c["text"], "evidence_ids": ids}
    payload = {
        "question": question,
        "requirements": points,
        "claims": published,
        "excerpts": excerpts,
    }
    if not published:
        payload["answer"] = body
    else:
        if any(c["text"].rstrip(".") not in body for c in published.values()):
            sys.stderr.write(f"{key} — в отчёте есть пересказ. Оцениваем тезисы cited_claim_ids.\n")
        if "The verified sources did not answer this part of the question." in body:
            payload["has_unanswered_sections"] = True
    return {"id": key, "sha256": hashlib.sha256(raw).hexdigest(), "input": payload}


def obj(fields: Row) -> Row:
    """Describe a JSON object with an exact set of required fields."""
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def request(model: str, name: str, instructions: str, data: Row, fields: Row) -> Row:
    """Keep model instructions separate from untrusted input."""
    format_spec = {"type": "json_schema", "name": name, "strict": True, "schema": obj(fields)}
    return {
        "model": model,
        "store": False,
        "max_output_tokens": MAX_OUTPUT,
        "instructions": instructions,
        "input": json.dumps(data, ensure_ascii=False),
        "text": {"format": format_spec},
    }


def split_request(model: str, task: Row) -> Row:
    """Extract facts without giving the model the grading criteria."""
    claims = task["input"]["claims"]
    fact = obj({"text": {"type": "string"}, "repeat_of": {"type": "string"}})
    fields = {cid: {"type": "array", "items": fact} for cid in claims}
    return request(model, "split_facts", SPLIT, {"claims": claims}, fields)


def expand(task: Row, split: Row) -> tuple[Row, Row]:
    """Assign fact IDs and validate references to earlier facts with the same evidence."""
    claims = task["input"]["claims"]
    require(
        isinstance(split, dict) and split.keys() == claims.keys(),
        "Не совпали ID тезисов при разбиении",
    )
    facts, repeats, links = {}, {}, {}
    for cid, claim in claims.items():
        require(isinstance(split[cid], list), f"{cid} — нужен массив фактов")
        for i, part in enumerate(split[cid], 1):
            fid = f"{cid}.{i}"
            require(
                isinstance(part, dict) and set(part) == {"text", "repeat_of"},
                f"{fid} — неверные поля",
            )
            text, original = part["text"], part["repeat_of"]
            require(
                isinstance(text, str) and text.strip() and isinstance(original, str),
                f"{fid} — неверное разбиение",
            )
            links[fid] = set(claim["evidence_ids"])
            if original:
                originals = original.split("+")
                require(
                    len(originals) == len(set(originals))
                    and all(
                        ref in facts and ref not in repeats and links[ref] == links[fid]
                        for ref in originals
                    ),
                    f"{fid} — повтор указывает на другой набор цитат или неверный ID",
                )
                repeats[fid] = original
            facts[fid] = text
    require(
        not claims or facts, "У опубликованных тезисов нет ни одного факта. Проверьте разбиение"
    )
    return facts, repeats


def grade_request(model: str, task: Row, facts: Row) -> Row:
    """Constrain each grade to an ID from this answer."""
    labels = {"type": "string", "enum": list("SPNX")}
    pairs = {"type": "string", "enum": [a + b for a in "012" for b in "012"]}
    fields = {
        "points": obj(dict.fromkeys(task["input"]["requirements"], pairs)),
        "relevance": {"type": "integer", "enum": [0, 1, 2]},
        "refusal": {"type": "boolean"},
    }
    if facts:
        fields["facts"] = obj(dict.fromkeys(facts, labels))
    return request(model, "grade_answer", JUDGE, {**task["input"], "facts": facts}, fields)


def score(task: Row, facts: Row, repeats: Row, vote: Row) -> Row:
    """Validate model grades before computing the two metrics locally."""
    required = {"points", "relevance", "refusal"}
    if facts:
        required.add("facts")
    require(
        set(vote) == required or (not facts and set(vote) == required | {"facts"}),
        "Неверные поля оценки",
    )
    labels, points = vote.get("facts", {}), vote["points"]
    require(isinstance(points, dict) and isinstance(labels, dict), "Ожидались словари с метками")
    require(
        labels.keys() == facts.keys() and points.keys() == task["input"]["requirements"].keys(),
        "У судьи несовпадение ID фактов или требований",
    )
    require(all(v in ("S", "P", "N", "X") for v in labels.values()), "Неизвестная метка факта")
    require(
        all(isinstance(v, str) and re.fullmatch("[012]{2}", v) for v in points.values()),
        "Неизвестный код критерия",
    )
    require(
        type(vote["refusal"]) is bool
        and type(vote["relevance"]) is int
        and vote["relevance"] in (0, 1, 2),
        "Неверная оценка ответа",
    )
    credit = {p: 0 if vote["refusal"] else min(map(int, code)) / 2 for p, code in points.items()}
    require(facts or not any(credit.values()), "Зачёт без фактов. Проверьте оценку")
    distinct = [label for fid, label in labels.items() if fid not in repeats]
    return {
        "facts": len(distinct),
        "supported_facts": distinct.count("S"),
        "points": credit,
        "confirmed_completeness": mean(credit.values()),
    }


def api_key(provider: str) -> str:
    """Read only the selected provider's key and never echo terminal input."""
    name = {"openai": "OPENAI_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}[provider]
    key = os.environ.get(name, "").strip()
    if not key:
        if not sys.stdin.isatty():
            raise ValueError(f"Задайте {name} или запустите в терминале")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass(f"{name} (ввод скрыт): ").strip()
    require(key and key.isascii() and all(32 < ord(c) < 127 for c in key), "Проверьте API-ключ")
    return key


def wire_request(provider: str, request: Row) -> tuple[str, Row]:
    """Build the provider-specific request without any credentials."""
    if provider == "openai":
        return "https://api.openai.com/v1/responses", request
    require(provider == "deepseek", "Неизвестный провайдер")
    schema = json.dumps(request["text"]["format"]["schema"], separators=(",", ":"))
    system = request["instructions"] + "\nReturn only JSON matching this schema:\n" + schema
    return "https://api.deepseek.com/chat/completions", {
        "model": request["model"],
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": request["input"]},
        ],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
        "max_tokens": MAX_OUTPUT,
    }


def unpack(provider: str, doc: Row) -> tuple[Row, Row]:
    """Require a complete JSON answer. Keep counts rather than raw provider logs."""
    if provider == "openai":
        require(doc["status"] == "completed", "OpenAI не завершил ответ")
        parts = [
            p for item in doc["output"] if item.get("type") == "message" for p in item["content"]
        ]
        require(len(parts) == 1 and parts[0]["type"] == "output_text", "Нет оценки OpenAI")
        text = parts[0]["text"]
    else:
        choice = doc["choices"][0]
        require(choice["finish_reason"] == "stop", "DeepSeek не завершил ответ")
        text = choice["message"]["content"]
    require(isinstance(text, str) and text.strip(), "Пустая оценка API")
    answer = json.loads(text, object_pairs_hook=unique)
    require(isinstance(answer, dict), "Ожидался JSON-объект")
    usage = doc.get("usage") or {}
    return answer, {"served_model": doc["model"], "tokens": usage.get("total_tokens")}


def call(provider: str, key: str, body: Row, guard: Any, qid: str) -> tuple[Row, Row]:
    """Send exactly one guarded request to the selected API. Never retry a paid call."""
    import httpx

    step = body["text"]["format"]["name"]
    guard.check_step(step, {"id": qid, "model": body["model"]})
    url, payload = wire_request(provider, body)
    try:
        response = httpx.post(
            url,
            json=payload,
            headers={"Authorization": "Bearer " + key},
            timeout=240,
            follow_redirects=False,
            trust_env=False,
        )
    except httpx.HTTPError as error:
        raise RuntimeError(f"{provider} — {type(error).__name__}. Автоповтора нет.") from None
    if response.status_code != 200:
        raise RuntimeError(f"{provider} HTTP {response.status_code}. Автоповтора нет.")
    answer, meta = unpack(provider, response.json())
    meta["prompt"] = SPLIT_FILE if step == "split_facts" else JUDGE_FILE
    return answer, meta


def fingerprint(task: Row, provider: str, model: str) -> str:
    """Bind saved work to both prompts, inputs, model and provider."""
    return digest([VERSION, SPLIT, JUDGE, task, provider, model])


def cached(path: Path, task: Row, provider: str, model: str) -> Row:
    """Refuse to mix versions of a run."""
    require(not path.is_symlink(), "Ожидается обычный файл оценки")
    doc = read(path)
    require(
        doc["input_hash"] == fingerprint(task, provider, model)
        and doc["id"] == task["id"]
        and doc["provider"] == provider
        and doc["model"] == model,
        f"{path.name} — другой ответ, промпт или модель. Задайте новый --out",
    )
    return doc


def load_progress(out: Path, tasks: list[Row], provider: str, model: str) -> tuple[Row, Row]:
    """Validate cached labels and recompute scores before skipping a request."""
    done, splits = {}, {}
    for task in tasks:
        qid = task["id"]
        path = out / f"{qid}.json"
        stage = out / f"{qid}.split.json"
        if path.exists():
            record = cached(path, task, provider, model)
            facts, repeats = expand(task, record["split"])
            current = score(task, facts, repeats, record["vote"])
            require(current == record["score"], f"{qid} — повреждена оценка")
            done[qid] = record
        elif stage.exists():
            record = cached(stage, task, provider, model)
            expand(task, record["split"])
            splits[qid] = record
    return done, splits


def save_stage(path: Path, data: Row, meta: Row, guard: Any) -> None:
    """Persist a validated response before accounting can stop a paid batch."""
    save(path, data)
    # Providers report tokens rather than the invoiced amount. No dollar cap is implied.
    guard.record_llm_call(tokens=meta["tokens"] or 0, cost_usd=0.0)
    guard.record_progress()


def evaluate(
    task: Row, provider: str, model: str, key: str, out: Path, prior: Row | None, guard: Any
) -> Row:
    """Persist the extraction first so a failed grade does not repeat that call."""
    qid = task["id"]
    record = {
        "id": qid,
        "provider": provider,
        "model": model,
        "version": VERSION,
        "input_hash": fingerprint(task, provider, model),
        "result_sha256": task["sha256"],
    }
    if prior is not None:
        record = prior
    elif task["input"]["claims"]:
        split, meta = call(provider, key, split_request(model, task), guard, qid)
        expand(task, split)
        record.update(split=split, extraction=meta)
        save_stage(out / f"{qid}.split.json", record, meta, guard)
    else:
        record["split"] = {}
    facts, repeats = expand(task, record["split"])
    vote, meta = call(provider, key, grade_request(model, task, facts), guard, qid)
    result = score(task, facts, repeats, vote)
    full = dict(record, vote=vote, grading=meta, score=result)
    save_stage(out / f"{qid}.json", full, meta, guard)
    return full


def totals(done: Row) -> Row:
    """Pool facts and average completeness by question."""
    total = sum(v["facts"] for v in done.values())
    supported = sum(v["supported_facts"] for v in done.values())
    return {
        "questions": len(done),
        "facts": total,
        "supported_facts": supported,
        "csr": supported / total if total else None,
        "confirmed_completeness": mean(v["confirmed_completeness"] for v in done.values()),
    }


def summary(done: Row) -> str:
    """Format the current sample size and scores."""
    s = totals(done)
    csr = "нет фактов"
    if s["facts"]:
        csr = f"{s['supported_facts']}/{s['facts']} = {s['csr']:.2%}"
    return f"Оценено {len(done)} из 100 · CSR {csr} · полнота {s['confirmed_completeness']:.2%}"


def output_root(source: Path, files: dict[str, Path]) -> Path:
    """Use the same cache for a single result and its run directory."""
    parent = source.parent if source.is_file() else source
    if source.is_file() and parent.name in files:
        parent = parent.parent
    if parent.name == SUITE.name:
        return parent.parent.parent if parent.parent.name == "results" else parent.parent
    if parent.name == "results" and (parent / SUITE.name).is_dir():
        return parent.parent
    return parent


def report(done: Row, available: int, provider: str, model: str) -> Row:
    """Summarize only completed answers, without prompts, text or secrets."""
    scores = {k: r["score"] for k, r in done.items()}
    usage = {}
    for step in ("extraction", "grading"):
        tokens = [r[step]["tokens"] for r in done.values() if step in r]
        usage[step] = {"calls": len(tokens), "tokens": None if None in tokens else sum(tokens)}
    return {
        "protocol": VERSION,
        "provider": provider,
        "judge": model,
        "prompts": {SPLIT_FILE: digest(SPLIT), JUDGE_FILE: digest(JUDGE)},
        "available": available,
        "summary": totals(scores),
        "usage": usage,
        "by_id": scores,
    }


def run_paid(args: argparse.Namespace, out: Path, todo: list[Row], splits: Row, done: Row) -> None:
    """Load project dependencies only after the explicit opt-in."""
    sys.path.insert(0, str(ROOT / "src"))
    try:
        from research_helper.config import load_budget
        from research_helper.controller import LoopGuard
        from research_helper.errors import AgentHaltError
    except ImportError as error:
        raise RuntimeError(
            "Нужно рабочее окружение SciStorm. Проверьте зависимости проекта."
        ) from error
    guard = LoopGuard(load_budget("default", ROOT / "configs/budgets.yaml"))
    out.mkdir(parents=True, exist_ok=True)
    require(not out.is_symlink() and out.is_dir(), "Нужна обычная папка вывода")
    sys.stdout.write(f"Платная оценка через {args.provider}. Папка результатов: {out}\n")
    sys.stdout.flush()
    key = api_key(args.provider)
    for task in todo:
        qid = task["id"]
        sys.stdout.write(f"{qid} · ")
        sys.stdout.flush()
        try:
            done[qid] = evaluate(task, args.provider, args.model, key, out, splits.get(qid), guard)
        except AgentHaltError as error:
            raise RuntimeError(f"Достигнут лимит запуска: {error}") from None
        sys.stdout.write(summary({k: r["score"] for k, r in done.items()}) + "\n")
        sys.stdout.flush()


def arguments() -> argparse.Namespace:
    """Require a provider and an explicit paid scope for any API requests."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("source", type=Path, help="Каталог прогона или один result.json")
    parser.add_argument(
        "--provider", choices=DEFAULTS, required=True, help="Провайдер внешней оценки"
    )
    parser.add_argument("--model", help="Модель выбранного API")
    parser.add_argument("--id", help="Один вопрос, например val-011")
    parser.add_argument("--limit", type=int, help="Сколько новых вопросов оценить за запуск")
    parser.add_argument("--out", type=Path, help="Отдельный каталог оценок")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--show", action="store_true", help="Показать инструкции и данные одного задания"
    )
    mode.add_argument("--report", type=Path, help="Записать сводку без текстов в новый файл")
    mode.add_argument(
        "--allow-paid-api", action="store_true", help="Отправить данные в платный API"
    )
    args = parser.parse_args()
    if args.model is None:
        args.model = DEFAULTS[args.provider]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}", args.model) or args.model.startswith(
        "sk-"
    ):
        parser.error("Проверьте имя модели. Не передавайте ключ в командной строке.")
    if args.limit is not None and not 1 <= args.limit <= 100:
        parser.error("--limit должен быть от 1 до 100")
    if args.allow_paid_api and not args.id and args.limit is None:
        parser.error("Укажите один --id или явный предел вопросов --limit")
    return args


def main() -> None:
    """Preview, summarize or evaluate the selected saved answers."""
    args = arguments()
    prompts, criteria = rubric()
    files = select_files(args.source, args.id, prompts)
    tasks = [make_task(k, p, prompts[k], criteria[k]["points"]) for k, p in files.items()]
    out = args.out or output_root(args.source, files) / "judgments" / args.provider / args.model
    done, splits = load_progress(out, tasks, args.provider, args.model)
    todo = [t for t in tasks if t["id"] not in done][: args.limit]
    calls = len(todo) + sum(bool(t["input"]["claims"]) and t["id"] not in splits for t in todo)
    sys.stdout.write(
        f"{args.provider} / {args.model} · выбрано {len(tasks)} · готовы {len(done)} · "
        f"новых {len(todo)} · до {calls} запросов\n"
    )
    if done:
        sys.stdout.write(summary({k: r["score"] for k, r in done.items()}) + "\n")
    if args.report:
        require(done, "Сначала оцените хотя бы один ответ")
        save(args.report, report(done, len(tasks), args.provider, args.model))
        sys.stdout.write(f"Сводка сохранена в {args.report}\n")
    if args.show:
        require(len(tasks) == 1, "Для просмотра одного задания укажите --id")
        sys.stdout.write(SPLIT + "\n\n" + JUDGE + "\n\n")
        sys.stdout.write(json.dumps(tasks[0]["input"], ensure_ascii=False, indent=2) + "\n")
    if not args.allow_paid_api or not todo:
        sys.stdout.write("Новых вызовов API нет.\n")
        return
    run_paid(args, out, todo, splits, done)


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        EOFError,
        RuntimeError,
        getpass.GetPassWarning,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        IndexError,
    ) as error:
        raise SystemExit(f"Оценка остановлена. {error}") from error
