# npu-proxy

NPU request gate that shares one PE among tenants by execution time.

## Overview

A PE can be used by only one runner at a time. npu-proxy owns the runner of a PE, executes inference requests on behalf of tenants, and keeps each tenant's execution time at its configured share. It uses the same control commands and accounting as the GPU runtime, so the controller feeder drives GPU and NPU tenants the same way (`resource: "npu"` on `POST /feeder/register`).

Scheduling (`gate_core.py`): among tenants that have credit and pending requests, the one with the lowest used-time / granted-budget ratio runs next. When every tenant is out of credit the PE stays idle. Measured execution time is added to usage and deducted from credit; credit is capped at 100 ms.

## Directory Structure
```
npu_proxy/
├── npu_proxy.py     # Proxy process (owns the PE runner)
├── gate_core.py     # Scheduling and accounting
├── client.py        # Reference client
└── diagnostics.py
```

## Quick Start
```bash
python3 npu_proxy.py --pe npu0pe0 \
  --data-sock /run/kraken/npu-data.sock --admin-sock /run/kraken/npu-admin.sock \
  --sock-dir /run/kraken/socks --log-dir /run/kraken/logs
```

## API Endpoints

Data socket (`--data-sock`, UDS stream)

1. Handshake: one JSON line `{"tenant": "<id>"}\n` (unknown tenants are registered automatically)
2. Request: 4-byte big-endian length + input tensor bytes
3. Response: 4-byte big-endian length + output tensor bytes (order kept per tenant)

Control socket per tenant (`<sock-dir>/<tenant>.sock`, UDS datagram)

| Command | Description |
|---|---|
| `time_mode <0\|1>` | Enable / disable the time gate |
| `time_credit <us>` | Set credit (`0` blocks, `-1` unlimited) |
| `time_add <us>` | Add budget (called by the feeder every tick) |
| `time_stats` | Write `total=<charged_us> kernels=<count>` to `<log-dir>/<tenant>.log` |

Admin socket (`--admin-sock`, UDS datagram): `register <t>`, `unregister <t>`, `npu_stats` (JSON to `<log-dir>/proxy.log`).

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `GATE_CREDIT_CAP_US` | 100000 | Credit cap (µs) |
