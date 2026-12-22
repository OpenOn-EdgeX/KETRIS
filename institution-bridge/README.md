# institution-bridge

gRPC server that receives workload profiles and partition plans from partner modules and runs the workloads on KETRIS resources.

## Overview

The server receives profiles and partition plans over gRPC (`ketris.integration.v1`), stores them in SQLite on a PVC, and runs the workloads through dedicated Kueue AdmissionChecks. It uses a control namespace (`ketris-integration`), a workload namespace (`ketris-integration-workloads`), a dedicated ClusterQueue and two AdmissionChecks.

## Directory Structure
```
institution-bridge/
├── proto/                     # gRPC contract
├── src/ketris_integration/    # Server, client, admission, controller, store
├── workload/                  # Worker image sources (workload.Dockerfile)
├── deploy/render.py           # Manifest rendering
├── tools/                     # generate_proto, build, preflight, deploy, run_e2e, verify_result
└── tests/
```

## Quick Start
```bash
.venv/bin/python institution-bridge/tools/generate_proto.py           # generate contract code
.venv/bin/python -m unittest discover -s institution-bridge/tests -v  # tests (localhost sockets)
.venv/bin/python institution-bridge/tools/build.py --compile          # build images
```

Deploy: record the target cluster with `tools/preflight.py --out <dir>`, then dry-run and apply the rendered manifests with `tools/deploy.py`. Provide the auth token in Secret `bridge-auth` (key `token`).

Query state and events:
```bash
kubectl -n ketris-integration exec deploy/ketris-institution-bridge -- \
  python3 -m ketris_integration.client --workload <workload-id> state
kubectl -n ketris-integration exec deploy/ketris-institution-bridge -- \
  python3 -m ketris_integration.client --trace <trace-id> events
```

`tools/run_e2e.py` runs the CPU rejection, GPU execution and restart/resend phases; `tools/verify_result.py` re-checks the results.

## Environment Variables

| Name | Where | Description |
|------|-------|-------------|
| `bridge-auth` / `token` | Secret | Client auth token |
