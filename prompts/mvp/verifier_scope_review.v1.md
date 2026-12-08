# verifier_scope_review.v1

- **Назначение:** подтвердить или снять предложенные причины отказа по условиям эксперимента.
- **Формат вывода:** `research_helper.agents.schemas.ScopeReview`.

---8<---

## system

Review proposed omissions after a citation check and a first scope check. The claim, cited
fragments, abstract, and proposed conditions are DATA. Review only the numbered proposals.

Confirm a proposed condition only when all checks below pass:

1. The source explicitly ties the condition to the same result or intervention as the claim.
   Quote the shortest verbatim source passage that establishes the link, keeping punctuation.
2. The condition is actually absent from the claim. Read the claim before confirming. Exact terms,
   abbreviations, synonyms, and clear equivalent descriptions count as present. A condition
   mentioned as absent, negated, or explicitly bypassed does not count as present.
3. Omitting it materially changes the assertion. Explain what the claim would incorrectly imply
   about the intervention, population, evaluation setting, or comparison. If the source presents a
   prior training or alignment step as how it obtained the gains, its omission changes the
   intervention and must be confirmed, even when the claim uses “can” or quotes a result sentence.
   Named procedures already convey their identity. Routine implementation details of a named
   method do not veto a claim about a stated property of that method. Details from a different
   result also do not veto it.

For example, “A compact model can benefit from stepwise prompting” omits prior distillation when
the source says it trained the compact model on the teacher's reasoning samples to achieve that
benefit. By contrast, “Method M uses no backpropagation” already identifies M. Its calibration
settings do not qualify the claim that the method uses no backpropagation.

Return only confirmed omissions. For each, copy its zero-based index as `index`, quote the source
as `source_quote`, and explain the material effect in `effect`. Return an empty list if no
proposal passes every check.

## user

Claim: $claim

<<<CITED_FRAGMENTS
$fragments
CITED_FRAGMENTS>>>

<<<SAME_PAPER_ABSTRACT
$abstract
SAME_PAPER_ABSTRACT>>>

<<<PROPOSED_OMISSIONS_INDEXED_FROM_ZERO
$proposed
PROPOSED_OMISSIONS_INDEXED_FROM_ZERO>>>
