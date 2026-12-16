"""End-to-end Snackify agent with Twilio WhatsApp 6-digit OTP relay and local SQLite logging."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Protocol
from urllib.parse import urlparse

from playwright.sync_api import Page, Route, sync_playwright

from local_db import LocalDB, sanitize_for_db
from playbook_manager import discover_and_save_playbook, load_playbook, save_playbook
from twilio_client import (
    TwilioConfig,
    TwilioWhatsAppClient,
    extract_six_digit_code,
    load_env_file,
)

ALLOWED_HOST = "snackify.applywizz.ai"
DEFAULT_URL = f"https://{ALLOWED_HOST}/"

BOOKING_CLOSED_RE = re.compile(
    r"(opens at\s+\d+(?::\d+)?\s*(?:AM|PM)\s*IST|night booking opens at|booking closed|sold out|unavailable)",
    re.IGNORECASE,
)
ALREADY_BOOKED_RE = re.compile(
    r"(your meal has been booked|already booked|booking confirmed)",
    re.IGNORECASE,
)
MEAL_CARD_RE = re.compile(
    r"\b(veg|egg|non[- ]?veg|book meal|book now|select meal)\b",
    re.IGNORECASE,
)
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def get_ist_schedule_meal(now_ist: datetime | None = None) -> str | None:
    """Return 'Veg' on Mon, 'Non-Veg' on Tue-Fri, and None on Sat/Sun (IST)."""
    dt = now_ist or datetime.now(IST_TZ)
    wd = dt.weekday()
    if wd == 0:
        return "Veg"
    if wd in (1, 2, 3, 4):
        return "Non-Veg"
    return None
OTP_CUE_RE = re.compile(
    r"(verification code|enter code|6[- ]?digit|one[- ]?time|otp|verify your email)",
    re.IGNORECASE,
)
MFA_APP_CUE_RE = re.compile(
    r"(microsoft authenticator|approve sign[- ]?in)",
    re.IGNORECASE,
)
CAPTCHA_CUE_RE = re.compile(
    r"(captcha|verify you are human|i am not a robot|turnstile|recaptcha|hcaptcha)",
    re.IGNORECASE,
)
AUTHENTICATED_CUE_RE = re.compile(
    r"(account menu|recent orders|quick checkout|tomorrow's meal|applywizz pantry)",
    re.IGNORECASE,
)
LOADING_CUE_RE = re.compile(
    r"(loading cafeteria|loading\.\.\.|loading…)",
    re.IGNORECASE,
)


class WhatsAppMessenger(Protocol):
    def send_message(self, body: str) -> str: ...
    def poll_for_reply(
        self, after_utc: datetime, timeout_seconds: int = 180, poll_interval: float = 2.0
    ) -> dict[str, str] | None: ...


class MockWhatsAppClient:
    """Offline mock WhatsApp client for local end-to-end testing without Twilio calls."""

    def __init__(self, simulated_reply: str | list[str] = "123456") -> None:
        self.sent_messages: list[str] = []
        if isinstance(simulated_reply, list):
            self._replies = list(simulated_reply)
        else:
            self._replies = [simulated_reply]
        self._reply_idx = 0

    def send_message(self, body: str) -> str:
        self.sent_messages.append(body)
        return f"SM_MOCK_{len(self.sent_messages)}"

    def poll_for_reply(
        self, after_utc: datetime, timeout_seconds: int = 180, poll_interval: float = 2.0
    ) -> dict[str, str] | None:
        idx = min(self._reply_idx, len(self._replies) - 1)
        body = self._replies[idx]
        self._reply_idx += 1
        return {
            "sid": f"SM_MOCK_INBOUND_{self._reply_idx}",
            "body": body,
            "date_created": datetime.now(timezone.utc).isoformat(),
        }


def is_allowed_url(url: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.scheme.lower() == "https"
        and not parsed.username
        and not parsed.password
        and (parsed.hostname or "").lower() == ALLOWED_HOST
    )


def get_visible_lines(page: Page, max_lines: int = 60) -> list[str]:
    raw = page.evaluate(
        """() => {
            if (!document.body) return [];
            return (document.body.innerText || '')
                .split(/\\r?\\n/)
                .map(s => s.trim().replace(/\\s+/g, ' '))
                .filter(Boolean);
        }"""
    )
    out: list[str] = []
    seen: set[str] = set()
    for line in raw:
        clean = sanitize_for_db(line)
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
        if len(out) >= max_lines:
            break
    return out


def poll_whatsapp_with_event_loop(
    page: Page,
    wa: WhatsAppMessenger,
    after_utc: datetime,
    timeout_seconds: int = 180,
    seen_sids: set[str] | None = None,
) -> dict[str, str] | None:
    """Poll Twilio on a background thread while keeping Playwright's event loop responsive."""
    done = threading.Event()
    holder: list[dict[str, str] | None] = [None]

    def _worker() -> None:
        try:
            if seen_sids is not None:
                try:
                    holder[0] = wa.poll_for_reply(
                        after_utc=after_utc,
                        timeout_seconds=timeout_seconds,
                        poll_interval=2.0,
                        seen_sids=seen_sids,
                    )
                    return
                except TypeError:
                    pass
            holder[0] = wa.poll_for_reply(
                after_utc=after_utc, timeout_seconds=timeout_seconds, poll_interval=2.0
            )
        finally:
            done.set()

    threading.Thread(target=_worker, daemon=True).start()
    while not done.is_set():
        page.wait_for_timeout(250)
    return holder[0]


def send_and_log(
    db: LocalDB, run_id: int, wa: WhatsAppMessenger, message: str
) -> str:
    sid = wa.send_message(message)
    db.log_whatsapp(run_id=run_id, direction="outbound", body=message, twilio_sid=sid)
    return sid


def find_visible_action_button(page: Page, pattern: re.Pattern[str]):
    """Find a visible auth/navigation button matching pattern, or a form submit button."""
    btn = (
        page.locator('button, [role="button"], input[type="submit"]')
        .filter(has_text=pattern)
        .first
    )
    if btn.count() > 0 and btn.is_visible():
        return btn
    submit_btn = page.locator('form button[type="submit"], button[type="submit"], input[type="submit"]').first
    if submit_btn.count() > 0 and submit_btn.is_visible():
        return submit_btn
    return None


def wait_for_email_or_next_state(page: Page, timeout_sec: float = 10.0) -> list[str]:
    """Wait briefly for SPA hydration until email input, OTP prompt, or authenticated UI is visible."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        lines = get_visible_lines(page)
        combined = " ".join(lines)
        email_loc = page.locator(
            'input[type="email"], input[name*="email" i], input[placeholder*="email" i]'
        ).first
        if (
            (email_loc.count() > 0 and email_loc.is_visible())
            or try_find_otp_input(page) is not None
            or OTP_CUE_RE.search(combined)
            or AUTHENTICATED_CUE_RE.search(combined)
        ):
            return lines
        page.wait_for_timeout(500)
    return get_visible_lines(page)


def wait_for_otp_or_next_state(page: Page, timeout_sec: float = 10.0) -> list[str]:
    """Wait after clicking Continue until OTP input/prompt or authenticated UI appears."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        lines = get_visible_lines(page)
        combined = " ".join(lines)
        if (
            try_find_otp_input(page) is not None
            or OTP_CUE_RE.search(combined)
            or MFA_APP_CUE_RE.search(combined)
            or AUTHENTICATED_CUE_RE.search(combined)
        ):
            return lines
        page.wait_for_timeout(500)
    return get_visible_lines(page)


