"""Transactional numeric telemetry and content-free learning provenance.

These records capture observations, not permission to serve pooled rankings.
"""

import hashlib
import json
import math
from collections import Counter

from sqlalchemy import event, select
from sqlalchemy.orm import Session as SyncSession

from app.models.engine import EngineEvent
from app.models.entities import uid

EVENT_VERSION = "foundation-events-v1"
TRACKED = {
    "AuditRun": "job_state",
    "IdeaVersion": "idea_version",
    "DailySet": "daily_set_created",
    "IntelligenceBrief": "brief_frozen",
    "Publication": "publication_match",
    "Outcome": "outcome_observed",
    "IdeaState": "idea_action",
    "CreatorProfile": "profile_changed",
}


def finite(value):
    return (
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def usage_record(db, user_id, key, category, *, cost=None, **facts):
    if cost is not None and not finite(cost):
        cost = None
    row = EngineEvent(
        user_id=user_id,
        event_key="usage:" + key,
        kind="operational_usage",
        subject_id=facts.get("run_id"),
        data={
            "version": EVENT_VERSION,
            "platform": "instagram",
            "category": category,
            "cost_usd": cost,
            "price_status": "reported" if cost is not None else "unknown",
            **facts,
        },
    )
    db.add(row)
    return row


@event.listens_for(SyncSession, "before_flush")
def capture_changes(session, flush_context, instances):
    # Changes and their evidence pointers commit or roll back atomically.
    from app.models.engine import MediaUpload, SourceEvidence
    from app.models.entities import AuditRun, InstagramAccount, LLMCall, Reel

    consent_by_user = {}
    changed = list(session.new) + list(session.dirty)
    owner_ids = {
        row.user_id
        for row in changed
        if hasattr(row, "user_id")
        and row.user_id
        and (
            type(row).__name__ in TRACKED
            or isinstance(row, (LLMCall, MediaUpload, SourceEvidence, Reel))
            or isinstance(row, EngineEvent)
            and row.kind == "operational_usage"
        )
    }
    identities = (
        {
            r.user_id: {"account_id": r.id, "provider_user_id": r.ig_user_id}
            for r in session.scalars(
                select(InstagramAccount).where(InstagramAccount.user_id.in_(owner_ids))
            ).all()
        }
        if owner_ids
        else {}
    )

    def identity(user_id, run_id=None):
        result = identities.get(user_id, {"account_id": None, "provider_user_id": None})
        if run_id:
            run = session.get(AuditRun, run_id)
            if run and run.user_id == user_id and run.context.get("foundation_snapshot"):
                snap = run.context["foundation_snapshot"]
                return {
                    "account_id": snap.get("account_id"),
                    "provider_user_id": snap.get("provider_user_id"),
                }
        return result

    for row in changed:
        if (
            isinstance(row, (SourceEvidence, Reel))
            and row in session.new
            and "provider_user_id" not in (row.data or {})
        ):
            row.data = {**(row.data or {}), **identity(row.user_id)}
        if (
            isinstance(row, AuditRun)
            and row in session.new
            and not (row.context or {}).get("foundation_snapshot")
        ):
            row.context = {**(row.context or {}), "foundation_snapshot": identity(row.user_id)}
        if isinstance(row, EngineEvent):
            if row.kind == "operational_usage" and "account_id" not in row.data:
                row.data = {**row.data, **identity(row.user_id, row.data.get("run_id"))}
            continue
        name = type(row).__name__
        if name not in TRACKED and not isinstance(row, (LLMCall, MediaUpload)):
            continue
        if row in session.dirty and not session.is_modified(row, include_collections=True):
            continue
        if not row.user_id:
            continue
        if not row.id:
            row.id = uid()
        if name in TRACKED:
            data = {
                "version": EVENT_VERSION,
                "entity_type": name,
                "entity_id": row.id,
                "platform": "instagram",
                "product_domain": "creator",
                "pooled_serving_enabled": False,
                **identity(row.user_id, row.id if name == "AuditRun" else None),
            }
            # References only. Never copy captions, prompts, raw comments or scripts.
            for attr in [
                "idea_id",
                "number",
                "parent_number",
                "current_version",
                "source",
                "format",
                "objective",
                "origin",
                "version",
                "publication_id",
                "checkpoint",
                "account_id",
                "brief_id",
                "status",
            ]:
                value = getattr(row, attr, None)
                if isinstance(value, (str, int, bool)) or value is None:
                    if value is not None:
                        data[attr] = value
            if name == "IntelligenceBrief":
                brief = row.data or {}
                data["source_fingerprint"] = row.fingerprint
                data["policy_versions"] = brief.get("policy_versions", {})
            if name == "AuditRun":
                data["job_kind"] = row.kind
                data["foundation_snapshot"] = (row.context or {}).get("foundation_snapshot", {})
                data["cost_totals"] = row.cost_totals or {}
                data["steps"] = {
                    k: {"status": v.get("status"), "attempts": v.get("attempts", 0)}
                    for k, v in (row.steps or {}).items()
                }
            for source in [getattr(row, "data", None), getattr(row, "evidence_snapshot", None)]:
                if isinstance(source, dict):
                    citations = source.get("evidence", [])
                    if isinstance(citations, dict):
                        citations = [
                            c for lane in citations.values() if isinstance(lane, list) for c in lane
                        ]
                    if isinstance(citations, list):
                        data["evidence_ids"] = sorted(
                            {
                                c.get("source_id", c.get("id"))
                                for c in citations
                                if isinstance(c, dict)
                                and isinstance(c.get("source_id", c.get("id")), str)
                            }
                        )
                    guards = source.get("pattern_guards", [])
                    if isinstance(guards, list):
                        data["principle_ids"] = sorted(
                            {
                                g["pattern_id"]
                                for g in guards
                                if isinstance(g, dict) and isinstance(g.get("pattern_id"), str)
                            }
                        )
            if name == "Publication":
                data["baseline_fingerprint"] = hashlib.sha256(
                    json.dumps(row.baseline or {}, sort_keys=True, default=str).encode()
                ).hexdigest()
            # Record the actual consent state as of the event, not a later lookup.
            if row.user_id not in consent_by_user:
                from app.services.foundation_controls import latest_consent_query

                consent_by_user[row.user_id] = session.scalars(
                    latest_consent_query(row.user_id)
                ).all()
            decisions = consent_by_user[row.user_id]
            consent: dict = {}
            for decision in decisions:
                consent.setdefault(
                    decision.data["purpose"],
                    {
                        "decision_id": decision.id,
                        "policy_version": decision.data["policy_version"],
                        "granted": decision.data["granted"],
                    },
                )
            data["consent"] = consent
            session.add(
                EngineEvent(
                    user_id=row.user_id,
                    event_key="learning:" + uid(),
                    kind="learning_event",
                    subject_id=row.id,
                    data={"event": TRACKED[name], **data},
                )
            )
        if isinstance(row, LLMCall) and row in session.new:
            usage = row.usage or {}
            usage_record(
                session,
                row.user_id,
                "llm:" + row.id,
                "llm",
                cost=usage.get("cost"),
                run_id=row.run_id,
                model=row.model,
                prompt_version=row.prompt_version,
                task=row.task,
                success=row.success,
                tokens=usage.get("total_tokens"),
                latency_ms=usage.get("latency_ms"),
                schema_version=usage.get("schema_version"),
                route_version=usage.get("route_version"),
                provider_model=usage.get("provider_model"),
                attempts=usage.get("transport_attempts"),
                **identity(row.user_id, row.run_id),
            )
        if isinstance(row, MediaUpload) and row in session.new:
            usage_record(
                session,
                row.user_id,
                "storage:" + row.id,
                "storage",
                bytes_written=row.size_bytes,
                asset_id=row.id,
                success=True,
                cost_basis="unpriced_asset_write_not_recurring_storage_invoice",
                **identity(row.user_id),
            )


def summarize_usage(rows):
    data = [r.data for r in rows]
    categories = Counter(r["category"] for r in data)
    costs = [r["cost_usd"] for r in data if finite(r.get("cost_usd"))]
    latencies = sorted(r["latency_ms"] for r in data if finite(r.get("latency_ms")))

    def pct(p):
        return latencies[max(0, math.ceil(len(latencies) * p) - 1)] if latencies else None

    required = {"llm", "acquisition", "storage", "media", "comments", "infrastructure"}
    unknown = len(data) - len(costs)
    return {
        "records": len(data),
        "categories": dict(categories),
        "reported_cost_usd": round(sum(costs), 8),
        "unpriced_records": unknown,
        "all_in_cost_usd": round(sum(costs), 8)
        if data and not unknown and required <= set(categories)
        else None,
        "coverage": {
            k: "observed" if k in categories else "not_observed" for k in sorted(required)
        },
        "latency_ms": {"p50": pct(0.5), "p95": pct(0.95), "observations": len(latencies)},
        "failed_records": sum(r.get("success") is False for r in data),
        "reported_tokens": sum(r["tokens"] for r in data if finite(r.get("tokens"))),
        "bytes_written": sum(r["bytes_written"] for r in data if finite(r.get("bytes_written"))),
        "media_seconds": sum(r["media_seconds"] for r in data if finite(r.get("media_seconds"))),
        "items_observed": sum(r["items"] for r in data if finite(r.get("items"))),
        "limitations": [
            "Reported costs do not substitute for missing invoices or unsupported telemetry.",
            "Latency percentiles describe observed records, not unobserved traffic.",
        ],
    }
