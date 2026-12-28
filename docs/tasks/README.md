# Задачи

Каждая задача — отдельный файл `NNNN-slug.md` по [шаблону](_TEMPLATE.md). Агент начинает работу **только** с файла задачи, в котором заполнены:
- контекст;
- scope;
- контракты;
- критерии приёмки;
- стоп-условия.

Агент выполняет заранее расписанную задачу заметно лучше, чем устную просьбу. Шаблон заставляет заранее решить то, о чём иначе агент будет гадать.

## Правила

- **Статусы:** `todo` → `in-progress` → `done` (или `blocked` / `dropped` с причиной в журнале).
- **Журнал выполнения** ведёт исполнитель: что сделано, что не получилось, какие гипотезы. Если сработало правило трёх попыток, это тоже записывается в журнал.
- **Большая задача** (больше дня или больше ~400 строк diff) делится на несколько.
- **Решения, принятые по ходу**, — в ADR и `docs/HISTORY.md`, ссылка из итога задачи.
- **Задачи для людих** (разметка, golden set, ключи) можно не оформлять отдельными файлами, если они уже расписаны в плане недели.

## Индекс

| ID | Задача | Исполнитель | Статус |
|---|---|---|---|
| [T-0001](0001-bootstrap-repository.md) | Bootstrap репозитория и инфраструктуры для агентов | agent | done |
| [T-0002](0002-s2-retriever-for-storm.md) | Клиент Semantic Scholar и retriever для STORM | agent | todo |
| [T-0003](0003-b0-citation-checker.md) | Проверка существования ссылок для B0 | agent | todo |
| [T-0004](0004-python-312-and-first-push.md) | Python 3.12, надёжный запуск хука и первый push | agent | done |
| [T-0005](0005-team-roles-in-readme.md) | Роли команды в README | agent | done |
| [T-0006](0006-drop-biomed-and-fix-data-volumes.md) | Убрать биомед и зафиксировать объёмы данных | agent | done |
| [T-0007](0007-mvp-pipeline-and-gradio.md) | Первая рабочая версия и Gradio-интерфейс | agent | done |
| [T-0008](0008-english-search-queries-for-non-english-questions.md) | Английские поисковые запросы для вопросов на русском | agent | todo |
| [T-0009](0009-local-gpt-oss-verifier.md) | Подключить локальный GPT-OSS для проверки утверждений | agent | done |
| [T-0010](0010-verifier-study-conditions.md) | Проверять условия эксперимента по аннотации | agent | done |
| [T-0011](0011-focused-search-grounded-scope.md) | Добавить поиск по методам и проверку ограничений | agent | done |
| [T-0012](0012-coverage-first-review.md) | Улучшить покрытие частей исследовательского вопроса | agent | done |
| [T-0013](0013-trace-timeline-and-history.md) | Добавить трассы, историю и метрики прогонов | agent | done |
| [T-0014](0014-llm-api-fallback.md) | Добавить резервный API для моделей SciStorm | agent | done |
| [T-0015](0015-merge-evidence-coverage.md) | Объединить улучшения покрытия и трассировку | agent | done |
| [T-0016](0016-fastapi-web-app.md) | Выпустить веб-приложение SciStorm в контейнере | agent | done |
| [T-0017](0017-collapse-trace-tree.md) | Сворачивать ветки дерева спанов | agent | done |
| [T-0018](0018-simplify-web-settings.md) | Упростить настройки веб-приложения | agent | done |
| [T-0019](0019-report-citations.md) | Открывать доказательства по ссылкам отчёта | agent | done |
| [T-0020](0020-web-launch-guide.md) | Описать запуск веб-приложения SciStorm | agent | done |
| [T-0021](0021-align-run-settings.md) | Выровнять поля настроек прогона | agent | done |
| [T-0022](0022-run-status-retries.md) | Ограничить повторы запроса статуса исследования | agent | done |
| [T-0023](0023-perspective-hints.md) | Пояснить перспективы и вопросы в настройках | agent | done |
| [T-0024](0024-web-planning-fields.md) | Убрать параметры планирования из веб-формы | agent | done |
| [T-0027](0027-mac-quality.md) | Подготовить Fast Quality для Mac | agent | done |
| [T-0028](0028-web-fast-quality.md) | Подключить Fast Quality к веб-приложению | agent | done |
| [T-0029](0029-openrouter-providers.md) | Подключить внешние системы к Fast Quality через OpenRouter | agent | done |
| [T-0030](0030-compose-providers.md) | Запускать веб-приложение и три сервиса через Compose | agent | done |
| [T-0031](0031-web-provider-selection.md) | Выбирать внешние системы в веб-форме | agent | done |
| [T-0032](0032-short-web-launch-guide.md) | Сократить инструкцию запуска веб-приложения | agent | done |
| [T-0033](0033-submission.md) | Подготовить SciStorm к сдаче | agent | done |

Задачи людей на неделю 1 — в [плане недели](../plans/week-01.md):
- ключ S2;
- выбор LLM;
- FreshSci-dev;
- related work;
- разметка.
