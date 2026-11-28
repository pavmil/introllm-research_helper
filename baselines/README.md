# Baselines

Системы для сравнения (design-doc §8.3). Все сравнения — на одних и тех же вопросах, с одинаковыми моделями на одинаковых ролях и при равном бюджете вычислений.

| ID | Система | Где | Задача |
|---|---|---|---|
| B0 | LLM без retrieval | `baselines/b0_closed_book/` | T-0003 (проверка ссылок) |
| B1 | Гибридный RAG + одна генерация | `baselines/b1_rag/` | неделя 2 |
| B2 | B1 + reranker + verifier + аудит | `baselines/b2_rag_verify/` | недели 5–6 |
| B3 | Ванильный STORM (`knowledge-storm`) | `baselines/storm/` | T-0002 |
| B4 | Наша система | `src/research_helper/` | недели 3–9 |
| B5 | PaperQA2 (`paper-qa`) | `baselines/paperqa/` | неделя 1, вручную |
| B6 | OpenScholar (реранкер + генерация, без vLLM) | `baselines/openscholar/` | T-0007 (сервис), сравнение — неделя 2+ |

## Отдельные окружения

`knowledge-storm`, `paper-qa` и OpenScholar тянут несовместимые версии зависимостей (dspy 2.4.9, две версии litellm, vLLM). Поэтому:
- в основное окружение их **не ставим**;
- у каждой системы свой uv-проект в её папке: `pyproject.toml` с зафиксированной версией и `uv.lock`; окружение — `baselines/<name>/.venv`;
- ставятся одной командой: `make providers-install` (OpenScholar клонируется в `baselines/openscholar/vendor/` на зафиксированный коммит).

Общее с основным пакетом — только форматы входа и выхода: вопросы из `eval/golden/`, результаты в `experiments/`.

## Сервисы для SciStorm v0 (T-0007)

STORM, PaperQA2 и OpenScholar подключены к ядру как поставщики фрагментов ([ADR-0007](../docs/adr/0007-external-systems-as-evidence-providers.md)):

| Система | Сервис | Порт | Что отдаёт ядру |
|---|---|---|---|
| STORM | `storm/server.py` | 8701 | статью STORM и сниппеты процитированных источников |
| PaperQA2 | `paperqa/server.py` | 8702 | ответ и сырые чанки PDF, отобранные как evidence |
| OpenScholar | `openscholar/server.py` | 8703 | ответ и top-8 фрагментов после его реранкера |

- Запуск: `make providers`, проверка: `make providers-status`.
- Общий HTTP-каркас (`/health`, `/run`, один прогон за раз) — `_service.py`, только stdlib; тесты — `tests/unit/test_provider_service.py`.
- Чем каждый сервис отличается от оригинала — в docstring его `server.py`. Это **не ванильные** настройки: для сравнения B3/B5/B6 их нужно зафиксировать отдельно.
- Установка и типичные проблемы — [docs/INSTALL.md](../docs/INSTALL.md).
