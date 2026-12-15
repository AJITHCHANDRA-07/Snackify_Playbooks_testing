"""Read-only Playwright browser observer for snackify.applywizz.ai (Phase 2)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import threading
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import uuid

from playwright.sync_api import Page, Route, sync_playwright

ALLOWED_HOST = "snackify.applywizz.ai"
DEFAULT_URL = f"https://{ALLOWED_HOST}/"
EXPECTED_AUTH_PATH = "/request"

RESTRICTED_CONTROL_RE = re.compile(
    r"\b(book|confirm|submit|cancel|delete|remove|order|pay|checkout)\b",
    re.IGNORECASE,
)
MFA_CUE_RE = re.compile(
    r"\b(microsoft authenticator|authenticator|approve sign[- ]?in|two[- ]?factor|2fa|mfa|verification code|enter code|one[- ]?time)\b",
    re.IGNORECASE,
)
PASSWORD_CUE_RE = re.compile(
    r"\b(enter your password|enter password|forgot password|password)\b",
    re.IGNORECASE,
)
CONTINUE_CUE_RE = re.compile(
    r"\b(continue|next)\b",
    re.IGNORECASE,
)
LOGIN_CUE_RE = re.compile(
    r"\b(sign in|log in|login|single sign[- ]?on|sso|microsoft account|work or school account)\b",
    re.IGNORECASE,
)
LOADING_CUE_RE = re.compile(
    r"^(loading|please wait|initializing|authenticating|redirecting)\.{0,3}$",
    re.IGNORECASE,
)
MEAL_CUE_RE = re.compile(
    r"\b(meal|snack|lunch|dinner|breakfast|menu|veg|non[- ]?veg|combo|salad|bowl|drink|beverage|available|sold out)\b",
    re.IGNORECASE,
)
AUTHENTICATED_APP_CUE_RE = re.compile(
    r"\b(account menu|recent orders|quick checkout|tomorrow's meal)\b",
    re.IGNORECASE,
)
SENSITIVE_QUERY_KEYS = {
    "code",
    "token",
    "access_token",
    "id_token",
    "refresh_token",
    "state",
    "session",
    "session_id",
    "otp",
    "password",
    "secret",
    "auth",
    "key",
}
SECRET_TEXT_PATTERNS = [
    (re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), "Bearer [REDACTED]"),
    (
        re.compile(
            r"\b(password|passwd|otp|secret|token|cookie|authorization)\s*[:=]\s*\S+",
            re.IGNORECASE,
        ),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"), "[REDACTED_JWT]"),
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
]
AUTH_STATES_REQUIRING_HUMAN = {
    "login_page",
    "continue_page",
    "password_page",
    "mfa_prompt",
}


def sanitize_text(value: str | None, max_len: int = 1000) -> str:
    """Redact potential secrets, tokens, and emails, and bound string length."""
    if not value:
        return ""
    cleaned = value
    for pattern, replacement in SECRET_TEXT_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def sanitize_url(url: str) -> str:
    """Strip sensitive query parameters and fragments from URLs."""
    parsed = urlparse(url)
    if parsed.scheme in ("about", "data"):
        return parsed.scheme + (":blank" if url == "about:blank" else ":[INLINE]")
    query_pairs = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        if k.lower() in SENSITIVE_QUERY_KEYS:
            query_pairs.append((k, "[REDACTED]"))
        else:
            query_pairs.append((k, sanitize_text(v, max_len=120)))
    sanitized_query = urlencode(query_pairs)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, sanitized_query, ""))


def is_allowed_url(url: str) -> bool:
    """Allow only https://snackify.applywizz.ai with no embedded credentials."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    return (parsed.hostname or "").lower() == ALLOWED_HOST


