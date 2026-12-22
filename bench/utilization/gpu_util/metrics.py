"""Pure DCGM counter parsing and GPU KPI2 calculations.

Counter fractions are normalized to [0, 1]. Results use percentage points.
Missing slots remain missing; neither interpolation nor zero filling is used.
"""
from __future__ import annotations

import math
import re
import statistics


_FIELDS = {"DCGM_FI_PROF_GR_ENGINE_ACTIVE": 1001, "DCGM_FI_PROF_SM_ACTIVE": 1002}
_SERIES = re.compile(
    r'^(DCGM_FI_PROF_(?:GR_ENGINE_ACTIVE|SM_ACTIVE))'
    r'(\{(?:[^"{}]|"(?:\\.|[^"\\])*")*\})?\s+'
    r'([^\s]+)(?:\s+([+-]?\d+))?\s*$')
_LABEL = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:\\.|[^"\\])*)"\s*(?:,|$)')


def _number(value, lower=0.0, upper=1.0):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and lower <= value <= upper)


def _unescape(value):
    def replace(match):
        escapes = {'n': '\n', '\\': '\\', '"': '"'}
        if match[1] not in escapes:
            raise ValueError("invalid Prometheus label escape")
        return escapes[match[1]]
    return re.sub(r'\\(.)', replace, value)


def _alias(labels, keys):
    values = {labels[key] for key in keys if labels.get(key)}
    if len(values) > 1:
        raise ValueError("conflicting identity labels")
    return next(iter(values), None)


def parse_prometheus(text):
    """Parse profiling fields 1001/1002 and reject ambiguous or invalid rows.

``uuid`` is a resolved MIG UUID only. A parent UUID plus GPU_I_ID is
preserved for the caller to resolve against its current inventory. Explicit
Prometheus timestamps are milliseconds and must be checked for freshness by
the collector against its wall clock; this function never guesses their age.
    """
    rows, seen = [], set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name = re.split(r'[\s{]', line, maxsplit=1)[0]
        if name not in _FIELDS:
            continue
        match = _SERIES.fullmatch(line)
        if not match:
            raise ValueError("malformed profiling series")
        metric, raw_labels, raw_value, timestamp = match.groups()
        labels = {}
        content = raw_labels[1:-1] if raw_labels else ""
        offset = 0
        while offset < len(content):
            label = _LABEL.match(content, offset)
            if not label:
                raise ValueError("malformed profiling labels")
            key, value = label.groups()
            if key in labels:
                raise ValueError("duplicate profiling label")
            labels[key] = _unescape(value)
            offset = label.end()
        try:
            value = float(raw_value)
        except ValueError as error:
            raise ValueError("invalid profiling value") from error
        if not _number(value):
            raise ValueError("unsupported or nonfinite profiling value")
        uuid = _alias(labels, ("MIG_UUID", "mig_uuid"))
        exported_uuid = _alias(labels, ("UUID", "uuid"))
        gi = _alias(labels, ("GPU_I_ID", "gpu_i_id", "gpu_instance_id"))
        if uuid is not None and not uuid.startswith("MIG-"):
            raise ValueError("invalid MIG UUID")
        if exported_uuid and exported_uuid.startswith("MIG-"):
            if uuid and uuid != exported_uuid:
                raise ValueError("conflicting MIG UUID labels")
            uuid, gpu_uuid = exported_uuid, None
        elif exported_uuid and exported_uuid.startswith("GPU-"):
            gpu_uuid = exported_uuid
        elif exported_uuid:
            raise ValueError("invalid GPU UUID")
        else:
            gpu_uuid = None
        if not uuid and not gpu_uuid:
            raise ValueError("profiling series has no device identity")
        identity = ("mig", uuid) if uuid else ("gpu", gpu_uuid, gi)
        key = (metric, identity)
        if key in seen:
            raise ValueError("ambiguous duplicate profiling entity")
        seen.add(key)
        rows.append({"metric": metric, "field_id": _FIELDS[metric], "labels": labels,
                     "value": value, "timestamp_ms": int(timestamp) if timestamp else None,
                     "uuid": uuid, "gpu_uuid": gpu_uuid, "gpu_instance_id": gi})
    return rows


