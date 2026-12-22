# KETRIS Dashboard

Monitoring dashboard for GPU, MIG and NPU resources.

## Overview

The dashboard shows the live resource layout (GPU → MIG → MPS limit and time budget → Pod/container), RNGD PE assignment and request timing, and replays stored measurement records. It is read-only and does not change resource settings. Missing values are shown as `—`, and the last value after a lost connection is marked stale.

| Component | Description |
|---|---|
| UI/API Deployment | Web UI and query API (port 8080) |
| Observer DaemonSet | Collects GPU/MIG/RNGD driver state, Kubernetes Pods and checkpoints, MIG runtime state, and sends them to the API (ingest port 8081, token auth) |
| PVC (SQLite) | State history (5-second samples, 7-day retention) |

```mermaid
flowchart LR
  Browser[Browser] -->|GET 8080| API[Dashboard Deployment]
  Observer[Node Observer DaemonSet] -->|token · 8081| API
  API --> DB[(PVC · SQLite)]
  Driver[GPU / MIG / RNGD driver] --> Observer
  Kube[K8s Pod · UID · checkpoint] --> Observer
  Runtime[MIG Runtime DaemonSet] --> Observer
```

## Directory Structure
```
dashboard/
├── backend/     # API server and observer (Python)
├── frontend/    # Web UI (TypeScript)
├── deploy/      # Kubernetes manifests
├── tools/       # build.sh, deploy.sh, UI verification
└── Dockerfile
```

## Quick Start
```bash
bash dashboard/tools/build.sh
bash dashboard/tools/deploy.sh --dry-run=server
bash dashboard/tools/deploy.sh --apply
kubectl -n ketris port-forward svc/ketris-dashboard 8080:8080
# open http://127.0.0.1:8080
```

Before deploying, set the nodeSelector, driver paths, image tag and NetworkPolicy node CIDR in `deploy/` for the target cluster. The ingest token Secret is created at deploy time. The API uses a single SQLite writer, so keep `replicas: 1` with the `Recreate` strategy.

Tests:
```bash
.venv/bin/python -m unittest discover -s dashboard/backend/tests -v
npm --prefix dashboard/frontend test -- --run
KETRIS_UI_URL=http://127.0.0.1:8080 npm --prefix dashboard/frontend run test:e2e
```

## Environment Variables

| Variable | Description |
|----------|-------------|
| `KETRIS_UI_URL` | UI address for end-to-end tests |

NPU gate statistics are optional: list the Pod UID, container and stats URL in ConfigMap `ketris-observer-config`.
