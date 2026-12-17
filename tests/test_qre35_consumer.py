import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devtool import qualification_consumer as c
from devtool import qualification_performance as performance

ROOT=Path(__file__).resolve().parents[1]


def policy(name="hooklab"):
    return c.policy((ROOT/"tools/qre35/pilots"/(name+".json")).read_bytes())


def context(p,event="push"):
    return {"repository":p["repository"],"repository_id":p["repository_id"],"source_sha":"a"*40,
            "source_tree":"b"*40,"base_sha":"c"*40,"event":event,"run_id":123,"run_attempt":1}


def plan(p,ctx,*,selected=None,defer=True):
    native={"schema":p["native"]["schema"],**{k:v for k,v in ctx.items() if k!="repository_id"},
            "gates":{k:{"required":k!="functional"} for k in p["gates"]}}
    if p["matrix"]:native["adaptive_cases"]=list(p["matrix"]["cases"] if selected is None else selected)
    if p["deferred"] and defer:native["ci24_execution"]="manual-deferred"
    for k in p["selection"]:native[k]=[]
    native["plan_sha256"]=c.digest(native)
    return native


def rehash(native):
    native["plan_sha256"]=c.digest({k:v for k,v in native.items() if k!="plan_sha256"})


def jobs(scheduled):
    return [{"id":i+1,"name":name,"head_sha":scheduled["source_sha"],"run_id":scheduled["run_id"],
             "run_attempt":scheduled["run_attempt"],"status":"completed","conclusion":outcome,
             "steps":[{"name":s,"status":"completed","conclusion":"success"}
                      for s in scheduled["mandatory_steps"].get(name,[])]}
            for i,(name,outcome) in enumerate(scheduled["jobs"].items())]


def receipt(p,s):
    return {"schema":p["native"]["receipt_schema"],**{k:s[k] for k in ("repository","source_sha","source_tree",
            "base_sha","run_id","run_attempt")},"plan_sha256":s["native_plan_sha256"],
            "adaptive_cases":s["selected_cases"],"gates":{k:{"verdict":"PASS","job_result":"success"} if k in s["fresh"]
            else {"verdict":"DEFERRED_MANUAL" if k in s["deferred"] else "NOT_APPLICABLE","job_result":"skipped"}
            for k in p["gates"]}}


