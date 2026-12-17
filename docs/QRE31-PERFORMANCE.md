# QRE31 — bounded Android benchmark evidence and compatibility

This cumulative overlay extends the QRE29 isolated emulator producer and QRE30
signed visual fixture without adding a scheduler, service or ledger.

## Fresh benchmark

The dedicated workflow uses API 29 and API 36, signed fixture APKs, clean boot,
exact installed hashes, target instrumentation smoke, and private emulator
cleanup. It benchmarks two independent fixture journeys (ready and complete),
using the Android ActivityManager `am start -W -S` cold-start command and its
raw `TotalTime` milliseconds, converted exactly to integer microseconds. Each
journey has two ordered warmups and seven ordered measured launches with no
retry, removal or post-hoc adjustment. Host monotonic elapsed time is retained
separately (never interpreted as guest launch time). The independent observer
checks origin source, exact provider run/attempt/job and archive digest, upload
window, signed APKs, full member roster, then recomputes every metric from the
raw trace and reviewed budget at the exact source commit.

The fixture's reviewed budgets are 1,500 ms median, 4,000 ms hard ceiling and
3,000 ms spread. They are fixture budgets, not HookLab or production app
thresholds. The #204 apps-recreate regression (median PASS, maximum 903.8 ms
against 800 ms) is an explicit comparator regression. A passing median never
overrides a hard ceiling or spread failure. Known unsuitable load, thermal
status or inconsistent host identity fails acquisition acceptance. Missing
thermal/CPU policy observations are recorded as unknown; a fresh fixture
measurement does not establish comparable conditions for reuse.

Every completed sample is written before continuing. An exceeded budget
produces a failed workflow and the workflow uploads retained raw evidence even
on failure. Missing or interrupted traces do not qualify; evidence is retained
for diagnosis subject to provider retention.

## Historical assessment

The direct-origin assessor is read-only with respect to GitHub and uses the
existing GitHub Actions observer, artifact verification and revocation state.
It requires a complete bounded workflow inventory, rejects a superseding
attempt or any later run conservatively, and verifies the original successful
archive. It measures the current configuration through the native isolated
boot/install/instrumentation path, without running the benchmark payload.
It compares exact whole-tree input projection (only the other case's budget
is excluded), APK digests/signers, runtime/runner/CPU identity, known load and
thermal conditions, freshness and the reviewed measurement contract.
No sensor or unknown runner = fresh required. A different benchmark budget
invalidates its own partition, while a shared harness change invalidates both.
The origin and trust state are re-observed after current measurement.

CLI (only on a suitable isolated hosted Linux worker with both SDK images and
exact locally available Git source objects):

```
python -m devtool.qualification_emulator_hosted assess-performance \
  --repository OWNER/REPO --origin-commit COMMIT --base PRIOR_REVIEWED_BASE \
  --run RUN --attempt ATTEMPT --sdk SDK \
  --app-29 APP29 --test-29 TEST29 --app-36 APP36 --test-36 TEST36
```

This is a compatibility assessment, not workflow omission authorization.
Actual scheduling of mixed reused/fresh performance partitions remains outside
this overlay until real comparable origin/current evidence is available.
Ephemeral fixture signatures usually require fresh execution. Hosted workflow
execution and actual Android performance measurements have not been performed
for this unpushed overlay. Physical device, HookLab app execution, Termux
benchmark timing, and release qualification are not asserted.