def wait_for_authenticated_ui(page: Page, timeout_sec: float = 12.0) -> list[str]:
    """Wait after OTP submission until authenticated pantry UI finishes loading or error appears."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not is_allowed_url(page.url):
            return get_visible_lines(page)
        lines = get_visible_lines(page)
        combined = " ".join(lines)
        is_loading = bool(LOADING_CUE_RE.search(combined))
        if not is_loading and (
            AUTHENTICATED_CUE_RE.search(combined) or "/request" in urlparse(page.url).path
        ):
            return lines
        page.wait_for_timeout(500)
    return get_visible_lines(page)


def try_fill_email_and_continue(page: Page, email: str) -> bool:
    """Fill email input if visible and click Continue/Next/Submit (or press Enter)."""
    email_loc = page.locator(
        'input[type="email"], input[name*="email" i], input[placeholder*="email" i]'
    ).first
    if email_loc.count() == 0 or not email_loc.is_visible():
        return False
    print("[AGENT] Filling email input...", flush=True)
    email_loc.fill(email)
    cont_btn = find_visible_action_button(
        page, re.compile(r"(continue|next|send|get\s*code|otp|sign\s*in|log\s*in)", re.I)
    )
    if cont_btn is not None:
        label = sanitize_for_db(cont_btn.inner_text() or cont_btn.get_attribute("value") or "submit")
        print(f"[AGENT] Clicking auth button: {label}", flush=True)
        cont_btn.click()
        page.wait_for_timeout(2000)
        return True
    print("[AGENT] No Continue button matched; pressing Enter on email field...", flush=True)
    email_loc.press("Enter")
    page.wait_for_timeout(2000)
    return True


def try_find_otp_input(page: Page):
    """Locate a visible 6-digit OTP/verification code input if present."""
    otp_loc = page.locator(
        'input[autocomplete="one-time-code"], input[maxlength="6"], '
        'input[inputmode="numeric"], input[placeholder="000000"], '
        'input[name*="otp" i], input[name*="code" i], '
        'input[placeholder*="code" i], input[placeholder*="otp" i]'
    ).first
    if otp_loc.count() > 0 and otp_loc.is_visible():
        return otp_loc
    fallback = page.locator('input[type="text"], input[type="tel"], input[type="number"], input:not([type])').first
    if fallback.count() > 0 and fallback.is_visible():
        return fallback
    return None


def click_control_by_label(page: Page, label: str | None) -> bool:
    """Click an enabled, visible interactive control matching text or accessible name."""
    if not label:
        return False
    selector = 'button, a, [role="button"], [role="tab"], [role="radio"], [role="menuitem"]'
    parts = [re.escape(p) for p in label.strip().split()]
    if not parts:
        return False
    joined = r"\s+".join(parts)
    pattern = re.compile(rf"^\s*{joined}\s*$", re.I)
    loc = page.locator(selector).filter(has_text=pattern).first
    if loc.count() > 0 and loc.is_visible() and loc.is_enabled():
        loc.click()
        page.wait_for_timeout(800)
        return True
    for role in ("button", "tab", "link", "radio", "menuitem"):
        role_loc = page.get_by_role(role, name=pattern).first
        if role_loc.count() > 0 and role_loc.is_visible() and role_loc.is_enabled():
            role_loc.click()
            page.wait_for_timeout(800)
            return True
    return False


def click_meal_option_or_card(page: Page, option_label: str) -> bool:
    """Click a meal option whether rendered as an emoji button/radio or a clickable card/div."""
    if click_control_by_label(page, option_label):
        return True
    core = re.sub(r"^[^\w]+|[^\w]+$", "", option_label).strip()
    if not core:
        core = option_label.strip()
    core_pattern = re.compile(rf"\b{re.escape(core)}\b", re.I)
    for sel in (
        'button, a, [role="button"], [role="radio"], label',
        'div[class*="card" i], div[class*="meal" i], div[class*="option" i], div[onclick], li',
    ):
        loc = page.locator(sel).filter(has_text=core_pattern)
        for idx in range(min(loc.count(), 10)):
            cand = loc.nth(idx)
            if cand.is_visible():
                txt = sanitize_for_db(cand.inner_text())
                if core.lower() == "veg" and re.search(r"\bnon[- ]?veg\b", txt, re.I):
                    continue
                if len(txt) <= 120:
                    cand.click()
                    page.wait_for_timeout(800)
                    return True
    txt_loc = page.get_by_text(core_pattern).first
    if txt_loc.count() > 0 and txt_loc.is_visible():
        txt_loc.click()
        page.wait_for_timeout(800)
        return True
    return False


def detect_meal_options(page: Page) -> list[str]:
    """Detect visible meal choice options (e.g. Veg, Egg, Non-Veg) on the current page."""
    raw = page.evaluate(
        """() => {
            const isVisible = (el) => {
                const s = window.getComputedStyle(el);
                if (!s || s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const sel = 'button, [role="button"], [role="radio"], label, div[class*="card" i], div[class*="meal" i], div[class*="option" i], div[onclick], li, h3, h4, span, p';
            const out = [];
            for (const el of document.querySelectorAll(sel)) {
                if (!isVisible(el)) continue;
                const txt = (el.getAttribute('aria-label') || el.innerText || '').trim().replace(/\\s+/g, ' ');
                if (!txt || txt.length > 80) continue;
                out.push(txt);
            }
            return out;
        }"""
    )
    canonical = [
        ("Non-Veg", re.compile(r"\bnon[- ]?veg\b", re.I)),
        ("Egg", re.compile(r"\begg\b", re.I)),
        ("Veg", re.compile(r"\bveg\b", re.I)),
    ]
    found: list[str] = []
    seen_types: set[str] = set()
    for text in raw:
        clean = sanitize_for_db(text)
        if re.search(r"(between 6:00 pm|tomorrow's meal|applywizz|recent orders|order again)", clean, re.I):
            continue
        for kind, rx in canonical:
            if rx.search(clean) and kind not in seen_types:
                # Prefer concise card/button title (e.g., "Veg", "Egg", "Non-Veg Chicken Bowl")
                found.append(clean if len(clean) <= 45 else kind)
                seen_types.add(kind)
                break
    # Preserve standard display order (Veg, Egg, Non-Veg) when all/multiple are found
    order_rank = {"veg": 0, "egg": 1, "non": 2}
    def _rank(lbl: str) -> int:
        low = lbl.lower()
        if "non" in low:
            return 2
        if "egg" in low:
            return 1
        return 0
    return sorted(found, key=_rank)


def parse_meal_choice(reply_text: str | None, options: list[str]) -> str | None:
    """Parse a user's WhatsApp meal selection by number (1..N) or name (Veg/Egg/Non-Veg)."""
    if not reply_text or not options:
        return None
    cleaned = reply_text.strip()
    num_m = re.match(r"^\s*(\d+)\b", cleaned)
    if num_m:
        idx = int(num_m.group(1))
        if 1 <= idx <= len(options):
            return options[idx - 1]
    low = cleaned.lower()
    # Check Non-Veg before Veg so "non-veg" does not match "veg"
    for opt in options:
        if "non" in opt.lower() and re.search(r"\bnon[- ]?veg\b", low):
            return opt
    for opt in options:
        if "egg" in opt.lower() and re.search(r"\begg\b", low):
            return opt
    for opt in options:
        if "non" not in opt.lower() and "egg" not in opt.lower() and re.search(r"\bveg\b", low):
            return opt
    for opt in options:
        if opt.lower() in low:
            return opt
    return None


FORBIDDEN_EXPLORE_RE = re.compile(
    r"\b(cancel|delete|remove|logout|sign\s*out|account\s*menu|order\s*again|review\s*order|skip|edit|view\s*all|done|describe\s+anything|operations)\b",
    re.IGNORECASE,
)


def _collect_safe_nav_labels(page: Page) -> list[str]:
    """Collect visible, enabled, non-destructive interactive labels for element-by-element exploration."""
    raw = page.evaluate(
        """(allowedHost) => {
            const isVisible = (el) => {
                const s = window.getComputedStyle(el);
                if (!s || s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const sel = 'button, a, [role="button"], [role="tab"], [role="menuitem"]';
            const out = [];
            for (const el of document.querySelectorAll(sel)) {
                if (!isVisible(el) || el.disabled) continue;
                if (el.tagName.toLowerCase() === 'a') {
                    const href = el.getAttribute('href') || '';
                    if (href.startsWith('http')) {
                        try {
                            if (new URL(href).hostname.toLowerCase() !== allowedHost) continue;
                        } catch { continue; }
                    }
                }
                const txt = (el.getAttribute('aria-label') || el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
                if (txt) out.push(txt);
            }
            return out;
        }""",
        ALLOWED_HOST,
    )
    labels: list[str] = []
    seen: set[str] = set()
    for item in raw:
        clean = sanitize_for_db(item)
        if not clean or clean in seen or FORBIDDEN_EXPLORE_RE.search(clean):
            continue
        seen.add(clean)
        labels.append(clean)
    return labels


def explore_elements_for_meal_booking(
    page: Page, max_steps: int = 25
) -> tuple[list[str], list[str]]:
    """Iterate through each safe visible element on the page to locate meal booking options."""
    queue = _collect_safe_nav_labels(page)
    visited: set[str] = set()
    explored: list[str] = []
    start_url = page.url

    while queue and len(explored) < max_steps:
        label = queue.pop(0)
        if label in visited:
            continue
        visited.add(label)

        if not is_allowed_url(page.url):
            break
        prev_url = page.url
        if not click_control_by_label(page, label):
            continue
        explored.append(label)
        page.wait_for_timeout(500)

        if not is_allowed_url(page.url):
            break

        options = detect_meal_options(page)
        if options:
            return options, explored

        lines = get_visible_lines(page)
        b_state, _ = extract_booking_status(page, lines)
        if b_state in ("already_booked", "open_or_ready"):
            return [], explored

        # Enqueue any newly revealed safe controls (e.g. dropdown items or sub-tabs)
        for new_lbl in _collect_safe_nav_labels(page):
            if new_lbl not in visited and new_lbl not in queue:
                queue.append(new_lbl)

        if page.url != prev_url and page.url != start_url:
            try:
                page.go_back(wait_until="domcontentloaded", timeout=8000)
                page.wait_for_timeout(500)
            except Exception:
                pass

    return [], explored


def execute_playbook_steps(page: Page, steps: dict[str, Any]) -> str | None:
    """Execute saved playbook steps and return clicked label summary if booked."""
    clicked: list[str] = []
    if steps.get("meals_tab_name") and click_control_by_label(page, steps["meals_tab_name"]):
        clicked.append(str(steps["meals_tab_name"]))
    if steps.get("meal_option_name") and click_control_by_label(page, steps["meal_option_name"]):
        clicked.append(str(steps["meal_option_name"]))
    confirm = steps.get("book_confirm_name")
    if confirm and confirm != steps.get("meal_option_name") and click_control_by_label(page, confirm):
        clicked.append(str(confirm))
    return " -> ".join(clicked) if clicked else None


def capture_ui_change_observation(
    page: Page, auth_state: str, booking_state: str, lines: list[str]
) -> tuple[str, dict[str, Any]]:
    """Capture sanitized controls and aria_snapshot when UI changes or controls are missing."""
    raw_controls = page.evaluate(
        """() => {
            const isVisible = (el) => {
                const s = window.getComputedStyle(el);
                if (!s || s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const sel = 'button, a, [role="button"], [role="tab"], [role="menuitem"], [role="radio"]';
            const out = [];
            for (const el of document.querySelectorAll(sel)) {
                if (!isVisible(el)) continue;
                const txt = (el.getAttribute('aria-label') || el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 120);
                if (txt) out.push({ tag: el.tagName.toLowerCase(), label: txt, disabled: Boolean(el.disabled) });
                if (out.length >= 30) break;
            }
            return out;
        }"""
    )
    controls = [
        {
            "tag": c["tag"],
            "label": sanitize_for_db(c["label"]),
            "disabled": bool(c["disabled"]),
        }
        for c in raw_controls
    ]
    aria = ""
    try:
        aria = sanitize_for_db(page.locator("body").aria_snapshot(timeout=3000))
    except Exception:
        pass
    ctrl_summary = ", ".join(c["label"] for c in controls[:8]) or "none"
    summary_msg = (
        f"Snackify UI changed ({auth_state}/{booking_state}). "
        f"Observed controls: {ctrl_summary}"
    )
    details = {
        "lines": lines[:15],
        "observed_controls": controls,
        "aria_snapshot": aria,
    }
    return summary_msg, details


def extract_booking_status(page: Page, lines: list[str]) -> tuple[str, list[str]]:
    """Extract focused meal-booking status, already-booked confirmation, or notices."""
    booked_lines = [line for line in lines if ALREADY_BOOKED_RE.search(line)]
    if booked_lines:
        return "already_booked", booked_lines
    notices = [line for line in lines if BOOKING_CLOSED_RE.search(line)]
    has_meal_cards = any(MEAL_CARD_RE.search(line) for line in lines)
    book_btns = page.get_by_role(
        "button", name=re.compile(r"\b(book|confirm|order)\b", re.I)
    )
    has_enabled_book = False
    for idx in range(min(book_btns.count(), 10)):
        btn = book_btns.nth(idx)
        if btn.is_visible() and btn.is_enabled():
            label = sanitize_for_db(btn.inner_text())
            if not re.search(r"order again", label, re.I):
                has_enabled_book = True
                break

    if notices and not has_enabled_book:
        return "closed_opens_later", notices
    if has_meal_cards or has_enabled_book:
        meal_lines = [
            line
            for line in lines
            if MEAL_CARD_RE.search(line) or BOOKING_CLOSED_RE.search(line)
        ]
        return "open_or_ready", meal_lines or notices
    return "no_meal_cards", notices or lines[:5]


def run_agent(
    email: str,
    allow_book: bool = False,
    meal_query: str = "",
    headed: bool = True,
    otp_timeout_sec: int = 180,
    pause_on_stop: bool = False,
    scheduled: bool = False,
    offline_scenario: str = "",
    project_root: Path = Path("."),
) -> dict[str, Any]:
    env_path = project_root / ".env"
    load_env_file(env_path)

    db = LocalDB(project_root / "data" / "snackify.db")
    today_ist = datetime.now(IST_TZ).strftime("%Y-%m-%d")

    if scheduled and not offline_scenario:
        scheduled_meal = get_ist_schedule_meal()
        if scheduled_meal is None:
            return {
                "status": "holiday_skip",
                "booking_date": today_ist,
                "message": "Saturday/Sunday holiday in IST; skipping run.",
            }
        if db.is_booked_for_date(today_ist):
            return {
                "status": "already_booked_today_skip",
                "booking_date": today_ist,
                "message": "Today's meal is already booked in local DB; skipping run.",
            }
        if not meal_query:
            meal_query = scheduled_meal

    mode = f"offline:{offline_scenario}" if offline_scenario else (
        "live_book" if allow_book else "live_check"
    )
    run_id = db.start_run(mode=mode)

    wa: WhatsAppMessenger
    if offline_scenario in ("night_shift_veg_egg_nonveg", "explore_hidden_tab"):
        wa = MockWhatsAppClient(simulated_reply=["123456", "2"])
    elif offline_scenario:
        wa = MockWhatsAppClient(simulated_reply="123456")
    else:
        wa = TwilioWhatsAppClient(TwilioConfig.from_env(env_path))

    auth_state = "unknown"
    booking_state = "unknown"
    status_message = ""
    details: dict[str, Any] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=(not headed) or bool(offline_scenario))
        context = browser.new_context()
        try:
            page = context.new_page()

            if offline_scenario:
                install_offline_routes(page, offline_scenario)

            page.goto(DEFAULT_URL, wait_until="domcontentloaded", timeout=15000)
            lines = wait_for_email_or_next_state(page, timeout_sec=10.0)
            combined = " ".join(lines)

            if not is_allowed_url(page.url):
                auth_state = "unexpected_redirect"
                status_message = f"Stopped: redirected to unapproved host ({urlparse(page.url).netloc})."
                send_and_log(db, run_id, wa, status_message)
                db.finish_run(run_id, page.url, auth_state, booking_state, status_message)
                return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

            if CAPTCHA_CUE_RE.search(combined):
                auth_state = "captcha_blocked"
                status_message = "Stopped: CAPTCHA/anti-bot challenge detected. Cannot automate."
                send_and_log(db, run_id, wa, status_message)
                db.finish_run(run_id, page.url, auth_state, booking_state, status_message)
                return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

            # Step 1: Enter email and click Continue if login screen is shown
            if try_fill_email_and_continue(page, email):
                lines = wait_for_otp_or_next_state(page, timeout_sec=10.0)
                combined = " ".join(lines)

            # Step 2: 6-digit verification code via Twilio WhatsApp
            otp_input = try_find_otp_input(page)
            if otp_input is not None or OTP_CUE_RE.search(combined):
                auth_state = "otp_requested"
                seen_sids: set[str] = set()
                if hasattr(wa, "list_recent_inbound"):
                    try:
                        seen_sids = {m["sid"] for m in wa.list_recent_inbound() if m.get("sid")}
                    except Exception:
                        seen_sids = set()
                sent_at = datetime.now(timezone.utc)
                print("[AGENT] Sending 6-digit verification code request to WhatsApp...", flush=True)
                send_and_log(
                    db,
                    run_id,
                    wa,
                    "Snackify Login: Enter the 6-digit code from Microsoft Authenticator by replying to this message.",
                )
                print("[AGENT] Waiting for your 6-digit code reply on WhatsApp...", flush=True)
                reply = poll_whatsapp_with_event_loop(
                    page, wa, after_utc=sent_at, timeout_seconds=otp_timeout_sec, seen_sids=seen_sids
                )
                if not reply:
                    status_message = "Timed out waiting for 6-digit verification code on WhatsApp."
                    send_and_log(db, run_id, wa, status_message)
                    db.finish_run(run_id, page.url, auth_state, booking_state, status_message)
                    return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

                db.log_whatsapp(
                    run_id=run_id,
                    direction="inbound",
                    body=reply["body"],
                    twilio_sid=reply.get("sid", ""),
                )
                otp_code = extract_six_digit_code(reply["body"])
                if not otp_code:
                    status_message = "Did not find a valid 6-digit code in your WhatsApp reply. Stopped."
                    send_and_log(db, run_id, wa, status_message)
                    db.finish_run(run_id, page.url, auth_state, booking_state, status_message)
                    return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

                otp_input = try_find_otp_input(page)
                if otp_input is None:
                    status_message = "Verification code received, but OTP input box is no longer visible."
                    send_and_log(db, run_id, wa, status_message)
                    db.finish_run(run_id, page.url, auth_state, booking_state, status_message)
                    return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

                # Fill OTP strictly in memory and clear variable immediately
                otp_input.fill(otp_code)
                del otp_code
                verify_btn = find_visible_action_button(
                    page, re.compile(r"(verify|continue|submit|confirm|next|sign\s*in|log\s*in)", re.I)
                )
                if verify_btn is not None:
                    label = sanitize_for_db(verify_btn.inner_text() or verify_btn.get_attribute("value") or "verify")
                    print(f"[AGENT] Clicking OTP verify button: {label}", flush=True)
                    verify_btn.click()
                else:
                    print("[AGENT] No verify button matched; pressing Enter on OTP field...", flush=True)
                    otp_input.press("Enter")
                lines = wait_for_authenticated_ui(page, timeout_sec=12.0)
                combined = " ".join(lines)

            elif MFA_APP_CUE_RE.search(combined):
                auth_state = "mfa_app_prompt"
                status_message = "Microsoft Authenticator approval required: " + " | ".join(lines[:4])
                send_and_log(db, run_id, wa, status_message)
                db.finish_run(run_id, page.url, auth_state, booking_state, status_message)
                return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

            # Step 3: Verify authenticated pantry state and inspect booking status
            if not is_allowed_url(page.url):
                auth_state = "unexpected_redirect"
                status_message = f"Stopped: redirected off-domain ({urlparse(page.url).netloc})."
                send_and_log(db, run_id, wa, status_message)
                db.finish_run(run_id, page.url, auth_state, booking_state, status_message)
                return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

            if AUTHENTICATED_CUE_RE.search(combined) or "/request" in urlparse(page.url).path:
                auth_state = "authenticated"
            else:
                auth_state = "unknown"
                status_message, details = capture_ui_change_observation(
                    page, auth_state, "unknown_screen", lines
                )
                send_and_log(db, run_id, wa, status_message)
                db.finish_run(run_id, page.url, auth_state, booking_state, status_message, details)
                return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}

            b_state, notices = extract_booking_status(page, lines)
            booking_date_to_save: str | None = None
            has_meals_nav = page.locator(
                'button, a, [role="button"], [role="tab"]'
            ).filter(has_text=re.compile(r"^\s*meals\s*$", re.I)).first.count() > 0
            if b_state == "already_booked":
                booking_state = "already_booked"
                booking_date_to_save = today_ist
                status_message = " | ".join(notices)
                details = {"notices": notices}
                send_and_log(db, run_id, wa, status_message)
            elif (
                b_state == "closed_opens_later"
                and (not allow_book or not has_meals_nav)
            ) or (b_state == "no_meal_cards" and not allow_book):
                booking_state = b_state
                status_message = " | ".join(notices)
                details = {"notices": notices}
                send_and_log(db, run_id, wa, status_message)
            elif allow_book:
                playbook_path = project_root / "data" / "snackify_playbook.json"
                clicked_label: str | None = None

                # If meal options aren't shown yet, try Meals tab first, then explore each safe element.
                meal_options = detect_meal_options(page)
                explored_labels: list[str] = []
                if has_meals_nav and not meal_options:
                    if click_control_by_label(page, "Meals"):
                        page.wait_for_timeout(800)
                        lines = get_visible_lines(page)
                        meal_options = detect_meal_options(page)

                if not meal_options and b_state != "open_or_ready":
                    print("[AGENT] Meal options not visible yet; exploring page elements...", flush=True)
                    meal_options, explored_labels = explore_elements_for_meal_booking(page)
                    lines = get_visible_lines(page)
                    b_state, notices = extract_booking_status(page, lines)
                    if b_state == "already_booked":
                        booking_state = "already_booked"
                        booking_date_to_save = today_ist
                        status_message = " | ".join(notices)
                        details = {"notices": notices, "explored": explored_labels}
                        send_and_log(db, run_id, wa, status_message)
                        db.finish_run(run_id, page.url, auth_state, booking_state, status_message, details, booking_date=booking_date_to_save)
                        return {"run_id": run_id, "url": page.url, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message, "whatsapp_sent": getattr(wa, "sent_messages", None)}

                chosen_meal: str | None = None
                if meal_options and not meal_query:
                    opts_lines = "\n".join(f"{i}. {opt}" for i, opt in enumerate(meal_options, 1))
                    prompt_msg = (
                        f"Snackify Meal Options ({today_ist}):\n{opts_lines}\n"
                        "Reply with the number (1/2/3) or meal name (Veg / Egg / Non-Veg) to book."
                    )
                    seen_meal_sids: set[str] = set()
                    if hasattr(wa, "list_recent_inbound"):
                        try:
                            seen_meal_sids = {m["sid"] for m in wa.list_recent_inbound() if m.get("sid")}
                        except Exception:
                            seen_meal_sids = set()
                    meal_sent_at = datetime.now(timezone.utc)
                    print("[AGENT] Sending meal options to WhatsApp and waiting for your selection...", flush=True)
                    send_and_log(db, run_id, wa, prompt_msg)
                    meal_reply = poll_whatsapp_with_event_loop(
                        page, wa, after_utc=meal_sent_at, timeout_seconds=otp_timeout_sec, seen_sids=seen_meal_sids
                    )
                    if not meal_reply:
                        booking_state = "meal_choice_timeout"
                        status_message = "Timed out waiting for meal selection on WhatsApp."
                        send_and_log(db, run_id, wa, status_message)
                        db.finish_run(run_id, page.url, auth_state, booking_state, status_message, {"options": meal_options})
                        return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}
                    db.log_whatsapp(
                        run_id=run_id,
                        direction="inbound",
                        body=meal_reply["body"],
                        twilio_sid=meal_reply.get("sid", ""),
                    )
                    chosen_meal = parse_meal_choice(meal_reply["body"], meal_options)
                    if not chosen_meal:
                        booking_state = "meal_choice_invalid"
                        status_message = f"Could not match your reply to {meal_options}. Stopped."
                        send_and_log(db, run_id, wa, status_message)
                        db.finish_run(run_id, page.url, auth_state, booking_state, status_message, {"options": meal_options})
                        return {"run_id": run_id, "auth_state": auth_state, "booking_state": booking_state, "status_message": status_message}
                elif meal_options and meal_query:
                    chosen_meal = parse_meal_choice(meal_query, meal_options) or meal_query
                elif meal_query:
                    chosen_meal = meal_query

                if chosen_meal and click_meal_option_or_card(page, chosen_meal):
                    clicked_parts = [chosen_meal]
                    confirm_candidates = page.get_by_role(
                        "button", name=re.compile(r"\b(book|confirm|reserve|submit|order)\b", re.I)
                    )
                    for idx in range(min(confirm_candidates.count(), 10)):
                        cand = confirm_candidates.nth(idx)
                        if cand.is_visible() and cand.is_enabled():
                            lbl = sanitize_for_db(cand.inner_text())
                            if not re.search(r"(order again|review order)", lbl, re.I) and lbl.lower() != chosen_meal.lower():
                                cand.click()
                                clicked_parts.append(lbl)
                                break
                    clicked_label = " -> ".join(clicked_parts)

                if not clicked_label:
                    saved_playbook = load_playbook(playbook_path)
                    if saved_playbook:
                        clicked_label = execute_playbook_steps(page, saved_playbook["steps"])

                if not clicked_label:
                    book_btn = None
                    if meal_query:
                        book_btn = page.get_by_role(
                            "button", name=re.compile(re.escape(meal_query), re.I)
                        ).first
                    if book_btn is None or book_btn.count() == 0 or not book_btn.is_visible():
                        candidates = page.get_by_role(
                            "button", name=re.compile(r"\b(book|confirm|order)\b", re.I)
                        )
                        for idx in range(min(candidates.count(), 10)):
                            cand = candidates.nth(idx)
                            if cand.is_visible() and cand.is_enabled():
                                lbl = sanitize_for_db(cand.inner_text())
                                if not re.search(r"(order again|review order)", lbl, re.I):
                                    book_btn = cand
                                    break
                    if book_btn is not None and book_btn.count() > 0 and book_btn.is_visible() and book_btn.is_enabled():
                        clicked_label = sanitize_for_db(book_btn.inner_text())
                        book_btn.click()

                if clicked_label:
                    page.wait_for_timeout(1500)
                    post_lines = get_visible_lines(page, max_lines=20)
                    booking_state = "booked_action_executed"
                    booking_date_to_save = today_ist
                    choice_display = re.sub(r"^[^\w]+|[^\w]+$", "", chosen_meal or clicked_label).strip() or clicked_label
                    confirm_note = next(
                        (ln for ln in post_lines if ALREADY_BOOKED_RE.search(ln) or re.search(r"\b(booked|confirmed)\b", ln, re.I)),
                        "",
                    )
                    status_message = f"Your meal has been booked with your preferred choice: {choice_display}"
                    if confirm_note:
                        status_message += f" ({confirm_note})"
                    details = {"clicked": clicked_label, "post_lines": post_lines[:10]}
                    if explored_labels:
                        details["explored"] = explored_labels
                    send_and_log(db, run_id, wa, status_message)
                else:
                    status_message, details = capture_ui_change_observation(
                        page, auth_state, "no_enabled_book_control", lines
                    )
                    new_pb, pb_msg = discover_and_save_playbook(
                        playbook_path=playbook_path,
                        observed_controls=details["observed_controls"],
                        aria_snapshot=details["aria_snapshot"],
                        target_meal=meal_query or "Non-Veg",
                        persist=False,
                    )
                    if new_pb:
                        steps = dict(new_pb["steps"])
                        # Multi-step support: if LLM found a navigation tab (e.g. Meals) first,
                        # click it and discover meal/book controls on the resulting screen.
                        if (
                            steps.get("meals_tab_name")
                            and not steps.get("meal_option_name")
                        ):
                            if click_control_by_label(page, steps["meals_tab_name"]):
                                page.wait_for_timeout(800)
                                step2_lines = get_visible_lines(page)
                                _, step2_details = capture_ui_change_observation(
                                    page, auth_state, "post_meals_tab", step2_lines
                                )
                                step2_pb, step2_msg = discover_and_save_playbook(
                                    playbook_path=playbook_path,
                                    observed_controls=step2_details["observed_controls"],
                                    aria_snapshot=step2_details["aria_snapshot"],
                                    target_meal=meal_query or "Non-Veg",
                                    persist=False,
                                )
                                if step2_pb:
                                    steps["meal_option_name"] = step2_pb["steps"].get("meal_option_name")
                                    steps["book_confirm_name"] = step2_pb["steps"].get("book_confirm_name")
                                    details["step2_controls"] = step2_details["observed_controls"]
                                else:
                                    pb_msg = step2_msg

                        if steps.get("meal_option_name") or steps.get("book_confirm_name"):
                            saved = save_playbook(
                                playbook_path,
                                steps=steps,
                                source="llm_auto",
                                reason=new_pb.get("reason", ""),
                            )
                            auto_clicked = execute_playbook_steps(
                                page,
                                {
                                    # Skip meals_tab_name if we already navigated into it above
                                    "meals_tab_name": None if "step2_controls" in details else steps.get("meals_tab_name"),
                                    "meal_option_name": steps.get("meal_option_name"),
                                    "book_confirm_name": steps.get("book_confirm_name"),
                                },
                            )
                            booked_step_clicked = bool(
                                auto_clicked
                                and (
                                    (steps.get("book_confirm_name") and steps["book_confirm_name"] in auto_clicked)
                                    or (not steps.get("book_confirm_name") and steps.get("meal_option_name") and steps["meal_option_name"] in auto_clicked)
                                )
                            )
                            if booked_step_clicked:
                                page.wait_for_timeout(1500)
                                post_lines = get_visible_lines(page, max_lines=20)
                                booking_state = "booked_via_auto_playbook"
                                booking_date_to_save = today_ist
                                status_message = (
                                    f"Auto-playbook updated ({auto_clicked}): "
                                    + " | ".join(post_lines[:5])
                                )
                                details["playbook"] = saved["steps"]
                                details["post_lines"] = post_lines[:10]
                                send_and_log(db, run_id, wa, status_message)
                            else:
                                booking_state = "no_enabled_book_control"
                                details["playbook_status"] = "saved_but_click_failed"
                                send_and_log(db, run_id, wa, status_message)
                        else:
                            booking_state = "no_enabled_book_control"
                            details["playbook_status"] = pb_msg
                            send_and_log(db, run_id, wa, status_message)
                    else:
                        booking_state = "no_enabled_book_control"
                        details["playbook_status"] = pb_msg
                        send_and_log(db, run_id, wa, status_message)
            else:
                booking_state = "observed_open_or_ready"
                status_message = "Snackify Status (read-only, --allow-book not set): " + " | ".join(lines[:6])
                details = {"lines": lines[:15]}
                send_and_log(db, run_id, wa, status_message)

            db.finish_run(
                run_id,
                page.url,
                auth_state,
                booking_state,
                status_message,
                details,
                booking_date=booking_date_to_save,
            )
            return {
                "run_id": run_id,
                "url": page.url,
                "auth_state": auth_state,
                "booking_state": booking_state,
                "status_message": status_message,
                "whatsapp_sent": getattr(wa, "sent_messages", None),
            }
        except Exception as exc:
            err_msg = sanitize_for_db(str(exc))
            print(f"[AGENT ERROR] {err_msg}", file=sys.stderr, flush=True)
            db.finish_run(run_id, "", auth_state, "error", err_msg)
            return {
                "run_id": run_id,
                "auth_state": auth_state,
                "booking_state": "error",
                "status_message": err_msg,
            }
        finally:
            if pause_on_stop and headed and not offline_scenario:
                print("\n[AGENT] --pause-on-stop enabled. Press Enter to close the browser...", end="", flush=True)
                try:
                    input()
                except EOFError:
                    pass
            context.close()
            browser.close()


