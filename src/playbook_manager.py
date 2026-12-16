"""Auto-playbook storage and LLM-assisted UI discovery for Snackify."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

FORBIDDEN_PLAYBOOK_LABEL_RE = re.compile(
    r"\b(cancel|delete|remove|logout|sign out|operations|account menu|order again|review order)\b",
    re.IGNORECASE,
)


def load_playbook(playbook_path: Path) -> dict[str, Any] | None:
    """Load saved playbook JSON if present and valid."""
    if not playbook_path.exists():
        return None
    try:
        data = json.loads(playbook_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("steps"), dict):
            return data
    except Exception:
        pass
    return None


def save_playbook(
    playbook_path: Path,
    steps: dict[str, str | None],
    source: str = "llm_auto",
    reason: str = "",
) -> dict[str, Any]:
    """Persist verified playbook steps to disk."""
    playbook_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "reason": reason,
        "steps": steps,
    }
    playbook_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _extract_json_object(text: str) -> dict[str, Any]:
    """Extract first JSON object from an LLM response."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    return json.loads(cleaned)


def call_llm_for_playbook(
    observed_controls: list[dict[str, Any]],
    aria_snapshot: str,
    target_meal: str,
    api_key: str,
    base_url: str,
    model: str,
) -> dict[str, Any]:
    """Query an OpenAI-compatible or Gemini LLM endpoint to map changed UI controls."""
    system_prompt = (
        "You map web UI controls for a meal-booking page. "
        "Return ONLY valid JSON with keys: meals_tab_name, meal_option_name, book_confirm_name, reason. "
        "Values must be EXACT label strings from observed_controls or null. "
        "Never select Cancel, Delete, Remove, Operations, Account menu, Order Again, or Review Order."
    )
    user_prompt = json.dumps(
        {
            "target_meal": target_meal or "Veg",
            "observed_controls": observed_controls,
            "aria_snapshot": aria_snapshot[:2000],
        }
    )

    is_gemini_native = "generativelanguage.googleapis.com" in base_url and "/openai" not in base_url
    if is_gemini_native:
        url = f"{base_url.rstrip('/')}/models/{model}:generateContent"
        body = json.dumps(
            {
                "contents": [
                    {
                        "parts": [
                            {"text": f"{system_prompt}\n\nInput:\n{user_prompt}"}
                        ]
                    }
                ],
                "generationConfig": {"temperature": 0.0},
            }
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
    else:
        url = f"{base_url.rstrip('/')}/chat/completions"
        body = json.dumps(
            {
                "model": model,
                "temperature": 0.0,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

    req = Request(url, data=body, method="POST", headers=headers)
    try:
        with urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"LLM API failed with HTTP {exc.code}") from None
    except URLError as exc:
        raise RuntimeError(f"LLM API network error: {exc.reason}") from None

    if is_gemini_native:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
    else:
        text = data["choices"][0]["message"]["content"]
    return _extract_json_object(text)


def validate_discovered_steps(
    candidate: dict[str, Any], observed_controls: list[dict[str, Any]]
) -> dict[str, str | None]:
    """Ensure LLM-suggested labels exist verbatim in observed_controls and are safe."""
    valid_labels = {
        str(c.get("label", "")).strip()
        for c in observed_controls
        if not c.get("disabled") and str(c.get("label", "")).strip()
    }
    out: dict[str, str | None] = {}
    for key in ("meals_tab_name", "meal_option_name", "book_confirm_name"):
        val = candidate.get(key)
        if not isinstance(val, str):
            out[key] = None
            continue
        val = val.strip()
        if val in valid_labels and not FORBIDDEN_PLAYBOOK_LABEL_RE.search(val):
            out[key] = val
        else:
            out[key] = None
    return out


def discover_and_save_playbook(
    playbook_path: Path,
    observed_controls: list[dict[str, Any]],
    aria_snapshot: str,
    target_meal: str,
    persist: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """Discover updated playbook steps via configured LLM API and optionally persist them."""
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        return None, "LLM_API_KEY not configured"
    base_url = os.environ.get(
        "LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
    ).strip()
    model = os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite").strip()

    raw = call_llm_for_playbook(
        observed_controls=observed_controls,
        aria_snapshot=aria_snapshot,
        target_meal=target_meal,
        api_key=api_key,
        base_url=base_url,
        model=model,
    )
    steps = validate_discovered_steps(raw, observed_controls)
    if not steps["meals_tab_name"] and not steps["meal_option_name"] and not steps["book_confirm_name"]:
        return None, "LLM did not identify a valid enabled navigation, meal, or book control"
    reason = str(raw.get("reason", ""))[:200]
    if persist and (steps["meal_option_name"] or steps["book_confirm_name"]):
        saved = save_playbook(
            playbook_path,
            steps=steps,
            source="llm_auto",
            reason=reason,
        )
        return saved, "ok"
    return {"version": 1, "source": "llm_auto", "reason": reason, "steps": steps}, "ok"
