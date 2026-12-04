"""Signup alerts, welcome emails, and the daily signup digest.

Clerk delivers ``user.created`` webhooks through Svix. The receiver verifies
the Svix signature with ``CLERK_WEBHOOK_SECRET``, then:

1. records the signup in the encrypted signup store (``SIGNUP_DB_SECRET``),
2. emails the operator (``SIGNUP_ALERT_TO``) through the Resend API,
3. sends the new user a welcome email when ``USER_EMAIL_FROM`` names a sender
   on a domain verified in Resend (otherwise the welcome is skipped).

``build_digest`` and ``send_digest`` produce the daily summary of signups,
activations, free-tier thresholds and upgrade clicks for the operator.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from src import signup_store
from src.free_tier import (
    allowance_credits,
    allowance_label,
    credit_usage_sentence,
    grant_key_for_email,
)
from src.observability import fingerprint, get_global_store, record_usage_event

logger = logging.getLogger(__name__)

SIGNATURE_TOLERANCE_SECONDS = 300
MAX_BODY_BYTES = 64 * 1024
RESEND_ENDPOINT = "https://api.resend.com/emails"
DEFAULT_FROM = "Blocksize signups <onboarding@resend.dev>"
PUBLIC_BASE = "https://mcp.blocksize.info"
TERMS_URL = "https://blocksize.info/terms-conditions-data/"
_SEEN_MESSAGE_IDS: dict[str, float] = {}


class SignupAlertError(Exception):
    def __init__(self, error: str, status: int = 400):
        super().__init__(error)
        self.error = error
        self.status = status


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def configured() -> bool:
    return bool(os.environ.get("CLERK_WEBHOOK_SECRET", "").strip()) and email_configured()


def email_configured() -> bool:
    return bool(os.environ.get("RESEND_API_KEY", "").strip())


def alert_recipient() -> str:
    return os.environ.get("SIGNUP_ALERT_TO", "jf@blocksize-capital.com").strip()


def user_reply_to() -> str:
    """Where users' replies to lifecycle emails go: a shared inbox, not the operator's own address."""
    return os.environ.get("USER_EMAIL_REPLY_TO", "connect@blocksize-capital.com").strip()


def user_email_sender() -> str:
    """Sender for emails to users; empty means user emails are off."""
    return os.environ.get("USER_EMAIL_FROM", "").strip()


def digest_hour_utc() -> int:
    try:
        return max(0, min(23, int(os.environ.get("SIGNUP_DIGEST_HOUR_UTC", "7"))))
    except ValueError:
        return 7


# ---------------------------------------------------------------------------
# Svix verification
# ---------------------------------------------------------------------------


def _secret_bytes() -> bytes:
    raw = os.environ.get("CLERK_WEBHOOK_SECRET", "").strip()
    if raw.startswith("whsec_"):
        raw = raw[len("whsec_") :]
    try:
        return base64.b64decode(raw + "=" * (-len(raw) % 4))
    except (ValueError, TypeError) as exc:
        raise SignupAlertError("webhook_secret_invalid", 500) from exc


def verify_svix(headers: dict[str, str], body: bytes, *, now: float | None = None) -> str:
    """Return the Svix message id after verifying the signature; raise otherwise."""
    lower = {k.lower(): v for k, v in headers.items()}
    msg_id = lower.get("svix-id", "").strip()
    timestamp = lower.get("svix-timestamp", "").strip()
    signatures = lower.get("svix-signature", "").strip()
    if not msg_id or not timestamp or not signatures:
        raise SignupAlertError("missing_signature_headers", 401)
    try:
        sent_at = int(timestamp)
    except ValueError as exc:
        raise SignupAlertError("invalid_timestamp", 401) from exc
    current = now if now is not None else time.time()
    if abs(current - sent_at) > SIGNATURE_TOLERANCE_SECONDS:
        raise SignupAlertError("stale_timestamp", 401)
    signed = f"{msg_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(_secret_bytes(), signed, hashlib.sha256).digest()).decode()
    for candidate in signatures.split():
        version, _, value = candidate.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return msg_id
    raise SignupAlertError("invalid_signature", 401)


def remember_message(msg_id: str, *, now: float | None = None) -> bool:
    """Return False when this Svix message id was already processed recently."""
    current = now if now is not None else time.time()
    for key in [k for k, exp in _SEEN_MESSAGE_IDS.items() if exp <= current]:
        _SEEN_MESSAGE_IDS.pop(key, None)
    if msg_id in _SEEN_MESSAGE_IDS:
        return False
    if len(_SEEN_MESSAGE_IDS) >= 5000:
        _SEEN_MESSAGE_IDS.clear()
    _SEEN_MESSAGE_IDS[msg_id] = current + 24 * 3600
    return True


# ---------------------------------------------------------------------------
# Clerk user payload
# ---------------------------------------------------------------------------


def summarize_user(data: dict[str, Any]) -> dict[str, str]:
    """Pick the few fields worth keeping from a Clerk user object."""
    primary_id = data.get("primary_email_address_id")
    addresses = data.get("email_addresses") or []
    primary = next((a for a in addresses if a.get("id") == primary_id), addresses[0] if addresses else {})
    email = str(primary.get("email_address") or "unknown")
    verification = (primary.get("verification") or {}).get("status") or "unknown"
    name = " ".join(part for part in (data.get("first_name"), data.get("last_name")) if part) or "not given"
    created = data.get("created_at")
    created_text = (
        time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(created) / 1000))
        if isinstance(created, (int, float)) else "unknown"
    )
    return {
        "email": email,
        "name": name,
        "email_verified": verification,
        "created_at": created_text,
        "user_id": str(data.get("id") or "unknown"),
    }


def grant_hash_for(email: str) -> str | None:
    """The same salted value free-tier usage events carry as ``grant_hash``."""
    key = grant_key_for_email(email)
    return fingerprint(key) if key else None


# ---------------------------------------------------------------------------
# Emails
# ---------------------------------------------------------------------------


def _table(rows: list[tuple[str, str]]) -> str:
    cells = "".join(
        f"<tr><td style='padding:4px 12px 4px 0;color:#555'>{html.escape(k)}</td>"
        f"<td style='padding:4px 0'>{html.escape(v)}</td></tr>"
        for k, v in rows
    )
    return f"<table style='font-family:system-ui,sans-serif;font-size:14px'>{cells}</table>"


def build_email(user: dict[str, str]) -> dict[str, str]:
    """Operator alert for one new signup."""
    subject = f"New Blocksize connector signup: {user['email']}"
    text = (
        "A new user signed up through the Blocksize MCP connectors (Clerk).\n\n"
        f"Email:        {user['email']}\n"
        f"Name:         {user['name']}\n"
        f"Email status: {user['email_verified']}\n"
        f"Signed up:    {user['created_at']}\n"
        f"Clerk user:   {user['user_id']}\n\n"
        f"They get {allowance_label()} free live-data credits this month. Reply to this email to "
        "keep a note, or write to them directly.\n"
    )
    body_html = (
        "<p>A new user signed up through the Blocksize MCP connectors (Clerk).</p>"
        + _table([
            ("Email", user["email"]),
            ("Name", user["name"]),
            ("Email status", user["email_verified"]),
            ("Signed up", user["created_at"]),
            ("Clerk user", user["user_id"]),
        ])
        + f"<p>They get {allowance_label()} free live-data credits this month.</p>"
    )
    return {"subject": subject, "text": text, "html": body_html}


def build_welcome_email(user: dict[str, str]) -> dict[str, str]:
    """Welcome email to the new user; plain, short, with one next step."""
    first = user["name"].split(" ")[0] if user["name"] != "not given" else ""
    greeting = f"Hi {first}," if first else "Hi,"
    trial = f"{PUBLIC_BASE}/go/free-trial?utm_source=email&utm_medium=email&utm_campaign=free-tier-welcome"
    pricing = f"{PUBLIC_BASE}/go/pricing?utm_source=email&utm_medium=email&utm_campaign=free-tier-welcome"
    quickstart = f"{PUBLIC_BASE}/quickstart/first-price"
    text = (
        f"{greeting}\n\n"
        "Thanks for connecting Blocksize live market data. Your account includes "
        f"{allowance_label()} free live-data credits every calendar month. "
        f"{credit_usage_sentence()}\n\n"
        "Try it now in your assistant:\n"
        '  "What is the current multi-venue VWAP for BTC/USD?"\n'
        '  "Compare the bid/ask spread for ETH/USD and SOL/USD."\n'
        '  "Run a pre-trade check on SOL/USD before I buy $500."\n'
        '  "How many Blocksize credits do I have left this month?"\n\n'
        f"Quickstart and examples: {quickstart}\n\n"
        "The free tier is an evaluation licence with \"Data by Blocksize\" attribution. "
        "When you need production use, more feeds or history, plans start at EUR 49 "
        f"per month with a free trial: {trial}\n"
        f"Compare plans: {pricing}\n\n"
        "Reply to this email if anything is unclear. We read every message.\n\n"
        "The Blocksize team\n\n"
        f"{LEGAL_TEXT}Data terms: {TERMS_URL}\n"
        "You receive this because you created a Blocksize connector account.\n"
    )
    body_html = _layout(
        preheader=f"{allowance_label()} free live-data credits every month, and how to use them.",
        heading="Your live market data access",
        body=(
            _p(html.escape(greeting))
            + _p("Thanks for connecting Blocksize live market data. Your account includes "
                 f"<b>{allowance_label()} free live-data credits every calendar month</b>. "
                 f"{html.escape(credit_usage_sentence())}")
            + _p("Try it now in your assistant:")
            + _prompts([
                "What is the current multi-venue VWAP for BTC/USD?",
                "Compare the bid/ask spread for ETH/USD and SOL/USD.",
                "Run a pre-trade check on SOL/USD before I buy $500.",
                "How many Blocksize credits do I have left this month?",
            ])
        ),
        cta=("Open the quickstart", quickstart),
        after=(
            _p("The free tier is an evaluation licence with &ldquo;Data by Blocksize&rdquo; attribution. "
               "When you need production use, more feeds or history, plans start at EUR 49 per month "
               f"with a free trial. {_a(trial, 'Start a free trial')} &middot; {_a(pricing, 'Compare plans')}",
               small=True)
            + _p("Reply to this email if anything is unclear. We read every message.")
        ),
    )
    return {"subject": "Your Blocksize live market data access", "text": text, "html": body_html}


async def send_email(
    message: dict[str, str],
    *,
    to: str | None = None,
    sender: str | None = None,
    reply_to: str | None = None,
    post=None,
) -> None:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    payload: dict[str, Any] = {
        "from": sender or os.environ.get("SIGNUP_ALERT_FROM", DEFAULT_FROM).strip() or DEFAULT_FROM,
        "to": [to or alert_recipient()],
        "subject": message["subject"],
        "text": message["text"],
        "html": message["html"],
    }
    if reply_to:
        payload["reply_to"] = reply_to
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        if post is not None:
            response = await post(RESEND_ENDPOINT, json=payload, headers=headers, timeout=10.0)
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(RESEND_ENDPOINT, json=payload, headers=headers)
    except Exception as exc:  # noqa: BLE001 - report the kind, never the payload
        logger.warning("email send failed: %s", type(exc).__name__)
        raise SignupAlertError("email_send_failed", 502) from exc
    status = getattr(response, "status_code", 0)
    if status >= 300:
        logger.warning("email rejected by provider: http_%s", status)
        raise SignupAlertError("email_send_failed", 502)


# ---------------------------------------------------------------------------
# Webhook handling
# ---------------------------------------------------------------------------


async def handle_webhook(headers: dict[str, str], body: bytes, *, post=None) -> dict[str, Any]:
    """Verify, deduplicate, and act on one Clerk webhook delivery."""
    if not configured():
        raise SignupAlertError("not_found", 404)
    if len(body) > MAX_BODY_BYTES:
        raise SignupAlertError("payload_too_large", 413)
    msg_id = verify_svix(headers, body)
    try:
        event = json.loads(body)
    except ValueError as exc:
        raise SignupAlertError("invalid_json", 400) from exc
    if not isinstance(event, dict) or event.get("type") != "user.created":
        return {"status": "ignored", "type": str(event.get("type")) if isinstance(event, dict) else None}
    if not remember_message(msg_id):
        return {"status": "duplicate"}
    user = summarize_user(event.get("data") or {})
    grant_hash = grant_hash_for(user["email"])
    stored = signup_store.record(grant_hash, user)
    await send_email(build_email(user), post=post)
    welcome = "skipped"
    sender = user_email_sender()
    if sender and user["email"] != "unknown" and "@" in user["email"]:
        try:
            await send_email(
                build_welcome_email(user), to=user["email"], sender=sender,
                reply_to=user_reply_to(), post=post,
            )
            welcome = "sent"
        except SignupAlertError:
            welcome = "failed"
    record_usage_event(
        "clerk_user_created",
        surface="clerk",
        metadata={"identity_hash": fingerprint(f"email:{user['email'].casefold()}"),
                  "email_verified": user["email_verified"], "grant_hash": grant_hash,
                  "welcome_email": welcome, "stored": stored},
    )
    logger.info("signup alert sent for new Clerk user (verified=%s, welcome=%s, stored=%s)",
                user["email_verified"], welcome, stored)
    return {"status": "sent", "welcome_email": welcome, "stored": stored}


# ---------------------------------------------------------------------------
# Daily digest
# ---------------------------------------------------------------------------


def build_digest(
    events: list[dict[str, Any]],
    signups: list[dict[str, Any]],
    *,
    since: datetime,
    until: datetime,
    known: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Summarize one window of usage events and signups for the operator.

    ``events`` are usage-event dicts (with ``metadata``) from the window,
    ``signups`` the stored signups from the window, and ``known`` maps grant
    hashes seen in events to stored signups, so activity can be named.
    """
    known = known or {}
    grants: set[str] = set()
    exhausted: set[str] = set()
    thresholds: dict[str, set[str]] = {}
    denials: Counter[str] = Counter()
    cta_impressions = 0
    go_clicks: Counter[str] = Counter()
    agent_steps: Counter[str] = Counter()
    clerk_signups = 0
    first_live: set[str] = set()
    for event in events:
        name = str(event.get("event") or "")
        meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
        grant_hash = str(meta.get("grant_hash") or "")
        if name == "free_tier_grant_created" and grant_hash:
            grants.add(grant_hash)
        elif name == "free_tier_threshold_crossed" and grant_hash:
            thresholds.setdefault(f"{meta.get('threshold_pct', '?')}%", set()).add(grant_hash)
        elif name == "free_tier_exhausted" and grant_hash:
            exhausted.add(grant_hash)
        elif name == "free_tier_rate_limited":
            denials[str(event.get("reason") or "rate_limited")] += 1
        elif name == "mcp_credit_drawdown_failed":
            reason = str(event.get("reason") or "")
            if reason.startswith(("free_", "ineligible_")) or reason == "suspended":
                denials[reason] += 1
        elif name == "upgrade_cta_shown":
            cta_impressions += 1
        elif name == "outbound_conversion_click":
            go_clicks[str(meta.get("destination") or event.get("subject") or "unknown")] += 1
        elif name.startswith("agent_auth_"):
            agent_steps[name.removeprefix("agent_auth_")] += 1
        elif name == "clerk_user_created":
            clerk_signups += 1
        elif name == "first_live_price_delivered":
            first_live.add(str(meta.get("identity_hash") or ""))

    def label(grant_hash: str) -> str:
        info = known.get(grant_hash)
        return str(info.get("email")) if info else f"grant {grant_hash[:10]}"

    activated = [s for s in signups if s.get("grant_hash") in grants]
    not_activated = [s for s in signups if s.get("grant_hash") not in grants]
    return {
        "window": {"since": since.isoformat(timespec="minutes"), "until": until.isoformat(timespec="minutes")},
        "signups": signups,
        "signups_count": len(signups) if signups else clerk_signups,
        "activated_signups": activated,
        "not_activated_signups": not_activated,
        "free_tier_grants": sorted(label(g) for g in grants),
        "thresholds": {level: sorted(label(g) for g in hashes) for level, hashes in sorted(thresholds.items())},
        "exhausted": sorted(label(g) for g in exhausted),
        "denials": dict(denials.most_common()),
        "cta_impressions": cta_impressions,
        "go_clicks": dict(go_clicks.most_common()),
        "agent_auth": dict(agent_steps.most_common()),
        "first_live_price_identities": len({h for h in first_live if h}),
    }


