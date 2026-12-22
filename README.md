# KETRIS

GPU/NPU resource partitioning and sharing platform for Kubernetes.

## Overview

KETRIS splits GPUs and NPUs among multiple workloads. It registers partitioned resources (GPU LSU, NPU PE) through a device plugin, applies spatial limits (MPS) and time credits at runtime, shares MIG instances, and provides a monitoring dashboard.

## Directory Structure
```
KETRIS/
├── controller/          # Resource control (ratio, interference, priority)
├── runtime/             # CUDA runtime hooking, time credit, NPU request gate
├── device-plugin/       # Kubernetes device plugin (GPU LSU, NPU PE)
├── webhook/             # Workload configuration injection
├── lsu/                 # LSU catalog
├── mig-sharing/         # In-MIG sharing (MPS limit, time weight)
├── remote_pool/         # Remote GPU resource pool
├── shm/                 # Shared memory contract
├── institution-bridge/  # Inter-institution integration gRPC server
├── dashboard/           # Monitoring dashboard
├── profiler/            # Kernel tracer and workload profiling
├── monitor/             # Monitoring
├── integration_demo/    # Integration examples
├── examples/            # Workload manifest examples
├── docs/                # API spec, integration message examples
├── tools/               # Build tools
└── tests/               # Tests
```

## Quick Start
```bash
# Python packages and dashboard frontend
python3 -m venv .venv
.venv/bin/pip install -e ./mig-sharing -e ./dashboard/backend -e ./institution-bridge
npm --prefix dashboard/frontend ci && npm --prefix dashboard/frontend run build

# Native libraries
make -C runtime/libbless CUDA_HOME=/usr/local/cuda
make -C runtime CUDA_HOME=/usr/local/cuda
make -C profiler/collector
mkdir -p device-plugin/image/lib
cp runtime/libbless/libbless.so runtime/gating_lib.so profiler/collector/kernel_tracer.so device-plugin/image/lib/

# Images
bash tools/build_image.sh
bash mig-sharing/tools/build.sh <tag>
bash dashboard/tools/build.sh
```

Requirements: CUDA Toolkit matching the NVIDIA driver, C++17 compiler, Go (see `go.mod`), Node.js (see `dashboard/frontend/package-lock.json`).

## Components

| Component | README |
|---|---|
| CUDA time-sharing runtime | [runtime/libbless](runtime/libbless/README.md) |
| NPU request gate | [runtime/npu_proxy](runtime/npu_proxy/README.md) |
| In-MIG sharing | [mig-sharing](mig-sharing/README.md) |
| Dashboard | [dashboard](dashboard/README.md) |
| Integration server | [institution-bridge](institution-bridge/README.md) |
| Kernel tracer | [profiler/collector](profiler/collector/README.md) |
| Examples | [examples](examples/README.md) |

## License

See [LICENSE](LICENSE) for details.
