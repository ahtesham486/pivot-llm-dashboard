"""Generate Flutter-oriented API key/value guide from Postman + OpenAPI."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COL = ROOT / "postman" / "Pivot-Engine.postman_collection.json"
OA = ROOT / "openapi.json"
OUT = ROOT / "postman" / "FLUTTER-API-GUIDE.md"


def resolve_ref(schemas: dict, ref: str):
    if not isinstance(ref, str) or not ref.startswith("#/components/schemas/"):
        return None
    return schemas.get(ref.split("/")[-1])


def schema_props(schemas: dict, schema: dict | None, depth: int = 0) -> dict:
    if not schema or depth > 5:
        return {}
    if "$ref" in schema:
        schema = resolve_ref(schemas, schema["$ref"]) or {}
    if "anyOf" in schema:
        for opt in schema["anyOf"]:
            if opt.get("type") != "null":
                return schema_props(schemas, opt, depth + 1)
        return {}
    if "allOf" in schema:
        out: dict = {}
        for part in schema["allOf"]:
            out.update(schema_props(schemas, part, depth + 1))
        return out
    if schema.get("type") == "array":
        return {"__array__": schema_props(schemas, schema.get("items") or {}, depth + 1)}

    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    out = {}
    for k, v in props.items():
        typ = v.get("type")
        if "$ref" in v:
            nested = schema_props(schemas, v, depth + 1)
            out[k] = {
                "type": "object",
                "required": k in required,
                "props": nested,
                "enum": None,
                "desc": v.get("description"),
            }
        elif typ == "array":
            items = v.get("items") or {}
            item_type = items.get("type")
            if "$ref" in items:
                item_type = items["$ref"].split("/")[-1]
            out[k] = {
                "type": f"array<{item_type or 'object'}>",
                "required": k in required,
                "enum": items.get("enum") or v.get("enum"),
                "desc": v.get("description"),
                "props": schema_props(schemas, items, depth + 1)
                if ("$ref" in items or items.get("type") == "object")
                else {},
            }
        else:
            out[k] = {
                "type": typ or "any",
                "required": k in required,
                "enum": v.get("enum"),
                "desc": v.get("description"),
                "format": v.get("format"),
                "default": v.get("default"),
                "min": v.get("minimum"),
                "max": v.get("maximum"),
            }
    return out


def walk(items, folder: str = ""):
    for it in items or []:
        if "item" in it and "request" not in it:
            name = it.get("name", "")
            nxt = f"{folder} / {name}" if folder else name
            yield from walk(it["item"], nxt)
        elif "request" in it:
            yield folder, it


def url_path(url) -> str:
    if isinstance(url, str):
        u = url.replace("{{base_url}}", "")
        return u.split("?")[0] or "/"
    raw = (url.get("raw") or "").replace("{{base_url}}", "")
    if raw:
        raw = raw.split("?")[0]
        return raw if raw.startswith("/") else "/" + raw.lstrip("/")
    parts = url.get("path") or []
    return "/" + "/".join(str(x) for x in parts)


def normalize_path(path: str) -> str:
    p = re.sub(r"\{\{([^}]+)\}\}", r"{\1}", path)
    p = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", r"{\1}", p)
    return p


def oa_match(paths: dict, method: str, path: str):
    target = re.sub(r"\{[^}]+\}", "{}", normalize_path(path))
    for k, v in paths.items():
        if method.lower() not in v:
            continue
        if re.sub(r"\{[^}]+\}", "{}", k) == target:
            return k, v[method.lower()]
    return None, None


def auth_label(req) -> str:
    a = req.get("auth")
    if a is None:
        return "Bearer JWT (`Authorization: Bearer {{access_token}}`)"
    if a.get("type") == "noauth":
        return "No auth"
    if a.get("type") == "apikey":
        return "Admin bootstrap key (`X-Admin-Bootstrap-Key`)"
    return a.get("type") or "unknown"


FIELD_HINTS = {
    "first_name": "user ka first name, e.g. `Ali`",
    "last_name": "optional last name",
    "email": "valid email string",
    "password": "account password (min length server policy)",
    "consent_version": "current consent policy id from `/consent` / onboarding (string, 1–100 chars)",
    "timezone": "IANA timezone e.g. `Europe/London`, `Asia/Karachi`",
    "refresh_token": "login/register response ka `refresh_token`",
    "access_token": "login/register response ka `access_token`",
}


def fmt_value(v, key: str | None = None):
    if v is None:
        return "`null`"
    if isinstance(v, bool):
        return "`true`" if v else "`false`"
    if isinstance(v, (int, float)):
        return f"`{v}`"
    if isinstance(v, str):
        if v.startswith("{{") and v.endswith("}}"):
            return f"`{v}` (Postman env var — Flutter mein apni value set karo)"
        if v == "REPLACE_WITH_VALID_VALUE":
            if key and key in FIELD_HINTS:
                return FIELD_HINTS[key]
            return "_required — real value bhejo_"
        return f"`{v}`"
    if isinstance(v, list):
        return "`[]` / list"
    if isinstance(v, dict):
        return "`{}` / object"
    return f"`{v}`"


def dart_type(info: dict) -> str:
    t = (info or {}).get("type") or "dynamic"
    if t == "string":
        return "String"
    if t == "integer":
        return "int"
    if t == "number":
        return "double"
    if t == "boolean":
        return "bool"
    if t == "object":
        return "Map<String, dynamic>"
    if isinstance(t, str) and t.startswith("array<"):
        inner = t[6:-1]
        mapping = {
            "string": "String",
            "integer": "int",
            "number": "double",
            "boolean": "bool",
            "object": "Map<String, dynamic>",
        }
        return f"List<{mapping.get(inner, 'dynamic')}>"
    return "dynamic"


def possible_values(info: dict, sample=None, key: str | None = None) -> str:
    parts = []
    hint = FIELD_HINTS.get(key or "")
    if hint:
        parts.append(hint)
    if info.get("enum"):
        parts.append("enum: " + ", ".join(f"`{e}`" for e in info["enum"]))
    if info.get("format"):
        parts.append(f"format `{info['format']}`")
    if info.get("default") is not None:
        parts.append(f"default `{info['default']}`")
    if info.get("min") is not None or info.get("max") is not None:
        parts.append(f"range {info.get('min')}…{info.get('max')}")
    if sample is not None and not isinstance(sample, (dict, list)):
        # skip placeholder duplicates when FIELD_HINTS already explained the field
        if not (
            hint
            and isinstance(sample, str)
            and (sample == "REPLACE_WITH_VALID_VALUE" or sample.startswith("{{"))
        ):
            parts.append(f"example {fmt_value(sample, key)}")
        elif isinstance(sample, str) and sample.startswith("{{"):
            parts.append(f"Postman: `{sample}`")
    if info.get("desc"):
        parts.append(str(info["desc"])[:120])
    if not parts:
        t = info.get("type") or "any"
        hints = {
            "string": "text / UUID / free-form string",
            "integer": "whole number",
            "number": "number",
            "boolean": "`true` | `false`",
            "object": "nested JSON object",
        }
        if isinstance(t, str) and t.startswith("array"):
            return "JSON array"
        return hints.get(t, "see OpenAPI / live response")
    seen = set()
    uniq = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return "; ".join(uniq)


def render_schema_table(props: dict, sample: dict | None, title: str) -> list[str]:
    if not props and not sample:
        return []
    lines = [f"**{title}**", "", "| Key | Required | Dart type | Possible / example values |", "| --- | --- | --- | --- |"]
    keys = list(props.keys()) if props else list((sample or {}).keys())
    # keep sample-only keys too
    if sample:
        for k in sample:
            if k not in keys:
                keys.append(k)
    for k in keys:
        if k == "__array__":
            continue
        info = props.get(k) or {"type": _infer(sample.get(k) if sample else None), "required": False}
        req = "yes" if info.get("required") else "no"
        samp = sample.get(k) if isinstance(sample, dict) else None
        lines.append(
            f"| `{k}` | {req} | `{dart_type(info)}` | {possible_values(info, samp, k)} |"
        )
        nested = info.get("props") or {}
        if nested and k != "__array__":
            # one-level nested summary
            nested_keys = ", ".join(f"`{nk}`" for nk in list(nested.keys())[:12])
            if nested_keys:
                lines.append(
                    f"| ↳ `{k}.*` | — | nested | fields: {nested_keys}{'…' if len(nested)>12 else ''} |"
                )
    lines.append("")
    return lines


def _infer(v):
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array<object>"
    if isinstance(v, dict):
        return "object"
    return "any"


def flutter_path(full: str) -> str:
    """EngineApi auto-prefixes /api/v1 when path does not start with /api/."""
    if full.startswith("/api/v1"):
        return full[len("/api/v1") :] or "/"
    return full


def main():
    col = json.loads(COL.read_text(encoding="utf-8"))
    oa = json.loads(OA.read_text(encoding="utf-8")) if OA.exists() else {}
    schemas = (oa.get("components") or {}).get("schemas") or {}
    paths = oa.get("paths") or {}

    rows = []
    for folder, it in walk(col["item"]):
        req = it["request"]
        method = (req.get("method") or "GET").upper()
        url = req.get("url") or {}
        path = url_path(url)
        query = []
        if isinstance(url, dict):
            for q in url.get("query") or []:
                if q.get("disabled"):
                    continue
                query.append(
                    {
                        "key": q.get("key"),
                        "value": q.get("value"),
                        "desc": q.get("description"),
                    }
                )
        headers = []
        for h in req.get("header") or []:
            if h.get("disabled"):
                continue
            key = h.get("key")
            if key and key.lower() == "content-type":
                continue
            headers.append({"key": key, "value": h.get("value")})

        body = req.get("body") or {}
        body_mode = body.get("mode") if isinstance(body, dict) else None
        body_json = None
        formdata = []
        body_raw_note = None
        if isinstance(body, dict):
            if body_mode == "raw":
                raw = body.get("raw") or ""
                try:
                    body_json = json.loads(raw) if raw.strip() else None
                except Exception:
                    body_raw_note = raw[:400]
            elif body_mode == "formdata":
                for f in body.get("formdata") or []:
                    if f.get("disabled"):
                        continue
                    formdata.append(
                        {
                            "key": f.get("key"),
                            "type": f.get("type"),
                            "value": f.get("value"),
                        }
                    )

        resp_sample = None
        for resp in it.get("response") or []:
            body_s = resp.get("body")
            if not body_s:
                continue
            try:
                parsed = json.loads(body_s)
                resp_sample = parsed
                break
            except Exception:
                pass

        oa_path, oa_op = oa_match(paths, method, path)
        req_schema = {}
        resp_schema = {}
        query_schema = {}
        if oa_op:
            rb = ((oa_op.get("requestBody") or {}).get("content") or {}).get(
                "application/json"
            ) or {}
            if rb.get("schema"):
                req_schema = schema_props(schemas, rb["schema"])
            for code in ("200", "201", "202"):
                r = (oa_op.get("responses") or {}).get(code) or {}
                content = (r.get("content") or {}).get("application/json") or {}
                if content.get("schema"):
                    resp_schema = schema_props(schemas, content["schema"])
                    break
            for p in oa_op.get("parameters") or []:
                if p.get("in") == "query":
                    query_schema[p.get("name")] = {
                        "type": (p.get("schema") or {}).get("type") or "string",
                        "required": bool(p.get("required")),
                        "enum": (p.get("schema") or {}).get("enum"),
                        "default": (p.get("schema") or {}).get("default"),
                        "desc": p.get("description"),
                    }

        rows.append(
            {
                "folder": folder,
                "name": it.get("name"),
                "method": method,
                "path": normalize_path(path),
                "auth": auth_label(req),
                "query": query,
                "query_schema": query_schema,
                "headers": headers,
                "body_mode": body_mode,
                "body_json": body_json,
                "formdata": formdata,
                "body_raw_note": body_raw_note,
                "resp_sample": resp_sample,
                "req_schema": req_schema,
                "resp_schema": resp_schema,
                "desc": (req.get("description") or it.get("description") or "").strip(),
            }
        )

    # Build markdown
    folders: list[str] = []
    for r in rows:
        if r["folder"] not in folders:
            folders.append(r["folder"])

    lines: list[str] = []
    lines += [
        "# Pivot Engine — Flutter API Guide",
        "",
        "Source: `postman/Pivot-Engine.postman_collection.json` + `openapi.json`.",
        "",
        "Yeh guide Flutter / Dart frontend ke liye hai: har API ke **request keys**, **possible values**, aur **response keys**.",
        "",
        "## Flutter setup (short)",
        "",
        "| Item | Value |",
        "| --- | --- |",
        "| Base URL | `http://127.0.0.1:8000` (local) ya `--dart-define=API_BASE_URL=...` |",
        "| Auth header | `Authorization: Bearer <access_token>` |",
        "| Content-Type | `application/json` (JSON bodies) |",
        "| Idempotency | Mutations pe `Idempotency-Key: <unique>` (recommended) |",
        "| Token storage | Web: `sessionStorage` keys `pivot.access` / `pivot.refresh` (see `EngineApi`) |",
        "",
        "### Path rule (`frontend/lib/engine/api.dart`)",
        "",
        "`EngineApi.request` automatically prefixes `/api/v1` unless the path already starts with `/api/` (or is `/ready`).",
        "",
        "| Full HTTP path (Postman) | Flutter `request(...)` path |",
        "| --- | --- |",
        "| `/api/v1/auth/login` | `/auth/login` |",
        "| `/api/v1/users/me` | `/me` or `/users/me` (jo aap call karte ho) |",
        "| `/api/v1/jobs/{job_id}` | `/jobs/$jobId` |",
        "",
        "Neeche har endpoint pe **Flutter path** short form di hai — wahi `api.request` mein use karo.",
        "",
        "### Dart call pattern",
        "",
        "```dart",
        "// GET — EngineApi adds /api/v1",
        "final json = await api.request('GET', '/me');",
        "",
        "// POST with body",
        "final json = await api.request('POST', '/auth/login', body: {",
        "  'email': email,",
        "  'password': password,",
        "});",
        "",
        "// Read fields safely",
        "final token = json['access_token'] as String?;",
        "final roles = (json['roles'] as List?)?.cast<String>() ?? [];",
        "```",
        "",
        "### Common error shape",
        "",
        "| Key | Type | Notes |",
        "| --- | --- | --- |",
        "| `error` / `code` | `String` | machine code e.g. `RESOURCE_BUSY`, `UNAUTHORIZED` |",
        "| `message` | `String` | human-readable |",
        "| `details` | `dynamic` | optional extra |",
        "",
        "---",
        "",
        "## Table of contents",
        "",
    ]

    for i, f in enumerate(folders, 1):
        anchor = re.sub(r"[^a-z0-9]+", "-", f.lower()).strip("-")
        count = sum(1 for r in rows if r["folder"] == f)
        lines.append(f"{i}. [{f}](#{anchor}) ({count})")
    lines.append("")

    for folder in folders:
        lines += [f"## {folder}", ""]
        for r in rows:
            if r["folder"] != folder:
                continue
            fp = flutter_path(r["path"])
            lines += [
                f"### `{r['method']}` `{r['path']}` — {r['name']}",
                "",
                f"- **Flutter path:** `{fp}`",
                f"- **Auth:** {r['auth']}",
            ]
            if r["desc"]:
                desc = r["desc"].replace("\n", " ")
                if len(desc) > 280:
                    desc = desc[:277] + "..."
                lines.append(f"- **Notes:** {desc}")
            lines.append("")

            # Path params
            path_params = re.findall(r"\{([^}]+)\}", r["path"])
            if path_params:
                lines += [
                    "**Path params**",
                    "",
                    "| Key | Dart type | Value |",
                    "| --- | --- | --- |",
                ]
                for pp in path_params:
                    hint = "UUID string from previous API"
                    if "username" in pp:
                        hint = "Instagram username string"
                    elif "id" in pp.lower():
                        hint = "resource id (UUID / string from list/create response)"
                    lines.append(f"| `{pp}` | `String` | {hint} |")
                lines.append("")

            # Query
            if r["query"] or r["query_schema"]:
                lines += [
                    "**Query params**",
                    "",
                    "| Key | Required | Dart type | Possible / example |",
                    "| --- | --- | --- | --- |",
                ]
                seen = set()
                for q in r["query"]:
                    k = q["key"]
                    seen.add(k)
                    info = r["query_schema"].get(k) or {
                        "type": "string",
                        "required": False,
                    }
                    lines.append(
                        f"| `{k}` | {'yes' if info.get('required') else 'no'} | `{dart_type(info)}` | {possible_values(info, q.get('value'), k)} |"
                    )
                for k, info in r["query_schema"].items():
                    if k in seen:
                        continue
                    lines.append(
                        f"| `{k}` | {'yes' if info.get('required') else 'no'} | `{dart_type(info)}` | {possible_values(info, key=k)} |"
                    )
                lines.append("")

            # Extra headers
            if r["headers"]:
                lines += [
                    "**Extra headers**",
                    "",
                    "| Key | Example / notes |",
                    "| --- | --- |",
                ]
                for h in r["headers"]:
                    lines.append(f"| `{h['key']}` | {fmt_value(h.get('value'))} |")
                lines.append("")

            # Body
            if r["body_mode"] == "formdata" and r["formdata"]:
                lines += [
                    "**Multipart form fields**",
                    "",
                    "| Key | Type | Notes |",
                    "| --- | --- | --- |",
                ]
                for f in r["formdata"]:
                    t = f.get("type") or "text"
                    dart = "`http.MultipartFile`" if t == "file" else "`String`"
                    lines.append(
                        f"| `{f['key']}` | {dart} | form field; type=`{t}`; example {fmt_value(f.get('value'))} |"
                    )
                lines.append("")
            elif r["body_json"] is not None or r["req_schema"]:
                lines += render_schema_table(
                    r["req_schema"],
                    r["body_json"] if isinstance(r["body_json"], dict) else None,
                    "Request body (JSON)",
                )
                if isinstance(r["body_json"], dict) and r["body_json"]:
                    lines += [
                        "<details><summary>Example request body</summary>",
                        "",
                        "```json",
                        json.dumps(r["body_json"], indent=2, ensure_ascii=False),
                        "```",
                        "",
                        "</details>",
                        "",
                    ]
            elif r["body_raw_note"]:
                lines += [
                    "**Request body (raw)**",
                    "",
                    "```",
                    r["body_raw_note"],
                    "```",
                    "",
                ]
            elif r["method"] in ("POST", "PUT", "PATCH") and r["body_mode"]:
                lines += ["_Request body: empty or server-defined._", ""]

            # Response
            sample = r["resp_sample"] if isinstance(r["resp_sample"], dict) else None
            if r["resp_schema"] or sample:
                lines += render_schema_table(
                    r["resp_schema"], sample, "Response body (JSON)"
                )
                if sample:
                    # keep examples short
                    dump = json.dumps(sample, indent=2, ensure_ascii=False)
                    if len(dump) > 2500:
                        dump = dump[:2500] + "\n… truncated …"
                    lines += [
                        "<details><summary>Example response</summary>",
                        "",
                        "```json",
                        dump,
                        "```",
                        "",
                        "</details>",
                        "",
                    ]
            else:
                lines += [
                    "_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.",
                    "",
                ]

            # Flutter snippet for mutations with body
            if r["body_json"] and isinstance(r["body_json"], dict):
                keys = list(r["body_json"].keys())
                body_map = ",\n  ".join(
                    f"'{k}': /* {type(r['body_json'][k]).__name__} */"
                    for k in keys[:12]
                )
                lines += [
                    "**Flutter snippet**",
                    "",
                    "```dart",
                    f"final res = await api.request('{r['method']}', '{fp}', body: {{",
                    f"  {body_map}",
                    "});",
                    "```",
                    "",
                ]
            elif r["method"] == "GET" and not path_params and not r["query"]:
                lines += [
                    "**Flutter snippet**",
                    "",
                    "```dart",
                    f"final res = await api.request('GET', '{fp}');",
                    "```",
                    "",
                ]

            lines.append("---")
            lines.append("")

    lines += [
        "## Env vars (Postman → Flutter)",
        "",
        "| Postman var | Flutter source |",
        "| --- | --- |",
        "| `base_url` | `EngineApi.baseUrl` / `--dart-define=API_BASE_URL` |",
        "| `access_token` | after login/register → `sessionStorage['pivot.access']` |",
        "| `refresh_token` | after login/register → `sessionStorage['pivot.refresh']` |",
        "| `email` / `password` | login form fields |",
        "| `job_id`, `idea_id`, `memory_id`, … | previous response se lo |",
        "",
        f"_Generated from {len(rows)} Postman requests. Re-run: `python scripts/gen_flutter_api_guide.py`_",
        "",
    ]

    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {OUT} ({len(rows)} endpoints, {OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