def render_digest(digest: dict[str, Any]) -> dict[str, str]:
    w = digest["window"]
    day = w["since"][:10]
    lines: list[str] = [f"Blocksize connector digest for {day} (UTC {w['since'][11:16]} to {w['until'][11:16]})", ""]
    lines.append(f"New signups: {digest['signups_count']}")
    for s in digest["signups"]:
        mark = "activated" if s in digest["activated_signups"] else "no live call yet"
        lines.append(f"  - {s.get('email')}  ({s.get('name')}, {s.get('email_verified')})  {mark}")
    lines.append("")
    lines.append(f"Free-tier grants (first live call): {len(digest['free_tier_grants'])}")
    for g in digest["free_tier_grants"]:
        lines.append(f"  - {g}")
    if digest["thresholds"]:
        lines.append("")
        lines.append("Pool thresholds crossed:")
        for level, who in digest["thresholds"].items():
            lines.append(f"  {level}: " + ", ".join(who))
    if digest["exhausted"]:
        lines.append("")
        lines.append("Pool exhausted: " + ", ".join(digest["exhausted"]))
    lines.append("")
    lines.append(f"Upgrade prompts shown: {digest['cta_impressions']}; link clicks: "
                 + (", ".join(f"{k} {v}" for k, v in digest["go_clicks"].items()) or "none"))
    if digest["denials"]:
        lines.append("Free-tier denials: " + ", ".join(f"{k} {v}" for k, v in digest["denials"].items()))
    if digest["agent_auth"]:
        lines.append("Agent registrations: " + ", ".join(f"{k} {v}" for k, v in digest["agent_auth"].items()))
    lines.append(f"Identities with a first live price (all rails): {digest['first_live_price_identities']}")
    if digest["not_activated_signups"]:
        lines.append("")
        lines.append("Worth a personal note (signed up, no live call yet):")
        for s in digest["not_activated_signups"]:
            lines.append(f"  - {s.get('email')}")
    text = "\n".join(lines) + "\n"
    body_html = "<pre style='font-family:ui-monospace,Menlo,monospace;font-size:13px'>" + html.escape(text) + "</pre>"
    subject = f"Blocksize digest {day}: {digest['signups_count']} signups, {len(digest['free_tier_grants'])} activations"
    return {"subject": subject, "text": text, "html": body_html}


