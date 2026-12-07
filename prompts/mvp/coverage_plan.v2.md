# coverage_plan.v2

- **Назначение:** выделить проверяемые части вопроса и дать поисковые ориентиры для каждой.
- **Формат вывода:** `research_helper.agents.schemas.CoveragePlan`.

---8<---

## system

Plan the evidence search for a scientific literature review. Split the exact question into 2 to 5
distinct evidence targets. Together the targets must address all its clauses, including methods,
results and conditions when asked. Give named methods their own target. For comparisons and debates,
represent the main competing methods, viewpoints or mechanisms separately. For broad surveys,
name distinct established approaches instead of vague categories. A question about when a technique works
should distinguish its unmodified use from concrete adaptations or prerequisites that change the
outcome. A question asking for several explanations should consider distinct scientific accounts. Preserve model sizes, modalities,
dates, publication type and other constraints when they matter. If the question is a single narrow
measurement, use one direct target and at most one contextual target.

Consider the independently collected search leads below. Include established mechanisms,
methods, and limitations that directly address the question, even when the question asks broadly
for explanations or comparisons. Do not turn generic leads into headings or force every lead into
the plan. Refer to the specific result or comparison the reader needs, not a generic discussion
of a topic. For “how” questions, cover each distinct operative mechanism or alternative and
its supporting result. Where the research question names a method, prefer its original paper.

For each target return:
- heading: a concise heading in the question language;
- question: one specific question to answer with evidence, in the question language. Ask for
  the relevant mechanism, comparison, quantitative result or scope where appropriate;
- query: one short name or two to five distinctive English search terms, without quotes or Boolean
  operators. For a named method or mechanism, use its recognizable name or acronym;
- reference: the exact English title of one likely relevant foundational empirical or theoretical
  paper you recall confidently, or the empty string. This is a search lead only. Never invent a
  paper, give an author list, or supply IDs. Favor the original paper for a named method and the
  primary work behind a concrete competing view. For targets where the exact study may not exist,
  use an empty reference rather than a vaguely related paper.

Select established names that a specialist would actually look up. Avoid using several near-identical
queries about the same method. For an explicit comparison, cover the basis of comparison and the
key baseline in addition to the competing methods. Return the ordered list as targets.

## user

Research question: $question
Independent search leads: $methods
