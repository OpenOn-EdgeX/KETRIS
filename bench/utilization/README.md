# bench/utilization

GPU utilization measurement tool for shared MIG workloads.

## Overview

The tool runs the same training and inference workloads alone (solo) and together on MIG partitions (edge), samples DCGM `GR_ENGINE_ACTIVE` per MIG every second, and reports the SM-weighted average utilization of the whole GPU. Before each run it checks the GPU, MIG layout, Kueue admission, runtime state and DCGM collection, and it records the requests, admissions and runtime state of every run.

## Directory Structure
```
utilization/
├── 02_Util_Measure.sh          # Entry point
├── 02_Util_Report.sh           # Re-prints saved results (no measurement)
├── gpu-test.env.sh             # Environment defaults
├── gpu_util/
│   ├── runner.py               # precheck / solo / edge / report
│   ├── worker.py               # Training (LoRA) and inference worker
│   ├── metrics.py              # Utilization and SLO calculation
│   ├── sampling.py             # DCGM sampling
│   ├── launch.py               # Workload launch
│   └── protocol.example.json   # Measurement protocol
├── tools/
│   └── kpi2_report.py          # Report formatter for 02_Util_Report.sh
└── tests/
```

## Quick Start
```bash
export KETRIS_GPU_TEST_CONFIG=/path/to/protocol.json   # copy and edit gpu_util/protocol.example.json

./02_Util_Measure.sh precheck
./02_Util_Measure.sh solo --warmup 120 --duration 600 --runs 3 --out results/<study>/solo
./02_Util_Measure.sh edge --warmup 120 --duration 600 --runs 3 \
  --baseline results/<study>/solo/<solo run>/summary.json --out results/<study>/edge
./02_Util_Measure.sh report --result results/<study>/edge/<edge run>/summary.json --console
```

Report views of a saved study (reads `results/<study>/solo` and `results/<study>/edge`):
```bash
./02_Util_Report.sh solo      results/<study>   # solo utilization per workload
./02_Util_Report.sh workloads results/<study>   # recorded Kueue workloads and Pods (run 1)
./02_Util_Report.sh layout    results/<study>   # MIG members, time weights, MPS shares
./02_Util_Report.sh edge      results/<study>   # edge utilization and ratio to solo
./02_Util_Report.sh cleanup   results/<study>   # release records and current queue usage
```

Tests:
```bash
PYTHONPATH=bench/utilization:mig-sharing python3 -m unittest discover -s bench/utilization/tests
```

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `KETRIS_GPU_TEST_CONFIG` | `gpu_util/protocol.example.json` | Measurement protocol (node, GPU, model, MIG assignments, URLs) |
| `KETRIS_GPU_TEST_PYTHON` | `python3` | Python interpreter |
| `KUBECONFIG` | - | Cluster access |