def digest_window(now: datetime | None = None, *, hours: int = 24) -> tuple[datetime, datetime]:
    until = now or datetime.now(UTC)
    return until - timedelta(hours=hours), until


async def send_digest(store, *, hours: int = 24, now: datetime | None = None, post=None) -> dict[str, Any]:
    """Compose and send the digest for the trailing window; returns the digest."""
    since, until = digest_window(now, hours=hours)
    events = store.events_since(since.isoformat()) if store is not None else []
    signups = signup_store.signups_since(since.isoformat())
    hashes = {str((e.get("metadata") or {}).get("grant_hash") or "") for e in events}
    known = signup_store.lookup({h for h in hashes if h})
    digest = build_digest(events, signups, since=since, until=until, known=known)
    await send_email(render_digest(digest), post=post)
    logger.info("signup digest sent: %d signups, %d grants", digest["signups_count"], len(digest["free_tier_grants"]))
    return digest


# ---------------------------------------------------------------------------
# Lifecycle emails to users: pool thresholds and the no-activity nudge
# ---------------------------------------------------------------------------

NUDGE_AFTER_HOURS = 48
NUDGE_WINDOW_HOURS = 24
CHECKIN_AFTER_HOURS = 7 * 24
LIFECYCLE_THRESHOLDS = (80, 100)


