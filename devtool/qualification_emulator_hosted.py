"""Producer and independent provider-side QRE29 receipt observer."""
import argparse
import os
import tempfile
from pathlib import Path
from zipfile import ZipFile

from . import qualification_emulator as q
from . import qualification_visual as visual_cases
from . import source_reuse as reuse
from .actions_artifacts import _digest, _metadata, check_zip, recovered_proof_archive
from .github_actions import GitHubActionsClient, resolve_token

MEMBERS = {"binding.json", "review.json", "receipt.json", "app.apk", "test.apk"}
STEPS = ("Checkout reviewed source", "Build signed fixtures", "Execute isolated emulator",
         "Upload exact emulator evidence")


def produce(root, output, *, visual=False):
    workflow_path = visual_cases.WORKFLOW if visual else q.WORKFLOW
    milestone = "QRE30" if visual else "QRE29"
    members = MEMBERS | (set().union(*(visual_cases.members(c) for c in visual_cases.CASES)) if visual else set())
    sdk = Path(os.environ["ANDROID_HOME"]).resolve()
    api = int(os.environ["QRE29_API"])
    app, test = output / "app.apk", output / "test.apk"
    reviewed = q.review(root, sdk, api, app, test, workflow=workflow_path)
    q.require(reviewed["source"]["commit"] == os.environ["QRE29_SOURCE"], "wrong checkout")
    pin = q.digest(q.canonical(reviewed))
    receipt = q.execute(root, sdk, app, test, reviewed, pin, workflow=workflow_path,
                        capture=(lambda *args: visual_cases.collect(root, output, reviewed, *args)) if visual else None)
    q.verify(reviewed, receipt)
    for name, data in (("review.json", reviewed), ("receipt.json", receipt)):
        (output / name).write_bytes(q.canonical(data))
    binding = {"repository": os.environ["GITHUB_REPOSITORY"],
               "repository_id": int(os.environ["GITHUB_REPOSITORY_ID"]),
               "run_id": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
               "job": os.environ["GITHUB_JOB"], "job_id": int(os.environ["QRE29_JOB_ID"]), "job_name": f"{milestone} API {api}", "api": api,
               "source": reviewed["source"], "members": {n: q.file_hash(output / n) for n in members - {"binding.json"}}}
    (output / "binding.json").write_bytes(q.canonical(binding))


