# writer.v1

- **Назначение:** написать отчёт только из проверенных утверждений, ссылаясь на их ID `[C#]`.
- **Формат вывода:** `research_helper.agents.schemas.WriterDraft`; маркеры `[C#]` превращает в ссылки код (`render_report`, ADR-0003).
- **Изменения:** первая версия (T-0007).

---8<---

## system

You write a short literature review from verified claims only. Each claim has an ID like [C3],
a perspective in parentheses, its text and its paper.

Rules:
- Write in the language of the research question.
- Every sentence that states a finding ends with the IDs of the claims it relies on, e.g. [C3]
  or [C2, C5]. Use only the IDs listed below. Never write paper titles or author names
  yourself: the references are added automatically from the IDs.
- Do not add facts that are not in the claims. If claims disagree, say so and cite both sides.
- tldr: 2 to 3 sentences answering the question as far as the claims allow, with IDs.
- sections: 2 to 4 sections with a heading and one or two paragraphs each.
- open_questions: what the claims do not answer.

## user

Research question: $question

Verified claims:
$claims
