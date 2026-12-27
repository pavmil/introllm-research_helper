#!/bin/bash
# Fixed local profile, no dependency on another machine's experiment directory.
set -euo pipefail
cd "$(dirname "$0")/.."
mode="${1:-run}"
case "$mode" in
  run|status|pack) ;;
  *) echo "Usage: bash scripts/mac-quality.sh [run|status|pack]" >&2; exit 2 ;;
esac
out=experiments/mac_quality
inputs="$HOME/Downloads"
if [[ -f "$inputs/mac_quality_inputs/03_pilot_50.yaml" ]]; then
  inputs="$inputs/mac_quality_inputs"
fi
for input in 03_pilot_50 02_behavior_24 01_comparison_100; do
  if [[ ! -r "$inputs/$input.yaml" ]]; then
    echo "Missing or unreadable: $inputs/$input.yaml" >&2
    exit 1
  fi
done
if [[ "$mode" == run ]]; then
  command -v caffeinate >/dev/null || { echo "macOS caffeinate required" >&2; exit 1; }
  command -v uv >/dev/null || { echo "Install uv first (brew install uv)" >&2; exit 1; }
  uv sync --locked --no-dev --inexact
fi
python=.venv/bin/python
fast=("$python" -u -m experiments.fast --profile quality --output "$out" --inputs "$inputs")
"${fast[@]}" --status
if [[ "$mode" == status ]]; then exit 0; fi
result=0
if [[ "$mode" == run ]]; then
  mkdir -p "$out"
  caffeinate -i "${fast[@]}" --batch 2>&1 | tee -a "$out/run.log" || result=$?
fi
if [[ -f "$out/config.yaml" ]]; then
  if [[ ! -f "$out/revision.txt" ]]; then git rev-parse HEAD > "$out/revision.txt"; fi
  "$python" -m experiments.fast.mac_report "$inputs"
  cat "$out/summary.md"
  echo "Archive: $PWD/$out.zip"
elif [[ "$result" == 0 ]]; then
  echo "No run manifest found." >&2
  exit 1
fi
exit "$result"