def observe(root, client, slug, commit, run_id, attempt, sdk, *, in_run=False, visual=False):
    workflow_path = visual_cases.WORKFLOW if visual else q.WORKFLOW
    milestone = "QRE30" if visual else "QRE29"
    members = MEMBERS | (set().union(*(visual_cases.members(c) for c in visual_cases.CASES)) if visual else set())
    observer_name = f"{milestone} independent provider observation"
    tree, _ = reuse.commit_identity(client, {"repository": slug}, commit)
    local = q.command(["git", "-C", root, "rev-parse", commit + "^{tree}"])
    q.require(local == tree, "source tree mismatch")
    workflow_hash = q.digest(reuse.blob(root, commit, workflow_path))
    source = {"commit": commit, "tree": tree, "workflow_sha256": workflow_hash}
    repository = client.repository(slug)
    q.require(repository["full_name"].lower() == slug.lower(), "wrong repository")
    repo_id = repository["id"]
    workflow = client.workflow(slug, workflow_path.rsplit("/", 1)[1])
    q.require(workflow["path"] == workflow_path, "workflow mismatch")
    run = client.get_run(slug, run_id)
    exact = client.get_run_attempt(slug, run_id, attempt)
    for row in (run, exact):
        q.require(row["id"] == run_id and row["run_attempt"] == attempt and row["head_sha"] == commit and
                  row["workflow_id"] == workflow["id"] and row["path"] == workflow_path and
                  (row["status"], row["conclusion"]) == (("in_progress", None) if in_run else ("completed", "success")) and row["head_repository"]["id"] == repo_id and
                  row["repository"]["id"] == repo_id and row["event"] in ("pull_request", "workflow_dispatch"),
                  "source/run/attempt mismatch")
    jobs = client.run_attempt_jobs(slug, run_id, attempt)
    producers = [j for j in jobs if j["name"] != observer_name]
    observers = [j for j in jobs if j["name"] == observer_name]
    q.require(len(producers) == len(q.APIS) and len(observers) == 1, "unexpected job roster")
    observer = observers[0]
    q.require(observer["run_id"] == run_id and observer["run_attempt"] == attempt and observer["head_sha"] == commit and
              (observer["status"], observer["conclusion"]) == (("in_progress", None) if in_run else ("completed", "success")),
              "observer job mismatch")
    inventory = client.run_artifacts(slug, run_id)
    result = {}
    for api in q.APIS:
        name = f"{milestone} API {api}"
        matched = [j for j in producers if j["name"] == name]
        q.require(len(matched) == 1, "missing/duplicate job")
        job = matched[0]
        q.require(job["run_id"] == run_id and job["run_attempt"] == attempt and job["head_sha"] == commit and
                  job["status"] == "completed" and job["conclusion"] == "success", "job mismatch")
        for step in STEPS:
            rows = [s for s in job["steps"] if s["name"] == step]
            q.require(len(rows) == 1 and rows[0]["status"] == "completed" and rows[0]["conclusion"] == "success",
                      "required step not executed")
        label = f"devtool-{milestone.lower()}-api-{api}-{run_id}-{attempt}"
        matches = [a for a in inventory if a["name"] == label]
        q.require(len(matches) == 1, "artifact absent/ambiguous")
        aid = matches[0]["id"]
        raw = client.get_artifact(slug, aid)
        reuse.check_artifact_deadline(raw)
        meta = _metadata(raw, slug, run, exact_id=aid)
        q.require(meta["name"] == label and 0 < meta["size_in_bytes"] <= 8 * 1024 * 1024,
                  "artifact metadata mismatch")
        # Attempt-bearing name, job step time window and embedded attempt are all required.
        upload = next(s for s in job["steps"] if s["name"] == STEPS[-1])
        q.require(upload["started_at"] <= raw["created_at"] <= upload["completed_at"],
                  "artifact was not created during selected upload step")
        sha = _digest(meta["digest"])
        with recovered_proof_archive(client, slug, meta, sha) as path:
            check_zip(path)
            with ZipFile(path) as archive, tempfile.TemporaryDirectory(prefix="qre29-observe-") as temp:
                infos = archive.infolist()
                q.require(len(infos) == len(members) and {i.filename for i in infos} == members and
                          all(0 < i.file_size <= 4 * 1024 * 1024 for i in infos), "bad evidence roster")
                payload = {n: archive.read(n) for n in members}
                binding, review, receipt = [reuse.strict_json(payload[n]) for n in
                                           ("binding.json", "review.json", "receipt.json")]
                expected = {"repository": slug, "repository_id": repo_id, "run_id": run_id,
                            "attempt": attempt, "job": "emulator", "job_id": job["id"], "job_name": name, "api": api,
                            "source": source, "members": {n: q.digest(payload[n]) for n in members - {"binding.json"}}}
                q.require(binding == expected and review["source"] == source and review["api"] == api,
                          "embedded source/job/artifact binding mismatch")
                q.verify(review, receipt)
                files = [Path(temp) / f"{role}.apk" for role in ("app", "test")]
                for file in files:
                    file.write_bytes(payload[file.name])
                q.require(q.apk_pair(sdk, *files) == review["apks"], "APK signature/identity mismatch")
                partitions = visual_cases.verify(root, commit, review, receipt, {n: payload[n] for n in members - MEMBERS}) if visual else None
        q.require(client.get_artifact(slug, aid) == raw, "artifact changed")
        result[api] = {"job_id": job["id"], "artifact_id": aid, "artifact_sha256": sha,
                       "review_sha256": receipt["review_sha256"]}
        if visual:
            result[api]["partitions"] = partitions
    for previous, current in ((run, client.get_run(slug, run_id)), (exact, client.get_run_attempt(slug, run_id, attempt))):
        q.require(all(current[k] == previous[k] for k in ("id", "run_attempt", "head_sha", "workflow_id", "path", "status", "conclusion", "head_repository", "repository", "event")), "provider run changed")
    final_jobs = client.run_attempt_jobs(slug, run_id, attempt)
    q.require([j for j in final_jobs if j["name"] != observer["name"]] == producers and
              len([j for j in final_jobs if j["id"] == observer["id"] and j["status"] == observer["status"]]) == 1 and
              client.run_artifacts(slug, run_id) == inventory, "provider state changed")
    return {"status": "HOSTED_EMULATOR_EXECUTED_VERIFIED_PENDING_AGGREGATE" if in_run else "HOSTED_EMULATOR_EXECUTED_VERIFIED", "source": source, "run": run_id,
            "attempt": attempt, "configurations": result, "reuse_eligible": False,
            "physical_qualified": False, "release_qualified": False}


