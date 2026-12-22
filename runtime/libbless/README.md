# libbless

CUDA time-sharing runtime loaded into workload processes with `LD_PRELOAD`.

## Overview

libbless intercepts CUDA kernel launches and splits GPU time among tenants using credits.

- **Kernel credit gate:** checks credit before each launch and deducts only what remains.
- **Time credit:** charges kernel execution time so that each tenant gets its configured share. A tenant without credit waits for the next refill; a deficit carries over. Unlimited mode is a separate flag.
- **SM limit:** under MPS, `BLESS_LIMIT_PCT` sets the spatial limit.
- **Control socket:** each process opens `/tmp/bless-<pid>.sock` and accepts `credit_set`, `mem_quota`, `set_route` and `time_*` commands.

## Directory Structure
```
libbless/
├── libbless.cpp                          # Interceptor
├── time_bootstrap.hpp, time_refill.hpp   # Time credit initialization and refill
├── qmd_layout.hpp                        # Kernel launch descriptor layout
├── context_manager.hpp, routing.hpp      # Context and routing helpers
└── Makefile
```

## Quick Start
```bash
make CUDA_HOME=/usr/local/cuda
LD_PRELOAD=$PWD/libbless.so BLESS_TENANT=A python3 <workload>
```

Requirements: CUDA 12.x, C++17 compiler.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `BLESS_TENANT` | - | Tenant name |
| `BLESS_LIMIT_PCT` | 50 | SM limit under MPS (%) |
| `BLESS_MEM_QUOTA_MB` | - | GPU memory quota (MB) |
| `BLESS_STATS_LOG` | - | File for `time_stats` output |