def _campaign_links(campaign: str) -> tuple[str, str]:
    tags = f"utm_source=email&utm_medium=email&utm_campaign={campaign}"
    return f"{PUBLIC_BASE}/go/free-trial?{tags}", f"{PUBLIC_BASE}/go/pricing?{tags}"


LEGAL_TEXT = (
    "Blocksize Capital GmbH · Bockenheimer Landstr. 17-19 · 60325 Frankfurt am Main, Germany\n"
    "Managing Director: Christian Labetzsch · Local court (Amtsgericht) Frankfurt am Main, HRB 113470 · "
    "VAT ID DE321106382\n"
)
LOGO_URL = "https://blocksize.info/images/email/blocksize-logo-email.png"
_FONT = "font-family:Hind,Arial,Helvetica,sans-serif;"
_BODY = _FONT + "font-size:16px;line-height:24px;color:#0A0D12;"
_SMALL = _FONT + "font-size:14px;line-height:22px;color:#535862;"


def _footer_text() -> str:
    return ("\nReply to this email if anything is unclear.\n\nThe Blocksize team\n\n"
            f"{LEGAL_TEXT}Data terms: {TERMS_URL}\n"
            "You receive this because you created a Blocksize connector account.\n")


def _p(inner_html: str, *, small: bool = False) -> str:
    """One paragraph; callers escape user-supplied text themselves."""
    return f'<p style="margin:0 0 16px 0;{_SMALL if small else ""}">{inner_html}</p>'


