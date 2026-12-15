# Snackify Playbook — Project Rules

## Experiment Scope & Mode
- This project is a **supervised browser automation experiment**.
- **Approved website:** `snackify.applywizz.ai` only. Do not navigate to or automate unapproved domains.
- **Authorized Phase 3 Workflow:** Headed end-to-end automation is authorized for:
  1. Entering the user's email and clicking `Continue`.
  2. Requesting the 6-digit verification code via Twilio WhatsApp, polling for the user's reply, and entering it in memory.
  3. Inspecting meal/booking availability, recording sanitized status in the local SQLite database, sending status updates via Twilio WhatsApp, and booking a meal only when explicitly invoked with booking enabled (`--allow-book`).
- `observe.py` remains strictly read-only.

## Authentication, MFA & Secrets Hygiene
- **Never** bypass CAPTCHAs, anti-bot gates, or security controls.
- **Never** log, store, print, or persist passwords, 6-digit OTPs, cookies, access tokens, or plaintext `.env` credentials to disk or the local database.
- OTP codes (whether from WhatsApp or computed in memory from `TOTP_SECRET`) must remain strictly in memory for immediate form entry and must be redacted from all logs and DB records.
- Store Twilio credentials, `TOTP_SECRET`, and user identifiers only in `.env.enc` (Windows DPAPI encrypted) or gitignored `.env`.

## Disk & State Hygiene
- **Never** save screenshots or authentication/session state (storage state, cookies, user-data profiles) to disk.
- Any screenshot captured in Playwright must remain strictly in-memory as a buffer.

## Evidence & Execution Discipline
- **Never** assume unverified selectors—use resilient semantic locators and stop/notify via WhatsApp whenever a page state is unexpected, ambiguous, or gated by an unhandled challenge.
- Every reported status and WhatsApp message must reflect actual observed browser text.
