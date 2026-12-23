"""Brands / commercial / subscription completion (Slice G).

Features: F019, F022, F031, F047, F128-F134, F141.

Evidence rules (non-negotiable):
* Opportunities come only from recorded ``BrandRegistry`` rows that are
  verified (registry status or an approved verification record whose
  evidence checklist passes) with a recorded open ``BrandProgramme``.
  Fewer than three real opportunities is reported as a shortage state;
  brands are never invented to fill the week.
* Pricing guidance is a distribution of recorded offers / agreed deals
  only, labelled with its basis and sample size; with no recorded deals
  it is explicitly unavailable.
* Claim checks compare draft text against recorded facts only.
* Stripe add-on checkout is env-gated through the existing billing
  patterns and fails honestly (503) when unconfigured.
* Subscription intelligence aggregates recorded subscription / usage /
  event rows; rates are suppressed for small cohorts (n < 5).

Persistence is the shared ``CompletionRecord`` table (kind-namespaced);
registry / programme / plan / subscription / usage rows are read-only.
Nothing here sends outreach: a pitch can only be recorded as sent by
the creator after creator approval.
"""

import os
import re
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.models.engine import BrandLead, Campaign, CreatorProfile, Invoice, PaymentEvent
from app.models.entities import now, uid
from app.models.platform import (
    BrandFit,
    BrandProgramme,
    BrandRegistry,
    SubscriptionPlan,
    UsageCounter,
    UserSubscription,
)
from app.services.billing import require_stripe, stripe_post
from app.services.engine_policy import aware

# --------------------------------------------------------------------------
# Constants / taxonomy
# --------------------------------------------------------------------------

DEFAULT_COOLDOWN_DAYS = 14
WEEKLY_TARGET = 3
SMALL_N = 5

DEFAULT_POLICY = {
    "weekly_cap": 3,
    "cooldown_days": DEFAULT_COOLDOWN_DAYS,
    "declined_cooldown_days": 90,
    "reservation_hours": 72,
    "max_active_reservations": 3,
    "followup_after_days": 7,
    "max_followups": 2,
}

# F019 opportunity types. Keys are canonical; aliases from programme kinds
# and the legacy lead types (paid/gifted/affiliate/ambassador) map onto them.
OPPORTUNITY_TYPES = {
    "sponsored_post": {"label": "Sponsored post", "disclosure": "#ad"},
    "gifted": {"label": "Gifted product review", "disclosure": "gifted"},
    "affiliate": {"label": "Affiliate programme", "disclosure": "affiliate link"},
    "ambassador": {"label": "Brand ambassador", "disclosure": "#ad"},
    "ugc": {"label": "UGC creation", "disclosure": None},
    "event": {"label": "Event appearance / coverage", "disclosure": "#ad"},
    "live": {"label": "Live session", "disclosure": "#ad"},
    "long_term_partnership": {"label": "Long-term partnership", "disclosure": "#ad"},
}
_TYPE_ALIASES = {
    "paid": "sponsored_post",
    "sponsored": "sponsored_post",
    "product_seeding": "gifted",
    "gifting": "gifted",
    "creator_programme": "affiliate",
    "program": "affiliate",
    "programme": "affiliate",
    "partnership": "long_term_partnership",
}

# F047 default add-on catalogue. Prices are NOT invented here: a SKU is
# purchasable only when an admin records it on a plan's ``data["addons"]``
# or sets STRIPE_ADDON_<SKU>_PRICE_ID (plus optional _PRICE_MINOR/_CURRENCY).
DEFAULT_ADDON_SKUS = [
    {
        "sku": "brand_outreach_addon",
        "name": "Brand outreach add-on",
        "description": "Brand leads, missions, pitches, invoices and brand discovery",
        "features": ["brand_outreach", "brand_discovery"],
        "quotas": {"brand_pitches_per_month": 60},
        "recurring": True,
    },
    {
        "sku": "multi_platform_addon",
        "name": "Multi-platform add-on",
        "description": "Connect additional social platforms as adapters activate",
        "features": ["multi_platform"],
        "quotas": {},
        "recurring": True,
    },
    {
        "sku": "priority_jobs_addon",
        "name": "Priority jobs add-on",
        "description": "Higher job concurrency allowance",
        "features": ["priority_jobs"],
        "quotas": {},
        "recurring": True,
    },
    {
        "sku": "extra_brand_pitches",
        "name": "Extra brand pitches (one-off pack)",
        "description": "Additional brand pitch quota for the current period",
        "features": [],
        "quotas": {"brand_pitches_per_month": 30},
        "recurring": False,
    },
]


def canonical_opportunity_type(value: str | None) -> str:
    key = re.sub(r"[^a-z0-9]+", "_", (value or "").casefold()).strip("_")
    return _TYPE_ALIASES.get(key, key or "sponsored_post")


def _domain_of(value: str | None) -> str:
    if not value:
        return ""
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return (parsed.hostname or "").lower().removeprefix("www.")


def _domain_matches(host: str, domain: str) -> bool:
    return bool(host and domain) and (host == domain or host.endswith("." + domain))