class ConsumerTests(unittest.TestCase):
    def test_dynamic_real_shape(self):
        p=policy();ctx=context(p);native=plan(p,ctx);s=c.schedule(p,ctx,native)
        self.assertEqual(len(s["selected_cases"]),7)
        self.assertEqual(s["deferred"],["ci24"])
        self.assertEqual(len(s["jobs"]),24)
        self.assertEqual(s["outputs"]["ci24"],"false")
        self.assertEqual(len(json.loads(s["outputs"]["adaptive_priority_cases"])),2)
        self.assertEqual(len(json.loads(s["outputs"]["adaptive_remaining_cases"])),5)
        self.assertFalse(s["qualification_omission"])
        self.assertEqual(len(c.provider_jobs(jobs(s),s)),24)
        self.assertTrue(c.verify_consumer_receipt(p,s,receipt(p,s))["native_test_verifier_retained"])

    def test_affected_adaptive_partition(self):
        p=policy();ctx=context(p);s=c.schedule(p,ctx,plan(p,ctx,selected=["api36-390"]))
        self.assertEqual(json.loads(s["outputs"]["adaptive_remaining_cases"]),[{"case":"api36-390","api":36}])
        self.assertEqual(s["jobs"]["adaptive_priority"],"skipped")
        self.assertNotIn("adaptive / Adaptive UI / api36-393",s["jobs"])

    def test_full_ci24(self):
        p=policy();ctx=context(p,"workflow_dispatch");s=c.schedule(p,ctx,plan(p,ctx,defer=False))
        self.assertEqual(s["outputs"]["ci24"],"true")
        self.assertEqual(sum("JVM / shard" in n for n in s["jobs"]),24)
        self.assertEqual(s["jobs"]["ci24 / Standalone dependency preparation"],"skipped")

    def test_wrong_plan_digest_roster_or_scope(self):
        p=policy();ctx=context(p)
        for key,value in (("source_sha","d"*40),("adaptive_cases",["unknown"]),("ci24_execution","passed"),
                          ("release_qualified",True),("gates",{})):
            n=plan(p,ctx);n[key]=value;rehash(n)
            with self.assertRaises(c.Refusal):c.schedule(p,ctx,n)
        n=plan(p,ctx);n["gates"]["android"]["required"]=False;rehash(n)
        with self.assertRaises(c.Refusal):c.schedule(p,ctx,n)

    def test_failed_current_and_missing_jobs_block(self):
        p=policy();ctx=context(p);s=c.schedule(p,ctx,plan(p,ctx));baseline=jobs(s)
        for name in ("visual / Exact predecessor and candidate Settings timing comparison",
                     "adaptive_priority / Adaptive UI / api36-compact"):
            mutated=copy.deepcopy(baseline)
            next(r for r in mutated if r["name"]==name)["conclusion"]="failure"
            with self.assertRaises(c.Refusal):c.provider_jobs(mutated,s)
        with self.assertRaises(c.Refusal):c.provider_jobs(baseline[:-1],s)
        changed=copy.deepcopy(baseline);changed[0]["run_attempt"]=2
        with self.assertRaises(c.Refusal):c.provider_jobs(changed,s)
        changed=copy.deepcopy(baseline)
        next(r for r in changed if r["steps"])["steps"][0]["conclusion"]="skipped"
        with self.assertRaises(c.Refusal):c.provider_jobs(changed,s)

    def test_receipt_failure_and_reuse_not_promoted(self):
        p=policy();ctx=context(p);s=c.schedule(p,ctx,plan(p,ctx))
        r=receipt(p,s);r["gates"]["visual"]["verdict"]="REUSED_TREE_QUALIFIED"
        with self.assertRaises(c.Refusal):c.verify_consumer_receipt(p,s,r)
        r=receipt(p,s);r["gates"]["ci24"]["verdict"]="PASS"
        with self.assertRaises(c.Refusal):c.verify_consumer_receipt(p,s,r)

    def test_second_static_consumer(self):
        p=policy("scriptexts");ctx=context(p)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"plan.json"
            n=c.native_plan(ROOT,p,ctx,path)
            s=c.schedule(p,ctx,n)
            self.assertEqual(s["fresh"],["validate"])
            self.assertEqual(c.provider_jobs(jobs(s),s),{"validate":{"id":1,"conclusion":"success"}})

    def test_provider_identity_and_attempt(self):
        p=policy("scriptexts");ctx=context(p);s=c.schedule(p,ctx,plan(p,ctx))
        row={"id":123,"run_attempt":1,"head_sha":ctx["source_sha"],"workflow_id":p["workflow"]["id"],
             "path":p["workflow"]["path"],"name":p["workflow"]["name"],"event":"push","head_branch":"main",
             "repository":{"full_name":p["repository"],"id":p["repository_id"]},
             "head_repository":{"full_name":p["repository"],"id":p["repository_id"]},
             "status":"completed","conclusion":"success"}
        class Client:
            def get_run(self,*args):return copy.deepcopy(row)
            def get_run_attempt(self,*args):return copy.deepcopy(row)
            def run_attempt_jobs(self,*args):return jobs(s)
        with patch.object(c.trust,"guard"):
            self.assertEqual(c.observe(Client(),p,s)["status"],"HOSTED_REQUIRED_JOBS_OBSERVED")
            row["run_attempt"]=2
            with self.assertRaises(c.Refusal):c.observe(Client(),p,s)

    def test_cross_repo_independent_ids_and_changes(self):
        def node(rid,repo,source,needs):
            return {"repository":repo,"repository_id":rid,"source":source*40,"tree":"b"*40,
                    "milestone":"M01","gate":"test","needs":needs}
        a=node(1,"owner/a","a",[]);b=node(2,"owner/b","c",[[1,"a"*40,"b"*40,"M01","test"]])
        z=node(3,"owner/c","d",[])
        self.assertEqual(len(c.linked_waves([a,b,z])),2)
        newa=node(1,"owner/a","e",[]);newb=node(2,"owner/b","c",[[1,"e"*40,"b"*40,"M01","test"]])
        result=c.affected_consumers([a,b,z],[newa,newb,z])
        self.assertEqual([r[0] for r in result["affected"]],[1,2])
        self.assertEqual([r[0] for r in result["unaffected"]],[3])
        a["needs"]=[[2,"c"*40,"b"*40,"M01","test"]]
        with self.assertRaises(c.Refusal):c.linked_waves([a,b,z])

    def test_native_routes_not_shadowed(self):
        with patch.object(c.history,"plan",return_value={"skip_authorized":False}) as h:
            self.assertFalse(c.historical_candidates(ROOT,None,None,{})["skip_authorized"])
            h.assert_called_once()
        with patch.object(c.transfers,"acquire",return_value={"qualification_conferred":False}) as t:
            self.assertFalse(c.acquire_inherited(ROOT,None,gate="shared-apks")["qualification_conferred"])
            t.assert_called_once()

    def test_median_not_hard_ceiling(self):
        b={"samples":7,"median_ceiling":700000,"hard_ceiling":800000,"spread_ceiling":800000}
        r=performance.evaluate([400000,450000,500000,520000,530000,600000,903800],b)
        self.assertTrue(r["checks"]["median"])
        self.assertEqual(r["status"],"failed")

    def test_unreviewed_empty_priority_phase_falls_back(self):
        p=policy();ctx=context(p)
        with self.assertRaisesRegex(c.Refusal,"UNREVIEWED_EMPTY_PHASE"):
            c.schedule(p,ctx,plan(p,ctx,selected=["api36-landscape"]))

    def test_prior_base_enrollment_required(self):
        with patch.object(c.s,"blob",return_value=None):
            with self.assertRaisesRegex(c.Refusal,"PRIOR_BASE_ENROLLMENT_REQUIRED"):
                # Runtime must be outside the candidate checkout.
                with tempfile.TemporaryDirectory() as d:
                    c.enrollment(Path(d),None,"a"*40,"b"*40,"push",1,1)

    def test_native_planner_progress_does_not_contaminate_receipt_stdout(self):
        import contextlib
        import io
        import sys
        p=policy()
        ctx=context(p)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            root=folder/"consumer"
            script=root/"scripts/qa/qualification.py"
            script.parent.mkdir(parents=True)
            script.write_text("import pathlib,sys\nprint('NATIVE_PROGRESS')\n"
                              "pathlib.Path(sys.argv[sys.argv.index('--plan')+1]).write_text('{}')\n")
            out=io.StringIO()
            with (folder/"diagnostics").open("w+") as diagnostics:
                with contextlib.redirect_stdout(out),patch.object(sys,"stderr",diagnostics):
                    self.assertEqual(c.native_plan(root,p,ctx,folder/"plan.json"),{})
                diagnostics.seek(0)
                self.assertEqual(diagnostics.read(),"NATIVE_PROGRESS\n")
            self.assertEqual(out.getvalue(),"")