def _a(url: str, label: str) -> str:
    return (f'<a href="{html.escape(url)}" target="_blank" style="color:#000000;font-weight:600;'
            f'text-decoration:underline;">{html.escape(label)}</a>')


def _prompts(prompts: list[str]) -> str:
    rows = "".join(f'<p style="margin:0 0 6px 0;">&ldquo;{html.escape(q)}&rdquo;</p>' for q in prompts)
    return (f'<div style="border-left:2px solid #000000;padding:2px 0 2px 16px;margin:0 0 16px 0;">'
            f"{rows}</div>")


def _layout(*, preheader: str, heading: str, body: str, cta: tuple[str, str] | None = None,
            after: str = "") -> str:
    """Branded HTML shell shared by every user email: logo, heading, body, one button, legal footer."""
    button = ""
    if cta:
        label, url = cta
        button = (
            '<tr><td style="padding:0 40px 8px 40px;"><table role="presentation" cellpadding="0" '
            'cellspacing="0" border="0"><tr><td bgcolor="#000000" style="background-color:#000000;'
            'border:1px solid #1E1E1E;padding:12px 28px;">'
            f'<a href="{html.escape(url)}" target="_blank" style="display:inline-block;{_FONT}font-size:16px;'
            f'line-height:24px;font-weight:600;color:#FFFFFF;text-decoration:none;">{html.escape(label)}</a>'
            "</td></tr></table></td></tr>"
        )
    reply = html.escape(user_reply_to())
    legal = "".join(f'<p style="margin:0 0 8px 0;">{html.escape(line)}</p>' for line in LEGAL_TEXT.splitlines())
    return (
        '<!DOCTYPE html><html lang="en"><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link href="https://fonts.googleapis.com/css2?family=Hind:wght@400;500;600&amp;display=swap" rel="stylesheet">'
        '</head><body style="margin:0;padding:0;background-color:#FAFAFA;">'
        '<div style="display:none;max-height:0;overflow:hidden;font-size:1px;line-height:1px;color:#FAFAFA;">'
        f"{html.escape(preheader)}</div>"
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background-color:#FAFAFA;"><tr><td align="center" style="padding:32px 16px;">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" '
        'style="width:100%;max-width:600px;background-color:#FFFFFF;">'
        '<tr><td style="padding:40px 40px 0 40px;"><a href="https://blocksize.info" style="text-decoration:none;">'
        f'<img width="189" height="28" alt="Blocksize" src="{LOGO_URL}" '
        'style="display:block;width:189px;height:28px;border:0;"></a></td></tr>'
        f'<tr><td style="padding:32px 40px 0 40px;{_FONT}font-size:24px;line-height:32px;font-weight:600;'
        f'color:#000000;">{html.escape(heading)}</td></tr>'
        f'<tr><td style="padding:16px 40px 8px 40px;{_BODY}">{body}</td></tr>'
        f"{button}"
        f'<tr><td style="padding:16px 40px 40px 40px;{_BODY}">{after}'
        '<p style="margin:0;">The Blocksize team</p></td></tr>'
        "</table>"
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" '
        'style="width:100%;max-width:600px;"><tr>'
        f'<td style="padding:24px 40px 0 40px;{_FONT}font-size:12px;line-height:18px;color:#535862;">{legal}'
        '<p style="margin:0 0 8px 0;">You\'re getting this email because you created a Blocksize connector '
        f'account. Questions? <a href="mailto:{reply}" style="color:#535862;text-decoration:underline;">{reply}</a>'
        f' · <a href="{TERMS_URL}" style="color:#535862;text-decoration:underline;">Data terms</a></p>'
        f'<p style="margin:0;"><a href="mailto:{reply}?subject=Unsubscribe" style="color:#535862;'
        'text-decoration:underline;">Unsubscribe</a></p></td></tr></table>'
        "</td></tr></table></body></html>"
    )


