"""Twilio WhatsApp REST client using Python standard library (zero extra deps)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from env_crypto import decrypt_env_to_text

SIX_DIGIT_RE = re.compile(r"\b(\d{6})\b")


def _parse_env_text(content: str) -> None:
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_env_file(env_path: Path) -> None:
    """Load env vars from encrypted .env.enc (in memory) or fallback to .env."""
    enc_path = env_path.with_name(f"{env_path.name}.enc")
    if enc_path.exists():
        _parse_env_text(decrypt_env_to_text(enc_path))
        return
    if env_path.exists():
        _parse_env_text(env_path.read_text(encoding="utf-8"))


def extract_six_digit_code(text: str | None) -> str | None:
    """Extract a 6-digit verification code from a WhatsApp message."""
    if not text:
        return None
    match = SIX_DIGIT_RE.search(text.strip())
    return match.group(1) if match else None


@dataclass(frozen=True)
class TwilioConfig:
    account_sid: str
    auth_token: str
    whatsapp_from: str
    user_whatsapp_to: str

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "TwilioConfig":
        if env_path is not None:
            load_env_file(env_path)
        missing = [
            k
            for k in (
                "TWILIO_ACCOUNT_SID",
                "TWILIO_AUTH_TOKEN",
                "TWILIO_WHATSAPP_FROM",
                "USER_WHATSAPP_TO",
            )
            if not os.environ.get(k)
        ]
        if missing:
            raise ValueError(
                f"Missing required Twilio environment variables: {', '.join(missing)}"
            )
        return cls(
            account_sid=os.environ["TWILIO_ACCOUNT_SID"].strip(),
            auth_token=os.environ["TWILIO_AUTH_TOKEN"].strip(),
            whatsapp_from=os.environ["TWILIO_WHATSAPP_FROM"].replace(" ", ""),
            user_whatsapp_to=os.environ["USER_WHATSAPP_TO"].replace(" ", ""),
        )


class TwilioWhatsAppClient:
    """Minimal, dependency-free Twilio WhatsApp API client."""

    def __init__(self, config: TwilioConfig) -> None:
        self.config = config
        creds = f"{config.account_sid}:{config.auth_token}".encode("utf-8")
        self._auth_header = "Basic " + base64.b64encode(creds).decode("ascii")
        self._base_url = (
            f"https://api.twilio.com/2010-04-01/Accounts/{config.account_sid}/Messages.json"
        )

    def send_message(self, body: str) -> str:
        """Send an outbound WhatsApp message and return the Twilio message SID."""
        payload = urlencode(
            {
                "From": self.config.whatsapp_from,
                "To": self.config.user_whatsapp_to,
                "Body": body,
            }
        ).encode("utf-8")
        req = Request(
            self._base_url,
            data=payload,
            method="POST",
            headers={
                "Authorization": self._auth_header,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            with urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return str(data.get("sid", ""))
        except HTTPError as exc:
            detail = ""
            try:
                err_json = json.loads(exc.read().decode("utf-8"))
                detail = f" (code={err_json.get('code')}: {err_json.get('message')})"
            except Exception:
                pass
            raise RuntimeError(f"Twilio send failed with HTTP {exc.code}{detail}") from None
        except URLError as exc:
            raise RuntimeError(f"Twilio send network error: {exc.reason}") from None

    def list_recent_inbound(self, page_size: int = 10) -> list[dict[str, str]]:
        """Fetch recent inbound WhatsApp messages from the configured user."""
        query = urlencode(
            {
                "From": self.config.user_whatsapp_to,
                "To": self.config.whatsapp_from,
                "PageSize": str(page_size),
            }
        )
        req = Request(
            f"{self._base_url}?{query}",
            method="GET",
            headers={"Authorization": self._auth_header},
        )
        try:
            with urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            detail = ""
            try:
                err_json = json.loads(exc.read().decode("utf-8"))
                detail = f" (code={err_json.get('code')}: {err_json.get('message')})"
            except Exception:
                pass
            raise RuntimeError(f"Twilio poll failed with HTTP {exc.code}{detail}") from None
        except URLError as exc:
            raise RuntimeError(f"Twilio poll network error: {exc.reason}") from None

        messages: list[dict[str, str]] = []
        for msg in data.get("messages", []):
            if str(msg.get("direction", "")).startswith("inbound"):
                messages.append(
                    {
                        "sid": str(msg.get("sid", "")),
                        "body": str(msg.get("body", "")),
                        "date_created": str(msg.get("date_created", "")),
                    }
                )
        return messages

    def poll_for_reply(
        self,
        after_utc: datetime,
        timeout_seconds: int = 180,
        poll_interval: float = 2.0,
        seen_sids: set[str] | None = None,
    ) -> dict[str, str] | None:
        """Poll Twilio until a new inbound WhatsApp reply arrives or timeout expires."""
        seen = seen_sids if seen_sids is not None else set()
        cutoff = after_utc - timedelta(seconds=10)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            for msg in self.list_recent_inbound():
                sid = msg["sid"]
                if not sid or sid in seen:
                    continue
                try:
                    msg_dt = parsedate_to_datetime(msg["date_created"])
                    if msg_dt.tzinfo is None:
                        msg_dt = msg_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    msg_dt = datetime.now(timezone.utc)
                if msg_dt >= cutoff:
                    seen.add(sid)
                    return msg
            time.sleep(poll_interval)
        return None
