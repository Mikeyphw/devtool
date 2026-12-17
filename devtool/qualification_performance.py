"""QRE31: bounded native Android launch benchmarks; raw evidence, not averages alone."""
from __future__ import annotations

import os
import platform
import re
import time
from pathlib import Path
from statistics import median

from . import qualification_emulator as q
from . import qualification_visual as visual
from . import source_reuse as s

WORKFLOW = ".github/workflows/devtool-qre31-performance.yml"
SCHEMA = "devtool.qre31.performance.v1"
CASES = visual.CASES
ACTIVITY = visual.ACTIVITY
BUDGET_KEYS = {"schema", "case", "warmup", "samples", "unit", "median_ceiling",
               "hard_ceiling", "spread_ceiling", "freshness_seconds", "max_load_per_cpu_milli"}
MAX_RAW = 65536


def budget_path(case):
    q.require(case in CASES, "unknown benchmark case")
    return f"tools/qre31/{case}.budget.json"


def budget(raw, case):
    row = s.strict_json(raw)
    q.require(type(row) is dict and set(row) == BUDGET_KEYS and
              row["schema"] == "devtool.qre31.benchmark.v1" and row["case"] == case and
              row["unit"] == "microseconds", "invalid performance contract")
    integers = BUDGET_KEYS - {"schema", "case", "unit"}
    q.require(all(type(row[k]) is int for k in integers) and 1 <= row["warmup"] <= 5 and
              3 <= row["samples"] <= 21 and row["samples"] % 2 == 1 and
              0 < row["median_ceiling"] <= row["hard_ceiling"] <= 10_000_000 and
              0 <= row["spread_ceiling"] <= row["hard_ceiling"] and
              0 < row["freshness_seconds"] <= 86400 and
              0 < row["max_load_per_cpu_milli"] <= 1000, "invalid budget thresholds")
    return row


def evaluate(samples, reviewed):
    """Integer microseconds; no retries, trimming, or averaging away a ceiling."""
    q.require(type(samples) is list and len(samples) == reviewed["samples"] and
              all(type(x) is int and 0 < x <= 120_000_000 for x in samples),
              "incomplete or invalid measured sample roster")
    middle, worst, spread = int(median(samples)), max(samples), max(samples)-min(samples)
    checks = {"median": middle <= reviewed["median_ceiling"],
              "hard_ceiling": worst <= reviewed["hard_ceiling"],
              "spread": spread <= reviewed["spread_ceiling"]}
    return {"unit": "microseconds", "count": len(samples), "median": middle,
            "maximum": worst, "spread": spread, "checks": checks,
            "status": "passed" if all(checks.values()) else "failed"}


def argv(case):
    q.require(case in CASES, "unknown benchmark case")
    # ActivityManager's TotalTime is Android's measured launch time, not adb RTT.
    return ["am", "start", "-W", "-S", "-n", ACTIVITY, "--es", "scenario", case]


def sample_us(raw):
    q.require(type(raw) is str and 0 < len(raw.encode()) <= MAX_RAW, "invalid benchmark output")
    def field(name):
        values = re.findall(rf"(?m)^{name}: (.*)$", raw)
        q.require(len(values) == 1, f"missing or duplicate {name}")
        return values[0]
    q.require(field("Status") == "ok" and field("Activity") in
              (ACTIVITY, q.PACKAGE + "/" + q.PACKAGE + ".VisualActivity"), "wrong launch result")
    q.require(not re.search(r"(?im)^(Error|Warning|Exception):", raw), "launch not clean")
    states = re.findall(r"(?m)^LaunchState: (.*)$", raw)
    q.require(not states or states == ["COLD"], "not a cold launch")
    total = field("TotalTime")
    q.require(re.fullmatch(r"[1-9][0-9]{0,5}", total) is not None, "invalid Android launch time")
    return int(total)*1000


def projection(root, commit, case):
    # No speculative import scanning. Other benchmark budget is the only exclusion.
    rows = q.command(["git", "-C", root, "ls-tree", "-r", "--full-tree", commit]).splitlines()
    exclusions = {budget_path(c) for c in CASES if c != case}
    result = []
    for line in rows:
        meta, path = line.split("\t", 1)
        q.require(meta.split()[1] == "blob" and not path.startswith('"'), "unsupported input tree")
        if path not in exclusions:
            result.append(line)
    q.require(any(line.endswith("\t"+budget_path(case)) for line in result), "missing reviewed budget")
    return q.digest(q.canonical(result))


