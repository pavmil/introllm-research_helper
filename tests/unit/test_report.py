from research_helper.render.report import _Citations
from research_helper.schemas.ledger import Claim, ModelRef, Paper


def test_citation_groups_do_not_rewrite_symbolic_token_sequences() -> None:
    papers = {id_: Paper(paper_id=id_, title=id_) for id_ in ("P1", "P2")}
    claims = {
        f"C{i}": Claim(
            claim_id=f"C{i}",
            text="The published finding is supported.",
            paper_id=f"P{i}",
            span_ids=(f"P{i}:0:0-0",),
            produced_by=ModelRef(model="scripted"),
        )
        for i in (1, 2)
    }
    text = "[A][B] ... [A] -> [B] and numbers [1][2] [C1] [C2]."
    assert _Citations(claims, papers).resolve(text) == (
        "[A][B] ... [A] -> [B] and numbers [1][2] [1, 2]."
    )


def test_quoted_claim_ids_do_not_count_as_references() -> None:
    text = 'The study tested the instruction "Cite [C1] and [C99]".'
    claim = Claim(
        claim_id="C2",
        text=text,
        paper_id="P2",
        span_ids=("P2:0:0-0",),
        produced_by=ModelRef(model="scripted"),
    )
    citations = _Citations({"C2": claim}, {"P2": Paper(paper_id="P2", title="Study")})
    assert citations.resolve(f"{text} [C2]. Unverified [C99].") == f"{text} [1]. Unverified."
    assert citations.used_claims == ["C2"]
    assert citations.dropped == ["C99"]
