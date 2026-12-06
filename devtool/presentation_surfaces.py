"""PRES-X01 presentation projections over canonical execution records.

This module deliberately renders *projections*.  It does not own process truth,
validation truth, progress truth, or reuse truth.  Every rendered field either
comes from an explicit RUN/EXO/RER/validation/environment reference or is a
pure, deterministic summary of those references.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Sequence

_SECRET_RE = re.compile(r"(?i)(token|secret|password|passwd|credential|api[_-]?key|authorization)")


def _stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def projection_digest(value: Any) -> str:
    return hashlib.sha256(_stable_json(value).encode("utf-8")).hexdigest()


def redact_value(key: str, value: Any) -> Any:
    if _SECRET_RE.search(key):
        return "<redacted>"
    # Presentation event details may contain nested dictionaries or lists.
    # Recursively remove secret-bearing values before machine serialization;
    # shallow redaction leaves credentials inside otherwise harmless fields.
    if isinstance(value, Mapping):
        return {str(k): redact_value(str(k), v) for k, v in sorted(value.items(), key=lambda x: str(x[0]))}
    if isinstance(value, (list, tuple)):
        return [redact_value(key, v) for v in value]
    if isinstance(value, str) and re.search(r"(?i)(bearer\s+[a-z0-9._-]+|(?:token|password|passwd|secret|api[_-]?key)=[^\s]+)", value):
        return "<redacted>"
    return value


def redact_mapping(values: Mapping[str, Any]) -> dict[str, Any]:
    return {str(k): redact_value(str(k), v) for k, v in sorted(values.items())}


class PresentationSurface(str, Enum):
    MACHINE = "machine"
    TERMINAL = "terminal"
    TUI = "tui"
    DESKTOP = "desktop"


@dataclass(frozen=True)
class CanonicalReference:
    authority: str
    ref: str
    kind: str
    digest: str | None = None

    def as_dict(self) -> dict[str, Any]:
        data = {"authority": self.authority, "ref": self.ref, "kind": self.kind}
        if self.digest:
            data["digest"] = self.digest
        return data


@dataclass(frozen=True)
class PresentationEvent:
    id: str
    authority: str
    status: str
    label: str
    timestamp: str | None = None
    progress: float | None = None
    refs: tuple[CanonicalReference, ...] = ()
    detail: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "authority": self.authority,
            "status": self.status,
            "label": self.label,
            "refs": [r.as_dict() for r in self.refs],
        }
        if self.timestamp is not None:
            payload["timestamp"] = self.timestamp
        if self.progress is not None:
            payload["progress"] = self.progress
        if self.detail:
            payload["detail"] = redact_mapping(self.detail)
        return payload


@dataclass(frozen=True)
class PresentationProjection:
    surface: PresentationSurface
    title: str
    summary: str
    status: str
    events: tuple[PresentationEvent, ...]
    refs: tuple[CanonicalReference, ...]
    truncated: bool = False
    cursor: str | None = None
    generated_truth: bool = False

    def as_machine(self) -> dict[str, Any]:
        payload = {
            "schema_version": 1,
            "surface": self.surface.value,
            "title": self.title,
            "summary": self.summary,
            "status": self.status,
            "events": [event.as_dict() for event in self.events],
            "refs": [ref.as_dict() for ref in self.refs],
            "truncated": self.truncated,
            "cursor": self.cursor,
            "generated_truth": self.generated_truth,
        }
        payload["projection_digest"] = projection_digest({k: v for k, v in payload.items() if k != "projection_digest"})
        return payload

    def terminal_rows(self) -> list[str]:
        rows = [f"{self.title}: {self.status} — {self.summary}"]
        for event in self.events:
            pct = "" if event.progress is None else f" {event.progress:.0%}"
            rows.append(f"{event.status.upper():9} {event.label}{pct} [{event.authority}:{event.id}]")
        if self.truncated:
            rows.append(f"… truncated; cursor={self.cursor}")
        from .host_context import display_home
        return [display_home(row) for row in rows]


def status_from_exo(records: Sequence[Mapping[str, Any]], *, surface: PresentationSurface = PresentationSurface.MACHINE, limit: int = 50) -> PresentationProjection:
    limited = list(records[:limit])
    truncated = len(records) > limit
    events: list[PresentationEvent] = []
    refs: list[CanonicalReference] = []
    for index, record in enumerate(limited):
        authority = str(record.get("authority", "EXO"))
        ref = str(record.get("ref", f"exo:{index}"))
        digest = str(record.get("digest", "")) or None
        cref = CanonicalReference(authority=authority, ref=ref, kind=str(record.get("kind", "execution-node")), digest=digest)
        refs.append(cref)
        events.append(
            PresentationEvent(
                id=str(record.get("id", ref)),
                authority=authority,
                status=str(record.get("status", "unknown")),
                label=str(record.get("label", record.get("id", ref))),
                timestamp=record.get("timestamp"),
                progress=record.get("progress"),
                refs=(cref,),
                detail=dict(record.get("detail", {})),
            )
        )
    # Preserve EXO terminal and nonterminal semantics: absence of a failure
    # event must never be interpreted as proof of success.
    # Truncation affects display only, NEVER terminal truth. A failure after
    # the visible window must not let a TUI, HUD or machine projection pass.
    states = {str(record.get("status") or "unknown").strip().lower() for record in records}
    if not records:
        status = "empty"
    elif states & {"failed", "error"}:
        status = "failed"
    elif states & {"blocked", "cancelled", "canceled", "aborted"}:
        status = "blocked" if "blocked" in states else "cancelled"
    elif states & {"running", "pending", "rerun", "planned", "queued"}:
        status = "running"
    elif states & {"unknown", "interrupted"} or not states.issubset({"passed", "succeeded", "reused", "skipped", "not-applicable"}):
        status = "unknown"
    elif states <= {"skipped", "not-applicable"}:
        status = "skipped"
    elif "skipped" in states:
        status = "unknown"
    else:
        status = "passed"
    summary = f"{len(events)} canonical event(s) projected from EXO/RUN records"
    cursor = None if not truncated else refs[-1].ref if refs else "start"
    return PresentationProjection(surface, "Execution status", summary, status, tuple(events), tuple(refs), truncated, cursor)


def validation_verdict_projection(contract: Mapping[str, Any], evidence: Mapping[str, Any], *, surface: PresentationSurface = PresentationSurface.MACHINE) -> PresentationProjection:
    required = tuple(contract.get("required", ()))
    optional = tuple(contract.get("optional", ()))
    satisfied = set(evidence.get("satisfied", ()))
    not_applicable = set(evidence.get("not_applicable", ()))
    skipped = set(evidence.get("skipped", ()))
    missing = [check for check in required if check not in satisfied and check not in not_applicable]
    invalid_skips = [check for check in required if check in skipped and check not in not_applicable]
    status = "passed" if not missing and not invalid_skips else "failed"
    refs = tuple(CanonicalReference("validation", str(r), "validation-evidence") for r in evidence.get("refs", ()))
    events = [
        PresentationEvent(
            id=str(check),
            authority="validation",
            status="not-applicable" if check in not_applicable else "passed" if check in satisfied else "failed",
            label=str(check),
            refs=refs,
            detail={"required": True},
        )
        for check in required
    ]
    for check in optional:
        events.append(
            PresentationEvent(
                id=str(check),
                authority="validation",
                status="passed" if check in satisfied else "optional",
                label=str(check),
                refs=refs,
                detail={"required": False},
            )
        )
    summary = "validation contract satisfied" if status == "passed" else f"missing={missing} invalid_skips={invalid_skips}"
    return PresentationProjection(surface, "Validation verdict", summary, status, tuple(events), refs)


def reuse_explain_projection(decisions: Sequence[Mapping[str, Any]], *, surface: PresentationSurface = PresentationSurface.MACHINE) -> PresentationProjection:
    events: list[PresentationEvent] = []
    refs: list[CanonicalReference] = []
    for i, decision in enumerate(decisions):
        disposition = str(decision.get("disposition", "run"))
        authority = str(decision.get("authority", "RER"))
        ref = str(decision.get("ref", f"rer:{i}"))
        cref = CanonicalReference(authority, ref, "reuse-decision", decision.get("digest"))
        refs.append(cref)
        status = "reused" if disposition == "reuse" else "rerun" if disposition in {"run", "rerun", "invalidated"} else disposition
        events.append(
            PresentationEvent(
                id=str(decision.get("node", ref)),
                authority=authority,
                status=status,
                label=str(decision.get("reason", disposition)),
                refs=(cref,),
                detail={"source_proof": decision.get("source_proof"), "override": decision.get("override")},
            )
        )
    status = "rerun" if any(event.status == "rerun" for event in events) else "reused" if events else "empty"
    return PresentationProjection(surface, "Reuse explanation", f"{len(events)} reuse decision(s)", status, tuple(events), tuple(refs))


def compose_dashboard(*projections: PresentationProjection, surface: PresentationSurface = PresentationSurface.TUI, limit: int = 100) -> PresentationProjection:
    events: list[PresentationEvent] = []
    refs: list[CanonicalReference] = []
    for projection in projections:
        events.extend(projection.events)
        refs.extend(projection.refs)
    truncated = len(events) > limit
    if truncated:
        events = events[:limit]
    # Aggregate canonical truth BEFORE truncating events for the UI. An
    # unrecognized/blocked/cancelled projection is never a green dashboard.
    # Successful child projections cannot mask an adverse child hidden below
    # the display limit.
    status_order = {
        "failed": 90, "error": 90,
        "blocked": 80, "cancelled": 80, "canceled": 80, "aborted": 80,
        "running": 70, "pending": 70, "planned": 70, "queued": 70,
        "rerun": 60, "unknown": 50, "interrupted": 50,
        "skipped": 40, "not-applicable": 30,
        "passed": 20, "succeeded": 20, "reused": 20,
        "empty": 0,
    }
    # Do not trust a green summary when one of its canonical child events
    # carries a failure, including events beyond the visible render limit.
    states = [str(p.status or "unknown").strip().lower() for p in projections]
    states.extend(str(event.status or "unknown").strip().lower()
                  for projection in projections for event in projection.events)
    states = [s if s in status_order else "unknown" for s in states]
    status = max(states, key=status_order.__getitem__, default="empty")
    return PresentationProjection(
        surface=surface,
        title="Devtool dashboard",
        summary=f"{len(projections)} projection(s), {len(events)} rendered event(s)",
        status=status,
        events=tuple(events),
        refs=tuple(refs),
        truncated=truncated,
        cursor=events[-1].id if truncated and events else None,
    )


def gradle_takeover_projection(
    records: Sequence[Mapping[str, Any]],
    *,
    surface: PresentationSurface = PresentationSurface.MACHINE,
) -> PresentationProjection:
    """Project canonical Gradle takeover evidence without owning execution truth.

    Each input must be a RUN/EXO-style record whose ``metadata`` contains the
    canonical ``gradle_takeover`` receipt emitted by the execution layer.  The
    projection deliberately keeps only receipt/config/launcher identity fields;
    process argv/stdout/stderr remain owned by RUN/EXO.
    """

    events: list[PresentationEvent] = []
    refs: list[CanonicalReference] = []
    modes: set[str] = set()
    scopes: set[str] = set()
    origins: set[str] = set()
    enabled_states: set[str] = set()

    for index, record in enumerate(records):
        metadata_raw = record.get("metadata", record)
        if not isinstance(metadata_raw, Mapping):
            continue
        takeover_raw = metadata_raw.get("gradle_takeover")
        if not isinstance(takeover_raw, Mapping):
            continue
        config = takeover_raw.get("config") if isinstance(takeover_raw.get("config"), Mapping) else {}
        launcher = takeover_raw.get("launcher") if isinstance(takeover_raw.get("launcher"), Mapping) else {}
        receipt = takeover_raw.get("receipt") if isinstance(takeover_raw.get("receipt"), Mapping) else {}
        if not receipt:
            continue

        authority = str(record.get("authority", "RUN") or "RUN")
        ref_value = str(
            record.get("ref")
            or record.get("run_ref")
            or metadata_raw.get("run_ref")
            or receipt.get("receipt_id")
            or f"gradle-takeover:{index}"
        )
        digest = str(record.get("digest") or metadata_raw.get("gradle_takeover_semantic_identity") or "") or None
        cref = CanonicalReference(authority, ref_value, "gradle-takeover-receipt", digest)
        refs.append(cref)

        enabled = bool(config.get("enabled", receipt.get("enabled", False)))
        mode = str(config.get("mode") or receipt.get("mode") or "off")
        scope = str(config.get("scope") or receipt.get("scope") or "devtool")
        origin = str(receipt.get("origin") or metadata_raw.get("gradle_takeover_origin") or "unknown")
        intent = str(receipt.get("intent") or "work")
        requested = str(receipt.get("requested_launcher") or launcher.get("requested") or "auto")
        real = str(receipt.get("real_launcher") or launcher.get("executable") or "unknown")
        canonicalized = bool(receipt.get("canonicalized", False))
        bypass = str(receipt.get("bypass_reason") or "")
        receipt_id = str(receipt.get("receipt_id") or metadata_raw.get("gradle_takeover_receipt_id") or "")

        modes.add(mode)
        scopes.add(scope)
        origins.add(origin)
        enabled_states.add("enabled" if enabled else "disabled")
        result_status = str(record.get("status") or "passed")
        label = (
            f"{origin}/{intent}: {requested} -> {real}; "
            f"mode={mode} scope={scope}; "
            + ("canonical" if canonicalized else f"bypass={bypass or 'none'}")
        )
        events.append(
            PresentationEvent(
                id=receipt_id or ref_value,
                authority=authority,
                status=result_status,
                label=label,
                refs=(cref,),
                detail={
                    "enabled": enabled,
                    "mode": mode,
                    "scope": scope,
                    "origin": origin,
                    "intent": intent,
                    "requested_launcher": requested,
                    "real_launcher": real,
                    "canonicalized": canonicalized,
                    "bypass_reason": bypass,
                    "receipt_id": receipt_id,
                    "semantic_identity": str(metadata_raw.get("gradle_takeover_semantic_identity") or ""),
                    "destination_identity": str(receipt.get("destination_identity") or ""),
                    "launcher_identity": str(receipt.get("launcher_identity") or ""),
                },
            )
        )

    failed = any(event.status in {"failed", "error"} for event in events)
    running = any(event.status in {"running", "pending"} for event in events)
    status = "failed" if failed else "running" if running else "passed" if events else "empty"
    if not events:
        summary = "no canonical Gradle takeover receipt is present"
    else:
        summary = (
            f"{len(events)} canonical takeover receipt(s); "
            f"state={','.join(sorted(enabled_states))}; "
            f"mode={','.join(sorted(modes))}; scope={','.join(sorted(scopes))}; "
            f"origin={','.join(sorted(origins))}"
        )
    return PresentationProjection(
        surface,
        "Gradle takeover",
        summary,
        status,
        tuple(events),
        tuple(refs),
    )


def environment_doctor_projection(records: Sequence[Mapping[str, Any]], *, surface: PresentationSurface = PresentationSurface.TERMINAL) -> PresentationProjection:
    events: list[PresentationEvent] = []
    refs: list[CanonicalReference] = []
    for i, record in enumerate(records):
        cref = CanonicalReference("ENV", str(record.get("ref", f"env:{i}")), "environment-explain", record.get("digest"))
        refs.append(cref)
        events.append(
            PresentationEvent(
                id=str(record.get("id", cref.ref)),
                authority="ENV",
                status=str(record.get("status", "info")),
                label=str(record.get("message", record.get("id", cref.ref))),
                refs=(cref,),
                detail=redact_mapping(dict(record.get("detail", {}))),
            )
        )
    status = "failed" if any(e.status in {"error", "failed"} for e in events) else "passed" if events else "empty"
    return PresentationProjection(surface, "Environment doctor", f"{len(events)} ENV explanation(s)", status, tuple(events), tuple(refs))


def assert_projection_is_reference_only(projection: PresentationProjection) -> None:
    machine = projection.as_machine()
    forbidden = ("stdout", "stderr", "argv", "heartbeat_owner", "process_attempt")
    encoded = _stable_json(machine)
    leaked = [item for item in forbidden if item in encoded]
    if leaked:
        raise AssertionError(f"projection contains validation/execution-owned truth: {leaked}")
    if machine.get("generated_truth") is not False:
        raise AssertionError("presentation projection attempted to own generated truth")

class PresentationProfile(str, Enum):
    COMPACT = "compact"
    STANDARD = "standard"
    DETAILED = "detailed"


@dataclass(frozen=True)
class SurfaceCapability:
    id: str
    supported: bool
    fallback: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload = {"id": self.id, "supported": self.supported}
        if self.fallback:
            payload["fallback"] = self.fallback
        return payload


@dataclass(frozen=True)
class PresentationAction:
    id: str
    label: str
    intent: str
    enabled: bool
    refs: tuple[CanonicalReference, ...] = ()
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "intent": self.intent,
            "enabled": self.enabled,
            "refs": [ref.as_dict() for ref in self.refs],
        }
        if self.reason:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True)
class DiagnosticSection:
    title: str
    body: str
    refs: tuple[CanonicalReference, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "body": self.body,
            "refs": [ref.as_dict() for ref in self.refs],
        }


@dataclass(frozen=True)
class LayoutIntent:
    surface: PresentationSurface
    profile: PresentationProfile
    width: int
    panes: int
    density: str
    capabilities: tuple[SurfaceCapability, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "surface": self.surface.value,
            "profile": self.profile.value,
            "width": self.width,
            "panes": self.panes,
            "density": self.density,
            "capabilities": [cap.as_dict() for cap in self.capabilities],
        }


@dataclass(frozen=True)
class PresentationView:
    projection: PresentationProjection
    layout: LayoutIntent
    sections: tuple[DiagnosticSection, ...]
    actions: tuple[PresentationAction, ...]

    def as_machine(self) -> dict[str, Any]:
        payload = {
            "schema_version": 2,
            "projection": self.projection.as_machine(),
            "layout": self.layout.as_dict(),
            "sections": [section.as_dict() for section in self.sections],
            "actions": [action.as_dict() for action in self.actions],
            "refs": [ref.as_dict() for ref in self.refs],
            "generated_truth": False,
        }
        payload["view_digest"] = projection_digest({k: v for k, v in payload.items() if k != "view_digest"})
        return payload

    @property
    def refs(self) -> tuple[CanonicalReference, ...]:
        refs: list[CanonicalReference] = list(self.projection.refs)
        for section in self.sections:
            refs.extend(section.refs)
        for action in self.actions:
            refs.extend(action.refs)
        unique: dict[tuple[str, str, str], CanonicalReference] = {}
        for ref in refs:
            unique.setdefault((ref.authority, ref.ref, ref.kind), ref)
        return tuple(unique.values())

    def terminal_text(self) -> str:
        lines = self.projection.terminal_rows()
        if self.sections:
            lines.append("")
            for section in self.sections:
                lines.append(f"{section.title}: {section.body}")
        enabled = [action for action in self.actions if action.enabled]
        if enabled:
            lines.append("")
            lines.append("Actions: " + ", ".join(f"{action.id}={action.label}" for action in enabled))
        from .host_context import display_home
        return display_home("\n".join(lines))


def _normalize_surface(value: PresentationSurface | str) -> PresentationSurface:
    if isinstance(value, PresentationSurface):
        return value
    return PresentationSurface(str(value))


def _normalize_profile(value: PresentationProfile | str) -> PresentationProfile:
    if isinstance(value, PresentationProfile):
        return value
    text = str(value or PresentationProfile.STANDARD.value).strip().lower()
    if text not in {p.value for p in PresentationProfile}:
        text = PresentationProfile.STANDARD.value
    return PresentationProfile(text)


def status_severity(status: str) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in {"failed", "error"}:
        return "error"
    if normalized in {"running", "pending", "rerun"}:
        return "active"
    if normalized in {"passed", "reused", "not-applicable"}:
        return "success"
    if normalized in {"optional", "empty"}:
        return "neutral"
    return "unknown"


def resolve_surface_capabilities(surface: PresentationSurface | str, *, requested: Iterable[str] = ()) -> tuple[SurfaceCapability, ...]:
    surface = _normalize_surface(surface)
    support = {
        PresentationSurface.MACHINE: {"structured", "refs", "actions", "sections", "cursor"},
        PresentationSurface.TERMINAL: {"text", "refs", "sections", "actions"},
        PresentationSurface.TUI: {"text", "refs", "sections", "actions", "cursor", "panes"},
        PresentationSurface.DESKTOP: {"structured", "refs", "sections", "actions", "cursor", "panes", "notifications"},
    }[surface]
    requested_set = set(str(item).strip().lower() for item in requested if str(item).strip())
    required = requested_set or {"refs", "sections", "actions"}
    result: list[SurfaceCapability] = []
    for cap in sorted(required):
        supported = cap in support
        fallback = "structured" if cap == "panes" and not supported else "text" if not supported else ""
        result.append(SurfaceCapability(cap, supported, fallback))
    return tuple(result)


def resolve_layout_intent(
    surface: PresentationSurface | str,
    *,
    width: int = 80,
    profile: PresentationProfile | str = PresentationProfile.STANDARD,
    requested_capabilities: Iterable[str] = (),
) -> LayoutIntent:
    surface = _normalize_surface(surface)
    profile = _normalize_profile(profile)
    width = max(20, int(width or 80))
    if profile == PresentationProfile.COMPACT or width < 72:
        panes = 1
        density = "compact"
    elif surface in {PresentationSurface.TUI, PresentationSurface.DESKTOP} and width >= 120:
        panes = 3 if profile == PresentationProfile.DETAILED else 2
        density = "comfortable"
    else:
        panes = 1 if surface == PresentationSurface.TERMINAL else 2
        density = "standard"
    return LayoutIntent(surface, profile, width, panes, density, resolve_surface_capabilities(surface, requested=requested_capabilities))


def diagnostic_sections_from_projection(projection: PresentationProjection) -> tuple[DiagnosticSection, ...]:
    refs = projection.refs
    severity = status_severity(projection.status)
    sections = [
        DiagnosticSection("What happened", f"{projection.title} is {projection.status}: {projection.summary}", refs),
        DiagnosticSection("Where", ", ".join(f"{ref.authority}:{ref.ref}" for ref in refs[:5]) or "No canonical reference", refs[:5]),
    ]
    if severity == "error":
        sections.insert(1, DiagnosticSection("Why", "One or more canonical events or validation checks reported failure.", refs))
        sections.append(DiagnosticSection("What you can do", "Inspect the referenced RUN/EXO/validation evidence and rerun the failed node or validation phase.", refs))
    elif severity == "active":
        sections.insert(1, DiagnosticSection("Why", "Canonical execution records still contain running, pending, or rerun work.", refs))
        sections.append(DiagnosticSection("What you can do", "Continue watching canonical RUN/EXO records or request the next semantic control action.", refs))
    else:
        sections.insert(1, DiagnosticSection("Why", "Canonical references are sufficient for the current presentation state.", refs))
    if projection.truncated:
        sections.append(DiagnosticSection("Technical details", f"Projection is bounded and can continue from cursor {projection.cursor}.", refs[-1:] if refs else ()))
    return tuple(sections)


def actions_for_projection(projection: PresentationProjection) -> tuple[PresentationAction, ...]:
    refs = projection.refs
    severity = status_severity(projection.status)
    actions = [PresentationAction("open-evidence", "Open evidence", "open_refs", bool(refs), refs, "canonical refs available" if refs else "no refs")]
    if severity == "error":
        actions.append(PresentationAction("rerun-failed", "Rerun failed", "validation_control:rerun_failed", True, refs))
    elif severity == "active":
        actions.append(PresentationAction("watch", "Watch progress", "follow_cursor", True, refs))
    else:
        actions.append(PresentationAction("copy-summary", "Copy summary", "copy_projection_summary", True, refs[:1]))
    if projection.truncated:
        actions.append(PresentationAction("next-page", "Next page", "follow_cursor", True, refs[-1:] if refs else ()))
    return tuple(actions)


def render_projection_view(
    projection: PresentationProjection,
    *,
    surface: PresentationSurface | str | None = None,
    width: int = 80,
    profile: PresentationProfile | str = PresentationProfile.STANDARD,
    requested_capabilities: Iterable[str] = (),
) -> PresentationView:
    chosen_surface = _normalize_surface(surface or projection.surface)
    layout = resolve_layout_intent(chosen_surface, width=width, profile=profile, requested_capabilities=requested_capabilities)
    projected = PresentationProjection(
        surface=chosen_surface,
        title=projection.title,
        summary=projection.summary,
        status=projection.status,
        events=projection.events,
        refs=projection.refs,
        truncated=projection.truncated,
        cursor=projection.cursor,
        generated_truth=False,
    )
    return PresentationView(projected, layout, diagnostic_sections_from_projection(projected), actions_for_projection(projected))


def assert_view_is_reference_only(view: PresentationView) -> None:
    assert_projection_is_reference_only(view.projection)
    machine = view.as_machine()
    encoded = _stable_json(machine)
    forbidden = ("stdout", "stderr", "argv", "heartbeat_owner", "process_attempt")
    leaked = [item for item in forbidden if item in encoded]
    if leaked:
        raise AssertionError(f"presentation view contains execution-owned truth: {leaked}")
    if machine.get("generated_truth") is not False:
        raise AssertionError("presentation view attempted to own generated truth")

class PresentationConsumer(str, Enum):
    MACHINE = "machine"
    TERMINAL = "terminal"
    TUI = "tui"
    DESKTOP = "desktop"
    HUD = "hud"
    IPC = "ipc"


@dataclass(frozen=True)
class RenderedSurface:
    consumer: PresentationConsumer
    payload: Mapping[str, Any]
    refs: tuple[CanonicalReference, ...]
    actions: tuple[PresentationAction, ...]
    parity_key: str
    fidelity: str = "full"
    generated_truth: bool = False

    def as_dict(self) -> dict[str, Any]:
        data = {
            "consumer": self.consumer.value,
            "payload": dict(self.payload),
            "refs": [ref.as_dict() for ref in self.refs],
            "actions": [action.as_dict() for action in self.actions],
            "parity_key": self.parity_key,
            "fidelity": self.fidelity,
            "generated_truth": self.generated_truth,
        }
        data["render_digest"] = projection_digest({k: v for k, v in data.items() if k != "render_digest"})
        return data


@dataclass(frozen=True)
class PresentationBundle:
    source_view: PresentationView
    renders: tuple[RenderedSurface, ...]
    parity: Mapping[str, Any]

    def as_machine(self) -> dict[str, Any]:
        payload = {
            "schema_version": 3,
            "source_view": self.source_view.as_machine(),
            "renders": [render.as_dict() for render in self.renders],
            "parity": dict(self.parity),
            "refs": [ref.as_dict() for ref in self.refs],
            "generated_truth": False,
        }
        payload["bundle_digest"] = projection_digest({k: v for k, v in payload.items() if k != "bundle_digest"})
        return payload

    @property
    def refs(self) -> tuple[CanonicalReference, ...]:
        unique: dict[tuple[str, str, str], CanonicalReference] = {}
        for ref in self.source_view.refs:
            unique.setdefault((ref.authority, ref.ref, ref.kind), ref)
        for render in self.renders:
            for ref in render.refs:
                unique.setdefault((ref.authority, ref.ref, ref.kind), ref)
        return tuple(unique.values())


def normalize_consumer(value: PresentationConsumer | PresentationSurface | str) -> PresentationConsumer:
    if isinstance(value, PresentationConsumer):
        return value
    if isinstance(value, PresentationSurface):
        return PresentationConsumer(value.value)
    text = str(value or PresentationConsumer.MACHINE.value).strip().lower().replace("android-hud", "hud")
    if text not in {consumer.value for consumer in PresentationConsumer}:
        raise ValueError(f"unknown presentation consumer: {value}")
    return PresentationConsumer(text)


def consumer_surface(consumer: PresentationConsumer | PresentationSurface | str) -> PresentationSurface:
    consumer = normalize_consumer(consumer)
    if consumer == PresentationConsumer.HUD:
        return PresentationSurface.TERMINAL
    if consumer == PresentationConsumer.IPC:
        return PresentationSurface.MACHINE
    return PresentationSurface(consumer.value)


def parity_identity(view: PresentationView) -> dict[str, Any]:
    refs = [ref.as_dict() for ref in view.refs]
    actions = [action.intent for action in view.actions if action.enabled]
    return {
        "status": view.projection.status,
        "severity": status_severity(view.projection.status),
        "ref_digest": projection_digest(refs),
        "action_intents": tuple(sorted(actions)),
    }


def _render_terminal_payload(view: PresentationView) -> dict[str, Any]:
    return {
        "format": "plain-text",
        "text": view.terminal_text(),
        "line_count": len(view.terminal_text().splitlines()),
    }


def _render_tui_payload(view: PresentationView) -> dict[str, Any]:
    return {
        "format": "structured-tui",
        "title": view.projection.title,
        "status": view.projection.status,
        "panes": view.layout.panes,
        "density": view.layout.density,
        "sections": [section.as_dict() for section in view.sections],
        "actions": [action.as_dict() for action in view.actions],
        "cursor": view.projection.cursor,
    }


def _render_desktop_payload(view: PresentationView) -> dict[str, Any]:
    severity = status_severity(view.projection.status)
    return {
        "format": "desktop-card",
        "window_title": view.projection.title,
        "status": view.projection.status,
        "severity": severity,
        "notification": severity in {"error", "active"},
        "panels": [section.as_dict() for section in view.sections],
        "actions": [action.as_dict() for action in view.actions],
    }


def _render_hud_payload(view: PresentationView) -> dict[str, Any]:
    enabled_actions = [action.as_dict() for action in view.actions if action.enabled]
    return {
        "format": "android-live-hud",
        "chip": f"{view.projection.title}: {view.projection.status}",
        "severity": status_severity(view.projection.status),
        "summary": view.projection.summary,
        "primary_action": enabled_actions[0] if enabled_actions else None,
        "refs": [ref.as_dict() for ref in view.refs[:3]],
    }


def _render_ipc_payload(view: PresentationView) -> dict[str, Any]:
    machine = view.as_machine()
    return {
        "format": "presentation-view-v2",
        "schema_version": machine["schema_version"],
        "status": machine["projection"]["status"],
        "view_digest": machine["view_digest"],
        "refs": machine["refs"],
        "actions": machine["actions"],
    }


def render_for_consumer(view: PresentationView, consumer: PresentationConsumer | PresentationSurface | str) -> RenderedSurface:
    assert_view_is_reference_only(view)
    consumer = normalize_consumer(consumer)
    renderers = {
        PresentationConsumer.MACHINE: lambda v: v.as_machine(),
        PresentationConsumer.TERMINAL: _render_terminal_payload,
        PresentationConsumer.TUI: _render_tui_payload,
        PresentationConsumer.DESKTOP: _render_desktop_payload,
        PresentationConsumer.HUD: _render_hud_payload,
        PresentationConsumer.IPC: _render_ipc_payload,
    }
    payload = renderers[consumer](view)
    identity = parity_identity(view)
    parity_key = projection_digest(identity)
    fidelity = "compact" if consumer == PresentationConsumer.HUD else "full"
    render = RenderedSurface(consumer, payload, view.refs, view.actions, parity_key, fidelity)
    assert_render_is_reference_only(render)
    return render


def build_presentation_bundle(
    projection: PresentationProjection,
    *,
    consumers: Iterable[PresentationConsumer | PresentationSurface | str] = (
        PresentationConsumer.MACHINE,
        PresentationConsumer.TERMINAL,
        PresentationConsumer.TUI,
        PresentationConsumer.DESKTOP,
        PresentationConsumer.HUD,
        PresentationConsumer.IPC,
    ),
    width: int = 120,
    profile: PresentationProfile | str = PresentationProfile.STANDARD,
) -> PresentationBundle:
    normalized = tuple(normalize_consumer(consumer) for consumer in consumers)
    base_surface = consumer_surface(normalized[0]) if normalized else projection.surface
    requested = {"refs", "sections", "actions", "cursor", "panes", "notifications"}
    view = render_projection_view(projection, surface=base_surface, width=width, profile=profile, requested_capabilities=requested)
    renders = tuple(render_for_consumer(view, consumer) for consumer in normalized)
    parity = cross_surface_parity(renders)
    bundle = PresentationBundle(view, renders, parity)
    assert_bundle_is_reference_only(bundle)
    return bundle


def cross_surface_parity(renders: Sequence[RenderedSurface]) -> dict[str, Any]:
    keys = {render.parity_key for render in renders}
    actions = {render.consumer.value: [action.intent for action in render.actions if action.enabled] for render in renders}
    refs = {render.consumer.value: [ref.as_dict() for ref in render.refs] for render in renders}
    return {
        "surface_count": len(renders),
        "parity_key": next(iter(keys)) if len(keys) == 1 else None,
        "consistent": len(keys) <= 1,
        "consumers": [render.consumer.value for render in renders],
        "action_intents_by_consumer": actions,
        "refs_by_consumer": refs,
    }


def assert_render_is_reference_only(render: RenderedSurface) -> None:
    encoded = _stable_json(render.as_dict())
    forbidden = ("stdout", "stderr", "argv", "heartbeat_owner", "process_attempt")
    leaked = [item for item in forbidden if item in encoded]
    if leaked:
        raise AssertionError(f"surface render contains execution-owned truth: {leaked}")
    if render.generated_truth is not False:
        raise AssertionError("surface render attempted to own generated truth")


def assert_bundle_is_reference_only(bundle: PresentationBundle) -> None:
    encoded = _stable_json(bundle.as_machine())
    forbidden = ("stdout", "stderr", "argv", "heartbeat_owner", "process_attempt")
    leaked = [item for item in forbidden if item in encoded]
    if leaked:
        raise AssertionError(f"presentation bundle contains execution-owned truth: {leaked}")
    if bundle.as_machine().get("generated_truth") is not False:
        raise AssertionError("presentation bundle attempted to own generated truth")
    if not bundle.parity.get("consistent", False):
        raise AssertionError("cross-surface renders do not preserve parity identity")