def is_authenticated_request_url(url: str) -> bool:
    """Check whether the URL matches the expected post-login /request path."""
    if not is_allowed_url(url):
        return False
    path = urlparse(url).path.rstrip("/") or "/"
    return path == EXPECTED_AUTH_PATH or path.startswith(f"{EXPECTED_AUTH_PATH}/")


def extract_visible_headings(page: Page) -> list[dict[str, str]]:
    """Collect visible headings without assuming custom classes."""
    raw = page.evaluate(
        """() => {
            const isVisible = (el) => {
                const style = window.getComputedStyle(el);
                if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
                const rect = el.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0;
            };
            const nodes = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6, [role="heading"]'));
            const seen = new Set();
            const out = [];
            for (const el of nodes) {
                if (!isVisible(el)) continue;
                const text = (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ');
                if (!text) continue;
                const key = el.tagName + ':' + text;
                if (seen.has(key)) continue;
                seen.add(key);
                out.push({ tag: el.tagName.toLowerCase(), text: text.slice(0, 200) });
                if (out.length >= 50) break;
            }
            return out;
        }"""
    )
    return [{"tag": h["tag"], "text": sanitize_text(h["text"], 200)} for h in raw]


def extract_visible_text_lines(page: Page, max_lines: int = 80) -> list[str]:
    """Collect bounded visible text lines from document.body."""
    raw_lines = page.evaluate(
        """() => {
            if (!document.body) return [];
            return (document.body.innerText || '')
                .split(/\\r?\\n/)
                .map(s => s.trim().replace(/\\s+/g, ' '))
                .filter(Boolean);
        }"""
    )
    seen: set[str] = set()
    lines: list[str] = []
    for line in raw_lines:
        clean = sanitize_text(line, max_len=240)
        if clean and clean not in seen:
            seen.add(clean)
            lines.append(clean)
        if len(lines) >= max_lines:
            break
    return lines


def extract_interactive_controls(page: Page) -> list[dict[str, Any]]:
    """Collect visible interactive controls without capturing form input values."""
    raw_controls = page.evaluate(
        """() => {
            const isVisible = (el) => {
                const style = window.getComputedStyle(el);
                if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
                const rect = el.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0;
            };
            const selector = 'button, a, input, select, textarea, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [role="checkbox"], [role="radio"]';
            const nodes = Array.from(document.querySelectorAll(selector));
            const out = [];
            for (const el of nodes) {
                if (!isVisible(el)) continue;
                const tag = el.tagName.toLowerCase();
                const typeAttr = (el.getAttribute('type') || '').toLowerCase();
                const role = el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'button' ? 'button' : tag);
                let label = el.getAttribute('aria-label') || el.getAttribute('title') || '';
                if (!label && el.id) {
                    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (lbl) label = lbl.innerText || '';
                }
                if (!label && tag !== 'input' && tag !== 'textarea' && tag !== 'select') {
                    label = el.innerText || el.textContent || '';
                }
                if (!label && tag === 'input' && (typeAttr === 'button' || typeAttr === 'submit' || typeAttr === 'reset')) {
                    label = el.getAttribute('value') || '';
                }
                if (!label) {
                    label = el.getAttribute('placeholder') || el.getAttribute('name') || '';
                }
                label = label.trim().replace(/\\s+/g, ' ').slice(0, 160);
                const disabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
                out.push({
                    tag,
                    role,
                    type: typeAttr || null,
                    accessible_name: label,
                    disabled,
                });
                if (out.length >= 100) break;
            }
            return out;
        }"""
    )
    controls: list[dict[str, Any]] = []
    for ctrl in raw_controls:
        name = sanitize_text(ctrl.get("accessible_name"), max_len=160)
        is_restricted = bool(RESTRICTED_CONTROL_RE.search(name)) or (
            ctrl.get("tag") == "input" and ctrl.get("type") == "submit"
        )
        controls.append(
            {
                "tag": ctrl["tag"],
                "role": ctrl["role"],
                "accessible_name": name,
                "disabled": bool(ctrl["disabled"]),
                "restricted": is_restricted,
            }
        )
    return controls