def _inventory_weights(inventory):
    total = inventory.get("total_sm")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        raise ValueError("total_sm must be a positive integer")
    if not inventory.get("gpu_uuid"):
        raise ValueError("gpu_uuid is required")
    weights = {}
    for entry in inventory.get("migs", []):
        uuid, sm = entry.get("uuid"), entry.get("sm")
        if (not isinstance(uuid, str) or not uuid or uuid in weights
                or not isinstance(sm, int) or isinstance(sm, bool) or sm <= 0):
            raise ValueError("invalid or duplicate inventory entity")
        weights[uuid] = sm
    if not weights or sum(weights.values()) > total:
        raise ValueError("inventory SM counts exceed the physical GPU or are empty")
    return total, weights


def aggregate_run(samples, inventory, start_ns, duration_s, period_s=1,
                  max_missing_fraction=.05):
    """Aggregate complete per-device scrapes on [start, start + duration).

The half-open one-period slots tolerate polling jitter. Two scrapes in one
slot are ambiguous and invalidate the run. A missing device/field makes that
slot missing. Invalid values or unexpected entities invalidate the run.
Within-run standard deviations use the population definition.
    """
    total_sm, weights = _inventory_weights(inventory)
    if (not isinstance(start_ns, int) or isinstance(start_ns, bool)
            or not _number(duration_s, 0, math.inf) or duration_s <= 0
            or not _number(period_s, 0, math.inf) or period_s <= 0
            or not _number(max_missing_fraction)):
        raise ValueError("invalid measurement interval or missing allowance")
    duration_ns, period_ns = round(duration_s * 1_000_000_000), round(period_s * 1_000_000_000)
    if not duration_ns or not period_ns:
        raise ValueError("measurement interval is below nanosecond resolution")
    expected = (duration_ns + period_ns - 1) // period_ns
    grid, reasons, discarded = {}, set(), 0
    for sample in samples:
        if not isinstance(sample, dict):
            reasons.add("INVALID_SAMPLE")
            continue
        timestamp = sample.get("monotonic_ns")
        if not isinstance(timestamp, int) or isinstance(timestamp, bool):
            reasons.add("INVALID_TIMESTAMP")
            continue
        if not start_ns <= timestamp < start_ns + duration_ns:
            discarded += 1
            continue
        slot = (timestamp - start_ns) // period_ns
        if slot in grid:
            reasons.add("DUPLICATE_SLOT")
            grid[slot] = None
        else:
            grid[slot] = sample.get("values")
    per_slot, gr_values, sm_values = [], [], []
    for slot in range(expected):
        result = {"slot": slot, "monotonic_ns": start_ns + slot * period_ns,
                  "status": "MISSING", "gr_pct": None, "sm_pct": None}
        values = grid.get(slot)
        if isinstance(values, dict):
            if set(values) - set(weights):
                reasons.add("UNEXPECTED_ENTITY")
                result["status"] = "INVALID"
            elif all(isinstance(values.get(uuid), dict)
                     and all(field in values[uuid] for field in ("gr", "sm")) for uuid in weights):
                if all(_number(values[uuid][field]) for uuid in weights for field in ("gr", "sm")):
                    result["status"] = "VALID"
                    for field, output in (("gr", gr_values), ("sm", sm_values)):
                        pct = sum(values[uuid][field] * sm for uuid, sm in weights.items()) / total_sm * 100
                        result[field + "_pct"] = pct
                        output.append(pct)
                else:
                    reasons.add("INVALID_VALUE")
                    result["status"] = "INVALID"
        per_slot.append(result)
    missing = expected - len(gr_values)
    if missing > expected * max_missing_fraction:
        reasons.add("SAMPLE_MISSING")
    valid = not reasons and bool(gr_values)
    result = {"status": "VALID" if valid else "INVALID", "reasons": sorted(reasons),
              "expected_samples": expected, "valid_samples": len(gr_values),
              "missing_samples": missing, "missing_fraction": missing / expected,
              "discarded_samples": discarded, "per_slot": per_slot,
              "gpu_uuid": inventory["gpu_uuid"]}
    for field, values in (("gr", gr_values), ("sm", sm_values)):
        result[field + "_mean_pct"] = statistics.fmean(values) if valid else None
        result[field + "_stddev_pct"] = statistics.pstdev(values) if valid else None
    result["target_pass"] = valid and result["gr_mean_pct"] > 60.0
    return result