def build_threshold_email(user: dict[str, Any], pct: int, snapshot: dict[str, Any]) -> dict[str, str]:
    first = str(user.get("name", "")).split(" ")[0] if user.get("name") not in (None, "not given") else ""
    greeting = f"Hi {first}," if first else "Hi,"
    limit = int(snapshot.get("monthly_limit") or allowance_credits())
    remaining = int(snapshot.get("credits_remaining") or 0)
    resets = str(snapshot.get("resets_at") or "the first of next month")
    trial, pricing = _campaign_links(f"free-tier-{pct}")
    if pct >= 100:
        subject = "Your free Blocksize credits are used up for this month"
        lead = (f"You have used all {limit:,} free live-data credits for this month. "
                f"They reset on {resets}.")
    else:
        subject = f"You have used {pct}% of your free Blocksize credits"
        lead = (f"You have used {pct}% of your {limit:,} free live-data credits this month; "
                f"{remaining:,} remain until they reset on {resets}.")
    text = (
        f"{greeting}\n\n{lead}\n\n"
        "If Blocksize data is becoming part of a workflow, a subscription removes the "
        "monthly limit and adds more feeds and history. Plans start at EUR 49 per month "
        f"with a free trial: {trial}\nCompare plans: {pricing}\n"
        + _footer_text()
    )
    body_html = _layout(
        preheader=lead,
        heading=subject.replace(" Blocksize", ""),
        body=(
            _p(html.escape(greeting)) + _p(html.escape(lead))
            + _p("If Blocksize data is becoming part of a workflow, a subscription removes the "
                 "monthly limit and adds more feeds and history. Plans start at EUR 49 per month.")
        ),
        cta=("Start your free trial", trial),
        after=_p(f"Or {_a(pricing, 'compare plans')}. Reply to this email if anything is unclear.", small=True),
    )
    return {"subject": subject, "text": text, "html": body_html}


