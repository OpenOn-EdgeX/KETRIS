# mig-sharing

Shares one MIG instance among containers with a per-container MPS limit and time weight.

## Overview

A MIG compute instance is registered as a Kubernetes extended resource. Each container on the same MIG gets its own MPS active-thread limit and a time weight that divides a 10 ms budget.

Flow: kubelet Allocate → allocation journal → Pod UID / container / checkpoint / CUDA UUID check → per-MIG MPS server and 10 ms time budget → observation export. The webhook validates the MIG UUID, space amount and time weight and rejects invalid requests. State is stored on the node under `/var/lib/ketris-mig/{inventory.json,allocations,bindings,partitions}`, and MPS runs on the host as `ketris-mps-*.service`.

Requirements: Linux x86_64, CUDA 12.9, containerd with CDI, systemd, one compute instance per GPU instance, CUDA programs linked with shared libcudart (`nvcc --cudart shared`).

## Directory Structure
```
mig-sharing/
├── ketris_mig/      # Runtime, admission, feeder, manifest tool (Python)
├── device_plugin/   # MIG device plugin (Go)
├── deploy/          # config.yaml, daemonset.yaml, rbac.yaml
├── schema/
├── tools/           # build.sh, build_runtime.sh
├── tests/
└── Dockerfile
```

## Quick Start
```bash
bash mig-sharing/tools/build.sh <image tag>
kubectl apply -f mig-sharing/deploy/
```

1. Create MIG instances and generate the CDI spec with `nvidia-ctk cdi generate`.
2. Put the MIG UUIDs in `allowlist` of `deploy/config.yaml` (`ketris-mig-config`). An empty allowlist manages no MIG.
3. Label the node `ketris.re.kr/mig-runtime=true`.

Create a workload manifest:
```bash
python3 -m ketris_mig.manifest --mig-uuid MIG-<UUID> --space-percent 50 \
  --time-weight 3 --image <CUDA image> -- /workload
```

`limits=requests=50` is an MPS limit of 50% of the MIG, and `ketris.re.kr/time-weight: "3"` is the time weight. Up to 200 logical units are registered per MIG. Memory is shared within the MIG.

## Environment Variables

| Name | Where | Description |
|------|-------|-------------|
| `allowlist` | `ketris-mig-config` | MIG UUIDs to manage |
| `ketris.re.kr/mig-runtime=true` | node label | Nodes that run the MIG runtime |
| `ketris.re.kr/time-weight` | Pod annotation | Time weight of the workload |
| `KETRIS_MIG_TIME_WC` | runtime DaemonSet, webhook Deployment | `1` lets a workload out of time credit run while its MIG peers still hold credit (default `0`) |
