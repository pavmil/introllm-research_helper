"""Автономные проверки SciStorm. Текстовые данные тестов синтетические."""

import json
import runpy
import subprocess
import sys
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / "experiments" / "2026-12-21_scistorm"
SCRIPTS = ROOT / "scripts" / "scistorm_v31"


def command(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(SCRIPTS / script), *args],
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


class TestSciStormEvaluation(unittest.TestCase):
    def test_local_checks_and_explicit_download(self) -> None:
        span = {
            "paper_id": "P",
            "section_idx": 0,
            "sent_start": 0,
            "sent_end": 0,
            "section_path": "abstract",
            "text": "Gain of 3% to 15%.",
        }
        answer = {
            "papers": [{"paper": {"paper_id": "P", "arxiv_id": "2303.07678"}}],
            "claims": [
                {
                    "paper_id": "P",
                    "claim_id": "C1",
                    "span_ids": ["P:0:0-0"],
                    "text": "BM25 gained 3–15% and 21%.",
                }
            ],
            "cited_claim_ids": ["C1"],
            "evidence": [{"span": span}, {"span": dict(span, section_idx=1, text="21%")}],
        }
        with TemporaryDirectory() as temp, patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            root = Path(temp)
            path = root / "results/01_comparison_100/val-011/result.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(answer), encoding="utf-8")
            args = ["--input", temp, "--id", "val-011"]
            result = command("numbers_review.py", *args)
            assert "найдено 2 · всего вхождений 3" in result.stdout
            assert command("numbers_review.py", *args, "--online").returncode == 2
            assert "проверено 0 · всего 1" in command("check_quotes.py", *args).stdout
            assert command("download_sources.py", temp).returncode == 0
            assert command("download_sources.py", temp, "--online").returncode == 2
            assert not (root / "sources").exists()
            loader = runpy.run_path(str(SCRIPTS / "download_sources.py"))
            page = loader["Article"](False)
            page.feed('<blockquote class="abstract">Abstract: Gain of 3% to 15%.</blockquote>')
            url = "https://arxiv.org/abs/2303.07678"
            fetch = Mock(return_value={"url": url, "parts": page.parts})
            main = loader["main"]
            with (
                patch.dict(main.__globals__, download=fetch),
                patch.object(sys, "argv", ["download_sources.py", temp, "--online", "--all"]),
            ):
                main()
                main()
            fetch.assert_called_once_with(url)
            assert "найдено 1 · проверено 1" in command("check_quotes.py", *args).stdout

    def test_literal_values_and_units(self) -> None:
        parse = runpy.run_path(str(SCRIPTS / "numbers_review.py"))["literals"]
        assert parse("3–15%") == parse(r"3.0% to 15\%")
        for other in ("13%", "3x", "−3%", "3.1%"):
            assert parse("3%") != parse(other)

    def test_published_scores(self) -> None:
        rows = [json.loads(line) for line in (RUN / "scores.jsonl").read_bytes().splitlines()]
        assert len(rows) == len({r["id"] for r in rows}) == 100
        assert sum(r["facts"] for r in rows) == 1405
        assert sum(r["supported_facts"] for r in rows) == 1193
        total = sum(
            sum(Fraction(score) for score in r["points"].values()) / len(r["points"]) for r in rows
        )
        saved = json.loads((RUN / "results.json").read_bytes())
        assert float(total / len(rows)) == saved["confirmed_completeness"]

    def test_replay_without_packages(self) -> None:
        result = command("replay.py")
        assert result.returncode == 0, result.stderr
        assert "84,91%" in result.stdout
        assert "50,33%" in result.stdout

    def test_public_checks_without_originals(self) -> None:
        cases = [
            ("check_quotes.py", "872/872", "90 из 100"),
            ("numbers_review.py", "192/205", "58 из 100"),
        ]
        for script, expected, questions in cases:
            with self.subTest(script=script):
                result = command(script)
                assert result.returncode == 0, result.stderr
                assert "сохранённым счётчикам" in result.stdout
                assert expected in result.stdout
                assert questions in result.stdout

    def test_partial_inputs_do_not_fall_back_to_summary(self) -> None:
        for script in ("check_quotes.py", "numbers_review.py"):
            result = command(script, "--archive", str(ROOT))
            assert result.returncode != 0
            assert "--data" in result.stderr
            assert not result.stdout

    def test_quote_boundaries(self) -> None:
        match = runpy.run_path(str(SCRIPTS / "check_quotes.py"))["matches"]
        assert match("gain of 10%", ["A gain  of\n10% was reported."])
        assert not match("10%", ["110%"])
        assert not match("gain of 10%", ["gain of", "10%"])
        assert not match("Gain of 10%", ["gain of 10%"])
        assert match("x" * 1400, ["x" * 1500], html=True)
        assert not match("x" * 1399, ["x" * 1500], html=True)

    def test_citations_are_scoped_to_the_paper(self) -> None:
        spans = runpy.run_path(str(SCRIPTS / "check_quotes.py"))["cited_spans"]
        evidence = {"paper_id": "P", "section_idx": 0, "sent_start": 1, "sent_end": 2}
        claims = [{"claim_id": c, "paper_id": "P", "span_ids": ["P:0:1-2"]} for c in ("a", "b")]
        answer = {"evidence": [{"span": evidence}], "claims": claims, "cited_claim_ids": ["a", "b"]}
        assert list(spans(answer)) == ["P:0:1-2"]
        claims[1]["paper_id"] = "Q"
        try:
            spans(answer)
        except ValueError:
            return
        self.fail("Принята цитата из другой статьи")

    def test_numeric_context_and_precision(self) -> None:
        functions = runpy.run_path(str(SCRIPTS / "numbers_review.py"))
        extracted = functions["candidates"]("BM25 improved by 3% to 15% [2].")
        assert [item["value"] for item in extracted] == ["3", "15"]
        outcome = functions["outcome"]
        case = {"action": "compare", "value": "2.3", "reference": "2.31", "unit": "%"}
        assert outcome(case) == "correct"
        assert outcome(dict(case, value="2.30")) == "incorrect"
        assert outcome(dict(case, value="2.4", reference="2.35")) == "correct"
        for label in ("context", "missing", "duplicate", "exclude"):
            assert outcome(dict(case, action=label, reference="2.3")) == label
        try:
            outcome(dict(case, unit=""))
        except ValueError:
            return
        self.fail("Принято число без единицы измерения")