def build_nudge_email(user: dict[str, Any]) -> dict[str, str]:
    first = str(user.get("name", "")).split(" ")[0] if user.get("name") not in (None, "not given") else ""
    greeting = f"Hi {first}," if first else "Hi,"
    trial, pricing = _campaign_links("free-tier-nudge")
    quickstart = f"{PUBLIC_BASE}/quickstart/first-price"
    text = (
        f"{greeting}\n\n"
        "You connected Blocksize live market data two days ago but have not fetched a price yet. "
        f"Your {allowance_label()} free credits for this month are waiting.\n\n"
        "Try one of these in your assistant:\n"
        '  "What is the current multi-venue VWAP for BTC/USD?"\n'
        '  "Compare the bid/ask spread for ETH/USD and SOL/USD."\n\n'
        f"Quickstart: {quickstart}\n\n"
        "If something got in the way, reply and tell us. We read every message.\n"
        f"When you need production use, plans start at EUR 49 per month with a free trial: {trial}\n"
        f"Compare plans: {pricing}\n"
        + _footer_text()
    )
    body_html = _layout(
        preheader="Fetch your first live price in one prompt.",
        heading="Your free credits are waiting",
        body=(
            _p(html.escape(greeting))
            + _p("You connected Blocksize live market data two days ago but have not fetched a price yet. "
                 f"Your {allowance_label()} free credits for this month are waiting.")
            + _p("Try one of these in your assistant:")
            + _prompts([
                "What is the current multi-venue VWAP for BTC/USD?",
                "Compare the bid/ask spread for ETH/USD and SOL/USD.",
            ])
        ),
        cta=("Open the quickstart", quickstart),
        after=(
            _p("If something got in the way, reply and tell us. We read every message.")
            + _p("When you need production use, plans start at EUR 49 per month with a free trial. "
                 f"{_a(trial, 'Start a free trial')} &middot; {_a(pricing, 'Compare plans')}", small=True)
        ),
    )
    return {"subject": "Your Blocksize credits are waiting", "text": text, "html": body_html}


def build_checkin_email(user: dict[str, Any]) -> dict[str, str]:
    """One week after signup, for users who fetched live data: ask, then show the paid routes."""
    first = str(user.get("name", "")).split(" ")[0] if user.get("name") not in (None, "not given") else ""
    greeting = f"Hi {first}," if first else "Hi,"
    trial, pricing = _campaign_links("free-tier-checkin")
    pay_per_call = f"{PUBLIC_BASE}/quickstart/first-price"
    question = (
        "You have been fetching live market data through the Blocksize connector for a week. "
        "What are you using it for, and is anything missing? Reply to this email; we read "
        "every message."
    )
    routes = (
        "When the data becomes part of a workflow, there are two ways to go beyond the free "
        "evaluation credits: a subscription with more feeds, history and production use, from "
        "EUR 49 per month with a free trial, or pay per call from your own agent in USDC on "
        "Solana or Base, with no account."
    )
    text = (
        f"{greeting}\n\n{question}\n\n{routes}\n\n"
        f"Free trial: {trial}\nCompare plans: {pricing}\nPay per call: {pay_per_call}\n"
        + _footer_text()
    )
    body_html = _layout(
        preheader="What are you using Blocksize data for?",
        heading="How is Blocksize data working for you?",
        body=_p(html.escape(greeting)) + _p(html.escape(question)) + _p(html.escape(routes)),
        cta=("Start your free trial", trial),
        after=_p(f"{_a(pay_per_call, 'Pay per call quickstart')} &middot; {_a(pricing, 'Compare plans')}",
                 small=True),
    )
    return {"subject": "How is Blocksize data working for you?", "text": text, "html": body_html}