def contract(root, commit, case, review):
    raw = s.blob(root, commit, budget_path(case))
    return {"schema": SCHEMA, "case": case, "api": review["api"],
            "projection_sha256": projection(root, commit, case), "budget_sha256": q.digest(raw),
            "budget": budget(raw, case), "method": "android-am-start-W-S-TotalTime-ms-v1",
            "order": "case-order-then-warmups-then-measured-no-retries", "command": argv(case),
            "environment": {k:v for k,v in review.items() if k != "source"}}


def _read(path):
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            raw = stream.read(MAX_RAW+1)
        return raw.strip() if len(raw) <= MAX_RAW else None
    except OSError:
        return None


def host_snapshot():
    raw = _read("/proc/cpuinfo")
    cpu = None
    if raw:
        # Ignore per-core clock/BogoMIPS drift, retain every reported model/feature set.
        fields = sorted(set(line.strip() for line in raw.splitlines() if
                        line.partition(":")[0].strip() in ("vendor_id", "model name", "cpu family",
                                                           "model", "stepping", "microcode", "flags")))
        if fields:
            cpu = q.digest(q.canonical(fields))
    affinity = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
    load = int(os.getloadavg()[0]*1000/affinity) if affinity else None
    thermal = {}
    for path in sorted(Path("/sys/class/thermal").glob("thermal_zone*"))[:32]:
        kind, temp = _read(path/"type"), _read(path/"temp")
        if not kind or not temp or not re.fullmatch(r"-?[0-9]{1,6}", temp):
            thermal = None
            break
        thermal[path.name] = {"type": kind, "millidegrees": int(temp)}
    policies=[]
    for path in sorted(Path("/sys/devices/system/cpu/cpufreq").glob("policy*"))[:256]:
        governor, maximum = _read(path/"scaling_governor"), _read(path/"cpuinfo_max_freq")
        if governor is None or maximum is None:
            policies=[]
            break
        policies.append([path.name,governor,maximum])
    return {"cpu_policy_sha256":q.digest(q.canonical(policies)) if policies else None,
            "os":platform.system(), "arch":platform.machine(), "kernel":platform.release(),
            "runner_image":os.environ.get("ImageVersion"), "cpu_sha256":cpu, "affinity":affinity,
            "cpu_quota":_read("/sys/fs/cgroup/cpu.max"), "load_per_cpu_milli":load,
            "thermal": thermal or None}


def guest_thermal(shell):
    # Android emulator may have no exposed thermal sensors; unknown is never equivalent.
    try:
        raw = shell("dumpsys", "thermalservice")
    except q.Refusal as exc:
        return {"raw": None, "error": str(exc)[:512]}
    q.require(len(raw.encode()) <= MAX_RAW, "oversized thermal record")
    return {"raw": raw, "error": None}


def thermal_status(row):
    q.require(type(row) is dict and set(row)=={"raw","error"}, "invalid thermal evidence")
    raw=row["raw"]
    if raw is None:
        q.require(type(row["error"]) is str, "missing thermal cause")
        return None
    q.require(type(raw) is str and len(raw.encode())<=MAX_RAW and row["error"] is None,
              "invalid thermal output")
    matches=re.findall(r"(?m)^\s*Thermal Status:\s*([0-6])\s*$", raw)
    if len(matches)!=1:
        return None
    status=int(matches[0])
    return status if status!=0 or re.search(r"Temperature\{[^}]*mValue=",raw) else None


