FROM python:3.12-slim AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.12.9 /uv /usr/local/bin/uv
ARG PROVIDER
WORKDIR /build
ENV UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 VIRTUAL_ENV=/opt/venv
COPY ${PROVIDER}/pyproject.toml ${PROVIDER}/uv.lock ./

# Use each provider's lockfile. Linux wheels for the default PyTorch build
# pull in CUDA libraries. These services only need CPU inference.
RUN uv venv /opt/venv \
    && uv export --frozen --no-emit-project --no-annotate --no-header --no-hashes -o /tmp/locked.txt \
    && grep -Ev '^(torch==|triton==|cuda-|nvidia-)' /tmp/locked.txt > /tmp/requirements.txt \
    && uv pip install --no-deps -r /tmp/requirements.txt \
    && if grep -q '^torch==' /tmp/locked.txt; then \
        torch_version="$(sed -n 's/^torch==\([^ ;]*\).*/\1/p' /tmp/locked.txt)" \
        && uv pip install --no-deps --index-url https://download.pytorch.org/whl/cpu "torch==${torch_version}+cpu"; \
    fi \
    && uv pip check

FROM python:3.12-slim AS provider
ARG PROVIDER
WORKDIR /app/${PROVIDER}
RUN useradd --uid 10001 --create-home scistorm \
    && mkdir -p /cache \
    && chown scistorm /cache
COPY --from=dependencies /opt/venv /opt/venv
COPY _service.py _openrouter.py /app/
COPY ${PROVIDER}/server.py ./
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HF_HOME=/cache/huggingface HF_HUB_DISABLE_XET=1 HF_HUB_DOWNLOAD_TIMEOUT=180 \
    SCISTORM_CACHE=/cache PQA_HOME=/cache TIKTOKEN_CACHE_DIR=/cache/tiktoken
USER scistorm
CMD ["python", "server.py", "--host", "0.0.0.0"]

FROM provider AS storm

FROM provider AS paperqa

FROM provider AS openscholar
ADD https://github.com/AkariAsai/OpenScholar.git#0e9b8fb912273d3dae39e593da86e4f6d3bf8de1 ./vendor/OpenScholar
