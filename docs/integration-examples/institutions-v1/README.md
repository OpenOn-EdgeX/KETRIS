# institutions-v1

Example gRPC messages for profile submission and partition plan submission.

## Overview

`institution_examples.proto` defines two services in package `ketris.integration.example.v1`, and the `.textproto` files are example messages for them.

| Service | RPC | Request | Response |
|---|---|---|---|
| `ProfileIngestService` | `PushProfile` | `PushProfileRequest` | `ProfileReceipt` |
| `PlanAdmissionService` | `SubmitPartitionPlan` | `SubmitPartitionPlanRequest` | `PlanReceipt` |

Every request carries `meta` (schema version, request ID, trace ID, workload ID, provider, origin, execution mode, creation and expiry time).

## Directory Structure
```
institutions-v1/
├── institution_examples.proto      # Messages and services
├── yonsei-slide-profile.textproto  # Profile example
├── yonsei-llm-a.textproto          # Profile example (workload A)
├── yonsei-llm-b.textproto          # Profile example (workload B)
├── skku-plan-a.textproto           # Partition plan example (workload A)
├── skku-plan-b.textproto           # Partition plan example (workload B)
├── profile-receipt.textproto       # Receipt example
├── plan-receipt.textproto          # Receipt example
└── verify_examples.py              # Compile, parse and check the examples
```

## Quick Start
```bash
python3 docs/integration-examples/institutions-v1/verify_examples.py
```

The script generates the Protobuf/gRPC code in a temporary directory, parses and round-trips every example, and checks the links between profiles and plans.
