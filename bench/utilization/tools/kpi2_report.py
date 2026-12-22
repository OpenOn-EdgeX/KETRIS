"""02_Util_Report.sh : re-print saved GPU utilization results (no measurement; values and verdicts unchanged).

  ./02_Util_Report.sh solo <study_dir>
  ./02_Util_Report.sh edge <study_dir>
  ./02_Util_Report.sh workloads <study_dir>   (Workload / Pod records saved during measurement)
  ./02_Util_Report.sh layout <study_dir>      (MIG members, KETRIS time weights, MPS shares)
  ./02_Util_Report.sh cleanup <study_dir>     (release records + remaining Pods / queue usage)

Sources: solo/*/summary.json, edge/*/summary.json, edge/*/run-*/{result,samples.jsonl,pods-latest,
admissions,progress,runtime-latest,manifests}.json. Pass when edge / solo GR mean > 1.6 (gain over solo > 60 %).
"""
import glob, json, os, statistics, sys, time

G, R, C, N = "\033[32m", "\033[31m", "\033[36m", "\033[0m"
LINE, DASH = "=" * 84, "-" * 84
TARGET_RATIO = 1.6


def load(p):
    with open(p) as f:
        return json.load(f)


def one(pattern):
    xs = sorted(glob.glob(pattern))
    if not xs:
        sys.exit(f"not found: {pattern}")
    return xs[-1]


def ok(b, t="PASS", f="FAIL"):
    return f"{G}{t}{N}" if b else f"{R}{f}{N}"


def header(mode, version):
    print(LINE)
    print(f" Program Name : Util_Measure (v{version})   Mode : {mode}")
    print(LINE)


def solo(study):
    d = os.path.dirname(one(os.path.join(study, "solo", "*", "summary.json")))
    s, pre = load(os.path.join(d, "summary.json")), load(os.path.join(d, "precheck.json"))
    p = pre["protocol"]
    print(f"{C}[INFO]{N} Mode   : solo (GPU exclusive, MIG off)")
    print(f"{C}[INFO]{N} Fields : DCGM 1001 GR_ENGINE_ACTIVE, 1002 SM_ACTIVE, interval 1 s")
    print(f"{C}[INFO]{N} Source : {os.path.relpath(d)}")
    header("solo", pre["version"])
    reps = s["repeats"]
    nrep = max(r["repeat"] for r in reps)
    print(f"> Step 1: Solo run (7 workloads, one at a time, W = 120 s, T = 600 s, {nrep} repeats)")
    print(DASH)
    print(f" {'Workload':<9}| {'Kind':<11}| {'Samples':<8}| {'Missing':<8}| {'GR(%)':<7}| {'SM(%)':<7}| Valid")
    print(f"{'-'*10}+{'-'*12}+{'-'*9}+{'-'*9}+{'-'*8}+{'-'*8}+{'-'*7}")
    for row in s["rows"]:
        w = row["workload_id"]
        rr = [r for r in reps if r["workload_id"] == w]
        kind = "Job" if w.startswith("train") else "Deployment"
        smp, mis = sum(r["valid_samples"] for r in rr), sum(r["missing_samples"] for r in rr)
        print(f" {w:<9}| {kind:<11}| {smp:<8}| {mis:<8}| {row['gr_mean_pct']:<7.2f}| {row['sm_mean_pct']:<7.2f}| "
              f"{ok(row['status'] == 'VALID', 'VALID', 'INVALID')}")
    print(f" (GR = GR_ENGINE_ACTIVE, SM = SM_ACTIVE, mean over T x {nrep} repeats)")
    print(DASH)
    print(f">>> Solo average (7 workloads) : GR {s['gr_mean_pct']:.2f} %  |  SM {s['sm_mean_pct']:.2f} %")
    print(LINE)
    return 0


