"""Read-only diagnostic for downloaded HookLab pilot evidence.

Digest pins and normalized provider rows are inputs, not an authenticated live
provider binding. This tool never confers qualification or reuse authority.
"""
import argparse
import hashlib
import json
from pathlib import Path
import zipfile

from devtool import qualification_consumer as c

ROOT = Path(__file__).resolve().parent

def member(archive, sha, name):
    if archive.stat().st_size > 64 * 1024 * 1024:
        raise c.Refusal("OVERSIZED_DIAGNOSTIC_ARCHIVE")
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
            raise c.Refusal("ARCHIVE_DIGEST_CHANGED")
        stream.seek(0)
        with zipfile.ZipFile(stream) as z:
            matches = [entry for entry in z.infolist() if entry.filename == name]
            if len(matches) != 1 or matches[0].file_size > c.MAX_BYTES:
                raise c.Refusal("DIAGNOSTIC_MEMBER_CHANGED")
            return z.read(matches[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--impact", type=Path, required=True)
    parser.add_argument("--impact-sha256", required=True)
    parser.add_argument("--aggregate", type=Path, required=True)
    parser.add_argument("--aggregate-sha256", required=True)
    parser.add_argument("--jobs", type=Path, required=True)
    a = parser.parse_args()
    p = c.policy((ROOT / "pilots/hooklab.json").read_bytes())
    plan = member(a.impact, a.impact_sha256, "plan.json")
    if plan != member(a.aggregate, a.aggregate_sha256, "plan.json"):
        raise c.Refusal("AGGREGATE_PLAN_CHANGED")
    n = c.s.strict_json(plan)
    receipt = c.s.strict_json(member(a.aggregate, a.aggregate_sha256, "receipt.json"))
    ctx = {k: n[k] for k in ("repository", "source_sha", "source_tree", "base_sha", "event")}
    ctx.update(repository_id=p["repository_id"], run_id=int(n["run_id"]), run_attempt=int(n["run_attempt"]))
    scheduled = c.schedule(p, ctx, n)
    jobs = c.roster_jobs(c.safe_file(a.jobs), scheduled)
    result = c.verify_consumer_receipt(p, scheduled, receipt)
    print(json.dumps({**ctx, **result, "jobs": jobs, "selected_cases": scheduled["selected_cases"],
                      "provider_binding_complete": False, "qualification_conferred": False}, sort_keys=True))

if __name__ == "__main__":
    main()
