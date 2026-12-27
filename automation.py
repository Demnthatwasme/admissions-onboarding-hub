import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from typing import Any

import httpx


def get_webhook_secret() -> str:
    return os.getenv("WEBHOOK_SECRET", "dev-webhook-secret")


def is_signature_required() -> bool:
    return os.getenv("ENFORCE_WEBHOOK_SIGNATURE", "true").strip().lower() not in {
        "0",
        "false",
        "no",
    }


def sign_payload(raw_body: bytes, secret: str | None = None) -> str:
    """Return HMAC-SHA256 hex digest with standard 'sha256=' prefix."""
    key = (secret if secret is not None else get_webhook_secret()).encode("utf-8")
    digest = hmac.new(key, raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str | None = None,
) -> bool:
    """Constant-time verification against 'sha256=<hex>' or raw '<hex>'."""
    if not signature_header:
        return False

    provided = signature_header.strip()
    if provided.startswith("sha256="):
        provided = provided.split("=", 1)[1].strip()

    expected = sign_payload(raw_body, secret).split("=", 1)[1]
    return hmac.compare_digest(provided.lower(), expected.lower())


def dispatch_outbound_webhook(
    event_type: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: float = 3.0,
) -> tuple[bool, str]:
    """
    Send lifecycle events to n8n / Make.com / Zapier / Slack / Discord.

    Never raises: returns (ok, message) so downstream automation outages do not
    roll back committed admissions or payment records.
    """
    url = os.getenv("OUTBOUND_WEBHOOK_URL", "").strip()
    envelope = {
        "event": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": payload,
    }

    if not url:
        return True, f"Dry-run dispatch for '{event_type}' (OUTBOUND_WEBHOOK_URL not set)"

    raw_body = json.dumps(envelope).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Admissions-Event": event_type,
        "X-Webhook-Signature": sign_payload(raw_body),
    }

    try:
        response = httpx.post(
            url,
            content=raw_body,
            headers=headers,
            timeout=timeout_seconds,
        )
        if 200 <= response.status_code < 300:
            return True, f"Delivered '{event_type}' webhook (HTTP {response.status_code})"
        return (
            False,
            f"Outbound webhook '{event_type}' returned HTTP {response.status_code}",
        )
    except httpx.HTTPError as exc:
        return False, f"Outbound webhook '{event_type}' failed: {exc}"