def edge(study):
    d = os.path.dirname(one(os.path.join(study, "edge", "*", "summary.json")))
    s, pre = load(os.path.join(d, "summary.json")), load(os.path.join(d, "precheck.json"))
    so = load(one(os.path.join(study, "solo", "*", "summary.json")))
    inv = pre["protocol"]["inventory"]
    migs = inv["migs"]
    total_sm = inv["total_sm"]
    res2mig = {m["resource_name"]: m["uuid"] for m in migs}
    runs = sorted(glob.glob(os.path.join(d, "run-*")))
    print(f"{C}[INFO]{N} Baseline : {os.path.relpath(os.path.dirname(one(os.path.join(study, 'solo', '*', 'summary.json'))))}")
    print(f"{C}[INFO]{N} Source   : {os.path.relpath(d)}")
    per_mig = {m["uuid"]: {"gr": [], "sm": []} for m in migs}
    meas, conc, perf, members, profile = [], [], [], {}, {}
    for rd in runs:
        r = load(os.path.join(rd, "result.json"))
        slots = [x for x in r["per_slot"] if x["status"] == "VALID"]
        t0 = r["per_slot"][0]["monotonic_ns"]
        t1 = r["per_slot"][-1]["monotonic_ns"] + 1_000_000_000
        with open(os.path.join(rd, "samples.jsonl")) as f:
            for line in f:
                smp = json.loads(line)
                if t0 <= smp["monotonic_ns"] < t1:
                    for u, v in smp["values"].items():
                        per_mig[u]["gr"].append(v["gr"] * 100); per_mig[u]["sm"].append(v["sm"] * 100)
        pods = load(os.path.join(rd, "pods-latest.json"))
        pods = pods.get("items", pods) if isinstance(pods, dict) else pods
        running = sum(1 for p in pods if p["status"]["phase"] == "Running")
        restarts = sum(c.get("restartCount", 0) for p in pods for c in p["status"].get("containerStatuses", []))
        oom = sum(1 for p in pods for c in p["status"].get("containerStatuses", [])
                  if "OOMKilled" in json.dumps(c.get("lastState", {})) + json.dumps(c.get("state", {})))
        adm = load(os.path.join(rd, "admissions.json"))
        ready = sum(1 for w in adm if any(c["name"] == "keti-scheduler" and c["state"] == "Ready"
                                          for c in w.get("status", {}).get("admissionChecks", [])))
        for p in pods:
            wid = p["metadata"]["labels"].get("ketris.re.kr/selfcheck-workload")
            lim = p["spec"]["containers"][0]["resources"].get("limits", {})
            for k in lim:
                if k in res2mig:
                    members.setdefault(res2mig[k], set()).add(wid)
        prog = load(os.path.join(rd, "progress.json"))
        last = prog[-1]["states"] if prog else {}
        plan_ok = 0
        for p in pods:
            wid = p["metadata"]["labels"].get("ketris.re.kr/selfcheck-workload")
            lim = p["spec"]["containers"][0]["resources"].get("limits", {})
            mig = next((res2mig[k] for k in lim if k in res2mig), None)
            if mig and last.get(wid, {}).get("actual_cuda_uuid") == mig:
                plan_ok += 1
        inf = r["inference"]
        meas.append(r); conc.append((running, len(pods), restarts, oom, ready, len(adm), plan_ok)); perf.append(inf)
    for rt in load(os.path.join(runs[-1], "runtime-latest.json")):
        profile[rt["mig_uuid"]] = rt["inventory"]["profile"].replace("MIG ", "")
    order = sorted(migs, key=lambda m: int(m["gpu_instance_id"]))
    prof = profile.get(order[0]["uuid"], "-")
    print(LINE)
    print(f" Program Name : Util_Measure (v{pre['version']})   Mode : edge ({conc[0][1]} concurrent, MIG {prof} x {len(migs)})")
    print(LINE)
    print("> Validity, concurrency"); print(DASH)
    mis = max(m["missing_samples"] for m in meas); exp = meas[0]["expected_samples"]
    reasons = [str(x) for m in meas for x in m.get("reasons", [])]
    has = lambda key: any(key in x for x in reasons)
    print(f" [Measure]      {ok(s['status'] == 'VALID', 'valid', 'invalid')} (missing {mis} / {exp} within 5 %, "
          f"{'config changed' if has('CONFIG') else 'no config change'}, {'load stopped' if has('LOAD_STOPPED') else 'load kept'}, "
          f"{len(meas)} / {s['expected_runs']} runs)")
    run_, tot = min(c[0] for c in conc), conc[0][1]
    print(f" [Concurrency]  {run_}/{tot} processing, restarts {max(c[2] for c in conc)}, OOM {max(c[3] for c in conc)}, "
          f"duplicate allocation {sum(has(k) for k in ('DUP_ALLOC',))}  -> {ok(s['concurrency'] == 'PASS')}")
    keys = sorted(perf[0])
    p95 = {k: max(x[k]["p95_ms"] for x in perf) for k in keys}
    slo = {k: perf[0][k]["slo_ms"] for k in keys}
    errs = sum(len(m.get("errors", [])) for m in meas)
    print(f" [Performance]  p95 / SLO {slo[keys[0]]:,} ms (worst of {len(meas)} runs), errors {errs}  -> {ok(s['performance'] == 'PASS')}")
    print(f"                {', '.join(f'{k} {p95[k]:,.0f}' for k in keys)}")
    print(f"> Edge AI server average U_edge (SM-weighted, idle instance = 0, GR_ENGINE_ACTIVE)"); print(DASH)
    print(f" {'GPU-I':<6}| {'Profile':<8}| {'Weight':<7}| {'Members':<18}| Active(%)")
    print(f"{'-'*7}+{'-'*9}+{'-'*8}+{'-'*19}+{'-'*10}")
    for i, m in enumerate(order):
        u = m["uuid"]
        mem = ", ".join(sorted(members.get(u, []), key=lambda x: (not x.startswith("train"), x)))
        print(f" {chr(65+i):<6}| {profile.get(u, '-'):<8}| {m['sm']/total_sm:<7.3f}| {mem:<18}| {statistics.fmean(per_mig[u]['gr']):6.2f}")
    out_sm = total_sm - sum(m["sm"] for m in migs)
    print(f" (Weight = {order[0]['sm']} SM / {total_sm} SM, {out_sm} SM outside MIG instances counted as 0)")
    print(DASH)
    a, a2 = so["gr_mean_pct"], s["gr_mean_pct"]
    ratio = a2 / a
    print(f" U_base (%) : {a:.2f}    U_edge (%) : {a2:.2f}    U_edge / U_base : {ratio:.2f}")
    print(LINE)
    passed = s["status"] == "VALID" and ratio > TARGET_RATIO
    print(f">>> Gain = (U_edge / U_base - 1) x 100 : {(ratio-1)*100:.1f} %   (target > {(TARGET_RATIO-1)*100:.0f} %)  ->  {ok(passed)}")
    print(LINE)
    print(f" Records saved : {os.path.relpath(d)}/")
    print(f"                 run-*/ (dcgm, kueue, pods, requests)")
    return 0 if passed else 1


