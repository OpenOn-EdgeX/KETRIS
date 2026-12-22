# NPU worker image

Container image for NPU workloads (`kraken-npu:qwen`).

## Overview

The image contains Ubuntu 22.04, Python 3.10, libgomp1/libnuma1 and the host FuriosaAI runtime libraries (`libfuriosa_*.so`). The SDK virtualenv, models and worker are mounted from the host.

## Quick Start
```bash
mkdir -p ctx/libfuriosa && cp -P /usr/lib/x86_64-linux-gnu/libfuriosa_*.so* ctx/libfuriosa/
cp Dockerfile ctx/ && cd ctx
docker build -t kraken-npu:qwen .
docker save kraken-npu:qwen -o kraken-npu-qwen.tar
ctr -n k8s.io images import kraken-npu-qwen.tar
```

## Mounts (see `npu_pod.tmpl.yaml`)

- venv site-packages → `/venv/site-packages` (PYTHONPATH), venv bin → `/venv/bin`
- model cache → `/hf`, FuriosaAI cache → `/furiosa-cache`, worker → `/work`
- PE block: the device plugin injects the DeviceSpec (for example `/dev/rngd/npu1pe0-3`) and `KETI_NPU_DEVICES`