def assess_visual_history(root, client, slug, origin_commit, run_id, attempt, sdk, pairs, *, base):
    """Reauthenticate a direct origin and measure current candidate contracts.

    This read-only decision cannot itself suppress a hosted job. The caller must
    retain fresh results for every partition not proven compatible.
    """
    from . import qualification_trust as trust
    current = q.source(root, visual_cases.WORKFLOW)["commit"]
    repository = client.repository(slug)
    repo_id = repository["id"]
    q.require(repository["full_name"].lower() == slug.lower(), "wrong repository")
    q.require(set(pairs) == set(q.APIS), "incomplete current APK roster")
    for ancestor in (base, origin_commit):
        reuse.commit_identity(client, {"repository": slug}, ancestor)
        q.command(["git", "-C", root, "merge-base", "--is-ancestor", ancestor, current])
    tree, _ = reuse.commit_identity(client, {"repository": slug}, current)
    q.require(tree == q.source(root, visual_cases.WORKFLOW)["tree"], "current tree mismatch")
    policy = trust.reviewed_source(root, base, current, repo_id)
    workflow = client.workflow(slug, visual_cases.WORKFLOW.rsplit("/", 1)[1])
    def inventory():
        return client._paged(slug, f"/repos/{slug}/actions/workflows/{workflow['id']}/runs",
                             "workflow_runs", max_results=200, complete=True)
    before = inventory()
    origin = client.get_run(slug, run_id)
    q.require(type(origin.get("run_number")) is int and attempt == origin.get("run_attempt"),
              "origin attempt superseded")
    q.require(sum(r["id"] == run_id for r in before) == 1, "origin not in provider inventory")
    # Conservative: no later run may supersede the origin, even on another branch.
    q.require(all(type(r.get("run_number")) is int and r["run_number"] <= origin["run_number"]
                  for r in before), "origin superseded by later workflow run")
    verified = observe(root, client, slug, origin_commit, run_id, attempt, sdk, visual=True)
    original, measured = {}, {}
    for api in q.APIS:
        configuration = verified["configurations"][api]
        trust.guard(repo_id, origin_commit, {"run_id": run_id, "attempt": attempt}, configuration, reviewed=policy)
        review = q.review(root, sdk, api, *pairs[api], workflow=visual_cases.WORKFLOW)
        for case in visual_cases.CASES:
            key = f"{api}/{case}"
            original[key] = configuration["partitions"][case]["contract_sha256"]
            measured[key] = q.digest(q.canonical(visual_cases.contract(root, current, case, review)))
    q.require(inventory() == before and q.source(root, visual_cases.WORKFLOW)["commit"] == current,
              "provider or current source changed")
    trust.guard(repo_id, origin_commit, {"run_id": run_id, "attempt": attempt}, verified, reviewed=policy)
    return {"status": "VISUAL_REUSE_ASSESSED", "origin": verified, "current_commit": current,
            "partitions": visual_cases.compare(measured, original), "qualification_omission": False}


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("produce")
    p.add_argument("--visual", action="store_true")
    p.add_argument("--output", type=Path, required=True)
    v = sub.add_parser("observe")
    v.add_argument("--visual", action="store_true")
    v.add_argument("--repository", required=True)
    v.add_argument("--commit", required=True)
    v.add_argument("--run", type=int, required=True)
    v.add_argument("--attempt", type=int, required=True)
    v.add_argument("--sdk", type=Path, required=True)
    v.add_argument("--in-run", action="store_true")
    args = parser.parse_args()
    if args.mode == "produce":
        import signal
        def cancel(signum, frame):
            raise q.Refusal("cancelled")
        signal.signal(signal.SIGTERM, cancel)
        signal.signal(signal.SIGINT, cancel)
        produce(Path.cwd(), args.output.resolve(), visual=args.visual)
    else:
        if args.in_run:
            q.require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_JOB") == "observe" and
                      os.environ.get("GITHUB_RUN_ID") == str(args.run) and os.environ.get("GITHUB_RUN_ATTEMPT") == str(args.attempt) and
                      os.environ.get("GITHUB_REPOSITORY") == args.repository, "not the designated provider observation job")
        token, _ = resolve_token()
        print(q.canonical(observe(Path.cwd(), GitHubActionsClient(token), args.repository, args.commit,
                                  args.run, args.attempt, args.sdk.resolve(), in_run=args.in_run, visual=args.visual)).decode())


if __name__ == "__main__":
    main()
