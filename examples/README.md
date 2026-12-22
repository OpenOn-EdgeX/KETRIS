# examples

Workload manifest examples that request `keti.re.kr/lsu`.

## Overview

Each manifest shows one request pattern. KETRIS reads only `resources.limits` and annotations, so replace the image and command with your own.

## Directory Structure
```
examples/
├── e1-basic.yaml            # Simplest request: keti.re.kr/lsu only
├── e2-annotations.yaml      # workload-class and priority annotations
├── e3-pair-3to1.yaml        # Two workloads 180:60, time split 3:1
├── e4-colocation.yaml       # Compute + memory co-location
├── e5-priority.yaml         # High / low priority
├── e6-too-small.yaml        # Rejected: not enough LSU for the memory request
├── e7-over-capacity.yaml    # Pending: request exceeds capacity
├── e8-npu.yaml              # NPU PE block request
└── e9-teardown.yaml         # Fast teardown
```

## Quick Start
```bash
kubectl create ns <namespace>
kubectl apply -n <namespace> -f e1-basic.yaml
```