def utc(path):
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(os.stat(path).st_mtime))


def workloads(study):
    """Re-print the Kueue Workload / Pod records saved during run 1 in kubectl get style."""
    d = os.path.dirname(one(os.path.join(study, "edge", "*", "summary.json")))
    pre = load(os.path.join(d, "precheck.json"))
    migs = sorted(pre["protocol"]["inventory"]["migs"], key=lambda m: int(m["gpu_instance_id"]))
    letter = {m["uuid"]: chr(65 + i) for i, m in enumerate(migs)}
    rd = sorted(glob.glob(os.path.join(d, "run-*")))[0]
    adm_p, pod_p = os.path.join(rd, "admissions.json"), os.path.join(rd, "pods-latest.json")
    adm = load(adm_p)
    pods = load(pod_p)
    pods = pods.get("items", pods) if isinstance(pods, dict) else pods
    wid = lambda o: o["metadata"]["labels"].get("ketris.re.kr/selfcheck-workload") or \
        o["metadata"]["labels"].get("keti.re.kr/workload-id", "").split("-", 2)[-1]
    order = lambda o: (not wid(o).startswith("infer"), wid(o))
    print(f"{C}[INFO]{N} Source : {os.path.relpath(rd)}")
    print(f"{C}[INFO]{N} Kind   : Workload / Pod records saved during measurement (run 1)")
    print(LINE)
    print(f"> kubectl get workloads -n {adm[0]['metadata']['namespace']}   (recorded {utc(adm_p)})")
    print(DASH)
    print(f" {'WORKLOAD':<9}| {'QUEUE':<7}| {'RESERVED IN':<12}| {'ADMITTED':<9}| keti-scheduler")
    print(f"{'-'*10}+{'-'*8}+{'-'*13}+{'-'*10}+{'-'*30}")
    n_adm = 0
    for w in sorted(adm, key=order):
        st = w.get("status", {})
        conds = {c["type"]: c["status"] for c in st.get("conditions", [])}
        chk = next((c for c in st.get("admissionChecks", []) if c["name"] == "keti-scheduler"), {})
        n_adm += conds.get("Admitted") == "True"
        print(f" {wid(w):<9}| {w['spec'].get('queueName', '-'):<7}| {st.get('admission', {}).get('clusterQueue', '-'):<12}| "
              f"{ok(conds.get('Admitted') == 'True', 'True', 'False'):<18}| {chk.get('state', '-')} ({chk.get('message', '')})")
    print()
    print(f"> kubectl get pods -n {pods[0]['metadata']['namespace']}   (recorded {utc(pod_p)})")
    print(DASH)
    print(f" {'WORKLOAD':<9}| {'KIND':<11}| {'READY':<6}| {'STATUS':<8}| {'RESTARTS':<9}| {'NODE':<10}| GPU-I")
    print(f"{'-'*10}+{'-'*12}+{'-'*7}+{'-'*9}+{'-'*10}+{'-'*11}+{'-'*7}")
    n_run = rs = 0
    for p in sorted(pods, key=order):
        cs = p["status"].get("containerStatuses", [])
        ready = f"{sum(c.get('ready', False) for c in cs)}/{len(cs)}"
        r = sum(c.get("restartCount", 0) for c in cs); rs += r
        ph = p["status"]["phase"]; n_run += ph == "Running"
        kind = "Job" if wid(p).startswith("train") else "Deployment"
        mig = letter.get(p["metadata"].get("annotations", {}).get("ketris.re.kr/mig-uuid"), "-")
        print(f" {wid(p):<9}| {kind:<11}| {ready:<6}| {ok(ph == 'Running', ph, ph):<17}| {r:<9}| "
              f"{p['spec'].get('nodeName', '-'):<10}| {mig}")
    print(LINE)
    print(f">>> Admitted {n_adm} / {len(adm)}, Running {n_run} / {len(pods)}, restarts {rs}")
    print(LINE)
    return 0 if n_adm == len(adm) == n_run == len(pods) and rs == 0 else 1