def extract_meal_candidates(
    visible_lines: list[str], controls: list[dict[str, Any]]
) -> list[str]:
    """Identify visible text or control labels that appear meal-related without assuming selectors."""
    candidates: list[str] = []
    seen: set[str] = set()
    for line in visible_lines:
        if MEAL_CUE_RE.search(line) and line not in seen:
            seen.add(line)
            candidates.append(line)
    for ctrl in controls:
        name = ctrl.get("accessible_name", "")
        if name and MEAL_CUE_RE.search(name) and name not in seen:
            seen.add(name)
            candidates.append(name)
    return candidates[:40]


def classify_page_state(
    url: str,
    ready_state: str,
    title: str,
    visible_lines: list[str],
    controls: list[dict[str, Any]],
    has_password_input: bool,
    redirected_off_domain: bool,
) -> tuple[str, str | None]:
    """Classify page authentication/loading state using positive evidence only."""
    if redirected_off_domain:
        return "unexpected_redirect", "unexpected_redirect"

    if ready_state != "complete" or not visible_lines:
        return "loading", "blank_or_loading"

    if all(LOADING_CUE_RE.match(line) for line in visible_lines):
        return "loading", "blank_or_loading"

    combined = " ".join([title, *visible_lines[:30]])
    control_names = " ".join(c.get("accessible_name", "") for c in controls)

    if MFA_CUE_RE.search(combined) or MFA_CUE_RE.search(control_names):
        return "mfa_prompt", "auth_required_mfa_prompt"

    if has_password_input or PASSWORD_CUE_RE.search(combined):
        return "password_page", "auth_required_password_page"

    if LOGIN_CUE_RE.search(combined) or LOGIN_CUE_RE.search(control_names):
        return "login_page", "auth_required_login_page"

    if CONTINUE_CUE_RE.search(control_names) and not is_authenticated_request_url(url):
        return "continue_page", "auth_required_continue_page"

    # Positive authenticated-page evidence required:
    # either /request path with visible content, or observed authenticated pantry UI cues
    # on an allowed URL with zero login/continue/password/MFA indicators.
    if is_authenticated_request_url(url) and (visible_lines or controls):
        return "authenticated", None
    if is_allowed_url(url) and (
        AUTHENTICATED_APP_CUE_RE.search(combined)
        or AUTHENTICATED_APP_CUE_RE.search(control_names)
    ):
        return "authenticated", None

    return "unknown", "ambiguous_or_unverified_state"


