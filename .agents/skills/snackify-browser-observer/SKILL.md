---
name: snackify-browser-observer
description: >-
  A reusable skill for observing Snackify website structure, identifying visible
  meal options, collecting DOM and accessibility evidence, and documenting
  workflow states without performing transactional actions.
---

# Snackify Browser Observer

Read-only browser observation runbook for `snackify.applywizz.ai` using local Python Playwright via `run_command`.

## 1. When to Activate
Activate this skill when the user asks to:
- Inspect or document the structure, layout, or workflow states of `snackify.applywizz.ai`.
- Identify visible meal options, labels, headings, or interactive controls on Snackify.
- Collect DOM or accessibility evidence without performing any booking or state-changing action.

## 2. Read-Only Responsibilities
- **Observe only:** Read URLs, titles, headings, visible text, DOM structure, and accessibility trees.
- **Zero mutations:** Never click `Book`, `Confirm`, `Submit`, `Cancel`, or any transactional/form-submission control.
- **No assumptions:** Report only what is directly observed in browser output. Do not guess selectors, labels, or hidden states.

## 3. Browser Initialization Requirements
Execute Playwright using the local Python installation (`python`) via `run_command` and [observe.py](./scripts/observe.py):
- Launch Chromium with `playwright.sync_api.sync_playwright` (headless by default, or headed with `--headed` / `--supervised`).
- Use an isolated, ephemeral context: `context = browser.new_context()` (never load an existing authenticated browser profile or save storage state to disk).
- Restrict navigation to `https://snackify.applywizz.ai/` (or explicitly approved subpaths such as `https://snackify.applywizz.ai/request`).
- Never write screenshots, traces, or session data to local disk. If a screenshot is ever needed in memory, keep it strictly as an in-memory buffer.
- Always close `context` and `browser` cleanly in a `finally` block.

## 4. Inspecting DOM and Accessibility Information
Collect evidence directly from the live page after load/stabilization:
- **Page identity:** `page.url` and `page.title()`.
- **Accessibility tree:** `page.locator("body").aria_snapshot()` (or `page.aria_snapshot()` / role and name queries) to inspect semantic roles, accessible names, headings, and interactive controls.
- **DOM inspection:** `page.content()` or targeted `page.locator(...).evaluate_all(...)` / `inner_text()` calls to verify actual tag names, attributes, and text without mutating the page.

## 5. Identifying Visible Page Elements
- Filter strictly for **visible** elements (e.g., `locator.is_visible()` / `:visible`) so hidden templates or off-screen placeholders are not misreported as active UI.
- Record each relevant element's:
  - Semantic role and tag name
  - Exact visible text / accessible name / label
  - Enabled/disabled state (`is_disabled()`)
- Classify interactive controls clearly (e.g., navigation/filter vs. restricted transactional controls like `Book`/`Confirm`/`Submit`/`Cancel`) without clicking restricted controls.

## 6. Collecting Structured Observations
Output observations as structured JSON to `stdout`. Screenshots must **NEVER** be saved to disk; observation JSON and Markdown reports may be saved to disk (`observations/` and `reports/`) only when explicitly approved via `--save-output`. Include:
- `timestamp` (UTC/ISO-8601)
- `url`, `title`, and `loading_state`
- `auth_state` (`login_page`, `continue_page`, `password_page`, `mfa_prompt`, `loading`, `authenticated`, `unexpected_redirect`, or `unknown`)
- `stopped_reason`
- `headings` (ordered list of visible headings)
- `visible_meal_options` (exact observed text/labels and availability indicators)
- `interactive_controls` (role, label, disabled state, and whether restricted)
- `aria_snapshot`
- `errors_or_ambiguities` (sanitized console/page errors or unclear states—never include credentials, tokens, cookies, emails, or personal information)

**Positive Authentication Evidence Rule:** Never classify a page as `authenticated` merely because visible text or controls exist. Require positive authenticated-page evidence (e.g., reaching `https://snackify.applywizz.ai/request` with `readyState == "complete"`, visible content, and no login/continue/password/MFA cues). Treat ambiguous states as `unknown`.

## 7. Handling Authentication and MFA Safely (Supervised Mode)
User-reported workflow (treat as expected behavior, never assume selectors): initial URL `https://snackify.applywizz.ai/`, clicking `Continue` retains the same URL, and successful login navigates to `https://snackify.applywizz.ai/request`.
- If a login screen (`login_page`, `continue_page`, `password_page`) or **Microsoft Authenticator** MFA challenge (`mfa_prompt`) is detected:
  1. **Stop** automated inspection immediately and do not capture authentication form values.
  2. **Do not** attempt to bypass login/MFA or automate credential/MFA inputs.
  3. **Do not** collect, log, or inspect passwords, OTPs, MFA secrets, cookies, or access tokens.
  4. In `--supervised` headed mode, keep the browser session open so the human operator can complete authentication manually, and resume read-only observation only after explicit human acknowledgement and re-validation of the approved URL.
  5. In non-supervised mode, close the browser cleanly and report the detected `auth_state`.

## 8. Handling Unexpected Page States
- Stop immediately and close the browser cleanly if you encounter:
  - Unexpected redirects or unapproved domains
  - HTTP 4xx/5xx error pages or blank/unrendered shells
  - Ambiguous modals, overlays, or conflicting labels
  - Any state where continuing could risk a transactional action
- Do not retry blindly or click through unknown dialogs.

## 9. Reporting Findings
- Summarize findings using **only** directly observed evidence from the Playwright run.
- State the exact `url`, `title`, `auth_state`, visible meal options, and observed interactive controls.
- Sanitize all browser errors and diagnostic output before reporting so credentials, tokens, cookies, and personal information are never exposed.
- Explicitly note any blocked states (e.g., login/MFA gates), ambiguities, or unverified areas.
