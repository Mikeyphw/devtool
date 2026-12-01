# Pre-D recovery HF02 — cumulative native recovery and CI24

This hotfix preserves HF01 and does not advance Batch D. The original interrupted apply has a dispatched RUN, completed private cleanup receipts, and no transaction intent. Recovery is positive, proof-bound reconciliation, not rollback or replay: verify the original scaffold, exact operation digest, clean source, receipt bytes, and absence of contradictory native effects; retire the dead RUN with unknown exit status. Any missing or changed proof refuses.

A successful Git push may precede ref and PR API visibility. Reconcile with up to three read-only observations. An unresolved or changed identity remains a refusal; never reissue a write.

The CI24 workflow is automatic on main-targeted PR open/synchronize/reopen and retains manual dispatch. The runner verifies exact event PR head in both jobs; the summary must independently reconcile all 24 shards and matrix success. The formerly redundant Launcher v3, RM15, S6, S7, S7 P02, GA and M8 source workflows retain their explicit manual commands; the complete shard module inventory plus the migrated prerequisite, compile, CLI and guide checks is the automatic Python gate. Distinct hosted provider, native .NET, Android, polyglot and release gates are not replaced. The required delivery policy also retains all six specialized .NET workflows.

The automatic CI24 route uses `ci24-track --pr-number NUMBER` and cannot acquire dispatch approval, guess a run or use the synthetic merge commit. It observes one exact same-repository PR run, validates the live PR, and invokes the existing complete 25-archive verifier. Manual native dispatch remains available for main and historical manually configured sources. On automatic feature sources, use the adoption route; explicit GitHub manual dispatch remains an independent operator action, not an automatic fallback. The old manual evidence and release authority are unchanged.

Actual owner host recovery, required checks, CI24 artifacts and release/device acceptance remain independent.

### Bounded native scaffold capacity

The native builder already limits inventories to 48 paths; scaffold previously
refused above 32. Align the native scaffold at 48 so the cumulative recovery
can be applied atomically. The 64 KiB plan, 5 MiB per-file, 6 MiB aggregate,
exact-source, path and no-clobber checks are unchanged. Tests accept 33 and 48
paths and refuse 49 without publication or target mutation.
