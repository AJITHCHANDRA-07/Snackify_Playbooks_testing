---
name: browser-lifecycle-hardening
description: >-
  Enforces safe Playwright browser lifecycle, SPA hydration waits, emoji/card
  locator resilience, bounded element exploration, and zero-disk-state hygiene
  on snackify.applywizz.ai. Use when modifying Playwright navigation, selectors,
  wait loops, or UI exploration in src/snackify_agent.py or observe.py.
---

# Browser Lifecycle Hardening (Snackify)

## Core Guardrails
1. **Approved Domain Only**: Verify `is_allowed_url(page.url)` (`https://snackify.applywizz.ai`) before and after every navigation or click. Stop immediately on off-domain redirects or CAPTCHA/anti-bot cues (`CAPTCHA_CUE_RE`).
2. **Zero Disk State & Screenshots**: Never save screenshots, cookies, `storage_state`, or persistent browser profiles to disk. Any Playwright screenshot must remain strictly an in-memory buffer. Always close `context` and `browser` in a `finally` block.
3. **Wait Past SPA Loading States**: Never return from `wait_for_authenticated_ui()` while `LOADING_CUE_RE` (e.g. `"Loading cafeteria…"`) is still visible on the page.

## Resilient Locators & Bounded Exploration
- **Emoji & Split-Span Buttons**: Snackify buttons often render emojis in separate spans (`<span>🥚</span><span>Egg</span>`).
  - Use `\s+` between tokens in `click_control_by_label()` and fall back to Playwright `get_by_role(...)`.
  - Strip leading/trailing emojis before applying `\b...\b` in `click_meal_option_or_card()`, and guard `"Veg"` against matching `"Non-Veg"`.
- **Safe Element Exploration**: When meal options are not visible on `/request`, use `explore_elements_for_meal_booking()` with `FORBIDDEN_EXPLORE_RE` (never click `Cancel`, `Delete`, `Remove`, `Logout`, `Account menu`, `Order Again`, `Review Order`, `Skip`, `Operations`, or external links) and cap at `max_steps=25`.