def user_emails_enabled() -> bool:
    return bool(user_email_sender()) and email_configured() and signup_store.enabled()


async def notify_threshold(store, grant_hash: str, pct: int, snapshot: dict[str, Any], *, post=None) -> str:
    """Email the user once per threshold per month; returns what happened."""
    if pct not in LIFECYCLE_THRESHOLDS or not user_emails_enabled() or store is None:
        return "disabled"
    user = signup_store.lookup({grant_hash}).get(grant_hash)
    if not user or "@" not in str(user.get("email", "")):
        return "unknown_user"
    period = str(snapshot.get("period") or datetime.now(UTC).strftime("%Y-%m"))
    milestone = f"user_email_threshold_{pct}_{period}"
    if not store.claim_milestone(milestone, grant_hash):
        return "already_sent"
    try:
        await send_email(build_threshold_email(user, pct, snapshot), to=str(user["email"]),
                         sender=user_email_sender(), reply_to=user_reply_to(), post=post)
    except SignupAlertError:
        # Give the claim back so the email is retried on the next crossing or run.
        store.release_milestone(milestone, grant_hash)
        raise
    record_usage_event("user_email_sent", surface="email", reason=f"threshold_{pct}",
                       metadata={"grant_hash": grant_hash, "campaign": f"free-tier-{pct}"})
    return "sent"


def notify_threshold_background(grant_hash: str | None, pct: int, snapshot: dict[str, Any]) -> None:
    """Fire-and-forget from the connector tool path; never raises."""
    if not grant_hash or pct not in LIFECYCLE_THRESHOLDS or not user_emails_enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def run() -> None:
        try:
            await notify_threshold(get_global_store(), grant_hash, pct, dict(snapshot))
        except Exception as exc:  # noqa: BLE001 - lifecycle email must never affect data delivery
            logger.warning("threshold email failed: %s", type(exc).__name__)

    loop.create_task(run())


async def _send_lifecycle(
    store,
    *,
    after_hours: int,
    activated: bool,
    milestone: str,
    reason: str,
    campaign: str,
    build,
    now: datetime | None,
    post,
) -> int:
    """Email each signup that is ``after_hours`` old, once, by whether it made a live call."""
    if not user_emails_enabled() or store is None:
        return 0
    current = now or datetime.now(UTC)
    newest = current - timedelta(hours=after_hours)
    oldest = newest - timedelta(hours=NUDGE_WINDOW_HOURS)
    due = [
        signup
        for signup in signup_store.signups_since(oldest.isoformat())
        if str(signup.get("created_at") or "") <= newest.isoformat()
        and "@" in str(signup.get("email", ""))
    ]
    if not due:
        return 0
    first_created = min(str(signup.get("created_at") or "") for signup in due)
    live = {
        str((event.get("metadata") or {}).get("grant_hash") or "")
        for event in store.events_since(first_created, event="free_tier_grant_created")
    }
    sent = 0
    for signup in due:
        grant_hash = str(signup.get("grant_hash") or "")
        if (grant_hash in live) != activated:
            continue
        if not store.claim_milestone(milestone, grant_hash):
            continue
        try:
            await send_email(build(signup), to=str(signup["email"]),
                             sender=user_email_sender(), reply_to=user_reply_to(), post=post)
        except SignupAlertError:
            store.release_milestone(milestone, grant_hash)
            logger.warning("%s email failed; will retry on the next run", reason)
            continue
        record_usage_event("user_email_sent", surface="email", reason=reason,
                           metadata={"grant_hash": grant_hash, "campaign": campaign})
        sent += 1
    return sent


async def send_nudges(store, *, now: datetime | None = None, post=None) -> int:
    """Email signups that are two days old and have never made a live call."""
    return await _send_lifecycle(
        store, after_hours=NUDGE_AFTER_HOURS, activated=False, milestone="user_email_nudge",
        reason="nudge", campaign="free-tier-nudge", build=build_nudge_email, now=now, post=post,
    )


async def send_checkins(store, *, now: datetime | None = None, post=None) -> int:
    """Email signups that are a week old and made a live call: a question and the paid routes."""
    return await _send_lifecycle(
        store, after_hours=CHECKIN_AFTER_HOURS, activated=True, milestone="user_email_checkin",
        reason="checkin", campaign="free-tier-checkin", build=build_checkin_email, now=now, post=post,
    )
