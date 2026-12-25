"""Скачать тексты для сверки цитат. Без --online только показываем план."""

import argparse
import hashlib
import json
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

if sys.flags.safe_path or __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_quotes import normalize, references, source_file
from replay import read_run


class Article(HTMLParser):
    """Берём аннотацию arXiv или ACL либо абзацы статьи arXiv."""

    def __init__(self, full: bool) -> None:
        super().__init__()
        self.full = full
        self.parts: list[str] = []
        self.tag = ""
        self.text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        paragraph = tag == "p" and "ltx_p" in classes
        abstract = (tag == "blockquote" and "abstract" in classes) or (
            a.get("id") == "abstract" or "acl-abstract" in classes
        )
        if not self.tag and (paragraph if self.full else abstract):
            self.tag, self.text = tag, ""

    def handle_data(self, data: str) -> None:
        if self.tag:
            self.text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == self.tag:
            text = normalize(self.text)
            if not self.full:
                text = text.removeprefix("Abstract").lstrip(": ")
            if text:
                self.parts.append(text)
            self.tag = ""


def download(url: str) -> dict | None:
    """Адрес построен из проверенного ID в references. Редиректы не открываем."""
    import httpx

    headers = {"User-Agent": "SciStorm/1.0 (academic citation verification)"}
    try:
        with httpx.stream(
            "GET", url, headers=headers, timeout=30, follow_redirects=False, trust_env=False
        ) as response:
            if response.status_code in {404, 406, 410} or response.is_redirect:
                return None
            response.raise_for_status()
            if "text/html" not in response.headers.get("content-type", ""):
                return None
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > 12 * 1024 * 1024:
                    return None
                data.extend(chunk)
    except httpx.HTTPError as error:
        raise RuntimeError(f"{url} — {error}") from error
    article = Article("/html/" in url)
    article.feed(data.decode("utf-8"))
    article.close()
    if not article.parts:
        return None
    return {"url": url, "sha256": hashlib.sha256(data).hexdigest(), "parts": article.parts}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", type=Path, help="Каталог прогона или val-XXX/result.json")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--id", help="Один вопрос")
    scope.add_argument("--all", action="store_true", help="Все сохранённые ответы")
    parser.add_argument("--online", action="store_true", help="Скачать тексты на компьютер")
    args = parser.parse_args()
    if args.online and not (args.id or args.all):
        parser.error("Для скачивания укажите --id или --all")
    folder, answers = read_run(args.input, args.id)
    urls = {url for answer in answers.values() for _, _, url in references(answer) if url}
    todo = sorted(url for url in urls if not source_file(folder, url).exists())
    sys.stdout.write(f"Адресов {len(urls)} · нет на диске {len(todo)} · папка {folder}\n")
    if not args.online:
        sys.stdout.write("Только просмотр. Запросов в сеть нет.\n")
        return
    folder.mkdir(parents=True, exist_ok=True)
    for i, url in enumerate(todo):
        if i:
            time.sleep(3.2)
        sys.stdout.write(f"Скачивание на компьютер · {url}\n")
        sys.stdout.flush()
        doc = download(url)
        if doc is None:
            sys.stderr.write(f"Нет текста для сверки · {url}\n")
            continue
        with source_file(folder, url).open("x", encoding="utf-8") as file:
            json.dump(doc, file, ensure_ascii=False)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ImportError, RuntimeError, ValueError, KeyError) as error:
        raise SystemExit(f"Загрузка остановлена. {error}") from error
