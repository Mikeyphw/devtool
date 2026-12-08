# Current-repository adoption after journal loss

`devtool recovery adopt` is a separate, non-destructive native recovery route.
It does not recreate a repository or recreate a historical journal. It cannot
be used with the destructive recovery commands, cannot restore historic metadata,
and cannot bypass the normal delivery/merge policy.

## Workflow

1. **Plan**: `devtool recovery adopt plan --repo OWNER/REPO --repository-id ID --pr NUMBER > review.json`.
   This performs only remote reads, clones a temporary Git mirror, binds all
   current heads/tags, exact PR head/base and repository ID, current protection,
   configuration inventory, registered workflows and exact CI policy Git bytes.
   It returns an incomplete review template, not permission to write.
2. Review the JSON locally. Set `actions_policy.allowed_actions` to the explicitly
   reviewed policy (`all` or `local_only`); do not choose a broader policy merely
   because historical settings are unavailable. Existing known policy and SHA
   pinning cannot be weakened. Supply the full native schema-1 credential policy,
   including known inbound GitHub App/PAT dependencies and dedicated environment
   variable names (never token values). Classify source-only references not
   deployed in the current repository with `reviewed_source_only`, and explicitly
   reviewed non-authorization secrets with `reviewed_noncredential`. Observed
   high-risk credentials cannot be excluded. Secret names alone do not prove
   authorization. Set `external_dependencies_reviewed` only after reviewing the
   actual inbound scope, and `dynamic_contexts_reviewed` only after reviewing
   dynamic references/inherited secrets. Unknown dependencies are not auto-discovered.
   Set `accept_local_only_risk` only if a same-filesystem current Git backup pair
   is acceptable. These are current Git heads/tags and reviewed metadata, not
   a complete original recovery snapshot, LFS object archive or secret-value vault.
3. **Prepare**: compute SHA-256 of the reviewed bytes. Run
   `devtool recovery adopt prepare --repo OWNER/REPO --repository-id ID --pr NUMBER --review review.json --review-sha256 DIGEST --ack-adopt OWNER/REPO@ID`.
   This re-observes the entire binding, refuses drift, creates and independently
   verifies two Git bundles, and publishes a durable separate journal under
   `~/.local/share/devtool/recovery-adoption/`. Repeating the exact preparation
   reuses the existing session; it does not repeat remote mutations. A recoverable
   or ambiguous canonical historical session blocks new adoption; inspect the
   original instead. Adoption roots may not overlap the historical namespace.
   This check does not search custom roots, external backups or other hosts.
4. **Continue**: `devtool recovery adopt continue --session SESSION` verifies
   current source, configuration, policy and independently declared credentials.
   Continuation takes a repository-wide local lock even for separately reviewed
   sessions or custom roots, preventing competing provider operations from this
   host. It refuses rather than waiting on another session.
   Without an activation acknowledgment no remote write occurs. Supply
   `--ack-enable-actions OWNER/REPO@ID` to activate the reviewed Actions policy.
   Existing native recovery transport requires `DEVTOOL_RECOVERY_ADMIN_TOKEN`
   and matching authenticated administrator identity. GitHub App discovery
   requires an App-authorized user access token in its dedicated policy variable;
   a classic PAT is not a substitute for that token. Configure missing credentials
   through their normal approved settings before continuing. Status includes
   stable credential refusal codes without token values. An observed deployed
   PAT must declare its actual secret host; a standalone probe cannot verify
   the stored secret value. Scoped environment/organization PAT value proof
   and deployed PAT reprovisioning are outside this read-only credential route.
   This route never grants App access or provisions secrets automatically.
5. Optional `--ack-retrigger OWNER/REPO#NUMBER` uses the native, journaled PR
   close/reopen route after Actions activation. HF01 refuses a new retrigger
   before any write unless both reviewed workflow versions select reopened
   for the target branch. Ambiguous path/glob filters require a separate review.
   An interrupted, already-started close/reopen can still be reconciled with
   its original journal. `--watch` observes exact scoped
   PR workflow/job results until success, an independently read-back terminal nonpassing attempt, or timeout (nonzero if not successful). The watcher emits flushed phase and CI-count progress to stderr while preserving JSON stdout and durable reports. An inconsistent or superseded attempt is not classified as a verified terminal failure.
   Without retrigger approval it observes only. Interrupted activation and
   close/reopen are reconciled by readback, with exact renewed authorization
   for remaining writes. `devtool recovery adopt status --session SESSION`
   verifies the local evidence and reports the last credential observation,
   without claiming current remote acceptance.

## Scope and refusals

- Require a same-repository unmerged PR targeting the current default branch,
  complete committed required-CI policy, unique active workflow registrations,
  exact workflow names, PR events and source blobs at base and head, strict
  classic branch protection with administrator enforcement, complete ref and
  credential inventory, and reviewed dependency scope. Require exact base/head
  repository IDs in hosted run metadata and successful exact-attempt jobs.
- Old IDs are mapped only to reviewed current source/registration pairs. The
  report includes the proposed replacement `config/delivery-required-ci.json`;
  it does not write that file or replace the ordinary guarded merge policy. A
  source-bound policy migration and subsequent exact-head acceptance remain
  separate obligations. Normal native guarded merge still rejects changed
  base/head policy bytes; the proposed migration does not authorize or bypass
  that separate review. Never call an adoption receipt historic restore proof.
- No deletion, recreation, ref changes, merge, release, device acceptance,
  credential repair, secret provisioning, workflow dispatch or branch protection
  mutation is included. Selected-action allowlists and known MMRL federation
  receipts require their dedicated native recovery paths. Ruleset-only protection,
  missing CI policy, ambiguous registry, incomplete scan, changed source,
  missing credentials and unknown outcomes fail closed. Review and resolve the
  actual issue; do not edit a journal to suppress a refusal.
