"""Локальный поиск чисел в цитатах или пересчёт архивной оценки по готовым решениям."""

import hashlib
import json
import re
import sys
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

DECISIONS = "4c08254eec4c20bbd5c00c8a866fb978cb2a1f8e8279f3bf0bd7f1047d397d29"

# На входе английские тексты. Запятая в 5,000 отделяет тысячи.
NUMBER = re.compile(
    r"(?<![\w.@])(?P<num>[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?P<unit>[%×xX]|[KMG]B|[KkMB]|\s+(?:million|billion|thousand))?(?!\w)"
)
IGNORE = re.compile(
    r"\[\d+\]|\b(?:19|20)\d{2}\b|\b(?:IWSLT|WMT|Lean|Game of|MasakhaNER|"
    r"Sonnet|Gemini) \d+(?:\.\d+)?"
    r"|\b(?:GPT|LLaMA|Falcon|OPT|Mamba|Medusa|Vicuna|Mistral|Yi|GShard|BLEU|ROUGE|top|"
    r"NLLB|CodeLlama|FlashAttention|BLIP|DS|numpy|VQA|RedPajama-Data|GPT-NeoX)-\d+"
    r"(?:\.\d+)?(?:/\d+)?[BTO]?(?:-\d+B)?|\b(?:8x7B|32-bit|\d+-billion-parameter)\b"
    r"|\b\d+(?:\.\d+)?B\b(?=[- ](?:parameter\b|based|backbone|model|LLM|base model))"
    r"|\b\d+B(?:/| to )\d+B\b|\bVicuna \d+B and \d+B\b"
    r"|\b70 billion parameter\b",
    re.I,
)


def candidates(text: str) -> list[dict]:
    """Выделяем числа. Показатель, единицы и условия уже проверены в решениях Codex."""
    masked = IGNORE.sub(lambda m: " " * len(m[0]), text)
    rows = []
    for m in NUMBER.finditer(masked):
        start, end = m.span()
        # Во второй границе 2.3-3.6x дефис разделяет значения.
        if m["num"][0] == "-" and re.search(r"\d[%×Xx]?$", masked[:start]):
            start += 1
        value = text[start : m.end("num")].replace(",", "").replace("−", "-")
        unit = (m["unit"] or "").strip()
        rows.append(dict(start=start, end=end, raw=text[start:end], value=value, unit=unit))
    return rows


def literals(text: str) -> list[tuple[Decimal, str]]:
    """Учитываем запись единиц и границы диапазона. Значения не округляем."""
    text = text.replace(r"\%", "%").replace(r"\times", "×").replace("$", " ")
    text = re.sub(r"−(\d+(?:\.\d+)?)-\1(?![\d.])", r"−\1", text)
    text = re.sub(r"(?<=\d)--(?=\d)", "–", text)
    text = re.sub(r"(?<=\d),(?=\d{1,2}(?!\d))", ".", text)
    text = re.sub(r"(?<=\d)\s*percent\b", "%", text)
    text = re.sub(r"(?<=\d)\s*times\b", "×", text)
    text = re.sub(r"(?<=\d)\s+(?=[%×])", "", text)
    units = {"×": "x", "X": "x", "k": "K", "million": "M", "billion": "B", "thousand": "K"}
    tokens = candidates(text)
    result = []
    for i, token in enumerate(tokens):
        unit = token["unit"]
        if not unit and i + 1 < len(tokens):
            right = tokens[i + 1]
            if text[token["end"] : right["start"]].strip() in {"-", "–", "—", "to"}:
                unit = right["unit"]
        result.append((Decimal(token["value"]), units.get(unit, unit)))
    return result


def check_local(_folder: Path, answers: dict) -> dict:
    """Каждое вхождение ищем только среди цитат его тезиса."""
    from check_quotes import cited_spans

    rows = {}
    found = total = 0
    for key, answer in answers.items():
        rows[key] = []
        spans = {sid: literals(s["text"]) for sid, s in cited_spans(answer).items()}
        claims = {c["claim_id"]: c for c in answer["claims"]}
        for cid in answer["cited_claim_ids"]:
            claim = claims[cid]
            for value, unit in literals(claim["text"]):
                hits = [sid for sid in claim["span_ids"] if (value, unit) in spans[sid]]
                total += 1
                found += bool(hits)
                number = f"{value}{unit}"
                rows[key].append({"claim": cid, "number": number, "matches": hits})
                if len(answers) == 1:
                    sys.stdout.write(f"{cid} · {number} → {', '.join(hits) or 'не найдено'}\n")
    sys.stdout.write(f"Числа в цитатах · найдено {found} · всего вхождений {total}\n")
    return {"number_presence": {"matched": found, "total": total}, "by_id": rows}


def outcome(row: dict) -> str:
    """Сравниваем значения только при совпадении условий эксперимента."""
    action = row["action"]
    if action in ("context", "missing", "duplicate", "exclude"):
        return action
    if action != "compare" or not row["unit"].strip():
        raise ValueError("Проверьте тип решения и единицу измерения")
    value, ref = [
        Decimal(row[k].replace(",", ".").replace("−", "-")) for k in ("value", "reference")
    ]
    rounded = ref.quantize(value, rounding=ROUND_HALF_UP)
    return "correct" if value == rounded else "incorrect"


def read_decisions(path: Path) -> list[dict]:
    review = json.loads(path.read_bytes())
    if (
        review["schema"] != "scistorm-numbers/1"
        or review["annotator_type"] != "model"
        or review["rule"] != "rounded"
    ):
        raise ValueError("Неизвестный формат проверки чисел")
    decisions = review["decisions"]
    payload = json.dumps(decisions, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if hashlib.sha256(payload.encode()).hexdigest() != DECISIONS:
        raise ValueError("Изменились решения по числам для прогона 21.12.2026")
    return decisions


def audit(folder: Path, answers: dict) -> dict[str, tuple[int, int]]:
    decisions = read_decisions(folder / "SciStorm-numbers-codex.json")
    cards = {}
    for key, answer in answers.items():
        claims = {c["claim_id"]: c for c in answer["claims"]}
        for cid in answer["cited_claim_ids"]:
            claim = claims[cid]
            cards[f"{key}/{cid}"] = candidates(claim["text"]), claim["span_ids"]

    seen: Counter[str] = Counter()
    matched: Counter[str] = Counter()
    totals: Counter[str] = Counter()
    for row in decisions:
        card = row["id"]
        values, spans = cards[card]
        pos = seen[card]
        seen[card] += 1
        # В разборе есть и значения, написанные словами. У них source равен null.
        source = values[pos] if pos < len(values) else None
        if row["index"] != pos + 1 or row["source"] != source or row["span_ids"] != spans:
            raise ValueError(f"{card} — изменились исходные числа или цитаты")
        status = outcome(row)
        if status != row["outcome"]:
            raise ValueError(f"{card} — не совпал результат сравнения")
        if status in ("exclude", "duplicate"):
            continue
        key = card.split("/")[0]
        totals[key] += 1
        matched[key] += status == "correct"
    for card, (values, _) in cards.items():
        if seen[card] < len(values):
            raise ValueError(f"{card} — не все числа проверены")
    return {key: (matched[key], totals[key]) for key in answers}


if __name__ == "__main__":
    if sys.flags.safe_path or __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from replay import run_audit

    run_audit("numbers", "Подтверждено числовых результатов", audit, check_local)