def inspect_current_page(page: Page, errors_or_ambiguities: list[str]) -> dict[str, Any]:
    """Perform read-only inspection of the current page without capturing auth form values."""
    final_url = page.url
    redirected_off_domain = not is_allowed_url(final_url)
    if redirected_off_domain:
        errors_or_ambiguities.append(
            f"Stopped: redirected to unapproved host ({urlparse(final_url).netloc})."
        )
        return {
            "url": sanitize_url(final_url),
            "title": "",
            "loading_state": "blocked",
            "auth_state": "unexpected_redirect",
            "stopped_reason": "unexpected_redirect",
            "headings": [],
            "relevant_visible_text": [],
            "visible_meal_options": [],
            "interactive_controls": [],
            "aria_snapshot": "",
        }

    title = sanitize_text(page.title(), max_len=200)
    ready_state = str(page.evaluate("() => document.readyState"))
    visible_lines = extract_visible_text_lines(page)
    controls = extract_interactive_controls(page)
    has_password_input = bool(
        page.evaluate("() => Boolean(document.querySelector('input[type=\"password\"]'))")
    )

    auth_state, stopped_reason = classify_page_state(
        final_url,
        ready_state,
        title,
        visible_lines,
        controls,
        has_password_input,
        redirected_off_domain,
    )

    if auth_state in AUTH_STATES_REQUIRING_HUMAN:
        errors_or_ambiguities.append(
            f"Authentication gate detected ({auth_state}); stopping automated inspection."
        )
        # Do not capture detailed form/text payloads on authentication pages.
        return {
            "url": sanitize_url(final_url),
            "title": title,
            "loading_state": ready_state,
            "auth_state": auth_state,
            "stopped_reason": stopped_reason,
            "headings": extract_visible_headings(page),
            "relevant_visible_text": [],
            "visible_meal_options": [],
            "interactive_controls": [],
            "aria_snapshot": "",
        }

    if auth_state in ("loading", "unknown"):
        errors_or_ambiguities.append(
            f"Stopped safely due to {auth_state} page state."
        )

    headings = extract_visible_headings(page)
    aria_text = ""
    try:
        aria_text = sanitize_text(
            page.locator("body").aria_snapshot(timeout=5000), max_len=3000
        )
    except Exception as exc:
        errors_or_ambiguities.append(
            f"aria_snapshot unavailable: {sanitize_text(str(exc), 200)}"
        )

    return {
        "url": sanitize_url(final_url),
        "title": title,
        "loading_state": ready_state,
        "auth_state": auth_state,
        "stopped_reason": stopped_reason,
        "headings": headings,
        "relevant_visible_text": visible_lines,
        "visible_meal_options": extract_meal_candidates(visible_lines, controls),
        "interactive_controls": controls,
        "aria_snapshot": aria_text,
    }


def write_outputs(
    observation: dict[str, Any], output_root: Path
) -> tuple[Path, Path]:
    """Write unique timestamped JSON observation and Markdown report."""
    obs_dir = output_root / "observations"
    rep_dir = output_root / "reports"
    obs_dir.mkdir(parents=True, exist_ok=True)
    rep_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d_%H%M%S_%f") + f"_{uuid.uuid4().hex[:6]}"
    json_path = obs_dir / f"obs_{stamp}.json"
    md_path = rep_dir / f"report_{stamp}.md"

    json_path.write_text(json.dumps(observation, indent=2), encoding="utf-8")

    lines = [
        "# Snackify Browser Observation Report",
        "",
        f"- **Timestamp (UTC):** `{observation['timestamp']}`",
        f"- **Mode:** `{observation['mode']}`",
        f"- **URL:** `{observation['url']}`",
        f"- **Title:** `{observation['title']}`",
        f"- **Loading State:** `{observation['loading_state']}`",
        f"- **Auth State:** `{observation['auth_state']}`",
        f"- **Stopped Reason:** `{observation['stopped_reason'] or 'None'}`",
        "",
        "## Visible Headings",
    ]
    if observation["headings"]:
        for h in observation["headings"]:
            lines.append(f"- `{h['tag']}`: {h['text']}")
    else:
        lines.append("- None observed")

    lines.extend(["", "## Visible Meal Option Candidates"])
    if observation["visible_meal_options"]:
        for item in observation["visible_meal_options"]:
            lines.append(f"- {item}")
    else:
        lines.append("- None observed")

    lines.extend(["", "## Interactive Controls"])
    if observation["interactive_controls"]:
        for c in observation["interactive_controls"]:
            flags = []
            if c["disabled"]:
                flags.append("disabled")
            if c["restricted"]:
                flags.append("RESTRICTED")
            flag_str = f" ({', '.join(flags)})" if flags else ""
            lines.append(
                f"- `{c['role']}` (`{c['tag']}`): {c['accessible_name'] or '[unnamed]'}{flag_str}"
            )
    else:
        lines.append("- None observed")

    lines.extend(["", "## Errors and Ambiguities"])
    if observation["errors_or_ambiguities"]:
        for err in observation["errors_or_ambiguities"]:
            lines.append(f"- {err}")
    else:
        lines.append("- None")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path


