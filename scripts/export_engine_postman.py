"""Generate a reviewable Postman collection from the current API schema; never sends requests."""

import json
from pathlib import Path

from app.main import app
from scripts.api_workflow import (
    FOLDERS,
    dependencies,
    environment,
    request_id,
    step_order,
    workflow,
)

schema = app.openapi()


def example(spec, depth=0):
    if depth > 7:
        return None
    if "$ref" in spec:
        return example(schema["components"]["schemas"][spec["$ref"].rsplit("/", 1)[-1]], depth + 1)
    if "default" in spec:
        return spec["default"]
    if "enum" in spec:
        return spec["enum"][0]
    if "const" in spec:
        return spec["const"]
    for kind in ("anyOf", "oneOf"):
        if kind in spec:
            return example(
                next((s for s in spec[kind] if s.get("type") != "null"), spec[kind][0]), depth + 1
            )
    typ = spec.get("type")
    if typ == "object":
        names = spec.get("propertyNames", {}).get("enum", [])
        if names and isinstance(spec.get("additionalProperties"), dict):
            return {name: example(spec["additionalProperties"], depth + 1) for name in names}
        return {
            key: example(value, depth + 1)
            for key, value in spec.get("properties", {}).items()
            if key in spec.get("required", [])
        }
    if typ == "array":
        return [
            example(spec.get("items", {}), depth + 1)
            for _ in range(min(5, spec.get("minItems", 1)))
        ]
    if typ in {"integer", "number"}:
        return spec.get("minimum", 1)
    if typ == "boolean":
        return False
    if spec.get("format") == "date-time":
        return "2026-11-03T09:00:00+05:00"
    if spec.get("format") == "date":
        return "2026-11-03"
    if typ == "string":
        return "REPLACE_WITH_VALID_VALUE"
    return {}


