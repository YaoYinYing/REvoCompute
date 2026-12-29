#!/usr/bin/env bash
# Copyright (c) 2026 The REvoDesign Developers.
# Distributed under the terms of the GNU General Public License v3.0.
# SPDX-License-Identifier: GPL-3.0-only

set -euo pipefail

usage() { echo "Usage: $0 -i <task.json> -o <output_dir>" >&2; exit 2; }
while getopts ":i:o:" opt; do
  case "$opt" in
    i) task_file=$OPTARG ;;
    o) output_dir=$OPTARG ;;
    *) usage ;;
  esac
done
[[ -n "${task_file:-}" && -n "${output_dir:-}" ]] || usage
task_file=$(readlink -f "$task_file")
[[ -f "$task_file" ]] || { echo "Task manifest not found: $task_file" >&2; exit 1; }
output_dir=$(readlink -m "$output_dir")
asset_root="${COLABFOLD_CUDA_ASSET_ROOT:-/mnt/db/weights/colabfold-cuda}"
runtime_root="${RUNNER_RUNTIME_ROOT:-/opt/revocompute/runtime}"
mkdir -p "$output_dir"

# One entrypoint invocation drives every work item: the adapter reads the named
# role from the immutable task.json, folds each member through one resident
# cf-af3 server, and commits each validated member atomically.
echo "REVODESIGN_STAGE:cf_af3"
export PYTHONPATH="$runtime_root/common/runtime${PYTHONPATH:+:$PYTHONPATH}"
"${COLABFOLD_CUDA_PYTHON:-python3}" "${COLABFOLD_CUDA_ADAPTER:-$runtime_root/colabfold_cuda/adapter.py}" \
  --task-manifest "$task_file" \
  --output-dir "$output_dir" \
  --asset-root "$asset_root"

[[ -s "$output_dir/work_items.json" ]] || { echo "colabfold_cuda wrote no durable work-item manifest" >&2; exit 1; }
touch "$output_dir/task_finished"
echo "AlphaFold 3 (cf-af3) prediction complete."