def dots(label, value, good, width=66):
    s = f"{label} : {value} "
    return f"{s}{'.' * max(3, width - len(s))} {ok(good, 'OK', 'NG')}"


def layout(study):
    """Placement and fixed settings: MIG members and KETRIS settings from the runtime / Pod / progress records of every run."""
    d = os.path.dirname(one(os.path.join(study, "edge", "*", "summary.json")))
    pre = load(os.path.join(d, "precheck.json"))
    migs = sorted(pre["protocol"]["inventory"]["migs"], key=lambda m: int(m["gpu_instance_id"]))
    runs = sorted(glob.glob(os.path.join(d, "run-*")))
    per_run, node_ok, node_n, plan_ok, plan_n, reasons = [], 0, 0, 0, 0, []
    prof = {}
    for rd in runs:
        pods = load(os.path.join(rd, "pods-latest.json"))
        pods = pods.get("items", pods) if isinstance(pods, dict) else pods
        uid2w = {p["metadata"]["uid"]: p["metadata"]["labels"].get("ketris.re.kr/selfcheck-workload") for p in pods}
        cfg = {}
        for rt in load(os.path.join(rd, "runtime-latest.json")):
            prof[rt["mig_uuid"]] = rt["inventory"]["profile"].replace("MIG ", "")
            for t in rt["tenants"]:
                cfg[uid2w.get(t["pod_uid"])] = (rt["mig_uuid"], int(t["time_weight"]), int(t["space_percent"]))
        per_run.append(cfg)
        last = (load(os.path.join(rd, "progress.json")) or [{}])[-1].get("states", {})
        plan_node = {}
        for w in load(os.path.join(rd, "admissions.json")):
            chk = next((c for c in w["status"].get("admissionChecks", []) if c["name"] == "keti-scheduler"), {})
            for u in chk.get("podSetUpdates", []):
                plan_node[w["metadata"]["labels"].get("keti.re.kr/workload-id", "").split("-", 2)[-1]] = \
                    u.get("annotations", {}).get("keti.re.kr/plan-node")
        for p in pods:
            w = p["metadata"]["labels"].get("ketris.re.kr/selfcheck-workload")
            node_n += 1; node_ok += plan_node.get(w) == p["spec"].get("nodeName")
            plan_n += 1; plan_ok += last.get(w, {}).get("actual_cuda_uuid") == p["metadata"]["annotations"].get("ketris.re.kr/mig-uuid")
        reasons += load(os.path.join(rd, "result.json")).get("reasons", [])
    locked = all(c == per_run[0] for c in per_run) and not any("CONFIG" in str(r) for r in reasons)
    cfg = per_run[0]
    print(f"{C}[INFO]{N} Source : {os.path.relpath(d)}")
    print(f"{C}[INFO]{N} Kind   : runtime / pod / progress records of {len(runs)} runs")
    print(LINE)
    print(f" Program Name : Util_Measure (v{pre['version']})   Mode : layout")
    print(LINE)
    print(f" {'GPU-I':<6}| {'Profile':<8}| {'Members':<18}| {'Time-slicing':<13}| {'Time':<5}| {'MPS(%)':<8}| Plan = Actual")
    print(f"{'-'*7}+{'-'*9}+{'-'*19}+{'-'*14}+{'-'*6}+{'-'*9}+{'-'*14}")
    for i, m in enumerate(migs):
        mem = sorted([w for w, v in cfg.items() if v[0] == m["uuid"]], key=lambda x: (not x.startswith("train"), x))
        shared = len(mem) > 1
        tw = ":".join(str(cfg[w][1]) for w in mem) if shared else "-"
        sp = ":".join(str(cfg[w][2]) for w in mem)
        print(f" {chr(65+i):<6}| {prof.get(m['uuid'], '-'):<8}| {', '.join(mem):<18}| "
              f"{'KETRIS ON' if shared else '-':<13}| {tw:<5}| {sp:<8}| {ok(plan_ok == plan_n, 'Y', 'N')}")
    print(DASH)
    print(dots("plan node = actual node", f"{node_ok // len(runs)} / {node_n // len(runs)} workloads", node_ok == node_n))
    print(dots("plan GPU-I = actual CUDA device", f"{plan_ok // len(runs)} / {plan_n // len(runs)} workloads", plan_ok == plan_n))
    print(dots("MIG layout, KETRIS time ratio, MPS ratio locked", f"{len(runs)} / {len(runs)} runs", locked))
    print(LINE)
    return 0 if locked and node_ok == node_n and plan_ok == plan_n else 1