def _parse_dt(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return aware(value)
    try:
        return aware(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


class BrandsCompletionService:
    def __init__(self, db, user_id, clock=None):
        self.db, self.user_id = db, user_id
        self._clock = clock or now

    def _now(self) -> datetime:
        return aware(self._clock())

    # -- CompletionRecord helpers -------------------------------------------
    async def _records(self, kind: str, user_id: str | None = None):
        rows = (
            await self.db.scalars(
                select(CompletionRecord)
                .where(
                    CompletionRecord.user_id == (user_id or self.user_id),
                    CompletionRecord.kind == kind,
                )
                .order_by(CompletionRecord.created_at, CompletionRecord.id)
            )
        ).all()
        return list(rows)

    async def _add(self, kind, key, status, payload, origin="brand", numeric=None):
        row = CompletionRecord(
            user_id=self.user_id,
            kind=kind,
            key=key,
            status=status,
            origin=origin,
            numeric_value=numeric,
            payload=payload,
        )
        self.db.add(row)
        await self.db.flush()
        return row

    @staticmethod
    def _view(row: CompletionRecord) -> dict:
        return {
            "id": row.id,
            "kind": row.kind,
            "key": row.key,
            "status": row.status,
            "origin": row.origin,
            "payload": row.payload or {},
            "created_at": aware(row.created_at).isoformat() if row.created_at else None,
        }

    # -- Policy (F131 caps/cooldowns are configurable, 14d default) ----------
    async def get_policy(self) -> dict:
        rows = await self._records("brand_outreach_policy")
        stored = (rows[-1].payload or {}) if rows else {}
        return {**DEFAULT_POLICY, **{k: v for k, v in stored.items() if k in DEFAULT_POLICY}}

    async def set_policy(self, updates: dict) -> dict:
        unknown = set(updates) - set(DEFAULT_POLICY)
        if unknown:
            raise AppError("POLICY_UNKNOWN", f"Unknown policy fields: {sorted(unknown)}", 422)
        bounds = {
            "weekly_cap": (1, 20),
            "cooldown_days": (0, 365),
            "declined_cooldown_days": (0, 730),
            "reservation_hours": (1, 24 * 30),
            "max_active_reservations": (1, 20),
            "followup_after_days": (1, 90),
            "max_followups": (0, 10),
        }
        for field, value in updates.items():
            lo, hi = bounds[field]
            if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
                raise AppError("POLICY_INVALID", f"{field} must be an integer {lo}-{hi}", 422)
        policy = {**await self.get_policy(), **updates}
        rows = await self._records("brand_outreach_policy")
        if rows:
            rows[-1].payload = policy
            await self.db.flush()
        else:
            await self._add(
                "brand_outreach_policy", "policy", "active", policy, origin="creator_owned"
            )
        return policy

    # -- F128 verification workflow + permitted-use checks -------------------
    @staticmethod
    def permitted_use(
        brand: BrandRegistry, programme: BrandProgramme | None, intended_use: str
    ) -> dict:
        """Permitted-use check from recorded brand/programme data only.

        An open programme permits applying to that programme. Cold outreach
        requires an explicit recorded permission; absence is ``unknown``,
        never silently treated as permitted.
        """
        bdata, pdata = brand.data or {}, (programme.data or {}) if programme else {}
        if brand.status == "archived" or bdata.get("do_not_contact"):
            return {
                "intended_use": intended_use,
                "state": "blocked",
                "reason": "Brand is archived or recorded do-not-contact",
            }
        if programme is not None and programme.status == "closed":
            return {
                "intended_use": intended_use,
                "state": "blocked",
                "reason": "Programme is closed",
            }
        if (
            programme is not None
            and programme.status == "invite_only"
            and not pdata.get("invitation_recorded")
        ):
            return {
                "intended_use": intended_use,
                "state": "blocked",
                "reason": "Invite-only programme with no recorded invitation",
            }
        blocked = set(bdata.get("blocked_uses") or []) | set(pdata.get("blocked_uses") or [])
        if intended_use in blocked or "all" in blocked:
            return {
                "intended_use": intended_use,
                "state": "blocked",
                "reason": f"Recorded blocked use: {intended_use}",
            }

        def _recorded(data):
            raw = data.get("permitted_use")
            if isinstance(raw, dict):
                if intended_use in raw:
                    return bool(raw[intended_use])
                return None
            if isinstance(raw, list):
                return intended_use in raw
            if data.get("outreach_allowed") is not None and intended_use == "cold_outreach":
                return bool(data["outreach_allowed"])
            return None

        recorded = _recorded(pdata)
        if recorded is None:
            recorded = _recorded(bdata)
        if recorded is True:
            return {
                "intended_use": intended_use,
                "state": "permitted",
                "reason": "Explicitly recorded as permitted",
            }
        if recorded is False:
            return {
                "intended_use": intended_use,
                "state": "not_permitted",
                "reason": "Recorded as not permitted",
            }
        if (
            intended_use == "programme_application"
            and programme is not None
            and programme.status == "open"
        ):
            return {
                "intended_use": intended_use,
                "state": "permitted",
                "reason": "Open programme accepts applications",
            }
        return {
            "intended_use": intended_use,
            "state": "unknown",
            "reason": "No recorded permitted-use evidence; do not assume permission",
        }

    def verification_checklist(
        self, brand: BrandRegistry, programme: BrandProgramme | None = None
    ) -> dict:
        domain = _domain_of(brand.domain)
        website_host = _domain_of(brand.website)
        source_host = _domain_of(programme.source_url) if programme else ""
        checks = [
            {"check": "brand_not_archived", "critical": True, "passed": brand.status != "archived"},
            {
                "check": "domain_recorded",
                "critical": True,
                "passed": bool(domain and "." in domain),
            },
            {
                "check": "identity_evidence_domain_match",
                "critical": True,
                "passed": _domain_matches(website_host, domain)
                or _domain_matches(source_host, domain),
                "detail": "Website or programme source URL must be on the recorded domain",
            },
            {
                "check": "programme_open",
                "critical": programme is not None,
                "passed": programme is None or programme.status == "open",
            },
            {
                "check": "source_recorded",
                "critical": False,
                "passed": bool(brand.source and brand.source != "unknown"),
            },
            {"check": "industry_recorded", "critical": False, "passed": bool(brand.industry)},
            {
                "check": "permitted_use_recorded",
                "critical": False,
                "passed": bool(
                    (brand.data or {}).get("permitted_use")
                    or (programme and (programme.data or {}).get("permitted_use"))
                ),
            },
        ]
        critical_failed = [c["check"] for c in checks if c["critical"] and not c["passed"]]
        return {
            "checks": checks,
            "critical_failed": critical_failed,
            "evidence_passed": not critical_failed,
        }

    async def _approved_verification_brand_ids(self) -> set[str]:
        rows = await self._records("brand_verification")
        return {(r.payload or {}).get("brand_id") for r in rows if r.status == "verified"} - {None}

    async def brand_verification_state(self, brand, programme=None) -> dict:
        checklist = self.verification_checklist(brand, programme)
        approved = brand.id in await self._approved_verification_brand_ids()
        registry_verified = brand.status in {"verified", "active"}
        verified = checklist["evidence_passed"] and (registry_verified or approved)
        if verified:
            state = "verified"
        elif not checklist["evidence_passed"]:
            state = "needs_evidence"
        else:
            state = "discovered_unverified"
        return {
            "brand_id": brand.id,
            "state": state,
            "verified": verified,
            "registry_status": brand.status,
            "verification_record_approved": approved,
            "checklist": checklist,
            "permitted_use": {
                use: self.permitted_use(brand, programme, use)
                for use in ("programme_application", "cold_outreach", "campaign_content")
            },
        }

    async def request_verification(
        self,
        brand_id: str,
        programme_id: str | None = None,
        evidence_urls: list[str] | None = None,
        note: str = "",
    ) -> dict:
        brand = await self.db.get(BrandRegistry, brand_id)
        if brand is None:
            raise AppError("NOT_FOUND", "Brand not found", 404)
        programme = await self._programme(programme_id, brand_id) if programme_id else None
        state = await self.brand_verification_state(brand, programme)
        row = await self._add(
            "brand_verification",
            brand_id,
            "verified" if state["verified"] else "pending",
            {
                "brand_id": brand_id,
                "programme_id": programme_id,
                "evidence_urls": evidence_urls or [],
                "note": note,
                "checklist_at_request": state["checklist"],
                "requested_at": self._now().isoformat(),
            },
        )
        return {**self._view(row), "verification": state}

    async def decide_verification(
        self, record_id: str, decision: str, reviewer: str, note: str = ""
    ) -> dict:
        """Admin/reviewer decision. Approval is gated on the evidence
        checklist re-run at decision time; it cannot override missing
        domain/identity evidence."""
        if decision not in {"verified", "rejected", "needs_evidence"}:
            raise AppError(
                "DECISION_INVALID", "decision must be verified|rejected|needs_evidence", 422
            )
        row = await self.db.get(CompletionRecord, record_id)
        if row is None or row.kind != "brand_verification":
            raise AppError("NOT_FOUND", "Verification record not found", 404)
        payload = dict(row.payload or {})
        brand = await self.db.get(BrandRegistry, payload.get("brand_id"))
        if brand is None:
            raise AppError("NOT_FOUND", "Brand not found", 404)
        programme = None
        if payload.get("programme_id"):
            programme = await self.db.get(BrandProgramme, payload["programme_id"])
        checklist = self.verification_checklist(brand, programme)
        if decision == "verified" and not checklist["evidence_passed"]:
            raise AppError(
                "VERIFICATION_EVIDENCE_MISSING",
                "Cannot verify: critical evidence checks fail "
                f"({', '.join(checklist['critical_failed'])})",
                422,
                critical_failed=checklist["critical_failed"],
            )
        row.status = decision
        row.payload = {
            **payload,
            "decision": decision,
            "reviewer": reviewer,
            "review_note": note,
            "decided_at": self._now().isoformat(),
            "checklist_at_decision": checklist,
        }
        await self.db.flush()
        return self._view(row)

    async def _programme(self, programme_id, brand_id=None):
        programme = await self.db.get(BrandProgramme, programme_id)
        if programme is None or (brand_id and programme.brand_id != brand_id):
            raise AppError("NOT_FOUND", "Programme not found for this brand", 404)
        return programme

    async def _brand(self, brand_id):
        brand = await self.db.get(BrandRegistry, brand_id)
        if brand is None:
            raise AppError("NOT_FOUND", "Brand not found", 404)
        return brand

    # -- F019 verified opportunity discovery + F129 fit scoring --------------
    async def _creator_areas(self) -> set[str]:
        profile = await self.db.scalar(
            select(CreatorProfile).where(CreatorProfile.user_id == self.user_id)
        )
        areas = (profile.data or {}).get("content_areas", []) if profile else []
        return {str(a).casefold() for a in areas}

    async def _fits(self) -> dict[str, BrandFit]:
        rows = (
            await self.db.scalars(select(BrandFit).where(BrandFit.user_id == self.user_id))
        ).all()
        return {r.brand_id: r for r in rows}

    def _fit_components(self, brand, programme, areas, stored_fit) -> dict:
        components, reasons, missing = {}, [], []
        if brand.industry and brand.industry.casefold() in areas:
            components["industry_match"] = 35
            reasons.append(f"Industry '{brand.industry}' matches recorded content areas")
        elif brand.industry:
            components["industry_match"] = 0
            reasons.append(f"Industry '{brand.industry}' not in recorded content areas")
        else:
            missing.append("brand industry")
        niches = {str(n).casefold() for n in (brand.data or {}).get("niches", [])}
        overlap = sorted(niches & areas)
        if overlap:
            components["niche_overlap"] = min(25, 10 * len(overlap))
            reasons.append(f"Niche overlap: {', '.join(overlap)}")
        elif niches:
            components["niche_overlap"] = 0
        else:
            missing.append("brand niches")
        if programme is not None:
            components["open_programme"] = 20 if programme.status == "open" else 0
            if programme.status == "open":
                reasons.append(f"Open programme '{programme.name}'")
        if stored_fit is not None:
            components["stored_brand_fit"] = round(min(20.0, stored_fit.score * 0.2), 2)
            reasons.extend(stored_fit.reasons or [])
        else:
            missing.append("stored BrandFit")
        score = round(min(100.0, sum(components.values())), 2)
        return {
            "score": score,
            "components": components,
            "reasons": reasons,
            "missing_evidence": missing,
            "calibrated": False,
            "basis": "recorded_evidence_only",
        }

    async def _eligible(self, intended_use="programme_application"):
        """Return (eligible opportunities, exclusion reason counts).

        One opportunity per brand (best open programme), verified only.
        """
        brands = (await self.db.scalars(select(BrandRegistry))).all()
        programmes = (await self.db.scalars(select(BrandProgramme))).all()
        by_brand: dict[str, list] = defaultdict(list)
        for p in programmes:
            by_brand[p.brand_id].append(p)
        fits, areas = await self._fits(), await self._creator_areas()
        approved = await self._approved_verification_brand_ids()
        cooldowns = await self._cooldown_map()
        eligible, excluded = [], Counter()
        for brand in brands:
            open_programmes = [p for p in by_brand.get(brand.id, []) if p.status == "open"]
            if brand.status == "archived":
                excluded["brand_archived"] += 1
                continue
            if not open_programmes:
                excluded["no_open_programme"] += 1
                continue
            # Best programme: source-url evidence first, then name for stability.
            programme = sorted(
                open_programmes,
                key=lambda p: (
                    0 if _domain_matches(_domain_of(p.source_url), _domain_of(brand.domain)) else 1,
                    p.name,
                ),
            )[0]
            checklist = self.verification_checklist(brand, programme)
            verified = checklist["evidence_passed"] and (
                brand.status in {"verified", "active"} or brand.id in approved
            )
            if not verified:
                excluded["unverified_or_evidence_missing"] += 1
                continue
            permitted = self.permitted_use(brand, programme, intended_use)
            if permitted["state"] != "permitted":
                excluded[f"permitted_use_{permitted['state']}"] += 1
                continue
            cd = cooldowns.get(brand.id)
            if cd and cd["active"]:
                excluded["cooldown_or_blocked"] += 1
                continue
            fit = self._fit_components(brand, programme, areas, fits.get(brand.id))
            eligible.append(
                {
                    "brand_id": brand.id,
                    "brand_name": brand.name,
                    "domain": brand.domain,
                    "industry": brand.industry,
                    "country": brand.country,
                    "programme_id": programme.id,
                    "programme_name": programme.name,
                    "opportunity_type": canonical_opportunity_type(programme.kind),
                    "programme_source_url": programme.source_url,
                    "verification": {
                        "state": "verified",
                        "registry_status": brand.status,
                        "checklist_passed": True,
                    },
                    "permitted_use": permitted,
                    "fit": fit,
                    "evidence": [
                        {
                            "source": "brand_registry",
                            "brand_id": brand.id,
                            "status": brand.status,
                            "domain": brand.domain,
                        },
                        {
                            "source": "brand_programme",
                            "programme_id": programme.id,
                            "status": programme.status,
                            "source_url": programme.source_url,
                        },
                    ],
                }
            )
        eligible.sort(key=lambda o: (-o["fit"]["score"], o["brand_name"].casefold()))
        return eligible, dict(excluded)

    async def verified_opportunities(
        self, limit: int = 20, opportunity_type: str | None = None
    ) -> dict:
        """F019: verified opportunity discovery over recorded brands only."""
        eligible, excluded = await self._eligible()
        if opportunity_type:
            wanted = canonical_opportunity_type(opportunity_type)
            eligible = [o for o in eligible if o["opportunity_type"] == wanted]
        return {
            "opportunities": eligible[: max(1, min(limit, 100))],
            "found": len(eligible),
            "excluded": excluded,
            "opportunity_types": [{"type": k, **v} for k, v in OPPORTUNITY_TYPES.items()],
            "basis": "recorded_verified_brands_and_open_programmes_only",
            "invented_brands": False,
        }

    async def campaign_fit(
        self, brand_id: str, programme_id: str | None = None, brief: dict | None = None
    ) -> dict:
        """F129 campaign fit: distinct from generic brand fit."""
        brand = await self._brand(brand_id)
        programme = await self._programme(programme_id, brand_id) if programme_id else None
        brief = brief or {}
        areas = await self._creator_areas()
        fit = self._fit_components(brand, programme, areas, (await self._fits()).get(brand_id))
        components = dict(fit["components"])
        reasons, missing, blockers = list(fit["reasons"]), list(fit["missing_evidence"]), []
        deliverables = [str(d) for d in brief.get("deliverables", [])]
        if deliverables:
            hits = [d for d in deliverables if any(a in d.casefold() for a in areas)]
            components["deliverable_area_overlap"] = 15 if hits else 5
            reasons.append(
                f"{len(deliverables)} recorded deliverable(s)"
                + (f", overlapping areas: {hits}" if hits else "")
            )
        else:
            missing.append("campaign deliverables")
        deadline = brief.get("deadline")
        if deadline:
            try:
                days = (date.fromisoformat(str(deadline)) - self._now().date()).days
                if days < 0:
                    blockers.append("Campaign deadline has passed")
                elif days < 7:
                    components["deadline_feasibility"] = 0
                    reasons.append(f"Deadline in {days} day(s): tight")
                else:
                    components["deadline_feasibility"] = 10
                    reasons.append(f"Deadline in {days} day(s)")
            except ValueError:
                missing.append("parseable campaign deadline")
        else:
            missing.append("campaign deadline")
        if brief.get("budget_minor") is not None:
            components["budget_recorded"] = 10
            reasons.append("Budget recorded in brief (amount not judged without deal history)")
        else:
            missing.append("campaign budget")
        permitted = self.permitted_use(brand, programme, "campaign_content")
        if permitted["state"] in {"blocked", "not_permitted"}:
            blockers.append(permitted["reason"])
        verification = await self.brand_verification_state(brand, programme)
        if not verification["verified"]:
            blockers.append(f"Brand not verified ({verification['state']})")
        # Rescale campaign-specific components onto the same 0-100 contract.
        score = round(min(100.0, sum(components.values())), 2)
        return {
            "brand_id": brand_id,
            "programme_id": programme_id,
            "kind": "campaign",
            "score": 0.0 if blockers else score,
            "raw_score": score,
            "components": components,
            "reasons": reasons,
            "missing_evidence": missing,
            "blockers": blockers,
            "permitted_use": permitted,
            "verification_state": verification["state"],
            "calibrated": False,
            "basis": "recorded_evidence_only",
        }

    async def cold_pitch_fit(self, brand_id: str, opportunity_type: str = "sponsored_post") -> dict:
        """F129 cold-pitch fit: no open programme is assumed; explicit
        permitted-use and contact evidence are required to proceed."""
        brand = await self._brand(brand_id)
        programmes = (
            await self.db.scalars(select(BrandProgramme).where(BrandProgramme.brand_id == brand_id))
        ).all()
        open_programmes = [p for p in programmes if p.status == "open"]
        areas = await self._creator_areas()
        fit = self._fit_components(
            brand,
            open_programmes[0] if open_programmes else None,
            areas,
            (await self._fits()).get(brand_id),
        )
        permitted = self.permitted_use(brand, None, "cold_outreach")
        verification = await self.brand_verification_state(brand)
        cooldowns = await self._cooldown_map()
        blockers, missing = [], list(fit["missing_evidence"])
        if not verification["verified"]:
            blockers.append(f"Brand not verified ({verification['state']})")
        if permitted["state"] != "permitted":
            blockers.append(
                f"Cold outreach permitted-use is {permitted['state']}: {permitted['reason']}"
            )
        contact = (brand.data or {}).get("contact") or (brand.data or {}).get("contact_route")
        if not contact:
            missing.append("recorded contact route")
            blockers.append("No recorded contact route for a cold pitch")
        cd = cooldowns.get(brand_id)
        if cd and cd["active"]:
            blockers.append(f"Cooldown/block active until {cd.get('until') or 'permanent'}")
        prior = (
            await self.db.scalars(
                select(BrandLead).where(
                    BrandLead.user_id == self.user_id,
                    BrandLead.brand_key == " ".join(brand.name.casefold().split()),
                )
            )
        ).all()
        return {
            "brand_id": brand_id,
            "kind": "cold_pitch",
            "opportunity_type": canonical_opportunity_type(opportunity_type),
            "score": 0.0 if blockers else fit["score"],
            "raw_score": fit["score"],
            "components": fit["components"],
            "reasons": fit["reasons"],
            "missing_evidence": missing,
            "blockers": blockers,
            "permitted_use": permitted,
            "verification_state": verification["state"],
            "has_open_programme": bool(open_programmes),
            "prior_lead_stages": [lead.stage for lead in prior],
            "calibrated": False,
            "basis": "recorded_evidence_only",
        }

    # -- F131 caps / reservations / cooldowns / response controls ------------
    async def _cooldown_map(self) -> dict[str, dict]:
        rows = await self._records("brand_cooldown")
        # Latest record per brand wins; seq breaks same-timestamp ties
        # deterministically (created_at alone is not a safe ordering).
        rows.sort(key=lambda r: (r.payload or {}).get("seq", 0))
        out: dict[str, dict] = {}
        for row in rows:
            payload = row.payload or {}
            until = _parse_dt(payload.get("until"))
            permanent = bool(payload.get("permanent"))
            out[row.key] = {
                "brand_id": row.key,
                "status": row.status,
                "reason": payload.get("reason", ""),
                "permanent": permanent,
                "until": until.isoformat() if until else None,
                "active": permanent or (until is not None and until > self._now()),
                "response_state": payload.get("response_state"),
                "record_id": row.id,
            }
        return out

    async def _set_cooldown(
        self, brand_id, *, days=None, reason="", permanent=False, response_state=None
    ):
        until = None if permanent else self._now() + timedelta(days=days or 0)
        seq = len([r for r in await self._records("brand_cooldown") if r.key == brand_id]) + 1
        row = await self._add(
            "brand_cooldown",
            brand_id,
            "blocked" if permanent else "active",
            {
                "brand_id": brand_id,
                "seq": seq,
                "reason": reason,
                "permanent": permanent,
                "until": until.isoformat() if until else None,
                "response_state": response_state,
                "set_at": self._now().isoformat(),
            },
        )
        return row

    async def _active_reservations(self, expire: bool = True):
        rows = await self._records("brand_reservation")
        active = []
        for row in rows:
            if row.status != "active":
                continue
            expires = _parse_dt((row.payload or {}).get("expires_at"))
            if expires is not None and expires <= self._now():
                if expire:
                    row.status = "expired"
                    row.payload = {**(row.payload or {}), "expired_at": self._now().isoformat()}
                continue
            active.append(row)
        if expire:
            await self.db.flush()
        return active

    async def _sent_in_week(self, week_start: date) -> list:
        rows = await self._records("brand_outreach_sent")
        out = []
        for row in rows:
            sent_at = _parse_dt((row.payload or {}).get("sent_at"))
            if (
                sent_at
                and week_start <= sent_at.date() < week_start + timedelta(days=7)
                and (row.payload or {}).get("kind", "initial") == "initial"
            ):
                out.append(row)
        return out

    async def cap_state(self, week_start: date | None = None) -> dict:
        policy = await self.get_policy()
        week = _week_start(week_start or self._now().date())
        sent = await self._sent_in_week(week)
        reservations = await self._active_reservations()
        committed = len(sent) + len(reservations)
        return {
            "week_start": week.isoformat(),
            "weekly_cap": policy["weekly_cap"],
            "sent_this_week": len(sent),
            "active_reservations": len(reservations),
            "committed": committed,
            "remaining": max(0, policy["weekly_cap"] - committed),
            "cooldown_days": policy["cooldown_days"],
            "policy": policy,
        }

    async def reserve_brand(
        self, brand_id: str, programme_id: str | None = None, source: str = "manual"
    ) -> dict:
        policy = await self.get_policy()
        eligible, _ = await self._eligible()
        match = next((o for o in eligible if o["brand_id"] == brand_id), None)
        if match is None:
            cd = (await self._cooldown_map()).get(brand_id)
            if cd and cd["active"]:
                raise AppError(
                    "BRAND_COOLDOWN_ACTIVE",
                    f"Outreach cooldown/block active for this brand "
                    f"({cd['reason'] or cd['status']})",
                    429,
                    until=cd["until"],
                    permanent=cd["permanent"],
                )
            raise AppError(
                "BRAND_NOT_ELIGIBLE",
                "Brand is not a verified opportunity with an open, permitted programme",
                409,
            )
        if programme_id and programme_id != match["programme_id"]:
            raise AppError(
                "PROGRAMME_NOT_ELIGIBLE",
                "Programme is not the eligible open programme for this brand",
                409,
            )
        reservations = await self._active_reservations()
        existing = next((r for r in reservations if r.key == brand_id), None)
        if existing is not None:
            return {**self._view(existing), "already_reserved": True}
        if len(reservations) >= policy["max_active_reservations"]:
            raise AppError(
                "RESERVATION_CAP_REACHED",
                f"Active reservation cap reached "
                f"({len(reservations)}/{policy['max_active_reservations']})",
                429,
                cap=policy["max_active_reservations"],
            )
        cap = await self.cap_state()
        if cap["committed"] >= policy["weekly_cap"]:
            raise AppError(
                "BRAND_WEEKLY_CAP",
                f"Weekly outreach cap reached ({cap['committed']}/{policy['weekly_cap']})",
                429,
                cap=policy["weekly_cap"],
                week_start=cap["week_start"],
            )
        expires = self._now() + timedelta(hours=policy["reservation_hours"])
        row = await self._add(
            "brand_reservation",
            brand_id,
            "active",
            {
                "brand_id": brand_id,
                "programme_id": match["programme_id"],
                "opportunity_type": match["opportunity_type"],
                "source": source,
                "reserved_at": self._now().isoformat(),
                "expires_at": expires.isoformat(),
                "fit_score": match["fit"]["score"],
            },
        )
        return {**self._view(row), "already_reserved": False}

    async def release_reservation(self, brand_id: str, reason: str = "") -> dict:
        reservations = await self._active_reservations()
        row = next((r for r in reservations if r.key == brand_id), None)
        if row is None:
            raise AppError("NOT_FOUND", "No active reservation for this brand", 404)
        row.status = "released"
        row.payload = {
            **(row.payload or {}),
            "released_at": self._now().isoformat(),
            "release_reason": reason,
        }
        await self.db.flush()
        return self._view(row)

    async def record_outreach_sent(
        self,
        brand_id: str,
        draft_id: str | None = None,
        kind: str = "initial",
        channel: str = "manual",
    ) -> dict:
        """Record creator-sent outreach (never sends anything itself).

        Enforces, in order: approved draft (when a draft is referenced),
        permanent blocks, initial-outreach cooldown, follow-up timing/count,
        and the weekly cap. Sets the cooldown (default 14 days)."""
        if kind not in {"initial", "follow_up"}:
            raise AppError("OUTREACH_KIND_INVALID", "kind must be initial|follow_up", 422)
        brand = await self._brand(brand_id)
        policy = await self.get_policy()
        draft = None
        if draft_id:
            draft = await self.db.get(CompletionRecord, draft_id)
            if draft is None or draft.user_id != self.user_id or draft.kind != "brand_pitch_draft":
                raise AppError("NOT_FOUND", "Pitch draft not found", 404)
            if (draft.payload or {}).get("brand_id") != brand_id:
                raise AppError("DRAFT_BRAND_MISMATCH", "Draft is for a different brand", 422)
            if draft.status != "approved":
                raise AppError(
                    "DRAFT_NOT_APPROVED",
                    "Creator approval is required before outreach is recorded "
                    f"as sent (draft is {draft.status})",
                    409,
                )
        cd = (await self._cooldown_map()).get(brand_id)
        sent_rows = [r for r in await self._records("brand_outreach_sent") if r.key == brand_id]
        if cd and cd["permanent"]:
            raise AppError(
                "BRAND_BLOCKED",
                f"Brand is permanently blocked ({cd['reason']})",
                403,
                permanent=True,
            )
        if kind == "initial":
            if cd and cd["active"]:
                raise AppError(
                    "BRAND_COOLDOWN_ACTIVE",
                    "Outreach cooldown active for this brand",
                    429,
                    until=cd["until"],
                )
            reservations = await self._active_reservations()
            own_reservation = next((r for r in reservations if r.key == brand_id), None)
            cap = await self.cap_state()
            # A held reservation already counts toward the cap; sending on it
            # does not double-count. Unreserved sends must fit the remainder.
            if own_reservation is None and cap["committed"] >= policy["weekly_cap"]:
                raise AppError(
                    "BRAND_WEEKLY_CAP",
                    f"Weekly outreach cap reached ({cap['committed']}/{policy['weekly_cap']})",
                    429,
                    cap=policy["weekly_cap"],
                )
        else:  # follow_up: timing + count controls, response state gates it
            initials = [
                r for r in sent_rows if (r.payload or {}).get("kind", "initial") == "initial"
            ]
            followups = [r for r in sent_rows if (r.payload or {}).get("kind") == "follow_up"]
            if not initials:
                raise AppError(
                    "NO_PRIOR_OUTREACH", "Record the initial outreach before a follow-up", 409
                )
            if cd and cd.get("response_state") in {
                "replied",
                "interested",
                "declined",
                "opted_out",
                "bounced",
            }:
                raise AppError(
                    "RESPONSE_CONTROL",
                    f"Follow-up is not permitted after response state '{cd['response_state']}'",
                    409,
                )
            if len(followups) >= policy["max_followups"]:
                raise AppError(
                    "FOLLOWUP_CAP_REACHED",
                    f"Follow-up cap reached ({len(followups)}/{policy['max_followups']})",
                    429,
                )
            last_sent = max(_parse_dt((r.payload or {}).get("sent_at")) for r in sent_rows)
            earliest = last_sent + timedelta(days=policy["followup_after_days"])
            if self._now() < earliest:
                raise AppError(
                    "FOLLOWUP_TOO_EARLY",
                    "Follow-up is not due yet",
                    429,
                    earliest_at=earliest.isoformat(),
                )
            own_reservation = None
        row = await self._add(
            "brand_outreach_sent",
            brand_id,
            "recorded",
            {
                "brand_id": brand_id,
                "brand_name": brand.name,
                "draft_id": draft_id,
                "kind": kind,
                "channel": channel,
                "sent_at": self._now().isoformat(),
                "automatically_sent": False,
                "recorded_by": "creator",
            },
        )
        if kind == "initial" and own_reservation is not None:
            own_reservation.status = "consumed"
            own_reservation.payload = {
                **(own_reservation.payload or {}),
                "consumed_at": self._now().isoformat(),
            }
        if draft is not None:
            draft.status = "sent_recorded"
            draft.payload = {**(draft.payload or {}), "sent_recorded_at": self._now().isoformat()}
        cooldown = await self._set_cooldown(
            brand_id,
            days=policy["cooldown_days"],
            reason=f"{kind} outreach recorded",
            response_state="awaiting_response",
        )
        await self._increment_usage("brand_pitches_per_month")
        await self.db.flush()
        return {
            "outreach": self._view(row),
            "cooldown_until": (cooldown.payload or {}).get("until"),
            "cooldown_days": policy["cooldown_days"],
            "cap": await self.cap_state(),
        }

    async def _increment_usage(self, metric: str):
        period = self._now().strftime("%Y-%m")
        row = await self.db.scalar(
            select(UsageCounter).where(
                UsageCounter.user_id == self.user_id,
                UsageCounter.metric == metric,
                UsageCounter.period_key == period,
            )
        )
        if row is None:
            row = UsageCounter(user_id=self.user_id, metric=metric, period_key=period, count=0)
            self.db.add(row)
            await self.db.flush()
        row.count += 1
        row.updated_at = self._now()

    async def record_response(self, brand_id: str, response: str, note: str = "") -> dict:
        """F131 response controls."""
        await self._brand(brand_id)
        policy = await self.get_policy()
        controls = {
            "replied": ("clear", "Follow-ups paused; creator owns next step"),
            "interested": ("clear", "Follow-ups paused; proceed to negotiation"),
            "no_response": (policy["cooldown_days"], "Cooldown before any new approach"),
            "declined": (policy["declined_cooldown_days"], "Declined: long cooldown"),
            "opted_out": ("permanent", "Opted out: permanent block"),
            "bounced": (
                "permanent",
                "Contact invalid: blocked until contact is re-verified and a reviewer clears it",
            ),
        }
        if response not in controls:
            raise AppError("RESPONSE_INVALID", f"response must be one of {sorted(controls)}", 422)
        action, effect = controls[response]
        if action == "clear":
            row = await self._set_cooldown(
                brand_id, days=0, reason=f"response: {response}", response_state=response
            )
        elif action == "permanent":
            row = await self._set_cooldown(
                brand_id, permanent=True, reason=f"response: {response}", response_state=response
            )
            # A blocked brand must not keep holding a reservation slot.
            for reservation in await self._active_reservations():
                if reservation.key == brand_id:
                    reservation.status = "released"
                    reservation.payload = {
                        **(reservation.payload or {}),
                        "release_reason": f"response: {response}",
                    }
        else:
            row = await self._set_cooldown(
                brand_id, days=action, reason=f"response: {response}", response_state=response
            )
        await self.db.flush()
        return {
            "brand_id": brand_id,
            "response": response,
            "effect": effect,
            "note": note,
            "cooldown": self._view(row),
            "followup_permitted": response
            not in {"replied", "interested", "declined", "opted_out", "bounced"},
        }

    async def revalidate_brand(self, brand_id: str) -> dict:
        """F131 revalidation: re-run verification/permitted-use/programme
        state now; expire reservations; mark stale verification records."""
        brand = await self._brand(brand_id)
        programmes = (
            await self.db.scalars(select(BrandProgramme).where(BrandProgramme.brand_id == brand_id))
        ).all()
        open_programmes = [p for p in programmes if p.status == "open"]
        programme = open_programmes[0] if open_programmes else None
        verification = await self.brand_verification_state(brand, programme)
        await self._active_reservations()  # lazy expiry
        cd = (await self._cooldown_map()).get(brand_id)
        eligible_now = bool(
            verification["verified"]
            and programme is not None
            and self.permitted_use(brand, programme, "programme_application")["state"]
            == "permitted"
            and not (cd and cd["active"])
        )
        stale_marked = []
        if not verification["verified"]:
            for row in await self._records("brand_verification"):
                if row.key == brand_id and row.status == "verified":
                    row.status = "stale"
                    row.payload = {
                        **(row.payload or {}),
                        "stale_at": self._now().isoformat(),
                        "stale_reason": verification["state"],
                    }
                    stale_marked.append(row.id)
        await self.db.flush()
        actions = []
        if not verification["verified"]:
            actions.append("Re-verify brand evidence before outreach")
        if programme is None:
            actions.append("No open programme recorded")
        if cd and cd["active"]:
            actions.append(f"Wait out cooldown/block ({cd['reason']})")
        return {
            "brand_id": brand_id,
            "eligible_now": eligible_now,
            "verification": verification,
            "open_programmes": len(open_programmes),
            "cooldown": cd,
            "stale_verification_records": stale_marked,
            "next_actions": actions,
            "revalidated_at": self._now().isoformat(),
        }

    # -- F130 three evidence-backed opportunities per week -------------------
    async def weekly_opportunities(
        self, week_start: date | None = None, generate: bool = True
    ) -> dict:
        week = _week_start(week_start or self._now().date())
        prefix = week.isoformat() + ":"
        existing = [
            r for r in await self._records("brand_weekly_opportunity") if r.key.startswith(prefix)
        ]
        eligible, excluded = await self._eligible()
        selected, stale = [], []
        for row in existing:
            payload = row.payload or {}
            brand_id = payload.get("brand_id")
            if row.status in {"stale", "replaced"}:
                stale.append(self._view(row))
                continue
            brand = await self.db.get(BrandRegistry, brand_id)
            programme = (
                await self.db.get(BrandProgramme, payload.get("programme_id"))
                if payload.get("programme_id")
                else None
            )
            still_valid = bool(
                brand
                and programme
                and programme.status == "open"
                and (await self.brand_verification_state(brand, programme))["verified"]
                and self.permitted_use(brand, programme, "programme_application")["state"]
                == "permitted"
            )
            if not still_valid:
                row.status = "stale"
                row.payload = {
                    **payload,
                    "stale_at": self._now().isoformat(),
                    "stale_reason": "revalidation_failed",
                }
                stale.append(self._view(row))
                continue
            selected.append({**payload, "record_id": row.id, "status": row.status})
        if generate and len(selected) < WEEKLY_TARGET:
            used = {s["brand_id"] for s in selected} | {
                (r.payload or {}).get("brand_id") for r in existing
            }
            for opportunity in eligible:
                if len(selected) >= WEEKLY_TARGET:
                    break
                if opportunity["brand_id"] in used:
                    continue
                reservation_state = "not_reserved"
                try:
                    reservation = await self.reserve_brand(
                        opportunity["brand_id"],
                        opportunity["programme_id"],
                        source="weekly_opportunities",
                    )
                    reservation_state = "reserved"
                    reservation_id = reservation["id"]
                except AppError as exc:  # cap reached: opportunity still shown, honestly
                    reservation_state = f"reservation_blocked:{exc.code}"
                    reservation_id = None
                payload = {
                    **opportunity,
                    "week_start": week.isoformat(),
                    "reservation_state": reservation_state,
                    "reservation_id": reservation_id,
                    "selected_at": self._now().isoformat(),
                }
                row = await self._add(
                    "brand_weekly_opportunity",
                    prefix + opportunity["brand_id"],
                    "selected",
                    payload,
                    numeric=opportunity["fit"]["score"],
                )
                selected.append({**payload, "record_id": row.id, "status": "selected"})
                used.add(opportunity["brand_id"])
        await self.db.flush()
        shortage = len(selected) < WEEKLY_TARGET
        return {
            "week_start": week.isoformat(),
            "week_end": (week + timedelta(days=6)).isoformat(),
            "target": WEEKLY_TARGET,
            "found": len(selected),
            "state": "shortage" if shortage else "complete",
            "shortage": (
                {
                    "missing": WEEKLY_TARGET - len(selected),
                    "excluded_reasons": excluded,
                    "note": "Fewer than three verified opportunities exist in "
                    "recorded data; no brands were invented to fill "
                    "the week.",
                    "next_actions": [
                        "Verify discovered brands (evidence checklist)",
                        "Record open programmes with source URLs",
                        "Wait out active cooldowns",
                    ],
                }
                if shortage
                else None
            ),
            "opportunities": selected,
            "stale": stale,
            "cap": await self.cap_state(week),
            "cadence": "one selection per ISO week (Monday start), revalidated on read",
            "basis": "recorded_verified_brands_and_open_programmes_only",
        }

    # -- F022/F133 claim checks ----------------------------------------------
    @staticmethod
    def _flatten_facts(facts: dict) -> tuple[list[float], list[str], list[str]]:
        numbers, strings, keys = [], [], []

        def walk(value, key=""):
            if isinstance(value, dict):
                for k, v in value.items():
                    walk(v, str(k))
            elif isinstance(value, (list, tuple)):
                for v in value:
                    walk(v, key)
            elif isinstance(value, bool):
                return
            elif isinstance(value, (int, float)):
                numbers.append(float(value))
                keys.append(key)
            elif isinstance(value, str) and value.strip():
                strings.append(value.casefold())
                keys.append(key)
                for token in re.findall(r"\d[\d,]*(?:\.\d+)?", value):
                    try:
                        numbers.append(float(token.replace(",", "")))
                    except ValueError:
                        pass

        walk(facts or {})
        return numbers, strings, sorted(set(k for k in keys if k))

    @staticmethod
    def _sentence(text: str, start: int, end: int) -> str:
        left = max(text.rfind(".", 0, start), text.rfind("\n", 0, start)) + 1
        right_candidates = [i for i in (text.find(".", end), text.find("\n", end)) if i != -1]
        right = min(right_candidates) + 1 if right_candidates else len(text)
        return text[left:right].strip()[:300]

    def check_claims(
        self, text: str, recorded_facts: dict | None = None, opportunity_type: str | None = None
    ) -> dict:
        """Flag claims in draft text that recorded facts do not substantiate."""
        facts = recorded_facts or {}
        numbers, strings, fact_keys = self._flatten_facts(facts)
        approved = [str(c).casefold() for c in facts.get("approved_claims", [])]
        flags, seen = [], set()

        def flag(kind, severity, excerpt, reason):
            key = (kind, excerpt.casefold())
            if key in seen:
                return
            seen.add(key)
            flags.append(
                {
                    "type": kind,
                    "severity": severity,
                    "excerpt": excerpt,
                    "reason": reason,
                    "suggestion": "Remove the claim or record substantiating "
                    "evidence before approval",
                }
            )

        def substantiated_number(value: float) -> bool:
            return any(
                abs(n - value) < 0.51 or (value and abs(n - value) / value < 0.01) for n in numbers
            )

        numeric_patterns = [
            ("percentage_claim", re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*%")),
            ("multiplier_claim", re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*x\b", re.I)),
            ("money_claim", re.compile(r"[£$€]\s*(\d[\d,]*(?:\.\d+)?)")),
            (
                "audience_claim",
                re.compile(
                    r"(\d[\d,]*(?:\.\d+)?)\s*(k|m|million|thousand)?\s*"
                    r"(followers|subscribers|views|sales|customers|users|reach|impressions)\b",
                    re.I,
                ),
            ),
        ]
        for kind, pattern in numeric_patterns:
            for match in pattern.finditer(text or ""):
                raw = float(match.group(1).replace(",", ""))
                multiplier = 1.0
                if kind == "audience_claim" and match.group(2):
                    multiplier = {
                        "k": 1_000,
                        "thousand": 1_000,
                        "m": 1_000_000,
                        "million": 1_000_000,
                    }[match.group(2).casefold()]
                value = raw * multiplier
                excerpt = self._sentence(text, match.start(), match.end())
                if excerpt.casefold() in approved or any(
                    a in excerpt.casefold() for a in approved if a
                ):
                    continue
                if not substantiated_number(value):
                    flag(
                        kind,
                        "blocking",
                        excerpt,
                        f"Numeric claim '{match.group(0)}' has no matching recorded fact",
                    )
        phrase_rules = [
            (
                "superlative_claim",
                "blocking",
                r"\b(best|number one|#1|no\.?\s*1|leading|top-rated|best-selling|fastest|"
                r"most popular|world'?s best)\b",
            ),
            (
                "guarantee_claim",
                "blocking",
                r"\b(guarantee[ds]?|guaranteed results|risk[- ]free|100%\s*(effective|success|"
                r"guaranteed))\b",
            ),
            (
                "efficacy_claim",
                "blocking",
                r"\b(cures?|treats?|clinically proven|dermatologist approved|doctor approved|"
                r"proven to|scientifically proven)\b",
            ),
            (
                "comparative_claim",
                "blocking",
                r"\b(better than|faster than|more effective than|outperforms?|beats?)\b",
            ),
            (
                "vague_results_claim",
                "warning",
                r"\b(amazing results|incredible results|life[- ]changing|game[- ]changer|"
                r"viral guaranteed)\b",
            ),
        ]
        for kind, severity, pattern in phrase_rules:
            for match in re.finditer(pattern, text or "", re.I):
                excerpt = self._sentence(text, match.start(), match.end())
                if any(a and a in excerpt.casefold() for a in approved):
                    continue
                if any(match.group(0).casefold() in s for s in strings):
                    continue
                flag(
                    kind,
                    severity,
                    excerpt,
                    f"'{match.group(0)}' is not substantiated by recorded facts",
                )
        if opportunity_type:
            canonical = canonical_opportunity_type(opportunity_type)
            disclosure = OPPORTUNITY_TYPES.get(canonical, {}).get("disclosure")
            if disclosure:
                lowered = (text or "").casefold()
                markers = [
                    "#ad",
                    "sponsored",
                    "gifted",
                    "affiliate",
                    "paid partnership",
                    "pr sample",
                    "advertisement",
                ]
                if not any(m in lowered for m in markers):
                    flag(
                        "disclosure_missing",
                        "blocking",
                        (text or "")[:200],
                        f"{canonical} content requires a clear disclosure (e.g. {disclosure})",
                    )
        blocking = [f for f in flags if f["severity"] == "blocking"]
        return {
            "passed": not blocking,
            "flags": flags,
            "blocking_count": len(blocking),
            "warning_count": len(flags) - len(blocking),
            "checked_against_fact_keys": fact_keys,
            "basis": "recorded_facts_only",
            "note": "Absence of a flag is not legal advice; creator remains "
            "responsible for advertising compliance.",
        }

    async def _recorded_facts_for_brand(self, brand_id=None, extra=None) -> dict:
        facts: dict = {}
        if brand_id:
            brand = await self.db.get(BrandRegistry, brand_id)
            if brand:
                facts.update(
                    {
                        k: v
                        for k, v in (brand.data or {}).items()
                        if k in {"facts", "approved_claims", "metrics"}
                    }
                )
                if isinstance(facts.get("facts"), dict):
                    facts.update(facts.pop("facts"))
                programmes = (
                    await self.db.scalars(
                        select(BrandProgramme).where(BrandProgramme.brand_id == brand_id)
                    )
                ).all()
                for programme in programmes:
                    pdata = programme.data or {}
                    if pdata.get("approved_claims"):
                        facts["approved_claims"] = list(facts.get("approved_claims", [])) + list(
                            pdata["approved_claims"]
                        )
                    if isinstance(pdata.get("facts"), dict):
                        facts.update(pdata["facts"])
        profile = await self.db.scalar(
            select(CreatorProfile).where(CreatorProfile.user_id == self.user_id)
        )
        if profile:
            for key in ("followers", "followers_count", "audience_size", "engagement_rate"):
                if (profile.data or {}).get(key) is not None:
                    facts.setdefault(key, profile.data[key])
        if extra:
            facts.update(extra)
        return facts

    async def campaign_claim_check(
        self,
        campaign_id: str | None = None,
        draft_text: str = "",
        brand_id: str | None = None,
        recorded_facts: dict | None = None,
    ) -> dict:
        """F022: claim-check a campaign brief and/or draft copy."""
        text_parts, campaign_data = [], {}
        if campaign_id:
            campaign = await self.db.scalar(
                select(Campaign).where(Campaign.id == campaign_id, Campaign.user_id == self.user_id)
            )
            if campaign is None:
                raise AppError("NOT_FOUND", "Campaign not found", 404)
            campaign_data = campaign.data or {}
            for key in ("title", "brief", "description", "claims", "copy", "script"):
                value = campaign_data.get(key)
                if isinstance(value, str):
                    text_parts.append(value)
                elif isinstance(value, list):
                    text_parts.extend(str(v) for v in value)
            text_parts.extend(str(d) for d in campaign_data.get("deliverables", []))
            brand_id = brand_id or campaign_data.get("brand_id")
            lead = await self.db.get(BrandLead, campaign.lead_id)
            if lead:
                facts_from_lead = {
                    k: v
                    for k, v in (lead.data or {}).items()
                    if k in {"approved_claims", "facts", "metrics"}
                }
                recorded_facts = {**facts_from_lead, **(recorded_facts or {})}
        if draft_text:
            text_parts.append(draft_text)
        if not text_parts:
            raise AppError(
                "NOTHING_TO_CHECK", "Provide a campaign_id or draft_text to claim-check", 422
            )
        facts = await self._recorded_facts_for_brand(brand_id, recorded_facts)
        result = self.check_claims(
            "\n".join(text_parts), facts, opportunity_type=campaign_data.get("opportunity_type")
        )
        row = await self._add(
            "brand_claim_check",
            campaign_id or brand_id or "draft",
            "passed" if result["passed"] else "flagged",
            {
                "campaign_id": campaign_id,
                "brand_id": brand_id,
                "result": result,
                "checked_at": self._now().isoformat(),
            },
        )
        return {**result, "record_id": row.id, "campaign_id": campaign_id, "brand_id": brand_id}

    # -- F031 outreach templates by type + quality evaluation -----------------
    _TEMPLATES = {
        "sponsored_post": (
            "Hi {brand_name} team — I create {content_area} content and have a "
            "concept for {programme_name}: {content_concept}. It would run as a "
            "clearly disclosed #ad post. Open to a short call this week?",
            "Subject: Sponsored concept for {brand_name}\n\nHi {brand_name} team,\n"
            "I create {content_area} content. Concept: {content_concept}. "
            "Deliverable, usage rights and timeline can be agreed up front; the "
            "post would be disclosed as #ad. Shall I send the one-page outline?",
        ),
        "gifted": (
            "Hi {brand_name} — I'd love to try {programme_name} and share an honest, "
            "clearly labelled gifted review if it's a fit for my {content_area} "
            "audience. Concept: {content_concept}. Would you like my address details?",
            "Subject: Gifted review idea for {brand_name}\n\nHi {brand_name} team,\n"
            "Concept: {content_concept}. Any post would be labelled gifted and "
            "reflect my honest view. Open to sending a sample?",
        ),
        "affiliate": (
            "Hi {brand_name} — I already talk about {content_area} and would like to "
            "join {programme_name} as an affiliate. Concept: {content_concept}, "
            "with the affiliate link clearly disclosed. Can you share joining details?",
            "Subject: Affiliate application — {brand_name}\n\nHi {brand_name} team,\n"
            "I'd like to join {programme_name}. Concept: {content_concept}. "
            "Links would be disclosed as affiliate links. What are the terms?",
        ),
        "ambassador": (
            "Hi {brand_name} — I'm interested in a longer ambassador relationship "
            "around {content_area}. Starting concept: {content_concept} (#ad). "
            "Open to discussing a trial period first?",
            "Subject: Ambassador proposal for {brand_name}\n\nHi {brand_name} team,\n"
            "Proposal: {content_concept}, disclosed as #ad, with agreed deliverables "
            "per month. Shall we discuss scope and exclusivity?",
        ),
        "ugc": (
            "Hi {brand_name} — I create UGC in {content_area} and can produce "
            "{content_concept} for your channels, with usage rights agreed in "
            "writing. Want me to send examples and rates?",
            "Subject: UGC concept for {brand_name}\n\nHi {brand_name} team,\n"
            "Concept: {content_concept}. Usage period, revisions and whitelisting "
            "can be scoped before production. Shall I quote?",
        ),
        "event": (
            "Hi {brand_name} — I'd like to cover {programme_name} for my "
            "{content_area} audience. Concept: {content_concept} (#ad where "
            "required). Who handles creator accreditation?",
            "Subject: Event coverage — {brand_name}\n\nHi {brand_name} team,\n"
            "Concept: {content_concept}. Coverage would be disclosed where required. "
            "Can you share accreditation details?",
        ),
        "live": (
            "Hi {brand_name} — idea for a live session on {content_area}: "
            "{content_concept}, disclosed as #ad. Open to a 20-minute planning call?",
            "Subject: Live session idea for {brand_name}\n\nHi {brand_name} team,\n"
            "Concept: {content_concept}. Format, moderation and disclosure can be "
            "agreed in advance. Shall we schedule a call?",
        ),
        "long_term_partnership": (
            "Hi {brand_name} — I'd like to propose a longer partnership in "
            "{content_area}, starting with {content_concept} (#ad). Open to a "
            "trial deliverable before committing to a term?",
            "Subject: Partnership proposal for {brand_name}\n\nHi {brand_name} team,\n"
            "Starting concept: {content_concept}. Term, exclusivity, usage and "
            "review points can be agreed up front. Shall I send an outline?",
        ),
    }

    def outreach_templates(self, opportunity_type: str, fields: dict | None = None) -> dict:
        canonical = canonical_opportunity_type(opportunity_type)
        if canonical not in self._TEMPLATES:
            raise AppError(
                "OPPORTUNITY_TYPE_UNKNOWN",
                f"Unknown opportunity type '{opportunity_type}'; known: {sorted(self._TEMPLATES)}",
                422,
            )
        dm, email = self._TEMPLATES[canonical]
        fields = fields or {}
        required = sorted(set(re.findall(r"\{(\w+)\}", dm + email)))

        def fill(template):
            out = template
            for name in required:
                if fields.get(name):
                    out = out.replace("{" + name + "}", str(fields[name]))
            return out

        return {
            "opportunity_type": canonical,
            "label": OPPORTUNITY_TYPES[canonical]["label"],
            "dm_template": fill(dm),
            "email_template": fill(email),
            "follow_up_template": "Hi {brand_name} — floating this back up in "
            "case it was buried. Happy to share the outline "
            "or close the loop if timing isn't right.",
            "required_fields": required,
            "unresolved_fields": [f for f in required if not fields.get(f)],
            "disclosure": OPPORTUNITY_TYPES[canonical]["disclosure"],
            "note": "Templates contain no creator metrics; add only recorded, substantiated facts.",
        }

    def evaluate_outreach_quality(
        self,
        text: str,
        opportunity_type: str,
        brand_name: str = "",
        channel: str = "dm",
        recorded_facts: dict | None = None,
    ) -> dict:
        canonical = canonical_opportunity_type(opportunity_type)
        lowered = (text or "").casefold()
        breakdown, suggestions = {}, []
        personalised = bool(brand_name and brand_name.casefold() in lowered) or "{" not in (
            text or ""
        )
        breakdown["personalisation"] = (
            20 if brand_name and brand_name.casefold() in lowered else (8 if personalised else 0)
        )
        if breakdown["personalisation"] < 20:
            suggestions.append("Name the brand/programme specifically")
        type_words = {
            "affiliate": ["affiliate"],
            "gifted": ["gifted", "sample", "review"],
            "ugc": ["ugc", "usage"],
            "ambassador": ["ambassador"],
            "live": ["live"],
            "event": ["event", "cover"],
            "sponsored_post": ["sponsored", "#ad", "post"],
            "long_term_partnership": ["partnership", "longer", "term"],
        }
        breakdown["type_relevance"] = (
            15 if any(w in lowered for w in type_words.get(canonical, [])) else 0
        )
        if not breakdown["type_relevance"]:
            suggestions.append(f"Make the {canonical} ask explicit")
        breakdown["content_concept"] = (
            20
            if any(
                w in lowered
                for w in ("concept", "video", "post", "review", "series", "reel", "story", "live")
            )
            else 0
        )
        if not breakdown["content_concept"]:
            suggestions.append("Include a concrete content concept")
        breakdown["call_to_action"] = (
            15
            if any(
                w in lowered
                for w in ("open to", "shall i", "reply", "call", "send", "discuss", "interested")
            )
            else 0
        )
        if not breakdown["call_to_action"]:
            suggestions.append("End with one clear call to action")
        limit = 600 if channel == "dm" else 1800
        breakdown["brevity"] = (
            10 if 40 <= len(text or "") <= limit else (5 if len(text or "") <= limit * 1.5 else 0)
        )
        if breakdown["brevity"] < 10:
            suggestions.append(f"Keep a {channel} within ~{limit} characters")
        claims = self.check_claims(text or "", recorded_facts or {}, canonical)
        breakdown["claims_and_disclosure"] = 10 if claims["passed"] else 0
        if not claims["passed"]:
            suggestions.append("Fix blocking claim/disclosure flags before approval")
        spammy = [
            w
            for w in (
                "guaranteed viral",
                "buy followers",
                "act now!!!",
                "dear sir/madam",
                "to whom it may concern",
            )
            if w in lowered
        ]
        unresolved = re.findall(r"\{\w+\}", text or "")
        breakdown["cleanliness"] = 10 if not spammy and not unresolved else 0
        if unresolved:
            suggestions.append(f"Resolve placeholders: {sorted(set(unresolved))}")
        if spammy:
            suggestions.append(f"Remove spam-like phrasing: {spammy}")
        score = sum(breakdown.values())
        return {
            "score": score,
            "breakdown": breakdown,
            "suggestions": suggestions,
            "claim_check": claims,
            "passes": score >= 60 and claims["passed"] and not unresolved,
            "basis": "deterministic_rubric_no_llm",
        }

    # -- F132 creator approval workflow for pitch drafts ---------------------
    async def create_pitch_draft(
        self,
        brand_id: str,
        opportunity_type: str = "sponsored_post",
        channel: str = "dm",
        text: str = "",
        fields: dict | None = None,
        programme_id: str | None = None,
    ) -> dict:
        brand = await self._brand(brand_id)
        canonical = canonical_opportunity_type(opportunity_type)
        programme = await self._programme(programme_id, brand_id) if programme_id else None
        if not text:
            templates = self.outreach_templates(
                canonical,
                {
                    "brand_name": brand.name,
                    "programme_name": programme.name if programme else brand.name,
                    **(fields or {}),
                },
            )
            text = templates["dm_template"] if channel == "dm" else templates["email_template"]
        facts = await self._recorded_facts_for_brand(brand_id)
        quality = self.evaluate_outreach_quality(text, canonical, brand.name, channel, facts)
        row = await self._add(
            "brand_pitch_draft",
            brand_id,
            "draft",
            {
                "brand_id": brand_id,
                "brand_name": brand.name,
                "programme_id": programme_id,
                "opportunity_type": canonical,
                "channel": channel,
                "text": text,
                "quality": quality,
                "claim_check": quality["claim_check"],
                "automatically_sent": False,
                "send_requires_creator_approval": True,
                "created_at": self._now().isoformat(),
            },
            numeric=float(quality["score"]),
        )
        return self._view(row)

    async def review_pitch_draft(
        self, draft_id: str, action: str, note: str = "", edited_text: str | None = None
    ) -> dict:
        """Creator approval / rejection / changes-requested, recorded.
        Approval is blocked while blocking claim flags remain."""
        if action not in {"approve", "reject", "request_changes"}:
            raise AppError(
                "REVIEW_ACTION_INVALID", "action must be approve|reject|request_changes", 422
            )
        row = await self.db.get(CompletionRecord, draft_id)
        if row is None or row.user_id != self.user_id or row.kind != "brand_pitch_draft":
            raise AppError("NOT_FOUND", "Pitch draft not found", 404)
        if row.status not in {"draft", "changes_requested"}:
            raise AppError(
                "DRAFT_ALREADY_REVIEWED",
                f"Draft is {row.status}; only draft/changes_requested drafts can be reviewed",
                409,
            )
        payload = dict(row.payload or {})
        if edited_text is not None:
            facts = await self._recorded_facts_for_brand(payload.get("brand_id"))
            quality = self.evaluate_outreach_quality(
                edited_text,
                payload.get("opportunity_type", "sponsored_post"),
                payload.get("brand_name", ""),
                payload.get("channel", "dm"),
                facts,
            )
            payload.update(
                {"text": edited_text, "quality": quality, "claim_check": quality["claim_check"]}
            )
        if action == "approve" and not (payload.get("claim_check") or {}).get("passed", False):
            raise AppError(
                "CLAIM_CHECK_FAILED",
                "Blocking claim/disclosure flags must be fixed (submit "
                "edited_text) before creator approval",
                422,
                flags=(payload.get("claim_check") or {}).get("flags", []),
            )
        row.status = {
            "approve": "approved",
            "reject": "rejected",
            "request_changes": "changes_requested",
        }[action]
        payload["review"] = {
            "action": action,
            "note": note,
            "reviewer": "creator",
            "reviewed_at": self._now().isoformat(),
        }
        row.payload = payload
        await self.db.flush()
        return self._view(row)

    async def outreach_review_queue(self, status: str | None = None) -> dict:
        rows = await self._records("brand_pitch_draft")
        if status:
            rows = [r for r in rows if r.status == status]
        return {
            "drafts": [self._view(r) for r in rows],
            "counts_by_status": dict(
                Counter(r.status for r in await self._records("brand_pitch_draft"))
            ),
            "automatically_sent": False,
        }

    # -- F133 offer-aware educational / launch sequences ---------------------
    async def build_offer_sequence(self, offer: dict) -> dict:
        """Educational + launch sequence built only from the recorded offer.

        Proof/testimonial steps are marked unavailable when no recorded
        proof is supplied — they are never invented."""
        name = str(offer.get("name") or "").strip()
        if not name:
            raise AppError("OFFER_NAME_REQUIRED", "Record the offer name first", 422)
        description = str(offer.get("description") or "")
        audience = str(offer.get("audience") or "your audience")
        facts = offer.get("recorded_facts") or {}
        proof = [str(p) for p in offer.get("recorded_proof", []) if str(p).strip()]
        objections = [str(o) for o in offer.get("objections", []) if str(o).strip()]
        price_text = ""
        if offer.get("price_minor") is not None:
            price_text = (
                f" Price: {offer.get('currency', 'GBP')} "
                f"{offer['price_minor'] / 100:.2f} (as recorded)."
            )
        steps = [
            {
                "step": 1,
                "kind": "problem_education",
                "status": "ready",
                "draft": f"Teach {audience} one thing about the problem {name} addresses. "
                f"{description}".strip(),
            },
            {
                "step": 2,
                "kind": "how_it_works",
                "status": "ready",
                "draft": f"Show how {name} works, step by step, using only features "
                "you can demonstrate on camera.",
            },
            {
                "step": 3,
                "kind": "proof",
                "status": "ready" if proof else "unavailable_no_recorded_proof",
                "draft": ("Share recorded proof: " + "; ".join(proof))
                if proof
                else "No recorded proof supplied. Add real results/testimonials "
                "with permission before publishing a proof step; do not "
                "invent outcomes.",
            },
            {
                "step": 4,
                "kind": "objection_handling",
                "status": "ready" if objections else "needs_creator_input",
                "draft": ("Answer recorded objections: " + "; ".join(objections))
                if objections
                else "List the real objections your audience raises; answers must "
                "stay within recorded facts.",
            },
            {
                "step": 5,
                "kind": "offer",
                "status": "ready",
                "draft": f"Present {name} plainly: who it is for, what is included, "
                f"and what is not.{price_text}",
            },
            {
                "step": 6,
                "kind": "call_to_action",
                "status": "ready",
                "draft": f"One clear next step for {audience} (link/DM), with any "
                "affiliate/sponsored relationship disclosed.",
            },
        ]
        for step in steps:
            step["claim_check"] = self.check_claims(step["draft"], facts)
        launch_date = offer.get("launch_date")
        sequence = {
            "offer_name": name,
            "audience": audience,
            "launch_date": launch_date,
            "steps": steps,
            "all_steps_claim_clean": all(s["claim_check"]["passed"] for s in steps),
            "basis": "recorded_offer_only_no_invented_proof",
        }
        row = await self._add(
            "offer_sequence",
            name[:200],
            "draft",
            {**sequence, "created_at": self._now().isoformat()},
            origin="creator_owned",
        )
        return {**sequence, "record_id": row.id}

    # -- F134 offer structure / pricing guidance / revenue attribution -------
    async def record_offer(self, offer: dict) -> dict:
        amount = offer.get("amount_minor")
        if amount is not None and (not isinstance(amount, int) or amount < 0):
            raise AppError(
                "OFFER_AMOUNT_INVALID", "amount_minor must be a non-negative integer", 422
            )
        status = offer.get("status", "offered")
        if status not in {"offered", "agreed", "declined", "completed"}:
            raise AppError(
                "OFFER_STATUS_INVALID", "status must be offered|agreed|declined|completed", 422
            )
        if offer.get("brand_id"):
            await self._brand(offer["brand_id"])
        payload = {
            "brand_id": offer.get("brand_id"),
            "lead_id": offer.get("lead_id"),
            "brand_name": offer.get("brand_name", ""),
            "opportunity_type": canonical_opportunity_type(offer.get("opportunity_type")),
            "amount_minor": amount,
            "currency": (offer.get("currency") or "GBP").upper(),
            "status": status,
            "deliverables": offer.get("deliverables", []),
            "usage_rights": offer.get("usage_rights", ""),
            "exclusivity_days": offer.get("exclusivity_days"),
            "revisions": offer.get("revisions"),
            "payment_terms": offer.get("payment_terms", ""),
            "recorded_at": self._now().isoformat(),
            "source": "creator_recorded_offer",
        }
        row = await self._add(
            "brand_offer",
            offer.get("brand_id") or "unattributed",
            status,
            payload,
            numeric=float(amount) if amount is not None else None,
        )
        return self._view(row)

    async def _deal_amounts(self, currency: str | None = None, opportunity_type: str | None = None):
        """Recorded deal amounts: agreed/completed offers + agreed leads."""
        deals = []
        for row in await self._records("brand_offer"):
            payload = row.payload or {}
            if (
                payload.get("status") in {"agreed", "completed"}
                and payload.get("amount_minor") is not None
            ):
                deals.append(
                    {
                        "amount_minor": payload["amount_minor"],
                        "currency": payload.get("currency", "GBP"),
                        "opportunity_type": payload.get("opportunity_type"),
                        "source": "recorded_offer",
                        "brand_id": payload.get("brand_id"),
                    }
                )
        leads = (
            await self.db.scalars(select(BrandLead).where(BrandLead.user_id == self.user_id))
        ).all()
        for lead in leads:
            data = lead.data or {}
            if data.get("agreed_minor") is not None:
                deals.append(
                    {
                        "amount_minor": data["agreed_minor"],
                        "currency": (data.get("currency") or "GBP").upper(),
                        "opportunity_type": canonical_opportunity_type(
                            data.get("opportunity_type")
                        ),
                        "source": "agreed_brand_lead",
                        "brand_name": data.get("brand_name"),
                    }
                )
        if currency:
            deals = [d for d in deals if d["currency"] == currency.upper()]
        if opportunity_type:
            wanted = canonical_opportunity_type(opportunity_type)
            deals = [d for d in deals if d["opportunity_type"] == wanted]
        return deals

    @staticmethod
    def _distribution(amounts: list[int]) -> dict:
        amounts = sorted(amounts)
        n = len(amounts)
        if n == 0:
            return {"available": False, "n": 0}
        median = statistics.median(amounts)
        if n >= 4:
            quartiles = statistics.quantiles(amounts, n=4, method="inclusive")
            p25, p75 = quartiles[0], quartiles[2]
        else:
            p25, p75 = amounts[0], amounts[-1]
        return {
            "available": True,
            "n": n,
            "min_minor": amounts[0],
            "p25_minor": round(p25),
            "median_minor": round(median),
            "p75_minor": round(p75),
            "max_minor": amounts[-1],
            "mean_minor": round(statistics.fmean(amounts)),
            "small_n": n < SMALL_N,
        }

    async def pricing_guidance(
        self, currency: str | None = None, opportunity_type: str | None = None
    ) -> dict:
        deals = await self._deal_amounts(currency, opportunity_type)
        if not deals:
            return {
                "available": False,
                "n": 0,
                "guidance": None,
                "basis": "no recorded agreed/completed deals"
                + (f" in {currency.upper()}" if currency else "")
                + "; pricing guidance is unavailable rather than invented",
                "next_actions": ["Record agreed offers/deals to build a distribution"],
            }
        by_currency: dict[str, list[int]] = defaultdict(list)
        for deal in deals:
            by_currency[deal["currency"]].append(deal["amount_minor"])
        guidance = {}
        for cur, amounts in sorted(by_currency.items()):
            dist = self._distribution(amounts)
            guidance[cur] = {
                **dist,
                "suggested_floor_minor": dist["p25_minor"],
                "suggested_anchor_minor": dist["median_minor"],
                "suggested_stretch_minor": dist["p75_minor"],
                "label": f"Guidance from {dist['n']} recorded deal(s) in {cur}; "
                "floor=p25, anchor=median, stretch=p75 of your own "
                "recorded deals — not a market rate."
                + (" Small sample: treat as indicative only." if dist["small_n"] else ""),
            }
        return {
            "available": True,
            "n": len(deals),
            "guidance_by_currency": guidance,
            "sources": dict(Counter(d["source"] for d in deals)),
            "opportunity_type": canonical_opportunity_type(opportunity_type)
            if opportunity_type
            else None,
            "basis": "recorded_agreed_or_completed_deals_only",
            "exchange_rates_applied": False,
        }

    async def offer_structure(self, structure: dict) -> dict:
        """Structure an offer; price comes from the creator or from labelled
        recorded-deal guidance, never from an invented rate card."""
        deliverables = [str(d) for d in structure.get("deliverables", []) if str(d).strip()]
        missing = []
        if not deliverables:
            missing.append("deliverables")
        for field in ("usage_rights", "payment_terms"):
            if not structure.get(field):
                missing.append(field)
        if structure.get("exclusivity_days") is None:
            missing.append("exclusivity_days (state 0 if none)")
        if structure.get("revisions") is None:
            missing.append("revisions")
        guidance = await self.pricing_guidance(
            structure.get("currency"), structure.get("opportunity_type")
        )
        price = structure.get("price_minor")
        if price is not None:
            price_block = {
                "price_minor": price,
                "source": "creator_supplied",
                "currency": (structure.get("currency") or "GBP").upper(),
            }
        elif guidance["available"]:
            cur = (
                structure.get("currency") or next(iter(guidance["guidance_by_currency"]))
            ).upper()
            block = guidance["guidance_by_currency"].get(cur)
            price_block = (
                {
                    "price_minor": None,
                    "source": "recorded_deal_guidance",
                    "currency": cur,
                    "guidance": block,
                }
                if block
                else {
                    "price_minor": None,
                    "source": "unavailable",
                    "reason": f"No recorded deals in {cur}",
                }
            )
        else:
            price_block = {
                "price_minor": None,
                "source": "unavailable",
                "reason": guidance["basis"],
            }
        return {
            "opportunity_type": canonical_opportunity_type(structure.get("opportunity_type")),
            "deliverables": deliverables,
            "usage_rights": structure.get("usage_rights", ""),
            "exclusivity_days": structure.get("exclusivity_days"),
            "revisions": structure.get("revisions"),
            "payment_terms": structure.get("payment_terms", ""),
            "timeline": structure.get("timeline", ""),
            "price": price_block,
            "missing_terms": missing,
            "complete": not missing and price_block["price_minor"] is not None,
            "checklist": [
                "Deliverables and formats named",
                "Usage rights period/territory stated",
                "Exclusivity stated (or explicitly none)",
                "Revision rounds capped",
                "Payment terms and kill fee stated",
                "Disclosure requirement stated",
            ],
        }

    async def revenue_attribution(self) -> dict:
        """Revenue by brand / opportunity type from recorded offers,
        invoices and payment events only. Unattributed stays unattributed."""
        leads = (
            await self.db.scalars(select(BrandLead).where(BrandLead.user_id == self.user_id))
        ).all()
        lead_by_id = {lead.id: lead for lead in leads}
        invoices = (
            await self.db.scalars(select(Invoice).where(Invoice.user_id == self.user_id))
        ).all()
        payments = (
            await self.db.scalars(select(PaymentEvent).where(PaymentEvent.user_id == self.user_id))
        ).all()
        received_by_invoice: dict[str, int] = defaultdict(int)
        for event in payments:
            if event.kind == "payment":
                received_by_invoice[event.invoice_id] += event.amount_minor
            elif event.kind == "refund":
                received_by_invoice[event.invoice_id] -= event.amount_minor

        def bucket():
            return {
                "offers": 0,
                "agreed_minor": 0,
                "invoiced_minor": 0,
                "received_minor": 0,
                "currency": None,
            }

        by_brand: dict[tuple, dict] = {}
        by_type: dict[tuple, dict] = {}

        def add(store, key, currency, **amounts):
            entry = store.setdefault((key, currency), {**bucket(), "currency": currency})
            for field, value in amounts.items():
                entry[field] += value

        for row in await self._records("brand_offer"):
            payload = row.payload or {}
            currency = payload.get("currency", "GBP")
            brand_key = payload.get("brand_id") or payload.get("brand_name") or "unattributed"
            add(
                by_brand,
                brand_key,
                currency,
                offers=1,
                agreed_minor=payload.get("amount_minor") or 0
                if payload.get("status") in {"agreed", "completed"}
                else 0,
            )
            add(
                by_type,
                payload.get("opportunity_type") or "unknown",
                currency,
                offers=1,
                agreed_minor=payload.get("amount_minor") or 0
                if payload.get("status") in {"agreed", "completed"}
                else 0,
            )
        for invoice in invoices:
            if invoice.status in {"draft", "cancelled"}:
                continue
            lead = lead_by_id.get(invoice.lead_id) if invoice.lead_id else None
            lead_data = (lead.data or {}) if lead else {}
            brand_key = lead_data.get("brand_id") or lead_data.get("brand_name") or "unattributed"
            type_key = (
                canonical_opportunity_type(lead_data.get("opportunity_type"))
                if lead
                else "unattributed"
            )
            received = received_by_invoice.get(invoice.id, 0)
            add(
                by_brand,
                brand_key,
                invoice.currency,
                invoiced_minor=invoice.total_minor,
                received_minor=received,
            )
            add(
                by_type,
                type_key,
                invoice.currency,
                invoiced_minor=invoice.total_minor,
                received_minor=received,
            )
        return {
            "by_brand": [{"brand": key, **value} for (key, _), value in sorted(by_brand.items())],
            "by_opportunity_type": [
                {"opportunity_type": key, **value} for (key, _), value in sorted(by_type.items())
            ],
            "basis": "recorded_offers_invoices_and_payment_events_only",
            "attribution_rule": "Invoice revenue attributes via its recorded lead; "
            "invoices without a lead stay in 'unattributed'.",
            "exchange_rates_applied": False,
        }

    # -- F047 purchasable add-on SKUs + Stripe checkout -----------------------
    async def addon_catalogue(self) -> dict:
        catalogue = {sku["sku"]: dict(sku) for sku in DEFAULT_ADDON_SKUS}
        plans = (
            await self.db.scalars(
                select(SubscriptionPlan).where(SubscriptionPlan.status == "active")
            )
        ).all()
        for plan in plans:
            for addon in (plan.data or {}).get("addons", []) or []:
                if isinstance(addon, dict) and addon.get("sku"):
                    catalogue[addon["sku"]] = {
                        **catalogue.get(addon["sku"], {}),
                        **addon,
                        "configured_on_plan": plan.key,
                    }
        items = []
        for sku in catalogue.values():
            env_price = os.getenv(f"STRIPE_ADDON_{sku['sku'].upper()}_PRICE_ID", "")
            price_id = sku.get("stripe_price_id") or env_price or None
            price_minor = sku.get("price_minor")
            if price_minor is None:
                raw = os.getenv(f"STRIPE_ADDON_{sku['sku'].upper()}_PRICE_MINOR", "")
                price_minor = int(raw) if raw.isdigit() else None
            items.append(
                {
                    **sku,
                    "stripe_price_id": price_id,
                    "price_minor": price_minor,
                    "currency": (
                        sku.get("currency")
                        or os.getenv(f"STRIPE_ADDON_{sku['sku'].upper()}_CURRENCY")
                        or "GBP"
                    ).upper(),
                    "purchasable": bool(price_id),
                    "price_basis": "admin_configured"
                    if price_minor is not None
                    else "unavailable_until_admin_sets_price",
                }
            )
        return {
            "addons": sorted(items, key=lambda a: a["sku"]),
            "stripe_configured": get_settings().stripe_configured,
            "note": "A SKU is purchasable only with a recorded Stripe Price ID "
            "(plan data or STRIPE_ADDON_<SKU>_PRICE_ID).",
        }

    async def addon_checkout(self, sku_key: str, customer_email: str | None = None) -> dict:
        settings = require_stripe()  # honest 503 when Stripe is unconfigured
        catalogue = await self.addon_catalogue()
        sku = next((a for a in catalogue["addons"] if a["sku"] == sku_key), None)
        if sku is None:
            raise AppError("ADDON_NOT_FOUND", f"Unknown add-on SKU '{sku_key}'", 404)
        if not sku["stripe_price_id"]:
            raise AppError(
                "STRIPE_ADDON_PRICE_NOT_SET",
                "Admin must set the Stripe Price ID for this add-on "
                f"(plan data addons or STRIPE_ADDON_{sku_key.upper()}_PRICE_ID)",
                503,
            )
        form = {
            "mode": "subscription" if sku.get("recurring") else "payment",
            "line_items[0][price]": sku["stripe_price_id"],
            "line_items[0][quantity]": "1",
            "success_url": settings.stripe_success_url
            or f"{settings.primary_frontend_url}/billing/success",
            "cancel_url": settings.stripe_cancel_url
            or f"{settings.primary_frontend_url}/billing/cancel",
            "client_reference_id": self.user_id,
            "metadata[user_id]": self.user_id,
            "metadata[kind]": "addon",
            "metadata[addon_sku]": sku_key,
        }
        if sku.get("recurring"):
            form["subscription_data[metadata][user_id]"] = self.user_id
            form["subscription_data[metadata][kind]"] = "addon"
            form["subscription_data[metadata][addon_sku]"] = sku_key
        if customer_email:
            form["customer_email"] = customer_email
        session = await stripe_post("checkout/sessions", form)
        row = await self._add(
            "addon_checkout",
            sku_key,
            "pending",
            {
                "sku": sku_key,
                "session_id": session.get("id"),
                "mode": form["mode"],
                "created_at": self._now().isoformat(),
            },
            origin="platform",
        )
        return {
            "checkout_url": session.get("url"),
            "session_id": session.get("id"),
            "sku": sku_key,
            "record_id": row.id,
            "entitlement_granted": False,
            "note": "Entitlement is granted only after a verified "
            "checkout.session.completed webhook is applied.",
        }

    async def apply_addon_checkout_completed(self, obj: dict) -> dict:
        """Grant an add-on entitlement from a verified Stripe checkout object.
        Idempotent by session id. Callers must verify the webhook signature
        first (existing billing webhook does); this never trusts raw input
        beyond the recorded metadata match."""
        metadata = obj.get("metadata") or {}
        if metadata.get("kind") != "addon" or metadata.get("user_id") != self.user_id:
            raise AppError(
                "ADDON_EVENT_MISMATCH",
                "Checkout object is not an add-on purchase for this user",
                422,
            )
        sku_key = metadata.get("addon_sku") or ""
        catalogue = await self.addon_catalogue()
        sku = next((a for a in catalogue["addons"] if a["sku"] == sku_key), None)
        if sku is None:
            raise AppError("ADDON_NOT_FOUND", f"Unknown add-on SKU '{sku_key}'", 404)
        session_id = obj.get("id") or uid()
        existing = [
            r
            for r in await self._records("addon_entitlement")
            if (r.payload or {}).get("session_id") == session_id
        ]
        if existing:
            return {**self._view(existing[0]), "duplicate": True}
        row = await self._add(
            "addon_entitlement",
            sku_key,
            "active",
            {
                "sku": sku_key,
                "session_id": session_id,
                "features": sku.get("features", []),
                "quotas": sku.get("quotas", {}),
                "granted_at": self._now().isoformat(),
                "source": "stripe_checkout_completed",
            },
            origin="platform",
        )
        for checkout in await self._records("addon_checkout"):
            if (checkout.payload or {}).get("session_id") == session_id:
                checkout.status = "completed"
        await self.db.flush()
        return {**self._view(row), "duplicate": False}

    async def effective_addons(self) -> dict:
        rows = [r for r in await self._records("addon_entitlement") if r.status == "active"]
        features, quotas = set(), {}
        for row in rows:
            payload = row.payload or {}
            features.update(payload.get("features", []))
            for metric, amount in (payload.get("quotas") or {}).items():
                quotas[metric] = quotas.get(metric, 0) + amount
        return {
            "addons": [self._view(r) for r in rows],
            "features": sorted(features),
            "quota_boosts": quotas,
        }

    # -- F141 subscription intelligence ---------------------------------------
    async def record_subscription_event(
        self, event_type: str, plan_key: str = "", note: str = ""
    ) -> dict:
        allowed = {
            "acquired",
            "trial_started",
            "trial_converted",
            "renewed",
            "upgraded",
            "downgraded",
            "canceled",
            "reactivated",
            "payment_failed",
            "payment_recovered",
        }
        if event_type not in allowed:
            raise AppError(
                "SUBSCRIPTION_EVENT_INVALID", f"event_type must be one of {sorted(allowed)}", 422
            )
        row = await self._add(
            "subscription_event",
            event_type,
            "recorded",
            {
                "event_type": event_type,
                "plan_key": plan_key,
                "note": note,
                "recorded_at": self._now().isoformat(),
            },
            origin="platform",
        )
        return self._view(row)

    async def _usage_ratios(self, user_id: str, quotas: dict) -> dict:
        rows = (
            await self.db.scalars(select(UsageCounter).where(UsageCounter.user_id == user_id))
        ).all()
        today = self._now().date()
        ratios = {}
        for metric, limit in (quotas or {}).items():
            if not isinstance(limit, int) or limit <= 0:
                continue
            period = today.strftime("%Y-%m") if metric.endswith("_per_month") else today.isoformat()
            used = next((r.count for r in rows if r.metric == metric and r.period_key == period), 0)
            ratios[metric] = {
                "used": used,
                "limit": limit,
                "ratio": round(used / limit, 4),
                "period": period,
            }
        return ratios

    async def my_subscription_intelligence(self) -> dict:
        sub = await self.db.scalar(
            select(UserSubscription).where(UserSubscription.user_id == self.user_id)
        )
        plans = (
            await self.db.scalars(
                select(SubscriptionPlan)
                .where(SubscriptionPlan.status == "active")
                .order_by(SubscriptionPlan.monthly_price_minor)
            )
        ).all()
        plan = None
        if sub is not None:
            plan = next((p for p in plans if p.id == sub.plan_id or p.key == sub.plan_key), None)
        ratios = await self._usage_ratios(self.user_id, plan.quotas if plan else {})
        high_usage = {m: r for m, r in ratios.items() if r["ratio"] >= 0.8}
        signals = []
        if sub is None:
            signals.append(
                {
                    "signal": "no_subscription_record",
                    "detail": "No recorded subscription for this user",
                }
            )
        else:
            if sub.cancel_at_period_end:
                signals.append(
                    {
                        "signal": "cancel_at_period_end",
                        "detail": "Retention risk: cancellation scheduled",
                    }
                )
            if sub.status == "past_due":
                signals.append({"signal": "past_due", "detail": "Retention risk: payment past due"})
            if sub.status in {"canceled", "expired"}:
                signals.append(
                    {"signal": "reactivation_eligible", "detail": f"Subscription is {sub.status}"}
                )
            if (
                sub.trial_end
                and aware(sub.trial_end) <= self._now() + timedelta(days=7)
                and sub.status == "trialing"
            ):
                signals.append(
                    {
                        "signal": "trial_ending_soon",
                        "detail": f"Trial ends {aware(sub.trial_end).isoformat()}",
                    }
                )
        if high_usage:
            signals.append(
                {
                    "signal": "high_quota_usage",
                    "detail": f"Usage at/above 80% of quota: {sorted(high_usage)}",
                }
            )
        upsell = None
        if plan is not None:
            higher = [p for p in plans if p.monthly_price_minor > plan.monthly_price_minor]
            if higher and (high_usage or sub is None or sub.status != "active"):
                nxt = higher[0]
                upsell = {
                    "plan_key": nxt.key,
                    "plan_name": nxt.name,
                    "monthly_price_minor": nxt.monthly_price_minor,
                    "currency": nxt.currency,
                    "added_features": sorted(set(nxt.features or []) - set(plan.features or [])),
                    "basis": "recorded usage/status vs recorded plan catalogue; "
                    "no conversion probability is claimed",
                }
        events = await self._records("subscription_event")
        return {
            "subscription": (
                {
                    "plan_key": sub.plan_key,
                    "status": sub.status,
                    "cancel_at_period_end": sub.cancel_at_period_end,
                    "current_period_end": aware(sub.current_period_end).isoformat()
                    if sub.current_period_end
                    else None,
                }
                if sub
                else None
            ),
            "usage_ratios": ratios,
            "signals": signals,
            "upsell": upsell,
            "recorded_events": dict(Counter((r.payload or {}).get("event_type") for r in events)),
            "basis": "recorded_subscription_usage_and_event_rows_only",
        }

    async def cohort_subscription_intelligence(self, window_days: int = 90) -> dict:
        """Admin aggregate. Counts are recorded facts; rates are suppressed
        below n=5 and history is never reconstructed from current state."""
        subs = (await self.db.scalars(select(UserSubscription))).all()
        plans = {p.id: p for p in (await self.db.scalars(select(SubscriptionPlan))).all()}
        active_plans = sorted(
            (p for p in plans.values() if p.status == "active"), key=lambda p: p.monthly_price_minor
        )
        cutoff = self._now() - timedelta(days=max(1, min(window_days, 730)))
        cohorts: dict[str, list] = defaultdict(list)
        for sub in subs:
            cohorts[aware(sub.created_at).strftime("%Y-%m")].append(sub)

        def rate(numerator, denominator):
            if denominator < SMALL_N:
                return None
            return round(numerator / denominator, 4)

        cohort_rows = []
        for month, members in sorted(cohorts.items()):
            retained = sum(1 for s in members if s.status in {"active", "trialing"})
            cohort_rows.append(
                {
                    "cohort_month": month,
                    "n": len(members),
                    "small_n": len(members) < SMALL_N,
                    "by_status": dict(Counter(s.status for s in members)),
                    "by_plan": dict(Counter(s.plan_key for s in members)),
                    "currently_active_or_trialing": retained,
                    "retention_rate_current_state": rate(retained, len(members)),
                    "rate_note": None
                    if len(members) >= SMALL_N
                    else f"Rate suppressed: cohort n={len(members)} < {SMALL_N}",
                }
            )
        events = (
            await self.db.scalars(
                select(CompletionRecord).where(CompletionRecord.kind == "subscription_event")
            )
        ).all()
        event_counts = Counter((r.payload or {}).get("event_type") for r in events)
        recent_events = Counter(
            (r.payload or {}).get("event_type")
            for r in events
            if (_parse_dt((r.payload or {}).get("recorded_at")) or cutoff) >= cutoff
        )
        # Upsell pool: high recorded usage on a non-top plan.
        top_price = active_plans[-1].monthly_price_minor if active_plans else None
        upsell_pool = 0
        for sub in subs:
            plan = plans.get(sub.plan_id) if sub.plan_id else None
            if plan is None or top_price is None or plan.monthly_price_minor >= top_price:
                continue
            ratios = await self._usage_ratios(sub.user_id, plan.quotas or {})
            if any(r["ratio"] >= 0.8 for r in ratios.values()):
                upsell_pool += 1
        canceled_pool = sum(1 for s in subs if s.status in {"canceled", "expired"})
        return {
            "window_days": window_days,
            "total_subscriptions": len(subs),
            "small_n": len(subs) < SMALL_N,
            "acquisition": {
                "new_subscriptions_in_window": sum(
                    1 for s in subs if aware(s.created_at) >= cutoff
                ),
                "by_plan": dict(Counter(s.plan_key for s in subs if aware(s.created_at) >= cutoff)),
                "recorded_events_in_window": dict(recent_events),
                "basis": "subscription created_at + recorded events",
            },
            "retention": {
                "by_status": dict(Counter(s.status for s in subs)),
                "cancel_at_period_end": sum(1 for s in subs if s.cancel_at_period_end),
                "past_due": sum(1 for s in subs if s.status == "past_due"),
                "trial_ending_within_7d": sum(
                    1
                    for s in subs
                    if s.status == "trialing"
                    and s.trial_end
                    and aware(s.trial_end) <= self._now() + timedelta(days=7)
                ),
                "cohorts": cohort_rows,
            },
            "reactivation": {
                "canceled_or_expired_pool": canceled_pool,
                "recorded_reactivations": event_counts.get("reactivated", 0),
                "recorded_cancellations": event_counts.get("canceled", 0),
                "reactivation_rate": rate(
                    event_counts.get("reactivated", 0), event_counts.get("canceled", 0)
                ),
                "rate_note": "Rate uses recorded events only and is suppressed "
                f"below {SMALL_N} recorded cancellations",
            },
            "upsell": {
                "high_usage_non_top_plan_users": upsell_pool,
                "basis": "recorded usage >=80% of a plan quota on a non-top plan; "
                "no conversion probability is claimed",
            },
            "recorded_events_total": dict(event_counts),
            "limitations": [
                "Current-state snapshot plus recorded events; unrecorded history "
                "is not reconstructed.",
                f"Rates suppressed for cohorts/denominators below n={SMALL_N}.",
                "No churn/conversion forecast is produced.",
            ],
            "basis": "recorded_subscription_usage_and_event_rows_only",
        }
