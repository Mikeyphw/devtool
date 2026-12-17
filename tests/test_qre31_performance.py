import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devtool import qualification_emulator as q
from devtool import qualification_emulator_hosted as hosted
from devtool import qualification_performance as p
from test_qre29_emulator import records

ROOT=Path(__file__).resolve().parents[1]


def budget(case="ready"):
    return p.budget((ROOT/p.budget_path(case)).read_bytes(),case)


def contract(case="ready"):
    return {"case":case,"api":29,"budget":budget(case),"command":p.argv(case)}


def raw(ms=350):
    return f"Starting: Intent\nStatus: ok\nLaunchState: COLD\nActivity: {p.ACTIVITY}\nTotalTime: {ms}\nWaitTime: {ms+12}\nComplete"


def host():
    return {"os":"Linux","arch":"x86_64","kernel":"test","runner_image":"image-v1",
            "cpu_sha256":"a"*64,"cpu_policy_sha256":"b"*64,"affinity":4,"cpu_quota":"400000 100000",
            "load_per_cpu_milli":200,"thermal":{"thermal_zone0":{"type":"CPU","millidegrees":45000}}}


def trace(c,guest,installed):
    b=c["budget"]
    return {"schema":p.SCHEMA,"case":c["case"],"boot_id":guest["boot_id"],"installed":installed,
            "command":c["command"],"samples":[
                {"index":i,"phase":"warmup" if i<b["warmup"] else "measured","raw":raw(350+i),
                 "host_elapsed_ns":1_000_000_000,"host_before":host(),"host_after":host(),
                 "guest_thermal":{"raw":"Thermal Status: 0\nTemperature{mValue=30.0}","error":None}}
                for i in range(b["warmup"]+b["samples"])]}


