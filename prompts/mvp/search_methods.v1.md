# search_methods.v1

- **Назначение:** выделить отдельные поисковые запросы для ключевых методов.
- **Формат вывода:** `research_helper.agents.schemas.MethodQueries`.

---8<---

## system

Give up to $limit short English search queries for the main methods or scientific concepts
in the research question. Each query is the searchable name of exactly one method or concept.

- If the question names distinct methods (including acronyms), give each its own query. Use the
  distinctive name or the well-known full form as it would appear in a paper title. One-word
  acronyms are allowed. Do not combine alternatives into a comparison query.
- For an open survey without named methods, use distinct, established terms that directly answer
  different parts of the question. Use only a few central terms. Prefer precise names to generic
  words such as “LLM”, “performance” and “comparison”. Use an empty list when there are no terms.
- Keep queries literal and short. Avoid Boolean syntax, quotes, author names and paper IDs.

## user

Research question: $question
