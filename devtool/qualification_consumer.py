"""QRE35: versioned consumer workflow adapter, exact roster and provider closure.

The reviewed consumer owns impact classification and test-result verification.
This module owns the common scheduling projection and independently observes
the realized job roster. No candidate-provided verdict authorizes reuse.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

from . import qualification_history_adoption as history
from . import partial_rerun_artifacts as transfers
from . import qualification_trust as trust
from . import source_reuse as s
from .github_actions import GitHubActionsClient, resolve_token, resolve_repository

SCHEMA="devtool.consumer-qualification.v1"
POLICY="config/devtool-consumer-qualification.json"
PLAN="devtool.consumer-schedule.v1"
RESULT="devtool.consumer-observation.v1"
IDENT=re.compile(r"[a-zA-Z0-9_.-]{1,100}\Z")
MAX_BYTES=8*1024*1024


class Refusal(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Refusal(reason)


def canonical(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()


def digest(value):
    return s.digest(canonical(value))


def safe_file(path):
    path=Path(path)
    require(path.is_file() and not path.is_symlink() and path.stat().st_size<=MAX_BYTES,"UNSAFE_EVIDENCE_FILE")
    return s.strict_json(path.read_bytes())


def roster(value):
    require(type(value) is list and len(value)<=200 and all(type(v) is str and 0<len(v)<=240 and
              not any(ord(c)<32 for c in v) for v in value) and len(set(value))==len(value),"INVALID_ROSTER")
    return value


def topological(graph):
    pending={k:set(v) for k,v in graph.items()}; waves=[]; seen=set()
    require(all(v<=pending.keys() and k not in v for k,v in pending.items()),"UNKNOWN_PREREQUISITE")
    while pending:
        ready=sorted(k for k,v in pending.items() if v<=seen)
        require(ready,"CROSS_REPOSITORY_CYCLE")
        waves.append(ready); seen.update(ready)
        for k in ready: del pending[k]
    return waves


def policy(raw):
    p=s.strict_json(raw)
    fields={"schema","repository","repository_id","base_branch","workflow","inputs","native","gates","matrix",
            "deferred","selection","always_jobs","always_steps","aggregate","aggregate_job_id","capabilities","artifact_families"}
    require(type(p) is dict and set(p)==fields and p["schema"]==SCHEMA and s.match(s.SLUG,p["repository"])
            and s.positive(p["repository_id"]) and s.match(s.BRANCH,p["base_branch"]),"INVALID_ENROLLMENT")
    wf=p["workflow"]
    require(type(wf) is dict and set(wf)=={"id","path","name"} and s.positive(wf["id"]) and
            s.match(s.WORKFLOW,wf["path"]) and s.text(wf["name"]),"INVALID_WORKFLOW")
    require(type(p["inputs"]) is list and len(p["inputs"])<=128 and wf["path"] in p["inputs"] and
            all(transfers.path_ok(v) for v in p["inputs"]) and len(set(p["inputs"]))==len(p["inputs"]),"INVALID_INPUT_CLOSURE")
    native=p["native"]
    require(type(native) is dict and set(native)=={"schema","command","receipt_schema"} and
            s.text(native["schema"]) and s.text(native["receipt_schema"]) and type(native["command"]) is list and
            all(type(v) is str and 0<len(v)<=300 and not any(ord(c)<32 for c in v) for v in native["command"]),
            "INVALID_NATIVE_INTERFACE")
    require(not native["command"] or (native["command"][0]=="python" and len(native["command"])>2 and
             transfers.path_ok(native["command"][1]) and any(native["command"][1]==x or native["command"][1].startswith(x+"/")
                                                          for x in p["inputs"])),"UNREVIEWED_NATIVE_COMMAND")
    gates=p["gates"]
    require(type(gates) is dict and 0<len(gates)<=40 and all(IDENT.fullmatch(k) for k in gates),"INVALID_GATES")
    for gate,row in gates.items():
        require(type(row) is dict and {"needs","jobs","skipped","steps"}<=set(row)<={"needs","jobs","skipped","steps","active_skipped"} and
                type(row["steps"]) is dict,"INVALID_GATE")
        roster(row["needs"]); roster(row["jobs"]); roster(row["skipped"]); roster(row.get("active_skipped",[]))
        require(set(row["steps"])<=set(row["jobs"]),"UNREVIEWED_STEP_JOB")
        for steps in row["steps"].values(): roster(steps)
    topological({k:v["needs"] for k,v in gates.items()})
    m=p["matrix"]
    if m is not None:
        require(type(m) is dict and set(m)=={"gate","field","cases","priority","phases","steps"} and m["gate"] in gates
                and IDENT.fullmatch(m["field"]) and type(m["cases"]) is dict and 0<len(m["cases"])<=30 and
                all(IDENT.fullmatch(k) and type(v) is int and 1<=v<=100 for k,v in m["cases"].items())
                and set(roster(m["priority"]))<=m["cases"].keys(),"INVALID_MATRIX")
        require(set(m["phases"])=={"priority","remaining"},"INVALID_PHASES")
        for phase in m["phases"].values():
            require(set(phase)=={"template","jobs","skipped","inactive"} and phase["template"].count("{case}")==1,
                    "INVALID_MATRIX_PHASE")
            for k in ("jobs","skipped","inactive"): roster(phase[k])
        roster(m["steps"])
    d=p["deferred"]
    require(d is None or (set(d)=={"gate","field","value","events"} and d["gate"] in gates and
                          IDENT.fullmatch(d["field"]) and s.text(d["value"]) and
                          set(roster(d["events"]))<={"push","pull_request"}),"INVALID_DEFERRED_SCOPE")
    require(type(p["selection"]) is dict and all(IDENT.fullmatch(k) and all(IDENT.fullmatch(v) for v in roster(values))
            for k,values in p["selection"].items()),"INVALID_SELECTION")
    roster(p["always_jobs"]); roster(p["capabilities"])
    require(type(p["always_steps"]) is dict and set(p["always_steps"])<=set(p["always_jobs"]),"INVALID_ALWAYS_STEPS")
    for steps in p["always_steps"].values(): roster(steps)
    require((p["aggregate"] in p["always_jobs"] or any(p["aggregate"] in g["jobs"] for g in gates.values()))
            and IDENT.fullmatch(p["aggregate_job_id"]) and type(p["artifact_families"]) is list,"INVALID_AGGREGATE")
    for row in p["artifact_families"]:
        require(type(row) is dict and set(row)=={"family","gate","transfer"} and s.text(row["family"]) and
                row["gate"] in gates and (row["transfer"] is None or IDENT.fullmatch(row["transfer"])),"INVALID_ARTIFACT_FAMILY")
    return p


def git(root,*args):
    return s.git_bytes(root,*args,offline=True).decode().strip()


def context(root,client,p,base,head,event,run,attempt):
    require(s.match(s.SHA,base) and s.match(s.SHA,head) and s.positive(run) and s.positive(attempt)
            and event in ("push","pull_request","workflow_dispatch"),"INVALID_SOURCE")
    require(resolve_repository("",root).casefold()==p["repository"].casefold(),"WRONG_REPOSITORY")
    require(s.repository_matches(client.repository(p["repository"]),p),"WRONG_REPOSITORY")
    require(git(root,"rev-parse","HEAD")==head and not git(root,"status","--porcelain","--untracked-files=no"),
            "CHECKOUT_DRIFT")
    require(git(root,"merge-base",base,head)==base,"DIVERGENT_BASE")
    base_tree,source_tree=(git(root,"rev-parse",c+"^{tree}") for c in (base,head))
    for commit,tree in ((base,base_tree),(head,source_tree)):
        actual,parents=s.commit_identity(client,p,commit)
        require(actual==tree and parents==git(root,"show","-s","--format=%P",commit).split(),"SOURCE_IDENTITY_CHANGED")
    ref=client._get(f"/repos/{p['repository']}/git/ref/heads/{quote(p['base_branch'],safe='/')}")
    require(ref.get("ref")=="refs/heads/"+p["base_branch"] and ref.get("object",{}).get("sha")==
            (base if event=="pull_request" else head),"BASE_REF_CHANGED")
    if event=="push":
        require(base in git(root,"rev-list","--first-parent","--max-count=200",head).splitlines(),
                "BASE_NOT_IN_REVIEWED_LINEAGE")
    result={"repository":p["repository"],"repository_id":p["repository_id"],"source_sha":head,
            "source_tree":source_tree,"base_sha":base,"event":event,"run_id":run,"run_attempt":attempt}
    return result


def enrollment(root,client,base,head,event,run,attempt):
    root=Path(root).resolve(strict=True)
    require(not Path(__file__).resolve().is_relative_to(root),"INDEPENDENT_RUNTIME_REQUIRED")
    raw=s.blob(root,base,POLICY)
    require(raw is not None and s.blob(root,head,POLICY)==raw,"PRIOR_BASE_ENROLLMENT_REQUIRED")
    p=policy(raw); ctx=context(root,client,p,base,head,event,run,attempt)
    # Pin whole producer/reusable workflow directories where necessary, rather
    # than guessing dynamically imported Python dependencies.
    for path in p["inputs"]:
        old=git(root,"rev-parse",base+":"+path)
        require(old==git(root,"rev-parse",head+":"+path),"REVIEWED_INPUT_CHANGED")
    reviewed=trust.reviewed_source(root,base,head,p["repository_id"])
    trust.guard(p["repository_id"],base,head,ctx["source_tree"],s.digest(raw),
                {"run_id":run,"run_attempt":attempt},reviewed=reviewed)
    workflow=client.workflow(p["repository"],str(p["workflow"]["id"]))
    require(workflow.get("id")==p["workflow"]["id"] and workflow.get("name")==p["workflow"]["name"]
            and workflow.get("path")==p["workflow"]["path"] and workflow.get("state")=="active","WORKFLOW_CHANGED")
    return p,ctx,s.digest(raw)


def schedule(p,ctx,native):
    """Actual output projection for a reviewed native plan, not historical skip authority."""
    require(type(native) is dict and native.get("schema")==p["native"]["schema"] and
            all(native.get(k)==ctx[k] for k in ("repository","source_sha","source_tree","base_sha","event"))
            and str(native.get("run_id"))==str(ctx["run_id"]) and
            str(native.get("run_attempt"))==str(ctx["run_attempt"]),"NATIVE_PLAN_IDENTITY_CHANGED")
    require(native.get("plan_sha256")==digest({k:v for k,v in native.items() if k!="plan_sha256"}),
            "NATIVE_PLAN_DIGEST_CHANGED")
    require(all(native.get(k,False) is False for k in ("physical_device_qualified","release_qualified","visual_approved")),
            "NATIVE_PLAN_OVERCLAIM")
    gates=native.get("gates")
    require(type(gates) is dict and set(gates)==set(p["gates"]),"NATIVE_GATE_ROSTER_CHANGED")
    needed={}
    for k,v in gates.items():
        require(type(v) is dict and type(v.get("required")) is bool,"INVALID_NATIVE_GATE")
        needed[k]=v["required"]
    deferred=set(); d=p["deferred"]
    if d and d["field"] in native:
        require(native[d["field"]]==d["value"] and ctx["event"] in d["events"] and needed[d["gate"]],
                "UNREVIEWED_DEFERRAL")
        deferred.add(d["gate"])
    fresh={k for k,v in needed.items() if v and k not in deferred}
    for k in fresh:
        require(set(p["gates"][k]["needs"])<=fresh,"REQUIRED_PREREQUISITE_NOT_EXECUTED")
    expected={}; mandatory={}
    def insert(names,status,steps=None):
        for name in names:
            require(name not in expected,"DUPLICATE_PROVIDER_JOB")
            expected[name]=status
            if steps: mandatory[name]=steps
    for k,row in p["gates"].items():
        if p["matrix"] and p["matrix"]["gate"]==k: continue
        if k in fresh:
            for job in row["jobs"]: insert([job],"success",row["steps"].get(job))
            insert(row.get("active_skipped",[]),"skipped")
        else: insert(row["skipped"],"skipped")
    outputs={k:str(k in fresh).lower() for k in needed}
    selected=[]
    m=p["matrix"]
    if m:
        selected=roster(native.get(m["field"]))
        require(set(selected)<=m["cases"].keys() and bool(selected)==needed[m["gate"]],"INVALID_ADAPTIVE_SELECTION")
        priority=[c for c in selected if c in m["priority"] and m["gate"] in fresh]
        remaining=[c for c in selected if c not in m["priority"] and m["gate"] in fresh]
        def matrix(xs): return json.dumps([{"case":c,"api":m["cases"][c]} for c in xs],separators=(",",":"))
        outputs.update({m["field"]:matrix(selected),m["gate"]+"_priority":str(bool(priority)).lower(),
                        m["gate"]+"_priority_cases":matrix(priority),m["gate"]+"_remaining_cases":matrix(remaining)})
        # A phase may have all its work in the other phase.
        for key,cases in (("priority",priority),("remaining",remaining)):
            phase=m["phases"][key]
            if cases:
                insert(phase["jobs"],"success"); insert(phase["skipped"],"skipped")
                for case in cases: insert([phase["template"].replace("{case}",case)],"success",m["steps"])
            else:
                # A selected priority-only graph still invokes the consumer's
                # remaining wrapper on HookLab. Its empty matrix provider
                # labels require independently observed enrollment.
                if key=="remaining" and priority and m["gate"] in fresh:
                    raise Refusal("UNREVIEWED_EMPTY_PHASE")
                insert(phase["inactive"],"skipped")
    for field,allowed in p["selection"].items():
        values=roster(native.get(field))
        require(set(values)<=set(allowed),"UNKNOWN_NATIVE_SELECTION")
        outputs[field]=",".join(values)
    for job in p["always_jobs"]: insert([job],"success",p["always_steps"].get(job))
    result={"schema":PLAN,**ctx,"native_plan_sha256":native["plan_sha256"],
            "enrollment_sha256":digest(p),"adapter_sha256":s.digest(Path(__file__).read_bytes()),"fresh":sorted(fresh),
            "deferred":sorted(deferred),"not_applicable":sorted(k for k in needed if not needed[k]),
            "selected_cases":selected,"outputs":outputs,"jobs":expected,"mandatory_steps":mandatory,
            "qualification_omission":False,"release_qualified":False,"physical_device_qualified":False}
    return {**result,"schedule_sha256":digest(result)}


def roster_jobs(rows,scheduled,*,in_run=False,aggregate=None):
    require(type(rows) is list and 0<len(rows)<=200,"INCOMPLETE_PROVIDER_JOBS")
    jobs={}
    for row in rows:
        name=row.get("name")
        require(name not in jobs and s.positive(row.get("id")),"DUPLICATE_PROVIDER_JOB")
        jobs[name]=row
    require(set(jobs)==set(scheduled["jobs"]),"PROVIDER_JOB_ROSTER_CHANGED")
    require(len({r["id"] for r in rows})==len(rows),"DUPLICATE_PROVIDER_ID")
    for name,expected in scheduled["jobs"].items():
        row=jobs[name]
        if in_run and name==aggregate:
            require(row.get("status")=="in_progress" and row.get("conclusion") is None,"AGGREGATE_NOT_RUNNING")
        else:
            require(row.get("status")=="completed" and row.get("conclusion")==expected,"REQUIRED_JOB_OUTCOME_CHANGED:"+name)
        for step in scheduled["mandatory_steps"].get(name,[]):
            matching=[r for r in row.get("steps",[]) if r.get("name")==step]
            require(len(matching)==1 and matching[0].get("status")=="completed" and
                    matching[0].get("conclusion")=="success","REQUIRED_STEP_NOT_SUCCESSFUL:"+step)
    return {name:{"id":r["id"],"conclusion":r["conclusion"]} for name,r in sorted(jobs.items())}


def provider_jobs(rows,scheduled,*,in_run=False,aggregate=None):
    require(type(rows) is list and all(type(row) is dict and row.get("head_sha")==scheduled["source_sha"] and
                type(row.get("run_id")) is int and row.get("run_id")==scheduled["run_id"] and
                type(row.get("run_attempt")) is int and row.get("run_attempt")==scheduled["run_attempt"] for row in rows),"PROVIDER_JOB_IDENTITY_CHANGED")
    return roster_jobs(rows,scheduled,in_run=in_run,aggregate=aggregate)


def observe(client,p,scheduled,*,in_run=False):
    slug=p["repository"]; rid=scheduled["run_id"]; attempt=scheduled["run_attempt"]
    def binding(r):
        require(r.get("id")==rid and r.get("run_attempt")==attempt and
                r.get("head_sha")==scheduled["source_sha"] and r.get("workflow_id")==p["workflow"]["id"] and
                r.get("path","").split("@",1)[0]==p["workflow"]["path"] and r.get("name")==p["workflow"]["name"] and
                r.get("event")==scheduled["event"] and s.repository_matches(r.get("repository"),p) and
                s.repository_matches(r.get("head_repository"),p) and
                (r.get("status"),r.get("conclusion"))==(("in_progress",None) if in_run else ("completed","success")),
                "PROVIDER_RUN_IDENTITY_CHANGED")
        if scheduled["event"]=="pull_request":
            prs=r.get("pull_requests")
            require(type(prs) is list and len(prs)==1 and prs[0].get("head",{}).get("sha")==scheduled["source_sha"] and
                    prs[0].get("base",{}).get("sha")==scheduled["base_sha"] and
                    prs[0].get("base",{}).get("ref")==p["base_branch"],"PROVIDER_PR_IDENTITY_CHANGED")
        elif scheduled["event"]=="push":
            require(r.get("head_branch")==p["base_branch"],"PROVIDER_BRANCH_CHANGED")
        return {k:r.get(k) for k in ("id","run_attempt","head_sha","workflow_id","path","name","event","status","conclusion")}
    before=binding(client.get_run(slug,rid))
    require(binding(client.get_run_attempt(slug,rid,attempt))==before,"PROVIDER_ATTEMPT_CHANGED")
    rows=client.run_attempt_jobs(slug,rid,attempt)
    checked=provider_jobs(rows,scheduled,in_run=in_run,aggregate=p["aggregate"])
    require(binding(client.get_run(slug,rid))==before and binding(client.get_run_attempt(slug,rid,attempt))==before and
            client.run_attempt_jobs(slug,rid,attempt)==rows,"PROVIDER_INVENTORY_CHANGED")
    trust.guard(p["repository_id"],{"run_id":rid,"run_attempt":attempt},scheduled)
    return {"schema":RESULT,"schedule_sha256":scheduled["schedule_sha256"],"jobs":checked,
            "status":"HOSTED_REQUIRED_JOBS_OBSERVED" if not scheduled["deferred"] else "EXTERNAL_GATES_PENDING",
            "deferred":scheduled["deferred"],"qualification_conferred":False,"release_qualified":False}


def verify_consumer_receipt(p,scheduled,receipt):
    """Keep native test authority, independently bind its exact aggregate and scopes."""
    require(type(receipt) is dict and receipt.get("schema")==p["native"]["receipt_schema"] and
            all(receipt.get(k)==scheduled[k] for k in ("repository","source_sha","source_tree","base_sha")) and
            str(receipt.get("run_id"))==str(scheduled["run_id"]) and
            str(receipt.get("run_attempt"))==str(scheduled["run_attempt"]) and
            receipt.get("plan_sha256")==scheduled["native_plan_sha256"],"CONSUMER_RECEIPT_IDENTITY_CHANGED")
    require(all(receipt.get(k,False) is False for k in ("physical_device_qualified","release_qualified","visual_approved")),
            "CONSUMER_RECEIPT_OVERCLAIM")
    rows=receipt.get("gates")
    require(type(rows) is dict and set(rows)==set(p["gates"]),"CONSUMER_RECEIPT_ROSTER_CHANGED")
    for key,row in rows.items():
        expected=("PASS","success") if key in scheduled["fresh"] else (
                  ("DEFERRED_MANUAL","skipped") if key in scheduled["deferred"] else ("NOT_APPLICABLE","skipped"))
        require((row.get("verdict"),row.get("job_result"))==expected,"CONSUMER_GATE_OUTCOME_CHANGED:"+key)
    if p["matrix"]:
        require(receipt.get(p["matrix"]["field"])==scheduled["selected_cases"],"CONSUMER_MATRIX_ROSTER_CHANGED")
    return {"native_receipt_sha256":digest(receipt),"deferred":scheduled["deferred"],"native_test_verifier_retained":True}


def native_plan(root,p,ctx,output):
    command=p["native"]["command"]
    if not command:
        require(p["native"]["schema"]=="devtool.consumer-static-plan.v1" and p["matrix"] is None and
                not p["selection"] and p["deferred"] is None,"NATIVE_PLAN_COMMAND_UNAVAILABLE")
        require(not output.exists() and not output.is_relative_to(root),"UNSAFE_PLAN_PATH")
        native={"schema":p["native"]["schema"],**{k:v for k,v in ctx.items() if k!="repository_id"},
                "gates":{key:{"required":True} for key in p["gates"]}}
        native["plan_sha256"]=digest(native);output.write_bytes(canonical(native));return native
    values={"@HEAD":ctx["source_sha"],"@BASE":ctx["base_sha"],"@EVENT":ctx["event"],
            "@RUN":str(ctx["run_id"]),"@ATTEMPT":str(ctx["run_attempt"]),"@PLAN":str(output)}
    argv=[sys.executable,"-B"]+[values.get(v,v) for v in command[1:]]
    require(not output.exists() and not output.is_relative_to(root),"UNSAFE_PLAN_PATH")
    # No shell, no provider token available to the impact producer: history is
    # independently acquired through the native APIs below, never from stdout.
    env={k:v for k,v in os.environ.items() if k not in ("GH_TOKEN","GITHUB_TOKEN")}
    # The CLI's stdout is a machine-readable receipt. Native planner progress
    # must never become a prefix in the JSON observation artifact.
    subprocess.run(argv,cwd=root,env=env,check=True,timeout=120,stdout=sys.stderr)
    return safe_file(output)


def linked_waves(nodes):
    """Cross-repo prerequisites are exact repo/commit/tree plus gate scope."""
    graph={}; index={}; slugs={}; ids={}
    require(type(nodes) is list and 0<len(nodes)<=128,"INVALID_CONSUMER_GRAPH")
    for node in nodes:
        require(set(node)=={"repository","repository_id","source","tree","milestone","gate","needs"} and
                s.match(s.SLUG,node["repository"]) and s.positive(node["repository_id"]) and
                s.match(s.SHA,node["source"]) and s.match(s.SHA,node["tree"]) and
                IDENT.fullmatch(node["milestone"]) and IDENT.fullmatch(node["gate"]),"INVALID_CONSUMER_NODE")
        rid,slug=node["repository_id"],node["repository"]
        require(slugs.setdefault(slug,rid)==rid and ids.setdefault(rid,slug)==slug,"REPOSITORY_IDENTITY_CONFLICT")
        key=(rid,node["source"],node["tree"],node["milestone"],node["gate"])
        require(key not in index,"DUPLICATE_CONSUMER_NODE")
        index[key]=node; graph[key]=[tuple(x) for x in node["needs"]]
    require(all(len(v)==len(set(v)) for v in graph.values()),"DUPLICATE_PREREQUISITE")
    return [[index[k] for k in wave] for wave in topological(graph)]


def affected_consumers(previous,current):
    """Independent repo workstreams; a prerequisite change invalidates its consumers only."""
    linked_waves(previous); waves=linked_waves(current)
    def stable(n): return (n["repository_id"],n["milestone"],n["gate"])
    old={stable(n):n for n in previous}; now={stable(n):n for n in current}
    require(len(old)==len(previous) and len(now)==len(current),"AMBIGUOUS_CONSUMER_LINEAGE")
    changed=set(); by_exact={(n["repository_id"],n["source"],n["tree"],n["milestone"],n["gate"]):stable(n) for n in current}
    for wave in waves:
        for n in wave:
            key=stable(n)
            if old.get(key)!=n or any(by_exact[tuple(d)] in changed for d in n["needs"]):
                changed.add(key)
    return {"affected":[list(v) for v in sorted(changed)],"unaffected":[list(v) for v in sorted(now.keys()-changed)],
            "removed":[list(v) for v in sorted(old.keys()-now.keys())],"automatic_push":False}


def historical_candidates(root,client,store,selection):
    """QRE34 authenticated direct-origin discovery, still no automatic omission."""
    return history.plan(root,client,store,selection)


def acquire_inherited(root,client,**options):
    """Use QRE19's prior-reviewed transfer contract and atomic materialization."""
    return transfers.acquire(root,client,**options)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("schedule","observe"))
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("--base",required=True); parser.add_argument("--head",required=True)
    parser.add_argument("--event",required=True); parser.add_argument("--run",type=int,required=True)
    parser.add_argument("--attempt",type=int,required=True)
    parser.add_argument("--plan",type=Path,required=True); parser.add_argument("--schedule",type=Path,required=True)
    parser.add_argument("--github-output",type=Path); parser.add_argument("--in-run",action="store_true")
    parser.add_argument("--receipt",type=Path)
    args=parser.parse_args(argv)
    try:
        root=args.root.resolve(strict=True); token,_=resolve_token(); client=GitHubActionsClient(token)
        p,ctx,pin=enrollment(root,client,args.base,args.head,args.event,args.run,args.attempt)
        if args.mode=="schedule":
            native=native_plan(root,p,ctx,args.plan.resolve())
            result=schedule(p,ctx,native)
            require(enrollment(root,client,args.base,args.head,args.event,args.run,args.attempt)==(p,ctx,pin),
                    "ENROLLMENT_CHANGED")
            require(not args.schedule.exists() and not args.schedule.resolve().is_relative_to(root),"UNSAFE_SCHEDULE_PATH")
            args.schedule.write_bytes(canonical(result))
            if args.github_output:
                with args.github_output.open("a") as out:
                    for key,value in result["outputs"].items(): out.write(key+"="+value+"\n")
            print(canonical(result).decode())
        else:
            if args.in_run:
                require(os.environ.get("GITHUB_ACTIONS")=="true" and os.environ.get("GITHUB_REPOSITORY")==p["repository"]
                        and os.environ.get("GITHUB_RUN_ID")==str(args.run) and os.environ.get("GITHUB_RUN_ATTEMPT")==str(args.attempt)
                        and os.environ.get("GITHUB_JOB")==p["aggregate_job_id"],
                        "NOT_DESIGNATED_HOSTED_RUN")
            import tempfile
            native=safe_file(args.plan)
            with tempfile.TemporaryDirectory(prefix="devtool-consumer-recompute-") as directory:
                recomputed=native_plan(root,p,ctx,Path(directory)/"plan.json")
            require(native==recomputed,"NATIVE_PLAN_RECOMPUTATION_CHANGED")
            result=schedule(p,ctx,native)
            require(safe_file(args.schedule)==result,"SCHEDULE_CHANGED")
            report=observe(client,p,result,in_run=args.in_run)
            if p["native"]["command"]:
                require(args.receipt is not None,"NATIVE_RECEIPT_REQUIRED")
                report["native_receipt"]=verify_consumer_receipt(p,result,safe_file(args.receipt))
            require(enrollment(root,client,args.base,args.head,args.event,args.run,args.attempt)==(p,ctx,pin),"ENROLLMENT_CHANGED")
            print(canonical(report).decode())
        return 0
    except (Refusal,*s.ERRORS,subprocess.SubprocessError,OSError,KeyError,TypeError) as exc:
        print("CONSUMER_REFUSED",str(exc),file=sys.stderr)
        return 4 if str(exc)=="UNREVIEWED_EMPTY_PHASE" else 2


if __name__=="__main__":
    raise SystemExit(main())
