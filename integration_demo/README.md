# integration_demo

Integration components around the KETRIS controller.

## Overview

`keti_bridge` registers device capabilities and watches capability status changes (drain and shrink on reclaim). `npu_stub` serves NPU inference through the time-credit gate (`runtime/npu_proxy/gate_core.py`) and includes the client, worker and Pod templates.

## Directory Structure
```
integration_demo/
├── keti_bridge/
│   ├── keti_bridge.py          # Capability registration
│   └── capability_watcher.py   # Capability status watcher
└── npu_stub/
    ├── npu_gate_serve.py       # NPU gate server (HTTP)
    ├── npu_gate_client.py      # Client
    ├── npu_worker.py           # Worker
    ├── npu_gate_pod.tmpl.yaml  # Gate Pod template
    ├── npu_pod.tmpl.yaml       # Worker Pod template
    └── image/                  # NPU worker image
```

## Quick Start
```bash
# NPU gate server (inside an NPU Pod, see npu_gate_pod.tmpl.yaml)
GATE_PORT=8000 python3 npu_stub/npu_gate_serve.py
```

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `GATE_PORT` | 8000 | NPU gate server port |