def host_identity(row):
    keys={"os","arch","kernel","runner_image","cpu_sha256","affinity","cpu_quota",
          "load_per_cpu_milli","thermal","cpu_policy_sha256"}
    q.require(type(row) is dict and set(row)==keys, "incomplete host observation")
    for k in ("os","arch","kernel"):
        q.require(type(row[k]) is str and bool(row[k]),"invalid host observation")
    q.require(row["affinity"] is None or type(row["affinity"]) is int and row["affinity"]>0,
              "invalid CPU affinity")
    q.require(row["load_per_cpu_milli"] is None or type(row["load_per_cpu_milli"]) is int and
              row["load_per_cpu_milli"]>=0,"invalid host load")
    for k in ("cpu_sha256","cpu_policy_sha256"):
        q.require(row[k] is None or type(row[k]) is str and bool(re.fullmatch(r"[0-9a-f]{64}",row[k])),
                  "invalid CPU identity")
    for k in ("runner_image","cpu_quota"):
        q.require(row[k] is None or type(row[k]) is str and bool(row[k]),"invalid host identity")
    if row["thermal"] is not None:
        q.require(type(row["thermal"]) is dict and 0<len(row["thermal"])<=32, "invalid host thermal roster")
        for sensor in row["thermal"].values():
            q.require(type(sensor) is dict and set(sensor)=={"type","millidegrees"} and
                      type(sensor["type"]) is str and type(sensor["millidegrees"]) is int,
                      "invalid host temperature")
    return {k:row[k] for k in sorted(keys-{"thermal","load_per_cpu_milli"})}


def members(case):
    return {f"{case}.samples.json", f"{case}.performance.json"}