class PerformanceTests(unittest.TestCase):
    def test_hard_max_regression_204(self):
        # HookLab apps-recreate incident: median success must not hide 903.8ms.
        b=budget(); b.update(median_ceiling=700000,hard_ceiling=800000,spread_ceiling=800000)
        result=p.evaluate([400000,450000,500000,520000,530000,600000,903800],b)
        self.assertTrue(result["checks"]["median"])
        self.assertFalse(result["checks"]["hard_ceiling"])
        self.assertEqual(result["maximum"],903800)
        self.assertEqual(result["status"],"failed")

    def test_missing_units_outlier_and_bool(self):
        b=budget()
        for samples in ([1]*6,[1]*8,[1]*6+[True],[1]*6+[0],[1]*6+[1.5]):
            with self.subTest(samples=samples),self.assertRaises(q.Refusal):
                p.evaluate(samples,b)
        b["unit"]="ms"
        with self.assertRaises(q.Refusal): p.budget(q.canonical(b),"ready")

    def test_parse_native(self):
        self.assertEqual(p.sample_us(raw(350)),350000)
        self.assertEqual(p.sample_us(raw(350).replace("LaunchState: COLD\n","")),350000)
        for altered in (raw().replace("COLD","HOT"),raw().replace("Status: ok","Status: timeout"),
                        raw().replace("TotalTime: 350","TotalTime: 350.0"),raw()+"\nTotalTime: 1",
                        raw().replace("TotalTime: 350","WaitTime: 350"),raw()+"\nWarning: not launched"):
            with self.assertRaises(q.Refusal): p.sample_us(altered)

    def test_trace_authentication(self):
        r,e=records(); c=contract(); base=trace(c,e["guest"],e["installed"])
        row=p.recompute(c,e["guest"],e["installed"],base)
        self.assertEqual(row["metrics"]["status"],"passed")
        self.assertTrue(row["environment"]["comparable"])
        for path,value in (("index",8),("phase","measured"),("host_elapsed_ns",10),("raw",raw(0))):
            changed=copy.deepcopy(base);changed["samples"][0][path]=value
            with self.assertRaises(q.Refusal): p.recompute(c,e["guest"],e["installed"],changed)
        for path,value in (("case","complete"),("boot_id","unknown"),("installed",{}),("command",[]),
                           ("samples",base["samples"][:-1])):
            changed=copy.deepcopy(base);changed[path]=value
            with self.assertRaises(q.Refusal): p.recompute(c,e["guest"],e["installed"],changed)

    def test_environment_fail_closed(self):
        r,e=records(); c=contract(); base=trace(c,e["guest"],e["installed"])
        for field,value,status in (("runner_image","different","failed"),("load_per_cpu_milli",1001,"failed"),
                                   ("thermal",None,"passed"),("cpu_policy_sha256",None,"failed"),
                                   ("thermal",{"zone":{"type":"CPU","millidegrees":90000}},"failed")):
            changed=copy.deepcopy(base)
            changed["samples"][1]["host_after"][field]=value
            row=p.recompute(c,e["guest"],e["installed"],changed)
            self.assertFalse(row["environment"]["comparable"])
            self.assertEqual(row["metrics"]["status"],status)
        changed=copy.deepcopy(base)
        changed["samples"][0]["guest_thermal"]["raw"]="Thermal Status: 3"
        row=p.recompute(c,e["guest"],e["installed"],changed)
        self.assertEqual(row["metrics"]["status"],"failed")
        self.assertFalse(row["environment"]["comparable"])

    def test_history_precedence_and_exact_comparability(self):
        r,e=records(); c=contract()
        original=p.recompute(c,e["guest"],e["installed"],trace(c,e["guest"],e["installed"]))
        current={"contract_sha256":original["contract_sha256"],"environment":copy.deepcopy(original["environment"]),
                 "freshness_seconds":86400}
        self.assertEqual(p.compare(current,original,age_seconds=50,history_clear=True),"COMPATIBLE_CANDIDATE")
        self.assertEqual(p.compare(current,original,age_seconds=50,history_clear=False),"FRESH_REQUIRED_INTERVENING_OUTCOME")
        self.assertEqual(p.compare(current,original,age_seconds=86401,history_clear=True),"FRESH_REQUIRED_EXPIRED")
        changed=copy.deepcopy(current); changed["contract_sha256"]="c"*64
        self.assertEqual(p.compare(changed,original,age_seconds=1,history_clear=True),"FRESH_REQUIRED_INPUT_CHANGED")
        for key in ("runner_image","cpu_sha256","cpu_policy_sha256"):
            changed=copy.deepcopy(current); changed["environment"]["host"][key]="different"
            self.assertEqual(p.compare(changed,original,age_seconds=1,history_clear=True),"FRESH_REQUIRED_ENVIRONMENT")
        changed=copy.deepcopy(current);changed["environment"]["thermal_band"]["thermal_zone0"][1]=10
        self.assertEqual(p.compare(changed,original,age_seconds=1,history_clear=True),"FRESH_REQUIRED_ENVIRONMENT")
        original["metrics"]["status"]="failed"
        self.assertEqual(p.compare(current,original,age_seconds=1,history_clear=True),"FRESH_REQUIRED_ORIGIN_FAILED")

    def test_independent_recompute_rejects_tamper_or_failed_budget(self):
        r,e=records(); payload={}
        with patch.object(p,"contract",lambda root,commit,case,review: contract(case)):
            for case in p.CASES:
                c=contract(case); t=trace(c,e["guest"],e["installed"])
                row=p.recompute(c,e["guest"],e["installed"],t)
                payload[f"{case}.samples.json"]=q.canonical(t)
                payload[f"{case}.performance.json"]=q.canonical(row)
            self.assertEqual(set(p.verify(ROOT,"fixture",r,e,payload)),set(p.CASES))
            modified=dict(payload); modified.pop("ready.samples.json")
            with self.assertRaises(q.Refusal): p.verify(ROOT,"fixture",r,e,modified)
            modified=dict(payload); modified["ready.performance.json"]=payload["complete.performance.json"]
            with self.assertRaises(q.Refusal): p.verify(ROOT,"fixture",r,e,modified)
            t=trace(contract(),e["guest"],e["installed"])
            t["samples"][-1]["raw"]=raw(4100);t["samples"][-1]["host_elapsed_ns"]=5_000_000_000
            row=p.recompute(contract(),e["guest"],e["installed"],t)
            modified=dict(payload); modified.update({"ready.samples.json":q.canonical(t),
                                                     "ready.performance.json":q.canonical(row)})
            with self.assertRaises(q.Refusal): p.verify(ROOT,"fixture",r,e,modified)
            self.assertEqual(p.verify(ROOT,"fixture",r,e,modified,require_pass=False)["ready"]["metrics"]["status"],"failed")

    def test_partition_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def git(*args): return subprocess.check_output(["git","-C",tmp,*args]).decode().strip()
            git("init","-q")
            for case in p.CASES:
                path=root/p.budget_path(case);path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes((ROOT/p.budget_path(case)).read_bytes())
            def commit():
                git("add",".");git("-c","user.name=Test","-c","user.email=test@example.invalid","commit","-qm","test")
                return git("rev-parse","HEAD")
            first=commit()
            path=root/p.budget_path("complete")
            changed=budget("complete");changed["hard_ceiling"]-=1;path.write_bytes(q.canonical(changed))
            second=commit()
            self.assertEqual(p.projection(root,first,"ready"),p.projection(root,second,"ready"))
            self.assertNotEqual(p.projection(root,first,"complete"),p.projection(root,second,"complete"))

    def test_lane_separation(self):
        self.assertEqual(hosted.lane(False,True)[1],"QRE31")
        self.assertEqual(hosted.lane(True,False)[1],"QRE30")
        self.assertEqual(hosted.lane()[1],"QRE29")
        with self.assertRaises(q.Refusal): hosted.lane(True,True)

    def test_provider_receipt_reauthentication(self):
        import contextlib
        from zipfile import ZipFile
        slug="Mikeyphw/devtool"; commit="a"*40; tree="b"*40
        workflow=b"reviewed performance workflow"
        source={"commit":commit,"tree":tree,"workflow_sha256":q.digest(workflow)}
        run={"id":7,"run_attempt":1,"head_sha":commit,"workflow_id":4,"path":p.WORKFLOW,
             "status":"completed","conclusion":"success","head_repository":{"id":3},
             "repository":{"id":3},"event":"pull_request"}
        jobs=[]; artifacts=[]; paths={}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def c(root,commit,case,review):
                return {**contract(case),"api":review["api"]}
            for api in q.APIS:
                review,receipt=records()
                review.update(api=api,source=source)
                review["apks"]={role:{"sha256":q.digest(role.encode())} for role in ("app","test")}
                receipt.update(source=source,review_sha256=q.digest(q.canonical(review)),
                               installed={role:review["apks"][role]["sha256"] for role in ("app","test")})
                receipt["guest"]["api"]=str(api)
                payload={"app.apk":b"app","test.apk":b"test","review.json":q.canonical(review),
                         "receipt.json":q.canonical(receipt)}
                for case in p.CASES:
                    cc=c(root,commit,case,review);t=trace(cc,receipt["guest"],receipt["installed"])
                    row=p.recompute(cc,receipt["guest"],receipt["installed"],t)
                    payload[f"{case}.samples.json"]=q.canonical(t)
                    payload[f"{case}.performance.json"]=q.canonical(row)
                name=f"QRE31 API {api}"
                binding={"repository":slug,"repository_id":3,"run_id":7,"attempt":1,"job":"emulator",
                         "job_id":api,"job_name":name,"api":api,"source":source,
                         "members":{n:q.digest(v) for n,v in payload.items()}}
                path=root/f"{api}.zip"
                with ZipFile(path,"w") as archive:
                    for n,v in {**payload,"binding.json":q.canonical(binding)}.items():
                        archive.writestr(n,v)
                paths[api]=path
                artifacts.append({"id":api,"name":f"devtool-qre31-api-{api}-7-1","expired":False,
                                  "created_at":"2026-12-17T10:05:00Z","size_in_bytes":path.stat().st_size,
                                  "digest":"sha256:"+q.file_hash(path),"workflow_run":{"id":7,"head_sha":commit}})
                jobs.append({"id":api,"name":name,"run_attempt":1,"run_id":7,"head_sha":commit,
                             "status":"completed","conclusion":"success","steps":[
                             {"name":step,"status":"completed","conclusion":"success",
                              "started_at":"2026-12-17T10:00:00Z","completed_at":"2026-12-17T10:10:00Z"}
                             for step in hosted.STEPS]})
            jobs.append({"id":88,"name":"QRE31 independent provider observation","run_attempt":1,"run_id":7,
                         "head_sha":commit,"status":"completed","conclusion":"success"})
            class Client:
                def repository(self,slug): return {"id":3,"full_name":slug}
                def workflow(self,slug,name): return {"id":4,"path":p.WORKFLOW}
                def get_run(self,*args): return copy.deepcopy(run)
                def get_run_attempt(self,*args): return copy.deepcopy(run)
                def run_attempt_jobs(self,*args): return copy.deepcopy(jobs)
                def run_artifacts(self,*args): return copy.deepcopy(artifacts)
                def get_artifact(self,slug,aid): return copy.deepcopy(next(a for a in artifacts if a["id"]==aid))
            @contextlib.contextmanager
            def recovered(client,slug,meta,expected):
                path=paths[meta["id"]]
                q.require(q.file_hash(path)==expected,"digest mismatch")
                yield path
            def inspect(sdk,app,test):
                return {"app":{"sha256":q.file_hash(app)},"test":{"sha256":q.file_hash(test)}}
            with patch.object(hosted.reuse,"commit_identity",return_value=(tree,[])), \
                 patch.object(hosted.reuse,"blob",return_value=workflow), \
                 patch.object(q,"command",return_value=tree), \
                 patch.object(hosted,"recovered_proof_archive",recovered), \
                 patch.object(q,"apk_pair",inspect),patch.object(p,"contract",c):
                def observe(): return hosted.observe(root,Client(),slug,commit,7,1,root,performance=True)
                verified=observe()
                self.assertEqual(verified["status"],"HOSTED_EMULATOR_EXECUTED_VERIFIED")
                self.assertEqual(set(verified["configurations"][29]["partitions"]),set(p.CASES))
                for row,key,value in ((run,"conclusion","failure"),(run,"run_attempt",2),
                                      (jobs[0],"conclusion","cancelled"),(jobs[0],"head_sha","c"*40),
                                      (artifacts[0],"digest","sha256:"+"c"*64)):
                    old=row[key];row[key]=value
                    with self.assertRaises(q.Refusal): observe()
                    row[key]=old

    def test_intervening_provider_history_refuses_before_probing(self):
        from devtool import qualification_trust as trust
        slug="Mikeyphw/devtool"; commit="a"*40; current={"commit":commit,"tree":"b"*40}
        class Client:
            def repository(self,slug): return {"id":3,"full_name":slug}
            def workflow(self,slug,name): return {"id":4,"path":p.WORKFLOW}
            def get_run(self,*args): return {"id":7,"run_attempt":1,"run_number":1}
            def _paged(self,*args,**kwargs):
                self.complete=kwargs.get("complete")
                return [{"id":7,"run_number":1,"conclusion":"success"},
                        {"id":8,"run_number":2,"conclusion":"failure"}]
        client=Client()
        with patch.object(q,"source",return_value=current),patch.object(q,"command",return_value=""), \
             patch.object(hosted.reuse,"commit_identity",return_value=(current["tree"],[])), \
             patch.object(trust,"reviewed_source",return_value=()),patch.object(p,"measure_context") as measure:
            result=hosted.assess_performance_history(ROOT,client,slug,commit,7,1,ROOT,
                                                     {api:(None,None) for api in q.APIS},base=commit)
            self.assertEqual(result["status"],"FRESH_REQUIRED_INTERVENING_OUTCOME")
            self.assertTrue(client.complete)
            measure.assert_not_called()
