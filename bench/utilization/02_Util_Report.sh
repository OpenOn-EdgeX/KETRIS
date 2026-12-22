#!/usr/bin/env bash
# Re-print saved GPU utilization results (no measurement; separate from 02_Util_Measure.sh)
set -euo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/tools/kpi2_report.py" "$@"
