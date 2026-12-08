FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.9 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-default-groups --group web --no-install-project
COPY src ./src
RUN uv sync --locked --no-default-groups --group web --no-editable

FROM python:3.12-slim
WORKDIR /app
RUN useradd --uid 10001 --create-home scistorm \
    && mkdir -p /app/data \
    && chown scistorm /app/data
COPY --from=build /app/.venv ./.venv
COPY configs ./configs
COPY prompts ./prompts
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER scistorm
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).close()"]
CMD ["python", "-m", "uvicorn", "research_helper.web.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