def summarize_repeats(runs, expected_runs=3):
    """Require every repeat; standard deviations here are sample deviations.

The collector supplies concurrency, performance and formal_eligible on each
run. Diagnostic measurements retain their statistics but cannot formally pass.
    """
    if not isinstance(expected_runs, int) or isinstance(expected_runs, bool) or expected_runs <= 0:
        raise ValueError("expected_runs must be positive")
    runs = list(runs)
    reasons = set()
    if len(runs) != expected_runs:
        reasons.add("REPEAT_COUNT")
    for run in runs:
        if run.get("status") != "VALID":
            reasons.add("INVALID_REPEAT")
        if run.get("concurrency") != "PASS":
            reasons.add("CONCURRENCY_FAILED")
        if run.get("performance") != "PASS":
            reasons.add("PERFORMANCE_FAILED")
        if not all(_number(run.get(field + "_mean_pct"), 0, 100) for field in ("gr", "sm")):
            reasons.add("INVALID_VALUE")
    valid = not reasons and bool(runs)
    formal_eligible = (expected_runs == 3 and len(runs) == 3
                       and all(run.get("formal_eligible") is True for run in runs))
    result = {"status": "VALID" if valid else "INVALID", "reasons": sorted(reasons),
              "concurrency": "PASS" if runs and all(r.get("concurrency") == "PASS" for r in runs) else "FAIL",
              "performance": "PASS" if runs and all(r.get("performance") == "PASS" for r in runs) else "FAIL",
              "runs_count": len(runs), "expected_runs": expected_runs,
              "formal_eligible": formal_eligible}
    for field in ("gr", "sm"):
        values = [run.get(field + "_mean_pct") for run in runs]
        result[field + "_mean_pct"] = statistics.fmean(values) if valid else None
        result[field + "_stddev_pct"] = (statistics.stdev(values) if len(values) > 1 else 0.0) if valid else None
    result["target_pass"] = valid and result["gr_mean_pct"] > 60.0
    result["formal_pass"] = result["target_pass"] and formal_eligible
    return result


def compare_baseline(edge, solo):
    """Compare GR means with seven equal-weight, protocol-matched solo rows."""
    reasons = set()
    for key in ("protocol_id", "gpu_uuid", "workload_signature", "field_id"):
        if not edge.get(key) or not solo.get(key) or edge[key] != solo[key]:
            reasons.add("BASELINE_MISMATCH:" + key)
    if edge.get("status") != "VALID" or solo.get("status") != "VALID":
        reasons.add("INVALID_MEASUREMENT")
    rows = solo.get("rows")
    if not isinstance(rows, list) or len(rows) != 7:
        reasons.add("SOLO_COUNT")
        rows = []
    ids = [row.get("workload_id") for row in rows]
    if any(not isinstance(wid, str) or not wid for wid in ids) or len(set(ids)) != len(ids):
        reasons.add("SOLO_IDENTITY")
    if any(row.get("status") != "VALID" for row in rows):
        reasons.add("INVALID_SOLO_ROW")
    if not _number(edge.get("gr_mean_pct"), 0, 100) or any(
            not _number(row.get("gr_mean_pct"), 0, 100) for row in rows):
        reasons.add("INVALID_VALUE")
    solo_mean = statistics.fmean(row["gr_mean_pct"] for row in rows) if rows and not reasons else None
    if solo_mean is not None and solo_mean <= 0:
        reasons.add("ZERO_BASELINE")
    valid = not reasons and solo_mean is not None
    return {"status": "VALID" if valid else "INVALID", "reasons": sorted(reasons),
            "edge_mean_pct": edge.get("gr_mean_pct") if valid else None,
            "solo_mean_pct": solo_mean if valid else None,
            "relative_pct": edge["gr_mean_pct"] / solo_mean * 100 if valid else None}
