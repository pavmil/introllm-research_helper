.DEFAULT_GOAL := help
UV ?= uv

.PHONY: help install lint fmt format-check typecheck test check clean ui web providers-install providers providers-status

help: ## Показать доступные команды
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-18s %s\n", $$1, $$2}'

install: ## Поставить окружение и git-хуки pre-commit
	$(UV) sync --all-groups
	$(UV) run pre-commit install --hook-type pre-commit --hook-type pre-push

lint: ## Линтер (ruff)
	$(UV) run ruff check .

fmt: ## Автоформат и автоисправления
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

format-check: ## Проверка форматирования без изменений
	$(UV) run ruff format --check .

typecheck: ## Проверка типов (mypy strict)
	$(UV) run mypy

test: ## Тесты с покрытием (без сетевых)
	$(UV) run pytest

check: lint format-check typecheck test ## Всё, что проверяет CI
	@echo "make check: OK"

ui: ## Запустить Gradio-интерфейс на http://127.0.0.1:7860
	$(UV) run python -m research_helper.ui

web: ## Запустить FastAPI и веб-интерфейс на http://127.0.0.1:8080
	$(UV) run --group web $(if $(and $(filter openrouter,$(SCISTORM_LLM_MODE)),$(wildcard .env)),--env-file .env) uvicorn research_helper.web.app:create_app --factory --port 8080

providers-install: ## Поставить внешние системы (STORM, PaperQA2, OpenScholar); P="storm paperqa" — выборочно
	scripts/providers.sh install $(P)

providers: ## Запустить сервисы внешних систем (Ctrl+C — остановить); P="..." — выборочно
	scripts/providers.sh start $(P)

providers-status: ## Какие сервисы внешних систем запущены
	scripts/providers.sh status

clean: ## Удалить кеши и артефакты сборки
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov dist build