def select_active_page(context: Any, fallback_page: Page) -> Page:
    """Pick the most relevant open page in the context (handles auth popups/new tabs)."""
    open_pages = [p for p in context.pages if not p.is_closed()]
    if not open_pages:
        return fallback_page
    for p in reversed(open_pages):
        if is_authenticated_request_url(p.url):
            return p
    for p in reversed(open_pages):
        if is_allowed_url(p.url):
            return p
    return open_pages[-1]


def wait_for_human_acknowledgement() -> tuple[threading.Event, list[str]]:
    """Wait for Enter/'abort' on a background thread while keeping Playwright's event loop alive."""
    ack_event = threading.Event()
    result: list[str] = ["abort"]

    def _read_input() -> None:
        try:
            result[0] = input().strip().lower()
        except EOFError:
            result[0] = "abort"
        finally:
            ack_event.set()

    reader = threading.Thread(target=_read_input, daemon=True)
    reader.start()
    return ack_event, result


def wait_for_page_ready(page: Page, timeout_ms: int) -> None:
    """Wait briefly for SPA hydration and non-loading visible content (bounded, read-only)."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 3000))
    except Exception:
        pass
    for _ in range(8):
        try:
            ready = page.evaluate("() => document.readyState")
            lines = extract_visible_text_lines(page, max_lines=5)
            if ready == "complete" and lines and not all(LOADING_CUE_RE.match(l) for l in lines):
                return
        except Exception:
            pass
        page.wait_for_timeout(500)


def run_observation(
    target_url: str,
    output_root: Path,
    headless: bool = True,
    supervised: bool = False,
    save_output: bool = False,
    timeout_ms: int = 15000,
) -> tuple[dict[str, Any], Path | None, Path | None]:
    """Execute a strictly read-only Playwright observation run."""
    if not is_allowed_url(target_url):
        raise ValueError(
            f"Blocked unapproved URL: {sanitize_url(target_url)}. Only https://{ALLOWED_HOST} is allowed."
        )

    errors_or_ambiguities: list[str] = []
    mode = "supervised_read_only" if supervised else "live_read_only"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False if supervised else headless)
        context = browser.new_context()
        try:
            page = context.new_page()
            page.on(
                "pageerror",
                lambda exc: errors_or_ambiguities.append(
                    f"pageerror: {sanitize_text(str(exc), 240)}"
                ),
            )
            page.on(
                "console",
                lambda msg: errors_or_ambiguities.append(
                    f"console.{msg.type}: {sanitize_text(msg.text, 240)}"
                )
                if msg.type == "error"
                else None,
            )

            response = page.goto(
                target_url, wait_until="domcontentloaded", timeout=timeout_ms
            )
            if response and response.status >= 400:
                errors_or_ambiguities.append(f"HTTP status {response.status}")

            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 5000))
            except Exception:
                errors_or_ambiguities.append(
                    "networkidle not reached within 5000ms; observing current DOM state."
                )

            snapshot = inspect_current_page(page, errors_or_ambiguities)

            if supervised and snapshot["auth_state"] in AUTH_STATES_REQUIRING_HUMAN:
                print(
                    f"\n[SUPERVISED PAUSE] Detected '{snapshot['auth_state']}' at {snapshot['url']}.\n"
                    f"Complete authentication manually in the browser window until you reach https://{ALLOWED_HOST}{EXPECTED_AUTH_PATH}.\n"
                    "Press Enter to resume read-only observation, or type 'abort' and press Enter to stop: ",
                    end="",
                    flush=True,
                )
                ack_event, ack_result = wait_for_human_acknowledgement()
                while not ack_event.is_set():
                    page.wait_for_timeout(250)
                reply = ack_result[0]

                if reply in ("abort", "q", "quit", "exit", "no", "n"):
                    errors_or_ambiguities.append(
                        "Supervised session aborted by operator during authentication."
                    )
                    snapshot["stopped_reason"] = "aborted_by_operator"
                else:
                    print(
                        "[SUPERVISED RESUME] Selecting active tab...",
                        flush=True,
                    )
                    errors_or_ambiguities.clear()
                    active_page = select_active_page(context, page)
                    print(
                        f"[SUPERVISED RESUME] Waiting for page readiness ({sanitize_url(active_page.url)})...",
                        flush=True,
                    )
                    wait_for_page_ready(active_page, timeout_ms)
                    if not is_allowed_url(active_page.url):
                        errors_or_ambiguities.append(
                            f"Resume blocked: unapproved URL ({urlparse(active_page.url).netloc})."
                        )
                    print(
                        "[SUPERVISED RESUME] Collecting read-only DOM/ARIA snapshot...",
                        flush=True,
                    )
                    snapshot = inspect_current_page(active_page, errors_or_ambiguities)
        finally:
            context.close()
            browser.close()

    observation: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        **snapshot,
        "errors_or_ambiguities": errors_or_ambiguities,
    }

    json_path: Path | None = None
    md_path: Path | None = None
    if save_output:
        json_path, md_path = write_outputs(observation, output_root)
    return observation, json_path, md_path


OFFLINE_FIXTURES: dict[str, dict[str, Any]] = {
    "login_page": {
        "url": f"https://{ALLOWED_HOST}/",
        "html": """<!doctype html><html><head><title>Snackify - Sign In</title></head>
        <body><main><h1>Sign in to Snackify</h1>
        <form><label for="email">Work Email</label><input id="email" type="email" placeholder="user@applywizz.com">
        <button type="button">Sign in with Microsoft</button></form></main></body></html>""",
    },
    "continue_page": {
        "url": f"https://{ALLOWED_HOST}/",
        "html": """<!doctype html><html><head><title>Snackify</title></head>
        <body><main><h1>Welcome to Snackify</h1>
        <button type="button">Continue</button></main></body></html>""",
    },
    "password_page": {
        "url": f"https://{ALLOWED_HOST}/",
        "html": """<!doctype html><html><head><title>Enter Password</title></head>
        <body><main><h1>Enter your password</h1>
        <form><label for="pw">Password</label><input id="pw" type="password">
        <button type="button">Next</button></form></main></body></html>""",
    },
    "mfa_page": {
        "url": f"https://{ALLOWED_HOST}/",
        "html": """<!doctype html><html><head><title>Approve Sign-In</title></head>
        <body><main><h1>Approve sign in request</h1>
        <p>Open your Microsoft Authenticator app and enter the verification code shown.</p>
        </main></body></html>""",
    },
    "loading_page": {
        "url": f"https://{ALLOWED_HOST}/request",
        "html": """<!doctype html><html><head><title>Snackify</title></head>
        <body><main><p>Loading...</p></main></body></html>""",
    },
    "authenticated_request_page": {
        "url": f"https://{ALLOWED_HOST}/request",
        "html": """<!doctype html><html><head><title>Snackify - Request Meal</title></head>
        <body><main>
          <h1>Today's Snack Menu</h1>
          <h2>Available Options</h2>
          <ul><li>Veg Sandwich - Available</li><li>Fruit Bowl - Available</li></ul>
          <button type="button">Filter Veg</button>
          <button type="button" disabled>Book Snack</button>
          <button type="button">Cancel</button>
        </main></body></html>""",
    },
    "unknown_page": {
        "url": f"https://{ALLOWED_HOST}/",
        "html": """<!doctype html><html><head><title>Snackify Portal</title></head>
        <body><main><h1>Service Notice</h1><p>Status unavailable.</p></main></body></html>""",
    },
    "unexpected_redirect": {
        "url": f"https://{ALLOWED_HOST}/",
        "redirect_to": "https://unapproved.example.invalid/login?token=secret123",
        "html": """<!doctype html><html><head><title>External Login</title></head>
        <body><main><h1>External Site</h1></main></body></html>""",
    },
}


def run_offline_test_suite(
    output_root: Path, save_output: bool = False
) -> list[dict[str, Any]]:
    """Run all 8 offline simulated state tests with zero external network traffic."""
    results: list[dict[str, Any]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for name, fixture in OFFLINE_FIXTURES.items():
                context = browser.new_context()
                errors: list[str] = []
                try:
                    def handle_route(route: Route, request: Any, fx: dict[str, Any] = fixture) -> None:
                        req_url = request.url
                        if "redirect_to" in fx and req_url == fx["url"]:
                            route.fulfill(
                                status=200,
                                content_type="text/html",
                                body=f'<script>window.location.replace("{fx["redirect_to"]}");</script>',
                            )
                            return
                        if req_url == fx["url"] or req_url == fx.get("redirect_to"):
                            route.fulfill(
                                status=200,
                                content_type="text/html",
                                body=fx["html"],
                            )
                            return
                        route.abort()

                    page = context.new_page()
                    page.route("**/*", handle_route)
                    page.goto(fixture["url"], wait_until="load", timeout=10000)
                    if "redirect_to" in fixture:
                        page.wait_for_url(fixture["redirect_to"], timeout=5000)
                    snapshot = inspect_current_page(page, errors)
                    observation = {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "mode": f"offline_test:{name}",
                        **snapshot,
                        "errors_or_ambiguities": errors,
                    }
                    saved_files: dict[str, str] = {}
                    if save_output and name == "authenticated_request_page":
                        jp, mp = write_outputs(observation, output_root)
                        saved_files = {"json_file": str(jp), "report_file": str(mp)}

                    results.append(
                        {
                            "scenario": name,
                            "url": observation["url"],
                            "auth_state": observation["auth_state"],
                            "stopped_reason": observation["stopped_reason"],
                            "headings_count": len(observation["headings"]),
                            "controls_count": len(observation["interactive_controls"]),
                            "meal_options_count": len(observation["visible_meal_options"]),
                            **saved_files,
                        }
                    )
                finally:
                    context.close()
        finally:
            browser.close()
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only Playwright observer for snackify.applywizz.ai"
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"Approved Snackify URL to observe (default: {DEFAULT_URL})",
    )
    parser.add_argument(
        "--output-root",
        default=".",
        help="Root directory where observations/ and reports/ are written when --save-output is set",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=15000,
        help="Navigation timeout in milliseconds (default: 15000)",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Launch Chromium in headed mode instead of headless",
    )
    parser.add_argument(
        "--supervised",
        action="store_true",
        help="Enable headed supervised mode: pause on authentication/MFA for manual login and resume on acknowledgement",
    )
    parser.add_argument(
        "--save-output",
        action="store_true",
        help="Explicitly approve writing JSON observation and Markdown report files to disk",
    )
    parser.add_argument(
        "--offline-test-suite",
        action="store_true",
        help="Run the 8-scenario offline simulated state test suite with zero network access",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output_root = Path(args.output_root).resolve()

    if args.offline_test_suite:
        results = run_offline_test_suite(
            output_root=output_root, save_output=args.save_output
        )
        print(json.dumps({"status": "ok", "scenarios": results}, indent=2))
        return 0

    try:
        observation, json_path, md_path = run_observation(
            target_url=args.url,
            output_root=output_root,
            headless=not args.headed,
            supervised=args.supervised,
            save_output=args.save_output,
            timeout_ms=args.timeout_ms,
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "blocked_or_error",
                    "error": sanitize_text(str(exc), 300),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    payload: dict[str, Any] = {
        "status": "ok",
        "mode": observation["mode"],
        "auth_state": observation["auth_state"],
        "stopped_reason": observation["stopped_reason"],
        "observation": observation,
    }
    if json_path and md_path:
        payload["json_file"] = str(json_path)
        payload["report_file"] = str(md_path)
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
