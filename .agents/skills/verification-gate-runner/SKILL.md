---
name: verification-gate-runner
description: >-
  Runs Snackify compile, AST safety, SQLite isolation, observer, and offline
  Playwright end-to-end verification gates after code changes. Use before
  reporting any fix or feature complete in Snackify-Playbook.
---

# Verification Gate Runner (Snackify)

Run these checks after editing `src/` or `.agents/skills/snackify-browser-observer/scripts/observe.py`:

## 1. Syntax & Read-Only Observer AST Guard
```powershell
python -m py_compile src/env_crypto.py src/local_db.py src/playbook_manager.py src/twilio_client.py src/snackify_agent.py .agents/skills/snackify-browser-observer/scripts/observe.py
```
Verify `observe.py` contains zero mutating Playwright calls (`click`, `fill`, `press`, `screenshot`, `storage_state`, etc.) using the AST check in `scripts/precheck/precheck.config.json`.

## 2. Offline End-to-End Playwright Suite
Run offline scenarios (all intercepted locally via `install_offline_routes`, never touching live Snackify or Twilio):
```powershell
python src/snackify_agent.py --offline-test otp_then_closed_6pm
python src/snackify_agent.py --offline-test otp_then_book_open --allow-book
python src/snackify_agent.py --offline-test otp_then_already_booked
python src/snackify_agent.py --offline-test night_shift_veg_egg_nonveg --allow-book
python src/snackify_agent.py --offline-test explore_hidden_tab --allow-book
python .agents/skills/snackify-browser-observer/scripts/observe.py --offline-test-suite
```

## 3. SQLite Offline Isolation Check
Confirm `LocalDB.is_booked_for_date(today_ist)` ignores `mode LIKE 'offline:%'` rows so offline tests never block live `--scheduled` runs.
