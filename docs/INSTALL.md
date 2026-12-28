# Руководство разработчика

Для демонстрации со всеми сервисами используйте [Docker Compose](../RUN.md). Для работы с кодом и тестами удобен локальный запуск FastAPI. Инструкция для человека, которому вы передадите работающий сайт, находится в [руководстве пользователя](USER_GUIDE.md).

## Локальная разработка

Понадобятся Git, Python 3.12, uv, Make и Bash. Для тестов интерфейса нужен Node.js 22 или новее. Используйте macOS, Linux или WSL2. Пакетный запуск использует файловые блокировки POSIX.

```bash
git clone https://github.com/pavmil/introllm-research_helper.git
cd introllm-research_helper
uv python install 3.12
uv sync --locked --all-groups
```

Команды выполняются в корне проекта. Файлы конфигурации и промпты загружаются из репозитория.

### Ollama

Запустите приложение Ollama или сервис `ollama serve`. Загрузите генератор выбранного профиля и общий верификатор. Для примера возьмём Balanced.

```bash
ollama pull qwen3:8b
ollama pull gpt-oss:20b
ollama list
export SCISTORM_LLM_MODE=local
make web
```

Откройте [веб-форму](http://127.0.0.1:8080) и выберите **Balanced**. Для Quality установите `ollama pull qwen3.8:27b-q4_K_M`. Если уже задан `OPENROUTER_API_KEY`, для некоторых моделей возможен резервный вызов API. Для полностью локального инференса оставьте этот ключ пустым. Поиск статей требует подключения к интернету.

### OpenRouter

В файле `.env` укажите ключ по образцу [.env.example](../.env.example). Файл должен остаться локальным. Установите режим в каждом терминале, где запускаете приложение или внешние сервисы.

```bash
export SCISTORM_LLM_MODE=openrouter
make web
```

В этом режиме используется пара моделей Quality из [configs/models.yaml](../configs/models.yaml). Вызовы могут тарифицироваться. Если внешние сервисы не запущены, снимите все три отметки в форме.

### Внешние системы

Для локальной разработки со встроенным поиском достаточно одного процесса `make web`. Чтобы подключить дополнительные источники, в другом терминале из корня проекта выполните

```bash
make providers-install
make providers
```

У каждого сервиса своё окружение. Можно установить и запустить подмножество, например `make providers-install P="storm paperqa"` и `make providers P="storm paperqa"`. Для PaperQA2 в Ollama нужна модель `nomic-embed-text`. OpenScholar при первом старте скачивает модель ранжирования размером около 2,2 ГБ. Логи пишутся в `.cache/providers/`. Остановить сервисы можно сочетанием Ctrl+C.

### Проверка запуска

В свободном терминале выполните

```bash
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8080/api/config
curl -fsS http://127.0.0.1:8080/api/providers
```

Первая команда должна вернуть `{"status":"ok"}`. Вторая показывает модели и верификатор. Третья возвращает состояние каждого провайдера. Значение `false` допустимо для отключённого сервиса. Встроенный поиск проверяется отдельно. Описание HTTP API доступно по адресу [http://127.0.0.1:8080/docs](http://127.0.0.1:8080/docs).

## Веб-приложение в Docker

[Основные команды и режимы](../RUN.md). Для проверки конфигурации без сборки используйте `docker compose config --quiet`. Сервис `web` ожидает успешной проверки готовности всех трёх контейнеров провайдеров, даже если вы позже отключите их в форме.

| Параметр окружения | Назначение |
|---|---|
| `SCISTORM_PORT` | Порт на хосте, по умолчанию 8080 |
| `SCISTORM_LLM_MODE` | `local` или `openrouter` |
| `SCISTORM_OLLAMA_URL` | Адрес Ollama для веб-контейнера, обычно `http://host.docker.internal:11434` |
| `SCISTORM_STORM_URL` | Адрес STORM, в Compose `http://storm:8701` |
| `SCISTORM_PAPERQA_URL` | Адрес PaperQA2, в Compose `http://paperqa:8702` |
| `SCISTORM_OPENSCHOLAR_URL` | Адрес OpenScholar, в Compose `http://openscholar:8703` |

На Linux сервис Ollama, слушающий только `127.0.0.1`, может оказаться недоступен контейнерам. Укажите в `OLLAMA_HOST` адрес интерфейса моста Docker и перезапустите Ollama. Ограничьте доступ локальным хостом и нужной сетью контейнеров. Веб-приложение по умолчанию публикуется на loopback.

Хранилище трасс находится в `data/traces.sqlite3`, в Docker используется том `traces`. Тома провайдеров сохраняют модели и кэш. Для обычной остановки выполните `docker compose stop`.

## Проверки перед сдачей

```bash
make check
node --test tests/frontend/*.test.mjs
docker compose config --quiet
```

`make check` запускает Ruff, проверку форматирования, mypy и pytest с покрытием. Тесты используют синтетические данные и заглушки. Для них не нужны запущенные модели, ключи или платные запросы. Для ручной проверки интерфейса после запуска откройте пример, проверьте ссылку в отчёте и доступность трассы в том же браузере.

## Где менять код

| Задача | Путь |
|---|---|
| Выбор моделей и профилей | [profiles.py](../src/research_helper/agents/fast/profiles.py), [models.yaml](../configs/models.yaml) |
| Поиск и кэш | [search.py](../src/research_helper/agents/fast/search.py) |
| Проверка привязки тезисов к источникам | [grounding.py](../src/research_helper/agents/fast/grounding.py) |
| Планирование, верификация и Gap Critic | [review.py](../src/research_helper/agents/fast/review.py) |
| Доступ к моделям и сервисам | [backend.py](../src/research_helper/ui/backend.py) |
| Веб-форма и обработчики | [web](../src/research_helper/web) |
| Ограничения на запросы | [budgets.yaml](../configs/budgets.yaml) |
| Локальные эксперименты | [инструкция CLI](../experiments/fast/README.md) |

Для воспроизведения ранних экспериментов исходный интерфейс Gradio доступен через `make ui`. Он использует отдельный ранний конвейер. Основной интерфейс для сдачи запускается через `make web`.

## Диагностика

| Симптом | Действие |
|---|---|
| Порт 8080 занят | Остановите другой процесс веб-приложения или задайте в Compose другой `SCISTORM_PORT` |
| Модель отсутствует | Сравните точный тег в `ollama list` с выбранным профилем. Проверьте и `gpt-oss:20b` |
| Веб-контейнер ожидает сервисы | Посмотрите `docker compose ps` и `docker compose logs --tail=80 openscholar` |
| Ошибка ключа OpenRouter | Проверьте режим и наличие ключа в окружении. Не выводите сам ключ в журнал |
| Не видны старые прогоны | Проверьте cookie браузера и сохранность тома `traces` |
| Установка зависимостей разошлась с CI | Используйте Python из `.python-version` и повторите `uv sync --locked --all-groups` |
