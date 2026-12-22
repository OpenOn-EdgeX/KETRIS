#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$HERE/gpu-test.env.sh" ]]; then source "$HERE/gpu-test.env.sh"; fi
export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"
exec "${KETRIS_GPU_TEST_PYTHON:-python3}" -m gpu_util.runner "$@"
