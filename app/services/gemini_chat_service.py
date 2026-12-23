"""Server-side Gemini API client using Python stdlib HTTPS requests (Prompt 12.4).

Rules:
- Strictly server-side: GEMINI_API_KEY is never exposed to the browser.
- Uses the Interactions API endpoint with store=false so user inputs are not retained remotely.
- Defaults to 'gemini-helium' and blocks deprecated models.
- Never fabricates simulated AI responses when GEMINI_API_KEY is missing or upstream fails.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from app.services.chat_processing_core import (
    DEFAULT_GEMINI_CHAT_MODEL,
    classify_gemini_http_error,
    resolve_gemini_model,
    sanitize_chat_error,
)

GEMINI_INTERACTIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"


class GeminiChatError(RuntimeError):
    def __init__(self, message: str, *, error_code: str, retryable: bool = False):
        super().__init__(message)
        self.error_code = error_code
        self.retryable = retryable


def is_gemini_configured(api_key: str | None) -> bool:
    return bool(api_key and str(api_key).strip())


def extract_interaction_output_text(data: dict[str, Any] | None) -> str:
    if not isinstance(data, dict):
        return ""
    direct = data.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    steps = data.get("steps")
    if isinstance(steps, list):
        chunks: list[str] = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            if step.get("type") == "model_output":
                content = step.get("content")
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                            chunks.append(str(block["text"]))
                elif isinstance(step.get("text"), str):
                    chunks.append(step["text"])
        if chunks:
            return "\n".join(c.strip() for c in chunks if c.strip()).strip()
    return ""


def call_gemini_interaction(
    *,
    api_key: str | None,
    system_instruction: str,
    turns: list[dict[str, Any]],
    model: str | None = None,
    timeout_seconds: float = 25.0,
) -> dict[str, Any]:
    """Call Gemini Interactions API statelessly (store=false)."""
    if not is_gemini_configured(api_key):
        raise GeminiChatError(
            "GEMINI_API_KEY is not configured on the server.",
            error_code="AI_NOT_CONFIGURED",
            retryable=False,
        )
    chosen_model = resolve_gemini_model(model or DEFAULT_GEMINI_CHAT_MODEL)
    payload = {
        "model": chosen_model,
        "system_instruction": system_instruction,
        "input": turns,
        "store": False,
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        GEMINI_INTERACTIONS_ENDPOINT,
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": str(api_key).strip(),
            "User-Agent": "aistudio-build",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=max(5.0, float(timeout_seconds))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        code, retryable, summary = classify_gemini_http_error(exc.code, err_body)
        raise GeminiChatError(summary, error_code=code, retryable=retryable) from exc
    except Exception as exc:
        code, retryable, summary = classify_gemini_http_error(None, sanitize_chat_error(str(exc), 200))
        raise GeminiChatError(summary, error_code=code, retryable=retryable) from exc

    text = extract_interaction_output_text(data)
    if not text:
        raise GeminiChatError(
            "Gemini API returned an empty response.",
            error_code="EMPTY_MODEL_RESPONSE",
            retryable=True,
        )
    return {
        "text": text,
        "model": chosen_model,
        "interaction_id": data.get("id"),
    }
