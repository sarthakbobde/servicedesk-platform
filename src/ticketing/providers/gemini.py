"""Gemini structured JSON adapter for extract and assess stages."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

import httpx

from ..config import get_config

_extract_fn: Callable[[dict], dict] | None = None
_assess_fn: Callable[[dict], dict] | None = None
_route_fn: Callable[[dict], dict] | None = None


@dataclass
class GeminiResult:
    data: dict | None
    raw: dict | None
    finish_status: str
    error_text: str | None = None
    model: str = "gemini"
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def set_extract_fn(fn: Callable[[dict], dict] | None) -> None:
    global _extract_fn
    _extract_fn = fn


def set_assess_fn(fn: Callable[[dict], dict] | None) -> None:
    global _assess_fn
    _assess_fn = fn


def set_route_fn(fn: Callable[[dict], dict] | None) -> None:
    global _route_fn
    _route_fn = fn


def _fixture_extract(context: dict) -> dict:
    fields = {}
    for rule in context.get("field_rules") or []:
        key = rule["field_key"]
        if rule.get("is_mandatory"):
            fields[key] = f"sample-{key}"
    types = context.get("ticket_types") or []
    projects = context.get("projects") or []
    priorities = context.get("priorities") or []
    return {
        "project_id": projects[0]["id"] if projects else None,
        "ticket_type_id": types[0]["id"] if types else None,
        "priority_id": priorities[0]["id"] if priorities else None,
        "title": (context.get("subject") or "Email request")[:200],
        "description": (context.get("body") or "")[:10000],
        "extracted_fields": fields,
        "routing_confidence": 0.85,
    }


def _fixture_assess(context: dict) -> dict:
    return {
        "team_ok": True,
        "assignee_ok": True,
        "priority_ok": True,
        "notes": [],
        "suggested_priority_id": None,
        "suggested_team_id": None,
    }


def _fixture_route(context: dict) -> dict:
    types = context.get("ticket_types") or []
    candidates = []
    for t in types[:5]:
        candidates.append({
            "project_id": t.get("project_id"),
            "ticket_type_id": t.get("id"),
            "team_id": t.get("team_id"),
            "confidence": 0.85,
        })
    return {"candidates": candidates}


def _call_gemini(prompt: str) -> GeminiResult:
    cfg = get_config()
    if not cfg.gemini_api_key:
        return GeminiResult(None, None, "PROVIDER_ERROR", error_text="gemini_api_key not set",
                            model=cfg.gemini_model)
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{cfg.gemini_model}:generateContent")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    try:
        # Pass the key in a header so httpx request logs never print ?key=...
        headers = {"x-goog-api-key": cfg.gemini_api_key, "content-type": "application/json"}
        with httpx.Client(timeout=60.0) as client:
            r = client.post(url, headers=headers, json=body)
        if r.status_code == 429:
            return GeminiResult(None, None, "RATE_LIMITED", "rate limited", cfg.gemini_model)
        if r.status_code >= 400:
            # Do not echo response bodies that might contain request echo of secrets.
            return GeminiResult(None, {"status": r.status_code},
                                "PROVIDER_ERROR", f"gemini HTTP {r.status_code}", cfg.gemini_model)
        payload = r.json()
        text = (((payload.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])[0].get("text")
        if not text:
            return GeminiResult(None, payload, "INVALID_JSON", "empty response", cfg.gemini_model)
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return GeminiResult(None, payload, "INVALID_JSON", "invalid json", cfg.gemini_model)
        usage = payload.get("usageMetadata") or {}
        return GeminiResult(
            data=data, raw=payload, finish_status="SUCCESS", model=cfg.gemini_model,
            prompt_tokens=usage.get("promptTokenCount"),
            completion_tokens=usage.get("candidatesTokenCount"),
        )
    except httpx.TimeoutException:
        return GeminiResult(None, None, "TIMEOUT", "timeout", cfg.gemini_model)
    except Exception as e:
        return GeminiResult(None, None, "PROVIDER_ERROR", str(e)[:500], cfg.gemini_model)


def extract(context: dict) -> GeminiResult:
    if _extract_fn is not None:
        data = _extract_fn(context)
        status = data.pop("finish_status", "SUCCESS") if isinstance(data, dict) else "SUCCESS"
        err = data.pop("error_text", None) if isinstance(data, dict) else None
        if status != "SUCCESS":
            return GeminiResult(None, data, status, err, model="gemini-fixture")
        return GeminiResult(data, data, "SUCCESS", model="gemini-fixture")
    cfg = get_config()
    if not cfg.gemini_api_key:
        data = _fixture_extract(context)
        return GeminiResult(data, data, "SUCCESS", model="gemini-fixture")
    prompt = (
        f"{cfg.intake_system_prompt}\n\n"
        f"Org context:\n{context.get('org_context') or ''}\n\n"
        f"Allowed projects: {json.dumps(context.get('projects') or [])}\n"
        f"Allowed ticket types: {json.dumps(context.get('ticket_types') or [])}\n"
        f"Priorities: {json.dumps(context.get('priorities') or [])}\n"
        f"Field rules: {json.dumps(context.get('field_rules') or [])}\n\n"
        f"Subject: {context.get('subject') or ''}\n"
        f"Body:\n{context.get('body') or ''}\n\n"
        "Return JSON with keys: project_id, ticket_type_id, priority_id, title, description, "
        "extracted_fields (object), routing_confidence (0-1)."
    )
    return _call_gemini(prompt)


def assess(context: dict) -> GeminiResult:
    if _assess_fn is not None:
        data = _assess_fn(context)
        status = data.pop("finish_status", "SUCCESS") if isinstance(data, dict) else "SUCCESS"
        err = data.pop("error_text", None) if isinstance(data, dict) else None
        if status != "SUCCESS":
            return GeminiResult(None, data, status, err, model="gemini-fixture")
        return GeminiResult(data, data, "SUCCESS", model="gemini-fixture")
    cfg = get_config()
    if not cfg.gemini_api_key:
        data = _fixture_assess(context)
        return GeminiResult(data, data, "SUCCESS", model="gemini-fixture")
    prompt = (
        f"{cfg.intake_system_prompt}\nAssess whether this ticket is correctly routed.\n"
        f"Org context:\n{context.get('org_context') or ''}\n"
        f"Ticket: {json.dumps(context.get('ticket') or {})}\n"
        f"Type team_id should match ticket.team_id. Priority should fit urgency.\n"
        "Return JSON: team_ok, assignee_ok, priority_ok (bools), notes (list of strings), "
        "suggested_priority_id, suggested_team_id (nullable ints)."
    )
    return _call_gemini(prompt)


def route(context: dict) -> GeminiResult:
    """Shortlist ticket type + owning team candidates for configurable classification."""
    if _route_fn is not None:
        data = _route_fn(context)
        status = data.pop("finish_status", "SUCCESS") if isinstance(data, dict) else "SUCCESS"
        err = data.pop("error_text", None) if isinstance(data, dict) else None
        if status != "SUCCESS":
            return GeminiResult(None, data, status, err, model="gemini-fixture")
        return GeminiResult(data, data, "SUCCESS", model="gemini-fixture")
    cfg = get_config()
    if not cfg.gemini_api_key:
        data = _fixture_route(context)
        return GeminiResult(data, data, "SUCCESS", model="gemini-fixture")
    prompt = (
        f"{cfg.intake_system_prompt}\n"
        "Shortlist every plausible ticket type + owning team for this inbound email. "
        "Return as many matches as fit; do not invent ids.\n\n"
        f"Org context:\n{context.get('org_context') or ''}\n"
        f"Allowed projects: {json.dumps(context.get('projects') or [])}\n"
        f"Allowed ticket types: {json.dumps(context.get('ticket_types') or [])}\n\n"
        f"Subject: {context.get('subject') or ''}\n"
        f"Body:\n{context.get('body') or ''}\n\n"
        "Return JSON with key candidates: a list of objects each with "
        "project_id, ticket_type_id, team_id, confidence (0-1)."
    )
    return _call_gemini(prompt)
