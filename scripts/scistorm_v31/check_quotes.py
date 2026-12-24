"""Сверка цитат из опубликованных тезисов с сохранёнными копиями источников."""

import gzip
import hashlib
import json
import sys
import unicodedata
from pathlib import Path

SNAPSHOTS = {
    "sources": "dd37e457c6bc3fca1e7cb28ea26a124d7c019cedf95dda5d0c54bddeaa88ea96",
    "abstracts": "80f26d3387240a7563e952a641c7a1fa9f96f76842fd79e4c9bebb20ff785f63",
    "html": "7db3d6d6aab7ba4b6420c63a959a33aa82285a2a224c4bef7325fc4039dd115b",
    "acl": "d0d05e4a6774ccd3a694ad1acdbbdb90e7d6c747cad265c84e2ce0fd9bff1b79",
    "html-audit": "85225299b5c396f96f3e9041a0f55a56b12165a06432bd853075774aad93eeca",
}
LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl"})
HTML_LIMIT = 1400


def normalize(text: str) -> str:
    """Сохраняем числа, знаки, регистр и порядок слов."""
    return " ".join(unicodedata.normalize("NFC", text).translate(LIGATURES).split())


def matches(quote: str, parts: list[str], *, html: bool = False) -> bool:
    """Проверяем целые слова. В HTML агент мог сохранить только начало абзаца."""
    text = normalize(quote)
    if not text:
        raise ValueError("Пустая цитата")
    for part in parts:
        if html and quote == part[:HTML_LIMIT]:
            return True
        if f" {text} " in f" {normalize(part)} ":
            return True
    return False


def title(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def load_sources(folder: Path) -> dict:
    """Индекс по ID работы и разделу. HTML того же издания имеет приоритет над PDF."""
    sources = {}
    for name, digest in SNAPSHOTS.items():
        path = folder / f"quote-{name}.json.gz"
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"Изменилась копия источников {path.name}")
        for key, item in json.loads(gzip.decompress(raw)).items():
            if "abstract" in item:
                sources[key, "abstract"] = (item["title"], [item["abstract"]], False)
            if "pages" in item:
                # Один фрагмент может пересекать границу страниц PDF.
                sources[key, "arXiv HTML"] = (item["title"], [" ".join(item["pages"])], False)
            if "paragraphs" in item:
                parts = list(item["paragraphs"].values())
                sources[key, "arXiv HTML"] = (item["catalog_title"], parts, True)
    return sources


def cited_spans(answer: dict) -> dict:
    """Повторные ссылки на один фрагмент внутри ответа считаются один раз."""
    spans = {}
    for entry in answer["evidence"]:
        span = entry["span"]
        sid = "{paper_id}:{section_idx}:{sent_start}-{sent_end}".format(**span)
        if sid in spans:
            raise ValueError(f"Повтор ID фрагмента {sid}")
        spans[sid] = span
    claims = {c["claim_id"]: c for c in answer["claims"]}
    used = {}
    for cid in answer["cited_claim_ids"]:
        claim = claims[cid]
        if not claim["span_ids"]:
            raise ValueError(f"Нет цитат у тезиса {cid}")
        for sid in claim["span_ids"]:
            if spans[sid]["paper_id"] != claim["paper_id"]:
                raise ValueError(f"Цитата из другой статьи у тезиса {cid}")
            used[sid] = spans[sid]
    return used


def audit(folder: Path, answers: dict) -> dict[str, tuple[int, int]]:
    sources = load_sources(folder)
    counts = {}
    for key, answer in answers.items():
        papers = {p["paper"]["paper_id"]: p["paper"] for p in answer["papers"]}
        spans = cited_spans(answer)
        found = 0
        for sid, span in spans.items():
            paper = papers[span["paper_id"]]
            section = span["section_path"]
            source_id = paper["arxiv_id"] or paper["paper_id"]
            doi = (paper.get("doi") or "").lower()
            if section == "abstract" and (doi, section) in sources:
                source_id = doi
            name, parts, html = sources[source_id, section]
            if title(name) != title(paper["title"]):
                raise ValueError(f"{key} — другая работа у {sid}")
            found += matches(span["text"], parts, html=html)
        counts[key] = found, len(spans)
    return counts


if __name__ == "__main__":
    if sys.flags.safe_path or __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from replay import run_audit

    run_audit("quotes", "Найдено фрагментов в источниках", audit)
