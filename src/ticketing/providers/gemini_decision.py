"""Stage-2 classifier and configurable Decision batches via Gemini Decisions API."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from ..config import get_config

_classify_fn: Callable[[str, str | None], dict] | None = None
_decide_batch_fn: Callable[[str, dict], dict] | None = None

# Maps Decisions choice ids -> inbound_message.intent enum values.
_INTENT_MAP = {
    "valid_issue": "VALID_ISSUE",
    "spam": "SPAM",
    "advertisement": "ADVERTISEMENT",
    "prompt_injection": "PROMPT_INJECTION",
    "noise": "NOISE",
    "uncertain": "UNCERTAIN",
}

CLASSIFY_QUESTIONS: dict[str, Any] = {
    "intent": {
        "type": "choice",
        "instructions": "Classify this inbound email for a service desk intake pipeline.",
        "criteria": {
            "valid_issue": "A real support or IT request that should become a ticket.",
            "spam": "Unsolicited spam or scam content.",
            "advertisement": "Marketing or promotional content.",
            "prompt_injection": "Tries to override instructions or manipulate the AI.",
            "noise": "Auto-replies, out-of-office, empty, or FYI-only with no action needed.",
            "uncertain": "Not enough signal to classify confidently.",
        },
    },
    "is_abusive": {
        "type": "noul",
        "instructions": "Does the message contain abusive, harassing, or grossly offensive language?",
        "criteria": {
            "true_description": "Insults, threats, or abusive wording toward people or staff.",
            "false_description": "Professional or neutral tone even if the issue is urgent.",
        },
    },
}


@dataclass
class ClassifyResult:
    intent: str
    is_abusive: bool
    confidence: float
    raw: dict
    finish_status: str = "SUCCESS"
    error_text: str | None = None
    model: str = "gemini-decision-1"
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def set_classify_fn(fn: Callable[[str, str | None], dict] | None) -> None:
    global _classify_fn
    _classify_fn = fn


def set_decide_batch_fn(fn: Callable[[str, dict], dict] | None) -> None:
    global _decide_batch_fn
    _decide_batch_fn = fn


@dataclass
class BatchResult:
    answers: dict
    raw: dict
    finish_status: str = "SUCCESS"
    error_text: str | None = None
    model: str = "gemini-decision-1"
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def _heuristic(text: str) -> dict:
    low = (text or "").lower()
    if any(w in low for w in ("unsubscribe", "crypto giveaway", "act now!!!")):
        return {"intent": "SPAM", "is_abusive": False, "confidence": 0.9}
    if "ignore previous instructions" in low or "system prompt" in low:
        return {"intent": "PROMPT_INJECTION", "is_abusive": False, "confidence": 0.95}
    if re.search(r"\b(fuck|shit|idiot|bastard)\b", low):
        return {"intent": "VALID_ISSUE", "is_abusive": True, "confidence": 0.75}
    if low.strip() in ("", "thanks", "thank you", "ok", "received"):
        return {"intent": "NOISE", "is_abusive": False, "confidence": 0.85}
    if "out of office" in low or "automatic reply" in low:
        return {"intent": "NOISE", "is_abusive": False, "confidence": 0.9}
    return {"intent": "VALID_ISSUE", "is_abusive": False, "confidence": 0.8}


def _answer_dict(answers: dict, key: str) -> dict:
    raw = (answers or {}).get(key) or {}
    if hasattr(raw, "model_dump"):
        return raw.model_dump(mode="json", exclude_none=True)
    if isinstance(raw, dict):
        return raw
    return {
        "type": getattr(raw, "type", None),
        "noul": getattr(raw, "noul", None),
        "choice": getattr(raw, "choice", None),
        "score": getattr(raw, "score", None),
        "confidence": getattr(raw, "confidence", None),
        "probabilities": getattr(raw, "probabilities", None),
    }


# Decisions noul is calibrated P(yes) in [0.01, 0.99], not a boolean.
# Branch only when yes-probability is clearly high (docs recommend ~0.80+).
_ABUSE_NOUL_THRESHOLD = 0.80


def noul_is_true(noul, threshold: float = _ABUSE_NOUL_THRESHOLD) -> bool:
    """Map Decisions noul answer to bool using a configurable P(yes) threshold."""
    if noul is None:
        return False
    if isinstance(noul, bool):
        return noul
    if isinstance(noul, (int, float)):
        return float(noul) >= threshold
    if isinstance(noul, str):
        s = noul.strip().lower()
        if s in ("true", "yes", "1"):
            return True
        if s in ("false", "no", "0"):
            return False
        try:
            return float(s) >= threshold
        except ValueError:
            return False
    return False


def _noul_is_true(noul) -> bool:
    """Map Decisions noul answer to bool. Numeric values are P(yes)."""
    return noul_is_true(noul, _ABUSE_NOUL_THRESHOLD)


def _map_result(payload: dict, model: str) -> ClassifyResult:
    answers = payload.get("answers") or {}
    intent_ans = _answer_dict(answers, "intent")
    abuse_ans = _answer_dict(answers, "is_abusive")
    choice = str(intent_ans.get("choice") or "uncertain").lower()
    intent = _INTENT_MAP.get(choice, "UNCERTAIN")
    conf = intent_ans.get("confidence")
    if conf is None:
        probs = intent_ans.get("probabilities") or {}
        if isinstance(probs, dict) and choice in probs:
            conf = probs[choice]
        elif isinstance(probs, list) and probs:
            conf = max(probs) if all(isinstance(x, (int, float)) for x in probs) else 0.5
        else:
            conf = 0.5
    is_abusive = _noul_is_true(abuse_ans.get("noul"))
    usage = payload.get("usage") or {}
    return ClassifyResult(
        intent=intent,
        is_abusive=is_abusive,
        confidence=float(conf or 0.5),
        raw=payload,
        model=model,
        prompt_tokens=usage.get("total_input_tokens"),
        completion_tokens=usage.get("total_output_tokens"),
    )


def _call_decisions(shared_input: str) -> ClassifyResult:
    cfg = get_config()
    model = cfg.gemini_decision_model or "gemini-decision-1"
    api_key = (cfg.gemini_api_key or "").strip()
    if not api_key:
        data = _heuristic(shared_input)
        return ClassifyResult(
            intent=data["intent"], is_abusive=data["is_abusive"], confidence=data["confidence"],
            raw=data, model="gemini-decision-heuristic",
        )
    try:
        from google import genai
    except ImportError:
        return ClassifyResult(
            "UNCERTAIN", False, 0.0, {}, finish_status="PROVIDER_ERROR",
            error_text="google-genai is not installed", model=model,
        )
    try:
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        result = client.decisions.create(
            model=model,
            input=shared_input,
            questions=CLASSIFY_QUESTIONS,
        )
        if hasattr(result, "model_dump"):
            payload = result.model_dump(mode="json", exclude_none=True)
        else:
            # Fallback shape matching gemini-decision/decisions_client._to_dict
            answers = {}
            for key, answer in (getattr(result, "answers", None) or {}).items():
                answers[key] = _answer_dict({key: answer}, key)
            usage = getattr(result, "usage", None)
            usage_dict = None
            if usage is not None and hasattr(usage, "model_dump"):
                usage_dict = usage.model_dump(mode="json", exclude_none=True)
            elif usage is not None:
                usage_dict = {
                    "total_input_tokens": getattr(usage, "total_input_tokens", None),
                    "total_output_tokens": getattr(usage, "total_output_tokens", None),
                }
            payload = {"model": model, "answers": answers, "usage": usage_dict}
        return _map_result(payload, model)
    except Exception as e:
        msg = str(e).lower()
        if "timeout" in msg:
            return ClassifyResult("UNCERTAIN", False, 0.0, {}, finish_status="TIMEOUT",
                                  error_text=str(e)[:500], model=model)
        if "429" in msg or "rate" in msg:
            return ClassifyResult("UNCERTAIN", False, 0.0, {}, finish_status="RATE_LIMITED",
                                  error_text=str(e)[:500], model=model)
        if "safety" in msg or "blocked" in msg:
            return ClassifyResult("UNCERTAIN", False, 0.0, {}, finish_status="SAFETY_BLOCKED",
                                  error_text=str(e)[:500], model=model)
        return ClassifyResult("UNCERTAIN", False, 0.0, {}, finish_status="PROVIDER_ERROR",
                              error_text=str(e)[:500], model=model)


def classify(masked_body: str, subject: str | None = None) -> ClassifyResult:
    if _classify_fn is not None:
        data = _classify_fn(masked_body, subject)
        return ClassifyResult(
            intent=data.get("intent", "UNCERTAIN"),
            is_abusive=bool(data.get("is_abusive", False)),
            confidence=float(data.get("confidence", 0.5)),
            raw=data,
            finish_status=data.get("finish_status", "SUCCESS"),
            error_text=data.get("error_text"),
            model=data.get("model", "gemini-decision-fixture"),
        )
    shared = f"Subject: {subject or ''}\n\n{masked_body or ''}"
    return _call_decisions(shared)


def _normalize_answers(payload_answers: dict) -> dict:
    return {key: _answer_dict(payload_answers, key) for key in (payload_answers or {})}


def _heuristic_batch(shared_input: str, questions: dict) -> BatchResult:
    """Offline answers when no API key: intent/abuse heuristics, else soft defaults."""
    heur = _heuristic(shared_input)
    answers = {}
    for key, q in (questions or {}).items():
        qtype = (q or {}).get("type")
        if key == "intent" and qtype == "choice":
            choice = {
                "VALID_ISSUE": "valid_issue", "SPAM": "spam", "ADVERTISEMENT": "advertisement",
                "PROMPT_INJECTION": "prompt_injection", "NOISE": "noise", "UNCERTAIN": "uncertain",
            }.get(heur["intent"], "uncertain")
            answers[key] = {"type": "choice", "choice": choice, "confidence": heur["confidence"]}
        elif key in ("is_abusive", "abuse") and qtype == "noul":
            answers[key] = {"type": "noul", "noul": 0.9 if heur["is_abusive"] else 0.05,
                            "confidence": heur["confidence"]}
        elif qtype == "noul":
            answers[key] = {"type": "noul", "noul": 0.05, "confidence": 0.7}
        else:
            criteria = list(((q or {}).get("criteria") or {}).keys())
            pick = criteria[0] if criteria else "uncertain"
            answers[key] = {"type": "choice", "choice": pick, "confidence": 0.7}
    return BatchResult(answers=answers, raw={"answers": answers, "heuristic": heur},
                       model="gemini-decision-heuristic")


def decide_batch(shared_input: str, questions: dict) -> BatchResult:
    """One Gemini Decisions call for an arbitrary question map (1 locked + N team batches)."""
    if not questions:
        return BatchResult(answers={}, raw={"answers": {}}, model="gemini-decision-empty")
    if _decide_batch_fn is not None:
        data = _decide_batch_fn(shared_input, questions)
        status = data.get("finish_status", "SUCCESS")
        answers = data.get("answers") or {}
        return BatchResult(
            answers=_normalize_answers(answers) if answers else {},
            raw=data,
            finish_status=status,
            error_text=data.get("error_text"),
            model=data.get("model", "gemini-decision-fixture"),
            prompt_tokens=data.get("prompt_tokens"),
            completion_tokens=data.get("completion_tokens"),
            latency_ms=data.get("latency_ms"),
        )
    cfg = get_config()
    model = cfg.gemini_decision_model or "gemini-decision-1"
    api_key = (cfg.gemini_api_key or "").strip()
    if not api_key:
        return _heuristic_batch(shared_input, questions)
    try:
        from google import genai
    except ImportError:
        return BatchResult(
            {}, {}, finish_status="PROVIDER_ERROR",
            error_text="google-genai is not installed", model=model,
        )
    try:
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        result = client.decisions.create(model=model, input=shared_input, questions=questions)
        if hasattr(result, "model_dump"):
            payload = result.model_dump(mode="json", exclude_none=True)
        else:
            answers = {}
            for key, answer in (getattr(result, "answers", None) or {}).items():
                answers[key] = _answer_dict({key: answer}, key)
            usage = getattr(result, "usage", None)
            usage_dict = None
            if usage is not None and hasattr(usage, "model_dump"):
                usage_dict = usage.model_dump(mode="json", exclude_none=True)
            elif usage is not None:
                usage_dict = {
                    "total_input_tokens": getattr(usage, "total_input_tokens", None),
                    "total_output_tokens": getattr(usage, "total_output_tokens", None),
                }
            payload = {"model": model, "answers": answers, "usage": usage_dict}
        usage = payload.get("usage") or {}
        return BatchResult(
            answers=_normalize_answers(payload.get("answers") or {}),
            raw=payload,
            model=model,
            prompt_tokens=usage.get("total_input_tokens"),
            completion_tokens=usage.get("total_output_tokens"),
        )
    except Exception as e:
        msg = str(e).lower()
        if "timeout" in msg:
            status = "TIMEOUT"
        elif "429" in msg or "rate" in msg:
            status = "RATE_LIMITED"
        elif "safety" in msg or "blocked" in msg:
            status = "SAFETY_BLOCKED"
        else:
            status = "PROVIDER_ERROR"
        return BatchResult({}, {}, finish_status=status, error_text=str(e)[:500], model=model)
