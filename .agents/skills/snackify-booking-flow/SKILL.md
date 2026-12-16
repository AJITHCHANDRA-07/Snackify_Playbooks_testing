---
name: snackify-booking-flow
description: >-
  Documents and enforces Snackify's end-to-end meal booking flow: Twilio
  WhatsApp 6-digit OTP relay, interactive Veg/Egg/Non-Veg selection, 2-step
  LLM playbook discovery, IST schedule rules, and SQLite sanitization. Use when
  updating booking logic, WhatsApp prompts, or playbook discovery.
---

# Snackify Booking Flow

## End-to-End Sequence
1. **IST Schedule (`--scheduled`)**: `Mon=Veg`, `Tue-Fri=Non-Veg`, `Sat/Sun=skip`. `LocalDB.is_booked_for_date()` checks only live runs (`mode NOT LIKE 'offline:%'`).
2. **Auth & OTP**: Fill email -> click Continue -> request 6-digit OTP on WhatsApp -> poll Twilio in background thread (`poll_whatsapp_with_event_loop`) -> enter OTP in memory and `del otp_code` immediately. Never log or store OTPs/secrets.
3. **Status Check**: Run `extract_booking_status()` after `wait_for_authenticated_ui()`. Return early on `already_booked` before any exploration or booking. Do not treat open night-shift instructions (`"Night shift: book the meal ... between ..."`) as closed.
4. **Interactive Meal Selection**:
   - Detect visible `Veg` / `Egg` / `Non-Veg` options via `detect_meal_options()`.
   - When `--meal-query` is empty, send numbered options to WhatsApp, parse the user's reply via `parse_meal_choice()`, click the card/button, and click any enabled `Book`/`Confirm`/`Reserve` button.
   - Confirm on WhatsApp with `"Your meal has been booked with your preferred choice: <choice>"`.
5. **LLM Playbook Fallback**: `discover_and_save_playbook()` supports 2-step discovery (`meals_tab_name` -> re-observe -> `meal_option_name` + `book_confirm_name`) and blocks forbidden labels (`FORBIDDEN_PLAYBOOK_LABEL_RE`, including `Order Again` and `Review Order`).
