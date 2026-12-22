# profiler/collector

CUPTI Activity kernel tracer loaded into a workload with `LD_PRELOAD`.

## Overview

`kernel_tracer.so` records kernel, memcpy and memset activity through the CUPTI Activity API and writes pipe-separated text. The output feeds kernel classification (`profiler/kernel_class`) and online phase detection (`profiler/phase_online`).

Output format:
```
K|start_ns|dur_ns|gx,gy,gz|bx,by,bz|stream|regs|smem|name(mangled)
M|start_ns|dur_ns|bytes|copyKind
S|start_ns|dur_ns|bytes
#dropped|N        (only when records were dropped)
```

## Directory Structure
```
collector/
├── kernel_tracer.c
└── Makefile
```

## Quick Start
```bash
make          # gcc -shared -fPIC -O2 kernel_tracer.c -o kernel_tracer.so -lcupti

KTRACE_OUT=/tmp/trace.txt KTRACE_FLUSH_MS=100 KTRACE_BUF_KB=64 \
  LD_LIBRARY_PATH=/usr/local/cuda/extras/CUPTI/lib64 \
  LD_PRELOAD=$PWD/kernel_tracer.so python3 workload.py
```

In a container, add `libcupti.so.12` to `LD_PRELOAD` instead of setting `LD_LIBRARY_PATH`:
```bash
LD_PRELOAD=/path/libcupti.so.12:/path/kernel_tracer.so KTRACE_OUT=/tmp/trace.%p.txt ...
```

Requirements: CUPTI from the CUDA toolkit (`/usr/local/cuda/extras/CUPTI`).

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `KTRACE_OUT` | stderr | Output file (`%p` is replaced by the process ID) |
| `KTRACE_DEFER` | off | `1` starts with collection off; call `ktrace_start()` to begin |
| `KTRACE_FLUSH_MS` | off | Periodic flush interval (ms) for streaming |
| `KTRACE_BUF_KB` | 8192 | Activity buffer size (KB); 64 is recommended for streaming |