class TestNewRun(unittest.TestCase):
    """Check both providers without credentials, network or SciStorm models."""

    def setUp(self) -> None:
        with patch.object(sys, "path", [str(SCRIPTS / "new_run"), *sys.path]):
            self.judge = runpy.run_path(str(SCRIPTS / "new_run" / "judge.py"))
        self.task = {
            "id": "val-011",
            "sha256": "example",
            "input": {
                "question": "Example?",
                "requirements": {"kp1": "Explain A"},
                "claims": {"C1": {"text": "A", "evidence_ids": ["E1"]}},
                "excerpts": {"E1": "A"},
            },
        }
        self.split = {"C1": [{"text": "A", "repeat_of": ""}]}
        self.vote = {
            "facts": {"C1.1": "S"},
            "points": {"kp1": "22"},
            "relevance": 2,
            "refusal": False,
        }

    def test_preview_and_paid_scope(self) -> None:
        result = command("new_run/run_scistorm.py", "unused", "--id", "val-011")
        assert result.returncode == 0
        assert "HyDE" in result.stdout
        assert "kp1" not in result.stdout
        for provider in ("openai", "deepseek"):
            result = command(
                "new_run/judge.py", "unused", "--provider", provider, "--allow-paid-api"
            )
            assert result.returncode != 0
            assert "--limit" in result.stderr

    def test_wire_formats(self) -> None:
        payload = self.judge["split_request"]("example", self.task)
        url, ai = self.judge["wire_request"]("openai", payload)
        assert url == "https://api.openai.com/v1/responses"
        assert not ai["store"]
        assert ai["text"]["format"]["strict"]
        url, ds = self.judge["wire_request"]("deepseek", payload)
        assert url == "https://api.deepseek.com/chat/completions"
        assert ds["response_format"] == {"type": "json_object"}
        assert "additionalProperties" in ds["messages"][0]["content"]
        assert ds["messages"][1]["content"] == ai["input"]
        assert "requirements" not in json.loads(ai["input"])

    def test_empty_or_truncated_json_is_not_a_score(self) -> None:
        for finish, raw in (("stop", " "), ("length", "{}"), ("stop", '{"A":1,"A":2}')):
            doc = {
                "model": "example",
                "choices": [{"finish_reason": finish, "message": {"content": raw}}],
            }
            try:
                self.judge["unpack"]("deepseek", doc)
            except ValueError:
                continue
            self.fail("Invalid provider result accepted")

    def test_repeat_and_point_score(self) -> None:
        parts = {"C1": [{"text": "A", "repeat_of": ""}, {"text": "A", "repeat_of": "C1.1"}]}
        facts, repeats = self.judge["expand"](self.task, parts)
        vote = dict(self.vote, facts={"C1.1": "S", "C1.2": "S"}, points={"kp1": "12"})
        result = self.judge["score"](self.task, facts, repeats, vote)
        assert result["facts"] == 1
        assert result["supported_facts"] == 1
        assert result["confirmed_completeness"] == 0.5
        vote["refusal"] = True
        assert self.judge["score"](self.task, facts, repeats, vote)["confirmed_completeness"] == 0

    def test_resume_and_model_isolation(self) -> None:
        evaluate = self.judge["evaluate"]
        progress = self.judge["load_progress"]
        with TemporaryDirectory() as temp:
            path = Path(temp)
            common = (self.task, "openai", "test", "offline", path)
            meta = {"tokens": 7, "served_model": "test"}
            stub = Mock(
                side_effect=[(self.split, meta), RuntimeError("interrupted"), (self.vote, meta)]
            )
            with patch.dict(evaluate.__globals__, {"call": stub}):
                try:
                    evaluate(*common, None, Mock())
                except RuntimeError as err:
                    if str(err) != "interrupted":
                        raise
                done, partial = progress(path, [self.task], "openai", "test")
                assert not done
                evaluate(*common, partial["val-011"], Mock())
                done, partial = progress(path, [self.task], "openai", "test")
                assert not partial
                assert stub.call_count == 3
            report = self.judge["report"](done, 1, "openai", "test")
            assert report["summary"]["csr"] == 1
            assert report["usage"]["grading"]["tokens"] == 7
            assert "excerpts" not in report["by_id"]["val-011"]
            for provider, model in [("deepseek", "test"), ("openai", "other")]:
                try:
                    progress(path, [self.task], provider, model)
                except ValueError:
                    continue
                self.fail("Reused grades for another model or provider")

    def test_paid_response_saved_before_budget_halt(self) -> None:
        evaluate = self.judge["evaluate"]
        progress = self.judge["load_progress"]
        guard = Mock()
        guard.record_llm_call.side_effect = RuntimeError("limit")
        http = Mock()
        http.post.return_value.status_code = 200
        with TemporaryDirectory() as temp, patch.dict(sys.modules, {"httpx": http}):
            folder = Path(temp)
            for label in (self.split, self.vote):
                http.post.return_value.json.return_value = {
                    "model": "demo",
                    "usage": {"total_tokens": 9},
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(label)}}
                    ],
                }
                _, saved = progress(folder, [self.task], "deepseek", "demo")
                try:
                    evaluate(
                        self.task,
                        "deepseek",
                        "demo",
                        "offline",
                        folder,
                        saved.get("val-011"),
                        guard,
                    )
                except RuntimeError as err:
                    if str(err) != "limit":
                        raise
                else:
                    self.fail("Budget limit ignored")
                done, saved = progress(folder, [self.task], "deepseek", "demo")
                assert "val-011" in (saved if label == self.split else done)
            assert http.post.call_count == 2


if __name__ == "__main__":
    unittest.main()
