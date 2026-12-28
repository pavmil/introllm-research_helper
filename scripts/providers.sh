#!/usr/bin/env bash
# Install or start the external evidence providers: STORM, PaperQA2, OpenScholar (T-0007).
#
#   scripts/providers.sh install [names...]   # uv environments, OpenScholar code, embedding model
#   scripts/providers.sh start   [names...]   # run the services; Ctrl+C stops them all
#   scripts/providers.sh status               # which services answer on their ports
#
# Without names, all three. Logs: .cache/providers/<name>.log. Guide: docs/INSTALL.md.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ALL=(storm paperqa openscholar)
OPENSCHOLAR_REPO="https://github.com/AkariAsai/OpenScholar.git"
OPENSCHOLAR_COMMIT="0e9b8fb912273d3dae39e593da86e4f6d3bf8de1"
EMBEDDING_MODEL="nomic-embed-text"
LOG_DIR="$ROOT/.cache/providers"
SERVICE_HOST="${SCISTORM_PROVIDER_HOST:-127.0.0.1}"
MODEL_MODE="${SCISTORM_LLM_MODE:-local}"

port_of() {
  case "$1" in
    storm) echo 8701 ;;
    paperqa) echo 8702 ;;
    openscholar) echo 8703 ;;
    *) echo "unknown provider: $1 (expected one of: ${ALL[*]})" >&2; exit 2 ;;
  esac
}

install_one() {
  local name="$1"
  echo "==> $name: uv sync"
  if [[ "$name" == "openscholar" ]]; then
    local vendor="$ROOT/baselines/openscholar/vendor/OpenScholar"
    if [[ ! -d "$vendor/.git" ]]; then
      echo "==> openscholar: cloning $OPENSCHOLAR_REPO"
      git clone --quiet "$OPENSCHOLAR_REPO" "$vendor"
    fi
    git -C "$vendor" fetch --quiet origin "$OPENSCHOLAR_COMMIT" 2>/dev/null || true
    git -C "$vendor" checkout --quiet "$OPENSCHOLAR_COMMIT"
  fi
  (cd "$ROOT/baselines/$name" && uv sync --frozen)
}

cmd_install() {
  command -v uv >/dev/null || { echo "uv not found: https://docs.astral.sh/uv/" >&2; exit 1; }
  for name in "$@"; do install_one "$name"; done
  if [[ "$MODEL_MODE" == local && " $* " == *" paperqa "* ]]; then
    if command -v ollama >/dev/null; then
      echo "==> ollama pull $EMBEDDING_MODEL (embeddings for PaperQA2)"
      ollama pull "$EMBEDDING_MODEL"
    else
      echo "!! ollama not found: install it and run 'ollama pull $EMBEDDING_MODEL'" >&2
    fi
  fi
  echo "Done. Start the services with: make providers"
}

cmd_start() {
  mkdir -p "$LOG_DIR"
  local env_flags=()
  if [[ "$MODEL_MODE" == openrouter && -f "$ROOT/.env" ]]; then
    env_flags=(--env-file "$ROOT/.env")
  fi
  if [[ "$MODEL_MODE" == openrouter && ${#env_flags[@]} == 0 && -z "${OPENROUTER_API_KEY:-}" ]]; then
    echo "OpenRouter requires OPENROUTER_API_KEY in .env or the environment" >&2
    exit 1
  fi
  local pids=()
  trap 'echo; echo "Stopping providers…"; kill "${pids[@]}" 2>/dev/null || true; wait 2>/dev/null || true' INT TERM EXIT
  for name in "$@"; do
    local port
    port="$(port_of "$name")"
    if [[ ! -d "$ROOT/baselines/$name/.venv" ]]; then
      echo "!! $name is not installed: make providers-install" >&2
      continue
    fi
    (cd "$ROOT/baselines/$name" && exec uv run --frozen "${env_flags[@]}" \
      python server.py --host "$SERVICE_HOST" --port "$port") \
      >"$LOG_DIR/$name.log" 2>&1 &
    pids+=("$!")
    echo "==> $name: http://$SERVICE_HOST:$port  (log: .cache/providers/$name.log)"
  done
  [[ ${#pids[@]} -gt 0 ]] || { echo "nothing to start" >&2; exit 1; }
  echo "Running. The first start of openscholar downloads its reranker (~2.2 GB). Ctrl+C stops all."
  wait
}

cmd_status() {
  for name in "${ALL[@]}"; do
    local port
    port="$(port_of "$name")"
    if curl -fsS --max-time 2 "http://$SERVICE_HOST:$port/health" >/dev/null 2>&1; then
      echo "$name :$port  up"
    else
      echo "$name :$port  down"
    fi
  done
}

main() {
  [[ "$MODEL_MODE" == local || "$MODEL_MODE" == openrouter ]] || {
    echo "SCISTORM_LLM_MODE must be local or openrouter" >&2
    exit 2
  }
  local cmd="${1:-}"
  shift || true
  local names=("$@")
  [[ ${#names[@]} -gt 0 ]] || names=("${ALL[@]}")
  for name in "${names[@]}"; do port_of "$name" >/dev/null; done
  case "$cmd" in
    install) cmd_install "${names[@]}" ;;
    start) cmd_start "${names[@]}" ;;
    status) cmd_status ;;
    *) sed -n '2,8p' "$0"; exit 2 ;;
  esac
}

main "$@"