def context(hosts, thermal, guest, reviewed):
    """Compare stable CPU/runner/thermal buckets only; unknown never qualifies reuse."""
    q.require(len(hosts)>=2 and thermal, "incomplete ambient observation")
    identities=[host_identity(h) for h in hosts]
    valid=all(x==identities[0] for x in identities) and all(t in (0,None) for t in thermal)
    comparable=valid and not any(
        any(v is None for v in x.values()) for x in identities) and all(t==0 for t in thermal)
    bands=[]
    for host in hosts:
        if host["load_per_cpu_milli"] is not None and host["load_per_cpu_milli"]>reviewed["max_load_per_cpu_milli"]:
            valid=False
        if host["thermal"] is None or host["load_per_cpu_milli"] is None:
            comparable=False
        if host["thermal"]:
            readings={k:[v["type"],v["millidegrees"]//5000] for k,v in host["thermal"].items()}
            bands.append(readings)
            if any(v["millidegrees"]>80000 or v["millidegrees"]<0 for v in host["thermal"].values()):
                valid=False
    comparable=valid and comparable and bool(bands) and all(x==bands[0] for x in bands)
    return {"host":identities[0],"thermal_band":bands[0] if bands else None,
            "guest_fingerprint":guest["fingerprint"],"comparable":comparable,"valid":valid}


def measure_context(root,sdk,pair,review):
    """Current boot/install probe, not a caller-issued equivalence assertion."""
    observed={}
    def capture(shell,binary,guest,installed):
        before=host_snapshot()
        thermal=thermal_status(guest_thermal(shell))
        after=host_snapshot()
        for case in CASES:
            c=contract(root,review["source"]["commit"],case,review)
            observed[case]={"contract_sha256":q.digest(q.canonical(c)),
                            "environment":context([before,after],[thermal],guest,c["budget"]),
                            "freshness_seconds":c["budget"]["freshness_seconds"]}
    pin=q.digest(q.canonical(review))
    result=q.execute(root,sdk,*pair,review,pin,workflow=WORKFLOW,capture=capture)
    q.verify(review,result)
    q.require(set(observed)==set(CASES),"missing current performance context")
    return observed


def recompute(c, guest, installed, raw):
    """Authenticate exact order and clocks, recompute all metrics from retained samples."""
    b=c["budget"]
    q.require(type(raw) is dict and set(raw)=={"schema","case","boot_id","installed","command","samples"} and
              raw["schema"]==SCHEMA and raw["case"]==c["case"] and raw["boot_id"]==guest["boot_id"] and
              raw["installed"]==installed and raw["command"]==c["command"],"wrong benchmark binding")
    rows=raw["samples"]
    q.require(type(rows) is list and len(rows)==b["warmup"]+b["samples"],"incomplete raw sample roster")
    durations=[]; hosts=[]; thermal=[]
    for i,row in enumerate(rows):
        q.require(type(row) is dict and set(row)=={"index","phase","raw","host_elapsed_ns","host_before",
                                                 "host_after","guest_thermal"} and row["index"]==i and
                  row["phase"]==("warmup" if i<b["warmup"] else "measured") and
                  type(row["host_elapsed_ns"]) is int and 0<row["host_elapsed_ns"]<=120_000_000_000,
                  "sample order/clock mismatch")
        us=sample_us(row["raw"])
        q.require(us*1000 <= row["host_elapsed_ns"]+10_000_000,"guest clock exceeds host elapsed")
        if i>=b["warmup"]:
            durations.append(us)
        thermal.append(thermal_status(row["guest_thermal"]))
        hosts.extend((row["host_before"],row["host_after"]))
    result=evaluate(durations,b)
    env=context(hosts,thermal,guest,b)
    result["checks"]["observed_environment"]=env["valid"]
    if not env["valid"]:
        result["status"]="failed"
    return {"schema":SCHEMA,"case":c["case"],"api":c["api"],"contract_sha256":q.digest(q.canonical(c)),
            "trace_sha256":q.digest(q.canonical(raw)),"metrics":result,
            "environment":env,
            "mode":"executed","physical_qualified":False,"release_qualified":False}


def collect(root, output, review, shell, binary, guest, installed):
    for case in CASES:
        c=contract(root,review["source"]["commit"],case,review); b=c["budget"]
        raw={"schema":SCHEMA,"case":case,"boot_id":guest["boot_id"],"installed":installed,
             "command":c["command"],"samples":[]}
        path=output/f"{case}.samples.json"
        path.write_bytes(q.canonical(raw))
        for i in range(b["warmup"]+b["samples"]):
            before=host_snapshot()
            start=time.monotonic_ns()
            try:
                result=shell(*c["command"])
            except q.Refusal as exc:
                # The partial trace remains in the artifact and cannot be accepted.
                (output/f"{case}.failure.json").write_bytes(q.canonical(
                    {"index":i,"reason":str(exc)[:4096],"command":c["command"]}))
                raise
            end=time.monotonic_ns()
            after=host_snapshot()
            raw["samples"].append({"index":i,"phase":"warmup" if i<b["warmup"] else "measured",
                                   "raw":result,"host_elapsed_ns":end-start,"host_before":before,
                                   "host_after":after,"guest_thermal":guest_thermal(shell)})
            # Preserve every completed raw observation even when the benchmark later fails.
            path.write_bytes(q.canonical(raw))
        row=recompute(c,guest,installed,raw)
        (output/f"{case}.performance.json").write_bytes(q.canonical(row))


def verify(root,commit,review,emulator_receipt,payload,*,require_pass=True):
    q.verify(review,emulator_receipt)
    q.require(set(payload)==set().union(*(members(c) for c in CASES)), "wrong benchmark evidence roster")
    results={}
    for case in CASES:
        c=contract(root,commit,case,review)
        raw=s.strict_json(payload[f"{case}.samples.json"])
        row=recompute(c,emulator_receipt["guest"],emulator_receipt["installed"],raw)
        q.require(row==s.strict_json(payload[f"{case}.performance.json"]),"benchmark summary tampered")
        results[case]={**row,"receipt_sha256":q.digest(q.canonical(row))}
    if require_pass:
        q.require(all(row["metrics"]["status"]=="passed" for row in results.values()),"performance budget failed")
    return results


def compare(current, original, *, age_seconds, history_clear):
    """Decision only, not permission to omit work. Unknown or failed beats old PASS."""
    q.require(type(history_clear) is bool and type(age_seconds) is int and age_seconds>=0,
              "invalid history context")
    if not history_clear:
        return "FRESH_REQUIRED_INTERVENING_OUTCOME"
    if original["metrics"]["status"]!="passed":
        return "FRESH_REQUIRED_ORIGIN_FAILED"
    if age_seconds>current["freshness_seconds"]:
        return "FRESH_REQUIRED_EXPIRED"
    if current["contract_sha256"]!=original["contract_sha256"]:
        return "FRESH_REQUIRED_INPUT_CHANGED"
    env=current["environment"]; old=original["environment"]
    if not env.get("comparable") or not old.get("comparable") or env!=old:
        return "FRESH_REQUIRED_ENVIRONMENT"
    return "COMPATIBLE_CANDIDATE"