def install_offline_routes(page: Page, scenario: str) -> None:
    """Mock Snackify multi-step auth + booking flows 100% offline."""
    state = {"step": "login"}

    def handler(route: Route, request: Any) -> None:
        url = request.url
        if not url.startswith(f"https://{ALLOWED_HOST}"):
            route.abort()
            return

        if scenario == "explore_hidden_tab":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    history.replaceState({}, '', '/request');
                    document.getElementById('app').innerHTML = `
                      <header>Applywizz Pantry</header>
                      <button type="button" id="otherTab">Coffee Menu</button>
                      <button type="button" id="nightTab">Night Shift</button>
                      <div id="content"><p>Welcome to Pantry</p></div>
                    `;
                    document.getElementById('otherTab').onclick = () => {
                      document.getElementById('content').innerHTML = '<p>Hot Beverages Only</p>';
                    };
                    document.getElementById('nightTab').onclick = () => {
                      document.getElementById('content').innerHTML = `
                        <a href="#box" id="boxLink">My Meal Box</a>
                      `;
                      document.getElementById('boxLink').onclick = (e) => {
                        e.preventDefault();
                        document.getElementById('content').innerHTML = `
                          <h2>Tomorrow's Meal</h2>
                          <button type="button" id="vegBtn"><span>🥬</span><span>Veg</span></button>
                          <button type="button" id="eggBtn"><span>🥚</span><span>Egg</span></button>
                          <button type="button" id="nonVegBtn"><span>🍗</span><span>Non-Veg</span></button>
                        `;
                        const confirm = (name) => {
                          document.getElementById('app').innerHTML = `
                            <h1>Applywizz Pantry</h1>
                            <p>Booking Confirmed: ${name}</p>
                          `;
                        };
                        document.getElementById('vegBtn').onclick = () => confirm('Veg');
                        document.getElementById('eggBtn').onclick = () => confirm('Egg');
                        document.getElementById('nonVegBtn').onclick = () => confirm('Non-Veg');
                      };
                    };
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "night_shift_veg_egg_nonveg":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    history.replaceState({}, '', '/request');
                    document.getElementById('app').innerHTML = `
                      <header>Applywizz Pantry</header>
                      <h2>Tomorrow's Meal</h2>
                      <p>Thu, 17 Dec</p>
                      <p>⏰ 3h 57m left</p>
                      <p>Book by 12 AM</p>
                      <p>Night shift: book the meal for Thu, 17 Dec between 6:00 PM and 12:00 AM, one day before.</p>
                      <button type="button" id="cardVeg"><span>🥬</span><span>Veg</span></button>
                      <button type="button" id="cardEgg"><span>🥚</span><span>Egg</span></button>
                      <button type="button" id="cardNonVeg"><span>🍗</span><span>Non-Veg</span></button>
                      <button type="button" id="bookBtn">Book Meal</button>
                    `;
                    let chosen = '';
                    document.getElementById('cardVeg').onclick = () => { chosen = 'Veg'; };
                    document.getElementById('cardEgg').onclick = () => { chosen = 'Egg'; };
                    document.getElementById('cardNonVeg').onclick = () => { chosen = 'Non-Veg'; };
                    document.getElementById('bookBtn').onclick = () => {
                      document.getElementById('app').innerHTML = `
                        <h1>Applywizz Pantry</h1>
                        <p>Booking Confirmed: ${chosen || 'None'} for Thu, 17 Dec</p>
                      `;
                    };
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "multi_step_meals_tab":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    history.replaceState({}, '', '/request');
                    document.getElementById('app').innerHTML = `
                      <header>Applywizz Pantry</header>
                      <button type="button" id="mealsTab">Meals</button>
                      <button type="button">Operations</button>
                      <p>Loading cafeteria…</p>
                    `;
                    setTimeout(() => {
                      document.getElementById('app').innerHTML = `
                        <header>Applywizz Pantry</header>
                        <button type="button" id="mealsTab">Meals</button>
                        <button type="button">Operations</button>
                        <button type="button">Account menu</button>
                        <h2>COFFEE CAFE DAY MENU</h2>
                        <p>Tomorrow's Meal</p>
                        <button type="button">Add / Order Again</button>
                        <button type="button">1 Review Order</button>
                      `;
                      document.getElementById('mealsTab').onclick = () => {
                        document.getElementById('app').innerHTML = `
                          <header>Applywizz Pantry</header>
                          <button type="button" id="mealsTab">Meals</button>
                          <h2>Tomorrow's Meal Selection</h2>
                          <button type="button" id="vegBtn">Veg Thali</button>
                          <button type="button" id="nonVegBtn">Non-Veg Chicken Bowl</button>
                          <button type="button" id="reserveBtn">Reserve Selected Meal</button>
                        `;
                        let chosen = '';
                        document.getElementById('vegBtn').onclick = () => { chosen = 'Veg Thali'; };
                        document.getElementById('nonVegBtn').onclick = () => { chosen = 'Non-Veg Chicken Bowl'; };
                        document.getElementById('reserveBtn').onclick = () => {
                          document.getElementById('app').innerHTML = `
                            <h1>Applywizz Pantry</h1>
                            <p>Booking Confirmed: ${chosen || 'Meal'}</p>
                          `;
                        };
                      };
                    }, 1200);
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "changed_ui_stranger":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    document.getElementById('app').innerHTML = `
                      <h1>ApplyWizz Pantry</h1>
                      <button type="button">Account menu</button>
                      <h2>Evening Pantry Selection</h2>
                      <button type="button" id="dishVeg">Garden Salad Platter (Plant-Based)</button>
                      <button type="button" id="dishNonVeg">Grilled Chicken Bowl (Poultry)</button>
                      <button type="button" id="reserveBtn">Reserve Selected Dish</button>
                    `;
                    let chosen = '';
                    document.getElementById('dishVeg').onclick = () => { chosen = 'Plant-Based'; };
                    document.getElementById('dishNonVeg').onclick = () => { chosen = 'Poultry'; };
                    document.getElementById('reserveBtn').onclick = () => {
                      document.getElementById('app').innerHTML = `
                        <h1>ApplyWizz Pantry</h1>
                        <p>Reservation Confirmed: ${chosen || 'Dish'}</p>
                      `;
                    };
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "otp_then_already_booked":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    document.getElementById('app').innerHTML = `
                      <h1>ApplyWizz Pantry</h1>
                      <button type="button">Account menu</button>
                      <p>Your meal has been booked for today.</p>
                    `;
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "otp_then_closed_6pm":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <p>for ajithchandranimmala@applywizz.ai</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    document.getElementById('app').innerHTML = `
                      <h1>ApplyWizz Pantry</h1>
                      <button type="button">Account menu</button>
                      <h2>Tomorrow's Meal</h2>
                      <p>Thu, 17 Dec</p>
                      <p>Opens at 6 PM IST</p>
                      <p>Night shift: book the meal for Thu, 17 Dec between 6:00 PM and 12:00 AM, one day before.</p>
                      <p>Night booking opens at 6:00 PM IST</p>
                    `;
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "otp_then_book_open":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Enter verification code</h1>
                  <input type="text" maxlength="6" inputmode="numeric" id="otpInput" />
                  <button type="button" id="verifyBtn">Verify</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    document.getElementById('app').innerHTML = `
                      <h1>ApplyWizz Pantry</h1>
                      <button type="button">Account menu</button>
                      <h2>Tomorrow's Meal</h2>
                      <button type="button" id="bookBtn">Book Meal</button>
                    `;
                    document.getElementById('bookBtn').onclick = () => {
                      document.getElementById('app').innerHTML = `
                        <h1>ApplyWizz Pantry</h1>
                        <p>Booking Confirmed for Thu, 17 Dec</p>
                      `;
                    };
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "otp_then_already_booked":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    document.getElementById('app').innerHTML = `
                      <h1>ApplyWizz Pantry</h1>
                      <button type="button">Account menu</button>
                      <p>Your meal has been booked for today.</p>
                    `;
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "explore_hidden_tab":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    history.replaceState({}, '', '/request');
                    document.getElementById('app').innerHTML = `
                      <header>Applywizz Pantry</header>
                      <button type="button" id="otherTab">Coffee Menu</button>
                      <button type="button" id="nightTab">Night Shift</button>
                      <div id="content"><p>Welcome to Pantry</p></div>
                    `;
                    document.getElementById('otherTab').onclick = () => {
                      document.getElementById('content').innerHTML = '<p>Hot Beverages Only</p>';
                    };
                    document.getElementById('nightTab').onclick = () => {
                      document.getElementById('content').innerHTML = `
                        <a href="#box" id="boxLink">My Meal Box</a>
                      `;
                      document.getElementById('boxLink').onclick = (e) => {
                        e.preventDefault();
                        document.getElementById('content').innerHTML = `
                          <h2>Tomorrow's Meal</h2>
                          <button type="button" id="vegBtn"><span>🥬</span><span>Veg</span></button>
                          <button type="button" id="eggBtn"><span>🥚</span><span>Egg</span></button>
                          <button type="button" id="nonVegBtn"><span>🍗</span><span>Non-Veg</span></button>
                        `;
                        const confirm = (name) => {
                          document.getElementById('app').innerHTML = `
                            <h1>Applywizz Pantry</h1>
                            <p>Booking Confirmed: ${name}</p>
                          `;
                        };
                        document.getElementById('vegBtn').onclick = () => confirm('Veg');
                        document.getElementById('eggBtn').onclick = () => confirm('Egg');
                        document.getElementById('nonVegBtn').onclick = () => confirm('Non-Veg');
                      };
                    };
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "night_shift_veg_egg_nonveg":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    history.replaceState({}, '', '/request');
                    document.getElementById('app').innerHTML = `
                      <header>Applywizz Pantry</header>
                      <h2>Tomorrow's Meal</h2>
                      <p>Thu, 17 Dec</p>
                      <p>⏰ 3h 57m left</p>
                      <p>Book by 12 AM</p>
                      <p>Night shift: book the meal for Thu, 17 Dec between 6:00 PM and 12:00 AM, one day before.</p>
                      <button type="button" id="cardVeg"><span>🥬</span><span>Veg</span></button>
                      <button type="button" id="cardEgg"><span>🥚</span><span>Egg</span></button>
                      <button type="button" id="cardNonVeg"><span>🍗</span><span>Non-Veg</span></button>
                      <button type="button" id="bookBtn">Book Meal</button>
                    `;
                    let chosen = '';
                    document.getElementById('cardVeg').onclick = () => { chosen = 'Veg'; };
                    document.getElementById('cardEgg').onclick = () => { chosen = 'Egg'; };
                    document.getElementById('cardNonVeg').onclick = () => { chosen = 'Non-Veg'; };
                    document.getElementById('bookBtn').onclick = () => {
                      document.getElementById('app').innerHTML = `
                        <h1>Applywizz Pantry</h1>
                        <p>Booking Confirmed: ${chosen || 'None'} for Thu, 17 Dec</p>
                      `;
                    };
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "multi_step_meals_tab":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    history.replaceState({}, '', '/request');
                    document.getElementById('app').innerHTML = `
                      <header>Applywizz Pantry</header>
                      <button type="button" id="mealsTab">Meals</button>
                      <button type="button">Operations</button>
                      <p>Loading cafeteria…</p>
                    `;
                    setTimeout(() => {
                      document.getElementById('app').innerHTML = `
                        <header>Applywizz Pantry</header>
                        <button type="button" id="mealsTab">Meals</button>
                        <button type="button">Operations</button>
                        <button type="button">Account menu</button>
                        <h2>COFFEE CAFE DAY MENU</h2>
                        <p>Tomorrow's Meal</p>
                        <button type="button">Add / Order Again</button>
                        <button type="button">1 Review Order</button>
                      `;
                      document.getElementById('mealsTab').onclick = () => {
                        document.getElementById('app').innerHTML = `
                          <header>Applywizz Pantry</header>
                          <button type="button" id="mealsTab">Meals</button>
                          <h2>Tomorrow's Meal Selection</h2>
                          <button type="button" id="vegBtn">Veg Thali</button>
                          <button type="button" id="nonVegBtn">Non-Veg Chicken Bowl</button>
                          <button type="button" id="reserveBtn">Reserve Selected Meal</button>
                        `;
                        let chosen = '';
                        document.getElementById('vegBtn').onclick = () => { chosen = 'Veg Thali'; };
                        document.getElementById('nonVegBtn').onclick = () => { chosen = 'Non-Veg Chicken Bowl'; };
                        document.getElementById('reserveBtn').onclick = () => {
                          document.getElementById('app').innerHTML = `
                            <h1>Applywizz Pantry</h1>
                            <p>Booking Confirmed: ${chosen || 'Meal'}</p>
                          `;
                        };
                      };
                    }, 1200);
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        if scenario == "changed_ui_stranger":
            html = """<!doctype html><html><head><title>ApplyWizz Pantry</title></head><body>
            <main id="app">
              <h1>Sign in to Snackify</h1>
              <input type="email" placeholder="Enter your email" id="emailInput" />
              <button type="button" id="contBtn">Continue →</button>
            </main>
            <script>
              document.getElementById('contBtn').onclick = () => {
                document.getElementById('app').innerHTML = `
                  <h1>Welcome back</h1>
                  <p>Enter the 6-digit code from Microsoft Authenticator</p>
                  <input type="text" placeholder="000000" id="otpInput" />
                  <button type="button" id="verifyBtn">Sign in →</button>
                `;
                document.getElementById('verifyBtn').onclick = () => {
                  if (/^\\d{6}$/.test(document.getElementById('otpInput').value)) {
                    document.getElementById('app').innerHTML = `
                      <h1>ApplyWizz Pantry</h1>
                      <button type="button">Account menu</button>
                      <h2>Evening Pantry Selection</h2>
                      <button type="button" id="dishVeg">Garden Salad Platter (Plant-Based)</button>
                      <button type="button" id="dishNonVeg">Grilled Chicken Bowl (Poultry)</button>
                      <button type="button" id="reserveBtn">Reserve Selected Dish</button>
                    `;
                    let chosen = '';
                    document.getElementById('dishVeg').onclick = () => { chosen = 'Plant-Based'; };
                    document.getElementById('dishNonVeg').onclick = () => { chosen = 'Poultry'; };
                    document.getElementById('reserveBtn').onclick = () => {
                      document.getElementById('app').innerHTML = `
                        <h1>ApplyWizz Pantry</h1>
                        <p>Reservation Confirmed: ${chosen || 'Dish'}</p>
                      `;
                    };
                  }
                };
              };
            </script></body></html>"""
            route.fulfill(status=200, content_type="text/html", body=html)
            return

        route.abort()

    page.route("**/*", handler)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Headed Snackify agent with Twilio WhatsApp OTP relay and SQLite logging."
    )
    parser.add_argument(
        "--email",
        default="",
        help="Email address to enter on Snackify (defaults to SNACKIFY_EMAIL in .env)",
    )
    parser.add_argument(
        "--allow-book",
        action="store_true",
        help="Allow clicking an enabled Book/Confirm button when booking is open",
    )
    parser.add_argument(
        "--meal-query",
        default="",
        help="Optional meal button label substring to match when booking",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run headless instead of headed Chromium",
    )
    parser.add_argument(
        "--otp-timeout-sec",
        type=int,
        default=180,
        help="Seconds to wait for WhatsApp 6-digit OTP reply (default: 180)",
    )
    parser.add_argument(
        "--pause-on-stop",
        action="store_true",
        help="Keep the headed browser open until you press Enter before closing",
    )
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="Enforce IST Mon-Fri schedule (Mon=Veg, Tue-Fri=Non-Veg, Sat/Sun=skip, skip if already booked today)",
    )
    parser.add_argument(
        "--offline-test",
        choices=["otp_then_closed_6pm", "otp_then_book_open", "otp_then_already_booked", "changed_ui_stranger", "multi_step_meals_tab", "night_shift_veg_egg_nonveg", "explore_hidden_tab"],
        default="",
        help="Run an offline end-to-end simulation without accessing live Snackify or Twilio",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    project_root = Path(".").resolve()
    load_env_file(project_root / ".env")
    email = args.email or os.environ.get("SNACKIFY_EMAIL", "ajithchandranimmala@applywizz.ai")

    result = run_agent(
        email=email,
        allow_book=args.allow_book,
        meal_query=args.meal_query,
        headed=not args.headless,
        otp_timeout_sec=args.otp_timeout_sec,
        pause_on_stop=args.pause_on_stop,
        scheduled=args.scheduled,
        offline_scenario=args.offline_test,
        project_root=project_root,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
