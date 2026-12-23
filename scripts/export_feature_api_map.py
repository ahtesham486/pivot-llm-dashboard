"""Map actual API surfaces to contracts without claiming title-level completion."""

import ast
import inspect
import json
from pathlib import Path

from fastapi.routing import APIRoute

from app.main import app
from scripts.api_workflow import request_id, workflow

# Shared surfaces are deliberately explicit. Missing features retain no fabricated API.
SURFACES = [
    (
        "023",
        ["/creator/day-preference", "/creator/profile", "/daily3"],
        ["identity", "generation", "orchestrator"],
        ["CreatorProfile", "EngineEvent", "IntelligenceBrief", "DailySet"],
    ),
    (
        "015 016 078",
        ["/creator/niche-", "/creator/identity", "/creator/dna", "/creator/leader-relevance"],
        ["identity", "niches", "leaders", "generation"],
        ["EngineEvent", "SourceEvidence", "CreatorProfile", "IngestedPost"],
    ),
    (
        "042 087 088 089",
        [
            "/creator/identity-policy",
            "/creator/protected-subjects",
            "/creator/constraints",
            "/content-ideas/{idea_id}/subject-derivative",
            "/content-ideas/{idea_id}/iterate",
            "/admin/identity/risk-policy",
        ],
        ["identity", "versions", "generation", "llm"],
        ["EngineEvent", "AdminConfiguration", "IdeaState", "IdeaVersion", "CreatorProfile"],
    ),
    (
        "107",
        ["/creator/discovery"],
        ["discovery_support", "instagram"],
        ["InstagramAccount", "EngineEvent"],
    ),
    (
        "021 059 060 061",
        [
            "/analysis/admission",
            "/analysis/content",
            "/analysis/contrasting",
            "/analysis/speech-capability",
            "/admin/analysis/speech-policy",
        ],
        ["understanding", "speech", "native_speech", "ingestion", "analysis_provenance"],
        ["EngineEvent", "IngestedPost", "MediaUpload", "AuditRun"],
    ),
    (
        "064 066 067",
        [
            "/visual-reviews",
            "/publications/{publication_id}/visual-review",
            "/publications/{publication_id}/media-assets",
        ],
        ["vision", "native_visual", "analysis_provenance"],
        ["EngineEvent", "MediaUpload", "Publication"],
    ),
    (
        "068",
        ["/admin/analysis/gold-sets", "/admin/analysis/evaluations", "/admin/instagram/"],
        ["understanding", "analysis_provenance", "vision"],
        ["EngineEvent", "AdminConfiguration"],
    ),
    ("048", ["/platforms"], ["ingestion"], ["Capability", "InstagramAccount", "AccountSync"]),
    (
        "049 050 051 052 053 054",
        ["/instagram/sync", "/instagram/posts", "/admin/instagram/"],
        ["ingestion", "attribution", "orchestrator"],
        ["AccountSync", "IngestedPost", "SourceEvidence", "EngineEvent", "AuditRun"],
    ),
    (
        "057",
        ["/instagram/baselines"],
        ["ingestion", "baselines"],
        ["AccountSync", "EngineEvent", "Publication"],
    ),
    (
        "114 115",
        ["/publications/match-intents", "/publications/{publication_id}/match"],
        ["attribution", "outcomes", "versions"],
        ["Publication", "IdeaVersion", "IdeaState", "EngineEvent"],
    ),
    (
        "135",
        [
            "/admin/foundations/adapters",
            "/admin/foundations/benchmarks",
            "/admin/foundations/routes",
        ],
        ["foundation_controls", "llm", "apify", "uploads"],
        ["AdminConfiguration", "EngineEvent", "LLMCall"],
    ),
    (
        "136",
        ["/admin/foundations/adapters"],
        ["llm", "analysis_validation", "engine_policy"],
        ["LLMCall"],
    ),
    (
        "137",
        ["/jobs"],
        ["queue", "foundation_events"],
        ["AuditRun", "EngineRequest", "EngineEvent"],
    ),
    (
        "139",
        ["/privacy/", "/uploads/", "/admin/foundations/consent-policy"],
        ["privacy", "foundation_controls"],
        ["EngineEvent", "AssetCleanup", "MediaUpload"],
    ),
    (
        "140",
        ["/engine/platform-policy", "/admin/foundations/platform-policies"],
        ["foundation_controls", "entitlements"],
        ["AdminConfiguration", "AuditRun", "IntelligenceBrief"],
    ),
    (
        "138",
        ["/operations/usage", "/admin/foundations/usage", "/admin/foundations/cost-allocations"],
        ["foundation_events", "operations"],
        ["EngineEvent", "LLMCall"],
    ),
    (
        "118",
        ["/learning/"],
        ["foundation_events", "foundation_controls"],
        ["EngineEvent", "IdeaVersion", "Publication", "Outcome", "DailySet"],
    ),
    (
        "014",
        ["/performance/publications/{publication_id}/success-score", "/admin/performance/policy"],
        ["performance"],
        ["Outcome", "Publication", "AdminConfiguration", "EngineEvent"],
    ),
    (
        "081",
        ["/performance/reliability", "/admin/performance/cohorts", "/admin/performance/policy"],
        ["performance"],
        ["AdminConfiguration", "Outcome", "Publication"],
    ),
    (
        "082",
        ["/performance/publications/{publication_id}/normalize", "/admin/performance/policy"],
        ["performance", "baselines", "measurements"],
        ["Publication", "Outcome", "AdminConfiguration", "EngineEvent"],
    ),
    (
        "111",
        ["/visual-reviews/{review_id}/integrity", "/visual-reviews"],
        ["integrity", "vision"],
        ["EngineEvent", "MediaUpload", "CreatorProfile"],
    ),
    (
        "112",
        ["/publishing/capabilities", "/publishing/ideas/", "/admin/capabilities"],
        ["trial_capabilities", "publishing"],
        ["Capability", "PublishingJob", "InstagramAccount"],
    ),
    (
        "020",
        ["/commercial/missions/"],
        ["missions"],
        ["BrandLead", "IdeaState", "IdeaVersion", "Publication", "EngineEvent"],
    ),
    (
        "028",
        ["/creator/profile", "/influencers"],
        ["leaders"],
        ["CreatorProfile", "Influencer", "AdminConfiguration"],
    ),
    (
        "035",
        ["/reignite/families/", "/reignite/generate"],
        ["winner_families", "reignite"],
        ["EngineEvent", "Outcome", "Publication", "SourceEvidence", "Reel"],
    ),
    (
        "001 002 003 004 005 006 007 008 024 025 038 089 098 099",
        [
            "/content-ideas/{idea_id}/iterate",
            "/content-ideas/{idea_id}/versions",
            "/content-ideas/{idea_id}/locks",
            "/content-ideas/{idea_id}/merge",
            "/content-ideas/{idea_id}/restore",
            "/steering-",
            "/creator/constraints",
        ],
        ["versions", "steering", "constraints"],
        ["IdeaState", "IdeaVersion", "EngineEvent", "CreatorProfile"],
    ),
    (
        "009 023 104",
        ["/strategy/", "/creator/profile"],
        ["weekly"],
        ["CreatorProfile", "EngineEvent"],
    ),
    ("010 030 034 035", ["/reignite/"], ["reignite"], ["IdeaState", "IdeaVersion", "EngineEvent"]),
    (
        "011 105",
        ["/stories/", "/story-boosts/", "/content-ideas/{idea_id}/story-"],
        ["content_support"],
        ["EngineEvent", "IdeaState", "IdeaVersion"],
    ),
    (
        "012 027 039 090 091 092 093 094 095 096 110 120",
        ["/daily3", "/format-scoring", "/creation"],
        ["generation", "orchestrator", "engine_policy"],
        ["DailySet", "IntelligenceBrief", "SourceEvidence", "ContentIdea"],
    ),
    (
        "013 040 063",
        ["/pre-post/", "/content-ideas/{idea_id}/pre-post"],
        ["draft_validation", "orchestrator"],
        ["DraftReview", "IdeaVersion"],
    ),
    (
        "014 041 057 079 080 081 082 113 115 116 117 118",
        ["/publications", "/reports/", "/creator/dna"],
        ["outcomes", "baselines", "measurements"],
        ["Publication", "Outcome", "IssuedReport"],
    ),
    (
        "015 016 028 044 049 078 084",
        ["/creator/niche-mix", "/creator/dna", "/influencers"],
        ["niches"],
        ["CreatorProfile", "EngineEvent", "Influencer"],
    ),
    (
        "019 020 022 031 124 125 126 127 128 129 130 131 132 133",
        ["/commercial/"],
        ["commercial"],
        ["BrandLead", "Campaign", "EngineEvent"],
    ),
    (
        "021 050 051 052 053 054 059 060 061 062",
        ["/analysis/", "/sources/discover", "/onboarding/", "/deep-dive"],
        ["pipeline", "discovery"],
        ["AuditRun", "Reel", "SourceEvidence"],
    ),
    (
        "029 100 101 102 103",
        [
            "/content-bank",
            "/content-ideas/{idea_id}/actions",
            "/content-ideas/{idea_id}/feedback",
            "/content-ideas/{idea_id}/schedule",
            "/calendar",
        ],
        ["generation", "engine_policy"],
        ["ContentIdea", "IdeaState", "EngineEvent"],
    ),
    ("032", ["/reports/"], ["outcomes"], ["IssuedReport"]),
    (
        "043 083 087",
        ["/admin/configuration/", "/influencers"],
        ["sources"],
        ["Influencer", "EngineEvent"],
    ),
    (
        "048 055 056",
        [
            "/metrics/",
            "/publications/{publication_id}/observations",
            "/publications/{publication_id}/refresh-metrics",
            "/instagram/",
            "/publishing/capabilities",
        ],
        ["metric_refresh", "measurements"],
        ["InstagramAccount", "Publication", "Outcome"],
    ),
    (
        "064 065 066 067",
        [
            "/visual-reviews",
            "/publications/{publication_id}/media-assets",
            "/publications/{publication_id}/visual-review",
        ],
        ["vision", "native_visual"],
        ["MediaUpload", "EngineEvent", "Publication"],
    ),
    ("068 119 121 135 136", ["/admin/evaluation/"], ["evaluation", "llm"], ["EngineEvent"]),
    (
        "069 070 071 072 073 074 075 076 077",
        ["/audience/"],
        ["audience"],
        ["AudienceComment", "AudienceRequest", "EngineEvent"],
    ),
    (
        "085 086",
        ["/trends", "/daily3", "/audits/", "/analysis/"],
        ["sources", "redaction"],
        ["SourceEvidence", "EngineEvent"],
    ),
    (
        "097",
        ["/ideas/refine-original", "/content-ideas/{idea_id}/versions"],
        ["orchestrator", "versions"],
        ["ContentIdea", "IdeaState", "IdeaVersion"],
    ),
    ("106", ["/content-ideas/{idea_id}/export"], ["exports", "pdf_exports"], ["IdeaVersion"]),
    (
        "107",
        ["/creator/discovery-"],
        ["discovery_support"],
        ["InstagramAccount", "CreatorProfile", "EngineEvent"],
    ),
    (
        "108",
        ["/content-ideas/{idea_id}/discovery", "/content-discovery/"],
        ["discovery_support"],
        ["IdeaVersion", "CreatorProfile", "EngineEvent"],
    ),
    (
        "109",
        ["/content-ideas/{idea_id}/distribution-support", "/distribution-support/"],
        ["content_support"],
        ["IdeaVersion", "EngineEvent"],
    ),
    (
        "111 114",
        ["/publishing/", "/publications"],
        ["publishing", "outcomes"],
        ["Publication", "Outcome"],
    ),
    ("122 123 140", ["/admin/entitlements", "/planner/allowance", "/admin/configuration/"], [], []),
    (
        "137",
        ["/analysis/{job_id}", "/audits/{audit_id}/cancel", "/audits/{audit_id}/stream"],
        ["queue", "orchestrator"],
        ["AuditRun", "EngineRequest"],
    ),
    ("138", ["/admin/operations"], ["operations"], ["LLMCall"]),
    (
        "139",
        [
            "/me",
            "/instagram/data-deletion",
            "/instagram/deauthorize",
            "/uploads/",
            "/audience/comments/",
        ],
        ["uploads"],
        ["MediaUpload", "EngineEvent"],
    ),
]