def main():
    groups = {}
    variables = {
        "base_url": "http://127.0.0.1:8000",
        "access_token": "",
        "idempotency_key": "REPLACE_WITH_UNIQUE_REQUEST_KEY",
    }
    operations_list = [
        (path, method, operation)
        for path, ops in schema["paths"].items()
        for method, operation in ops.items()
        if method in {"get", "post", "put", "patch", "delete"}
    ]
    for path, method, operation in sorted(
        operations_list, key=lambda row: (workflow(row[0], row[1]), step_order(row[1], row[0]))
    ):
        operations = {method: operation}
        for method, operation in operations.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            route = path
            headers = []
            query = []
            for param in operation.get("parameters", []):
                name, where = param["name"], param["in"]
                if where == "path":
                    variables.setdefault(name, "")
                    route = route.replace("{" + name + "}", "{{" + name + "}}")
                elif where == "header" and name.lower() == "idempotency-key":
                    headers.append({"key": name, "value": "{{idempotency_key}}"})
                elif where == "query":
                    query.append(
                        {
                            "key": name,
                            "value": str(example(param.get("schema", {}))),
                            "disabled": not param.get("required", False),
                        }
                    )
            raw = "{{base_url}}" + route
            if (
                method == "post"
                and "202" in operation.get("responses", {})
                and not any(h["key"].lower() == "idempotency-key" for h in headers)
            ):
                headers.append({"key": "Idempotency-Key", "value": "{{idempotency_key}}"})
            if query:
                raw += "?" + "&".join(
                    q["key"] + "=" + q["value"] for q in query if not q["disabled"]
                )
            request = {
                "method": method.upper(),
                "header": headers,
                "url": {
                    "raw": raw,
                    "host": ["{{base_url}}"],
                    "path": route.strip("/").split("/"),
                    "query": query,
                },
                "description": dependencies(path, method) + operation.get("description", ""),
            }
            content = operation.get("requestBody", {}).get("content", {})
            if "application/json" in content:
                request["header"].append({"key": "Content-Type", "value": "application/json"})
                request["body"] = {
                    "mode": "raw",
                    "raw": json.dumps(
                        example(content["application/json"]["schema"]), ensure_ascii=False, indent=2
                    ),
                    "options": {"raw": {"language": "json"}},
                }
            if "multipart/form-data" in content:
                request["body"] = {
                    "mode": "formdata",
                    "formdata": [{"key": "file", "type": "file", "src": []}],
                }
            if path == "/api/v1/admin/performance/policy" and method == "put":
                from app.schemas.performance import DIRECT_METRICS

                payload = json.loads(request["body"]["raw"])
                payload["maximum_posts_per_creator"] = max(
                    payload["maximum_posts_per_creator"], payload["minimum_own_posts"]
                )
                payload["objectives"] = {
                    name: [{"metric": sorted(counters)[0], "denominator": "none", "weight": 1}]
                    for name, counters in DIRECT_METRICS.items()
                }
                request["body"]["raw"] = json.dumps(payload, indent=2)
                request["description"] += (
                    " Structural example only: replace all thresholds, weights, expiry and approval reference with the approved product policy. No policy is configured by export."
                )
            if path == "/api/v1/admin/foundations/cost-allocations" and method == "post":
                payload = json.loads(request["body"]["raw"])
                payload["allocations"] = [{"user_id": "{{user_id}}", "fraction": 1.0}]
                request["body"]["raw"] = json.dumps(payload, indent=2)
            if path == "/api/v1/commercial/missions/weekly" and method == "post":
                from datetime import datetime, timedelta
                from zoneinfo import ZoneInfo

                today = datetime.now(ZoneInfo("Asia/Karachi")).date()
                monday = today + timedelta(days=7 - today.weekday())
                variables.setdefault("lead_id", "")
                variables.setdefault("idea_id", "")
                request["body"]["raw"] = json.dumps(
                    {
                        "week_start": monday.isoformat(),
                        "missions": [
                            {
                                "lead_id": "{{lead_id}}",
                                "idea_id": "{{idea_id}}",
                                "version": 1,
                                "contextual_post_at": monday.isoformat() + "T09:00:00+05:00",
                                "contact_on": (monday + timedelta(days=1)).isoformat(),
                                "alignment_reason": "REPLACE_WITH_CREATOR_CONFIRMED_BRAND_AND_CONTENT_ALIGNMENT",
                            }
                        ],
                    },
                    indent=2,
                )
            if "application/x-www-form-urlencoded" in content:
                spec = content["application/x-www-form-urlencoded"].get("schema", {})
                request["body"] = {
                    "mode": "urlencoded",
                    "urlencoded": [{"key": k, "value": str(v)} for k, v in example(spec).items()],
                }
            if not operation.get("security"):
                request["auth"] = {"type": "noauth"}
            if path.startswith("/api/v1/admin/"):
                request["header"].append(
                    {"key": "X-Admin-Key", "value": "{{admin_key}}", "disabled": True}
                )
                variables.setdefault("admin_key", "")
            events = []
            if any(header["key"].lower() == "idempotency-key" for header in headers):
                request["description"] += (
                    " Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input."
                )
                events.append(
                    {
                        "listen": "prerequest",
                        "script": {
                            "type": "text/javascript",
                            "exec": [
                                "const storageKey = 'request_key_' + pm.info.requestId;",
                                "const override = pm.environment.get('idempotency_key');",
                                "if (override && override !== 'REPLACE_WITH_UNIQUE_REQUEST_KEY') { pm.variables.set('idempotency_key', override); }",
                                "else {",
                                "  if (!pm.environment.get(storageKey)) pm.environment.set(storageKey, pm.variables.replaceIn('{{$guid}}'));",
                                "  pm.variables.set('idempotency_key', pm.environment.get(storageKey));",
                                "}",
                            ],
                        },
                    }
                )
            # Only response fields verified against the declared Tokens schema are captured.
            responses = operation.get("responses", {})
            token_response = any(
                v.get("content", {})
                .get("application/json", {})
                .get("schema", {})
                .get("$ref", "")
                .endswith("/Tokens")
                for k, v in responses.items()
                if k.startswith("2")
            )
            if token_response:
                events.append(
                    {
                        "listen": "test",
                        "script": {
                            "type": "text/javascript",
                            "exec": [
                                "if (pm.response.code >= 200 && pm.response.code < 300) {",
                                "  const body = pm.response.json();",
                                "  if (typeof body.access_token === 'string') pm.environment.set('access_token', body.access_token);",
                                "  if (typeof body.refresh_token === 'string') pm.environment.set('refresh_token', body.refresh_token);",
                                "}",
                            ],
                        },
                    }
                )
            declared_properties = set()
            for code, response in responses.items():
                if not code.startswith("2"):
                    continue
                spec = response.get("content", {}).get("application/json", {}).get("schema", {})
                if "$ref" in spec:
                    spec = schema["components"]["schemas"].get(spec["$ref"].rsplit("/", 1)[-1], {})
                declared_properties.update(spec.get("properties", {}))
            capture = sorted(
                declared_properties
                & {
                    "job_id",
                    "audit_id",
                    "session_id",
                    "authorization_url",
                    "mission_plan_id",
                    "snapshot_id",
                }
            )
            if capture:
                for field in capture:
                    variables.setdefault(field, "")
                events.append(
                    {
                        "listen": "test",
                        "script": {
                            "type": "text/javascript",
                            "exec": [
                                "if (pm.response.code >= 200 && pm.response.code < 300) {",
                                "  const body = pm.response.json();",
                                *[
                                    f"  if (typeof body.{field} === 'string') pm.environment.set('{field}', body.{field});"
                                    for field in capture
                                ],
                                "}",
                            ],
                        },
                    }
                )
            if request.get("body", {}).get("mode") == "raw" and path in {
                "/api/v1/auth/login",
                "/api/v1/auth/register",
                "/api/v1/auth/refresh",
            }:
                payload = json.loads(request["body"]["raw"])
                for field in ("email", "password", "refresh_token"):
                    if field in payload:
                        variables.setdefault(field, "")
                        payload[field] = "{{" + field + "}}"
                request["body"]["raw"] = json.dumps(payload, indent=2)
            group = workflow(path, method)
            groups.setdefault(group, []).append(
                {
                    "id": request_id(method, path),
                    "name": operation.get("summary", method.upper() + " " + path),
                    "request": request,
                    "response": [],
                    "event": events,
                }
            )
    collection = {
        "info": {
            "name": "Pivot Creator Engine — current API",
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
            "description": "Generated route inventory, not proof of feature completion. No real credentials included. Required examples are placeholders and require review, particularly admin, financial and publishing operations. JSON/Markdown exports use a selected saved version. Automatic publishing remains gated.",
        },
        "auth": {
            "type": "bearer",
            "bearer": [{"key": "token", "value": "{{access_token}}", "type": "string"}],
        },
        "variable": [{"key": k, "value": v} for k, v in variables.items()],
        "item": [{"name": group, "item": groups[group]} for group in FOLDERS if group in groups],
    }
    Path("postman/Pivot-Engine.postman_collection.json").write_text(
        json.dumps(collection, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("Generated request templates:", sum(len(v) for v in groups.values()))
    for name, base in [
        ("Local Development", "http://127.0.0.1:8000"),
        ("Staging", "https://staging-api.example.test"),
        ("Production Template", "https://api.example.test"),
    ]:
        Path(f"postman/Pivot-{name.replace(' ', '-')}.postman_environment.json").write_text(
            json.dumps(environment(name, base, variables), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
