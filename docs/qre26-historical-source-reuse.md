# QRE26 — reviewed cross-PR and cross-commit source qualification

QRE26 is opt-in. Existing EOR13/QRE01–QRE25 policies and proof routes keep their
existing behavior when no history review exists. The reviewed source policy
must pin the exact current producer and complete gate-specific input contract.
No historical producer compatibility, candidate-side policy adoption, dynamic
workflow admission, emulator support, or CI24/release exemption is introduced.

## Enrollment and authority

After the new producer is independently reviewed/enrolled, obtain directly
executed evidence under the same source policy and retain its provider archive.
In a separate reviewed base-branch change, add
`config/delivery-source-reuse-history.json`:

```json
{
  "schema": "devtool.source-reuse-history.v1",
  "repository": "owner/repository",
  "repository_id": 123456,
  "base_branch": "main",
  "policy_sha256": "<exact SHA-256 of config/delivery-source-reuse.json>",
  "roots": {
    "android-build": {
      "commit": "<exact previously qualified first-parent commit>",
      "event": "push"
    },
    "source-tests": {
      "commit": "<exact earlier merged PR commit>",
      "event": "pull_request",
      "pr_number": 123
    }
  }
}
```

Placeholders above are documentation only, not admitted values. A `push` root
must identify a directly executed gate on that exact commit. A `pull_request`
root must identify a merged same-repository PR and its directly executed
synthetic-merge gate, with the exact historical merge parents and equivalent
inputs. A reused proof is never a root. The separate reviewed file must be
byte-identical in the preceding base and tested source, as established by
provider Git object inventories and locally authenticated prior-base bytes.
It must also be unchanged in the actual merge when PR evidence is reused.

The root is a first-parent ancestor of the preceding reviewed base, within
16 commits inclusive. A nonshallow checkout retaining those commits and the
root's preceding base is necessary; missing objects cause fresh execution.
The same independently reviewed source policy, workflow, gate, toolchain,
dependency and trust contracts apply. Gate-specific projected inputs must
match the actual original execution, not merely the repository tree or a
claimed digest. A `source_paths: ["*"]` or commit-sensitive gate may naturally
require fresh qualification when any committed input differs. No policy
transition is implicitly admitted. Retain roots and all intervening evidence
archives; an expired or missing archive causes fresh execution.

## Producer, observer, artifacts and failures

* First-attempt PRs and direct single-parent pushes can use a reviewed root.
  The producer first verifies the unique exact current provider run. Competing
  runs, retries, changed review, missing ancestry, changed inputs, unproven
  evidence, trust denial or an applicable unsuccessful intervening push cause
  fresh execution. A historical origin cannot override a failed current PR.
* Every applicable intervening first-parent commit requires a unique successful
  first-attempt push with an exact bound proof. These receipts are failure and
  provenance guards, not execution roots. Commits with different verified gate
  inputs are not treated as applicable execution evidence. Unknown inventory
  is a conservative fresh fallback. The root PR's actual merged push is also
  checked. Historical ancestry is bounded and no unbounded recursive proof
  chain is admitted.
* On an ordinary merge push, the existing corresponding-PR verifier rechecks
  the actual PR execution receipt or independently verifies the reviewed direct
  historical origin inside it. The target job still runs and publishes its
  own proof. The native post-merge observer, artifact materializer and QRE12
  composition independently repeat the verification; historical root metadata
  is not an asserted qualification verdict.
* Existing exact capsule, artifact, graph, prerequisite, trust and provider
  readback requirements remain in force. Artifact outputs are downloaded,
  checked and published by the existing staged atomic publication path, and
  their manifests must match the directly executed origin. No device or release
  acceptance is granted by historical source reuse.
* Receipts preserve the original executed artifact/run/job/attempt identities,
  reviewed anchor, history review hash, ancestry hash and compact intervening
  proof locators. Registry facets, retention and trust propagation preserve
  the actual execution root and intermediates; efficiency projection attributes
  saved execution to the direct root rather than a later reused PR.

Current branch-protection, native merge identity, CI24 and release authority
remain independent. QRE26 deliberately uses an explicit reviewed root per gate;
QRE27 will add native impact/discovery planning, QRE28 dynamic graphs, and QRE33
policy transition semantics. QRE34 will address adoption of evidence from
older producer/enrollment contracts. Existing consumers require separate
reviewed enrollment, not a candidate-only config change.