def export():
    schema = app.openapi()
    routes = {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    models = set()
    for filename in Path("app/models").glob("*.py"):
        models.update(
            node.name
            for node in ast.walk(ast.parse(filename.read_text(encoding="utf-8-sig")))
            if isinstance(node, ast.ClassDef)
        )
    definitions = {}
    for ids, selectors, services, tables in SURFACES:
        for number in ids.split():
            fid = "F" + number
            record = definitions.setdefault(fid, {"selectors": [], "services": [], "models": []})
            record["selectors"] += selectors
            record["services"] += services
            record["models"] += tables
    features = []
    for line in Path("docs/FEATURE-TRACEABILITY.md").read_text(encoding="utf-8").splitlines():
        if not line.startswith("| F"):
            continue
        parts = [part.strip() for part in line.split("|")]
        fid, title, status, notes = parts[1:5]
        definition = definitions.get(fid, {"selectors": [], "services": [], "models": []})
        ops = []
        # A missing/deferred feature cannot acquire fictitious coverage from a related endpoint.
        if status not in {"MISSING", "DEFERRED", "BLOCKED"}:
            for path, methods in schema["paths"].items():
                if any(
                    path.removeprefix("/api/v1").startswith(prefix)
                    for prefix in definition["selectors"]
                ):
                    for method, operation in methods.items():
                        if method.upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                            continue
                        route = routes.get((method.upper(), path))
                        source = inspect.getsource(route.endpoint) if route else ""
                        ops.append(
                            {
                                "method": method.upper(),
                                "path": path,
                                "operation_id": operation.get("operationId"),
                                "endpoint_source": f"{route.endpoint.__module__}.{route.endpoint.__name__}"
                                if route
                                else None,
                                "postman_folder": workflow(path, method),
                                "postman_request_id": request_id(method, path),
                                "response_schema_declared": any(
                                    bool(
                                        r.get("content", {})
                                        .get("application/json", {})
                                        .get("schema")
                                    )
                                    for code, r in operation.get("responses", {}).items()
                                    if code.startswith("2")
                                ),
                                "worker": "EngineOrchestrator.execute"
                                if "engine_job(" in source
                                else "queue.create_job"
                                if "create_job(" in source
                                else None,
                            }
                        )
        services = [
            f"app/services/{name}.py"
            for name in sorted(set(definition["services"]))
            if Path(f"app/services/{name}.py").is_file()
        ]
        features.append(
            {
                "feature_id": fid,
                "title": title,
                "implementation_status": status,
                "specification": {
                    "roadmap": "tmp/document-analysis/source1.txt",
                    "feature_id": fid,
                    "ledger": "docs/FEATURE-TRACEABILITY.md",
                },
                "service_modules": services,
                "api_operations": ops,
                "database_models": sorted(set(definition["models"]) & models),
                "worker_tasks": sorted({op["worker"] for op in ops if op["worker"]}),
                "coverage_kind": "supporting_surface_not_full_contract_certification"
                if ops
                else "no_contract_api_certified",
                "no_public_api_reason": None
                if ops
                else "Explicitly deferred/blocked, missing implementation, or internal behavior without a dedicated operation; see contract requirements.",
                "remaining_requirements_and_evidence": notes,
                "validation_status": "existing_evidence_with_row_limits"
                if status == "IMPLEMENTED"
                else "final_acceptance_not_passed",
                "external_blockers": [notes] if status == "BLOCKED" else [],
                "api_delivery_gaps": ["No mapped contract API"]
                if not ops and status not in {"DEFERRED", "BLOCKED"}
                else [],
            }
        )
    assert len(features) == 144 and len({f["feature_id"] for f in features}) == 144
    collection = json.loads(
        Path("postman/Pivot-Engine.postman_collection.json").read_text(encoding="utf-8")
    )
    requests = [item for folder in collection["item"] for item in folder["item"]]
    request_ids = {item["id"] for item in requests}
    inventory = []
    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            identifier = request_id(method, path)
            inventory.append(
                {
                    "method": method.upper(),
                    "path": path,
                    "postman_request_id": identifier,
                    "postman_present": identifier in request_ids,
                    "feature_ids": [
                        f["feature_id"]
                        for f in features
                        if any(
                            op["method"] == method.upper() and op["path"] == path
                            for op in f["api_operations"]
                        )
                    ],
                    "response_schema_declared": any(
                        bool(r.get("content", {}).get("application/json", {}).get("schema"))
                        or "204" == code
                        or any(mime != "application/json" for mime in r.get("content", {}))
                        for code, r in operation.get("responses", {}).items()
                        if code.startswith("2")
                    ),
                }
            )
    assert len(request_ids) == len(requests) == len(inventory)
    assert all(op["postman_present"] for op in inventory)
    data = {
        "phase": "A",
        "certifies_completion": False,
        "api_delivery": {
            "actual_operations": len(inventory),
            "postman_requests": len(requests),
            "postman_coverage_gaps": [op for op in inventory if not op["postman_present"]],
            "response_contract_gaps": [
                f"{op['method']} {op['path']}"
                for op in inventory
                if not op["response_schema_declared"]
            ],
            "unmapped_feature_surfaces": [
                f["feature_id"] for f in features if f["api_delivery_gaps"]
            ],
        },
        "api_inventory": inventory,
        "features": features,
        "additional_modules": [
            {
                "module": "30-day planner",
                "routes": [
                    p
                    for p in schema["paths"]
                    if p.startswith(("/api/v1/plans", "/api/v1/planner/", "/api/v1/calendar"))
                ],
                "acceptance": "34-item contract reconciliation pending",
            },
            {
                "module": "commercial CRM/invoices/payment recording",
                "routes": [p for p in schema["paths"] if p.startswith("/api/v1/commercial/")],
                "acceptance": "not payment processing or certified checkout",
            },
            {
                "module": "administration and entitlements",
                "routes": [p for p in schema["paths"] if p.startswith("/api/v1/admin/")],
                "acceptance": "role/configuration foundations; outstanding contracts remain",
            },
        ],
    }
    frontend_map = Path('docs/FRONTEND-FEATURE-MAP.json')
    if frontend_map.is_file():
        data['frontend_delivery'] = json.loads(frontend_map.read_text(encoding='utf-8'))
    Path("FEATURE-API-MAP.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("Mapped feature records:", len(features))


if __name__ == "__main__":
    export()