def cleanup(study):
    """Cleanup: release records of every run + current cluster state (remaining Pods, ClusterQueue usage)."""
    import subprocess
    d = os.path.dirname(one(os.path.join(study, "edge", "*", "summary.json")))
    pre = load(os.path.join(d, "precheck.json"))
    runs = sorted(glob.glob(os.path.join(d, "run-*")))
    wl = [load(os.path.join(rd, "quota-release.json")) for rd in runs]
    deleted = sum(len(q["deleted_uids"]) for q in wl); orig = sum(len(q["original_uids"]) for q in wl)
    res = [x for rd in runs for x in load(os.path.join(rd, "reservations-end.json"))]
    rel = sum(x["state"] == "RELEASED" for x in res)
    errs = sum(len(load(os.path.join(rd, "result.json")).get("cleanup_errors", [])) for rd in runs)
    kc = lambda *a: json.loads(subprocess.check_output(["kubectl", *a, "-o", "json"], text=True))
    left = len(kc("get", "pods", "-A", "-l", "ketris.re.kr/selfcheck-owner")["items"])
    cq = kc("get", "clusterqueue", "gpu-cq")["status"]
    used = sum(float(r["total"].rstrip("m") or 0) for f in cq.get("flavorsReservation", []) for r in f["resources"]
               if r["name"].startswith("keti.re.kr/mig-"))
    adm = cq.get("admittedWorkloads", 0)
    n = len(runs)
    print(f"{C}[INFO]{N} Source : {os.path.relpath(d)}")
    print(f"{C}[INFO]{N} Kind   : release records of {n} runs + current Pod / ClusterQueue state")
    print(LINE)
    print(f" Program Name : Util_Measure (v{pre['version']})   Mode : cleanup")
    print(LINE)
    checks = [
        dots(f"[CHECK] Workloads deleted ({wl and load(os.path.join(runs[0], 'admissions.json'))[0]['metadata']['namespace']})",
             f"{deleted // n} / {orig // n} x {n} runs", deleted == orig and all(q["status"] == "RELEASED" for q in wl)),
        dots("[CHECK] Containers removed", f"{orig // n} / {orig // n}, remaining Pods {left}", left == 0 and errs == 0),
        dots("[CHECK] Resource pool allocations", f"RELEASED {rel // n} / {len(res) // n} x {n} runs", rel == len(res)),
        dots("[CHECK] ClusterQueue gpu-cq quota", f"used {used:g}, admitted {adm}", used == 0 and adm == 0),
    ]
    for c in checks:
        print(c)
    passed = sum("OK" in c[-12:] for c in checks)
    print(LINE)
    print(f">>> Cleanup : {passed} / {len(checks)} passed")
    print(LINE)
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    cmds = {"solo": solo, "edge": edge, "workloads": workloads, "layout": layout, "cleanup": cleanup}
    if len(sys.argv) != 3 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    sys.exit(cmds[sys.argv[1]](sys.argv[2].rstrip("/")))
