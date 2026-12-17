"""Render an unpushed pilot overlay from exact, observed consumer workflow bytes.

Supply a genuinely published Devtool runtime SHA when adopting. No GitHub
write, checkout mutation, dependency installation or dispatch is performed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parent
PINS={"hooklab":("5633af05d9fc4901b07f6f94b9c790f0fc3a462e",
                 "daa3c56027f7a75eaac83e037ca83360201dde63",".github/workflows/android.yml"),
      "scriptexts":("e08bfd65cbbb6ba622c836fd9d44708ba2e41642",
                    "b3f2e2474e0b5c9c39bb3182b44fc141c3e337a9",".github/workflows/validate.yml")}


def blob(raw):
    return hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()


def once(text,old,new):
    if text.count(old)!=1:
        raise ValueError("pilot context changed")
    return text.replace(old,new,1)


def runtime(ref,indent):
    lines=[
        'runtime="$RUNNER_TEMP/devtool-qre35-runtime"',
        'test ! -e "$runtime"',
        'git init -q "$runtime"',
        f'git -C "$runtime" fetch -q --depth=1 https://github.com/Mikeyphw/devtool.git {ref}',
        f'git -C "$runtime" checkout -q --detach {ref}',
        f'test "$(git -C "$runtime" rev-parse HEAD)" = "{ref}"',
        'export PYTHONPATH="$runtime"',
    ]
    return "\n".join(indent+line for line in lines)


def render(name,raw,ref):
    if not re.fullmatch(r"[0-9a-f]{40}",ref) or blob(raw)!=PINS[name][1]:
        raise ValueError("exact source/runtime pin required")
    data=raw.decode()
    if name=="hooklab":
        # Existing workflow owns fallback while initial enrollment is reviewed
        # or the reviewed producer/workflow closure changes.
        old='        run: python3 -B scripts/qa/qualification.py plan --head "$SOURCE_SHA" --base "$BASE_SHA" --event "$EVENT_NAME" --run-id "$GITHUB_RUN_ID" --attempt "$GITHUB_RUN_ATTEMPT" --plan "$RUNNER_TEMP/qualification/plan.json" --github-output "$GITHUB_OUTPUT" --reuse "$RUNNER_TEMP/qualification/reuse.json"'
        legacy=old.split('run: ',1)[1]
        new='''        run: |
          set -Eeuo pipefail
          mkdir -p "$RUNNER_TEMP/qualification"
          if [[ "$GITHUB_RUN_ATTEMPT" == 1 && "$EVENT_NAME" != workflow_dispatch ]] &&
             git cat-file -e "$BASE_SHA:config/devtool-consumer-qualification.json" 2>/dev/null &&
             git diff --quiet "$BASE_SHA" "$SOURCE_SHA" -- .github/workflows .github/actions scripts/qa config; then
'''+runtime(ref,"            ")+'''
            if python3 -P -B -m devtool.qualification_consumer schedule --root "$PWD" --base "$BASE_SHA" --head "$SOURCE_SHA" --event "$EVENT_NAME" --run "$GITHUB_RUN_ID" --attempt "$GITHUB_RUN_ATTEMPT" --plan "$RUNNER_TEMP/qualification/plan.json" --schedule "$RUNNER_TEMP/qualification/devtool-schedule.json" --github-output "$GITHUB_OUTPUT"; then
              :
            else
              code=$?
              test "$code" = 4
              rm -f "$RUNNER_TEMP/qualification/plan.json"
              '''+legacy+'''
            fi
          else
            '''+legacy+'''
          fi'''
        data=once(data,old,new)
        anchor='      - uses: actions/upload-artifact@v7.0.2\n        if: always()\n        with:\n          name: hooklab-qualification-'
        # After the existing independent raw test and aggregate verifier.
        check='''      - name: Devtool independent required-job and native receipt verification
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          set -Eeuo pipefail
          if [[ "$GITHUB_RUN_ATTEMPT" == 1 && -f "$RUNNER_TEMP/qualification/devtool-schedule.json" ]]; then
'''+runtime(ref,"            ")+'''
            python3 -P -B -m devtool.qualification_consumer observe --root "$PWD" --base "$BASE_SHA" --head "$SOURCE_SHA" --event "$EVENT_NAME" --run "$GITHUB_RUN_ID" --attempt "$GITHUB_RUN_ATTEMPT" --plan "$RUNNER_TEMP/qualification/plan.json" --schedule "$RUNNER_TEMP/qualification/devtool-schedule.json" --receipt "$RUNNER_TEMP/qualification/receipt.json" --in-run > "$RUNNER_TEMP/qualification/devtool-observation.json"
          fi
'''
        data=once(data,anchor,check+anchor)
    else:
        data=once(data,"      - uses: actions/checkout@v4","      - uses: actions/checkout@v4\n        with:\n          fetch-depth: 0\n          persist-credentials: false")
        anchor="      - run: git diff --exit-code\n"
        check='''      - name: Devtool independent static consumer verification
        if: github.event_name == 'push' && github.ref == 'refs/heads/main'
        env:
          GH_TOKEN: ${{ github.token }}
          BASE_SHA: ${{ github.event.before }}
        run: |
          set -Eeuo pipefail
          if git cat-file -e "$BASE_SHA:config/devtool-consumer-qualification.json" 2>/dev/null &&
             git diff --quiet "$BASE_SHA" "$GITHUB_SHA" -- .github/workflows/validate.yml config/devtool-consumer-qualification.json; then
'''+runtime(ref,"            ")+'''
            python3 -P -B -m devtool.qualification_consumer schedule --root "$PWD" --base "$BASE_SHA" --head "$GITHUB_SHA" --event push --run "$GITHUB_RUN_ID" --attempt "$GITHUB_RUN_ATTEMPT" --plan "$RUNNER_TEMP/devtool-plan.json" --schedule "$RUNNER_TEMP/devtool-schedule.json"
            python3 -P -B -m devtool.qualification_consumer observe --root "$PWD" --base "$BASE_SHA" --head "$GITHUB_SHA" --event push --run "$GITHUB_RUN_ID" --attempt "$GITHUB_RUN_ATTEMPT" --plan "$RUNNER_TEMP/devtool-plan.json" --schedule "$RUNNER_TEMP/devtool-schedule.json" --in-run
          fi
'''
        data=once(data,anchor,anchor+check)
        # Only read-only provider permissions are needed for the new observer.
        data=once(data,"\njobs:\n","\npermissions:\n  contents: read\n  actions: read\n\njobs:\n")
    return data.encode()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("pilot",choices=PINS);p.add_argument("--workflow",type=Path,required=True)
    p.add_argument("--runtime-commit",required=True);p.add_argument("--output",type=Path,required=True)
    a=p.parse_args()
    raw=a.workflow.read_bytes(); result=render(a.pilot,raw,a.runtime_commit)
    a.output.mkdir(parents=True,exist_ok=False)
    path=a.output/PINS[a.pilot][2];path.parent.mkdir(parents=True);path.write_bytes(result)
    config=a.output/"config/devtool-consumer-qualification.json";config.parent.mkdir()
    config.write_bytes((ROOT/"pilots"/(a.pilot+".json")).read_bytes())
    meta={"repository":json.loads(config.read_bytes())["repository"],"predecessor":PINS[a.pilot][0],
          "preimage_blob":blob(raw),"postimage_blob":blob(result),"runtime_commit":a.runtime_commit,
          "publication_authorized":False,"hosted_qualified":False}
    (a.output/"manifest.json").write_text(json.dumps(meta,indent=2)+"\n")
    print(json.dumps(meta))


if __name__=="__main__":main()
