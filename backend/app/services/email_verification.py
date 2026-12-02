"""Email-existence verification.

Breach databases cannot confirm that a mailbox exists. This module supports a
free, keyless SMTP probe, a hosted live-SMTP fallback for networks that block
outbound port 25 (cloud hosts such as Render/Vercel), and optional third-party
providers.

Every check performs a standard RCPT TO handshake and never sends a message.
It only returns "invalid" when the recipient server explicitly says the mailbox
does not exist; timeouts, blocked probes, greylisting and catch-all servers are
reported as "unknown" so they never block a legitimate breach check.
"""
from __future__ import annotations

import asyncio
import smtplib
import socket
import time
from dataclasses import dataclass

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx

from app.core.config import settings

SMTP_PORT = 25
SMTP_MAX_HOSTS = 2
# Hosted fallback: real SMTP handshake from the provider's own network.
MAILTESTER_URL = "https://happy.mailtester.ninja/ninja"


@dataclass(frozen=True)
class EmailVerificationResult:
    # "valid" | "invalid" | "unknown" | "not_configured"
    status: str
    reason: str = ""


# Hosted fallback answers are cached to avoid spending the small free quota.
_MAILTESTER_CACHE: dict[str, tuple[float, EmailVerificationResult]] = {}
_MAILTESTER_CACHE_TTL_SECONDS = 1800.0


def _interpret_smtp_code(code: int) -> EmailVerificationResult:
    if code in (250, 251):
        return EmailVerificationResult("valid", "The recipient server accepted this mailbox.")
    if code in (550, 551, 553):
        return EmailVerificationResult(
            "invalid", "The recipient server reports that this mailbox does not exist."
        )
    return EmailVerificationResult("unknown", f"The recipient server returned SMTP {code}.")


def _smtp_timeout() -> float:
    return float(getattr(settings, "EMAIL_VERIFICATION_SMTP_TIMEOUT_SECONDS", 5.0))


async def _resolve_mx(domain: str) -> list[str]:
    try:
        answers = await dns.asyncresolver.resolve(domain, "MX", lifetime=_smtp_timeout())
    except dns.exception.DNSException:
        return []

    hosts = sorted((int(record.preference), str(record.exchange).rstrip(".")) for record in answers)
    return [host for _, host in hosts if host]


def _smtp_probe_sync(mx_host: str, email: str) -> EmailVerificationResult:
    try:
        with smtplib.SMTP(mx_host, SMTP_PORT, timeout=_smtp_timeout()) as smtp:
            smtp.ehlo_or_helo_if_needed()
            mail_code, _ = smtp.mail("")
            if mail_code >= 400:
                return EmailVerificationResult(
                    "unknown", "The recipient server rejected the verification probe."
                )
            code, _ = smtp.rcpt(email)
            return _interpret_smtp_code(code)
    except (smtplib.SMTPException, OSError, socket.timeout):
        return EmailVerificationResult("unknown", "SMTP verification could not complete.")


async def _verify_smtp(email: str) -> EmailVerificationResult:
    domain = email.rpartition("@")[2]
    if not domain:
        return EmailVerificationResult("unknown", "The email address has no domain.")

    mx_hosts = await _resolve_mx(domain)
    if not mx_hosts:
        return EmailVerificationResult(
            "unknown", "No mail server (MX) records were found for this domain."
        )

    last_reason = "SMTP verification could not complete."
    for mx_host in mx_hosts[:SMTP_MAX_HOSTS]:
        result = await asyncio.to_thread(_smtp_probe_sync, mx_host, email)
        if result.status != "unknown":
            return result
        last_reason = result.reason
    return EmailVerificationResult("unknown", last_reason)


def _map_abstract(payload: dict) -> EmailVerificationResult:
    # Abstract has used both a flat `deliverability` field and the nested
    # `email_deliverability.status` shape, so support either.
    deliverability = payload.get("deliverability")
    if not deliverability and isinstance(payload.get("email_deliverability"), dict):
        deliverability = payload["email_deliverability"].get("status")
    deliverability = str(deliverability or "").strip().upper()
    if deliverability == "DELIVERABLE":
        return EmailVerificationResult("valid", "The provider reports this address as deliverable.")
    if deliverability == "UNDELIVERABLE":
        return EmailVerificationResult("invalid", "The provider reports this address as undeliverable.")
    return EmailVerificationResult("unknown", "The provider could not confirm this address.")


def _map_hunter(payload: dict) -> EmailVerificationResult:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    status = str(data.get("status", "")).strip().lower()
    result = str(data.get("result", "")).strip().lower()
    if status == "valid" or result == "deliverable":
        return EmailVerificationResult("valid", "The provider reports this address as deliverable.")
    if status == "invalid" or result == "undeliverable":
        return EmailVerificationResult("invalid", "The provider reports this address as undeliverable.")
    return EmailVerificationResult("unknown", "The provider could not confirm this address.")


def _map_zerobounce(payload: dict) -> EmailVerificationResult:
    if payload.get("error"):
        return EmailVerificationResult("unknown", "The provider could not confirm this address.")
    status = str(payload.get("status", "")).strip().lower()
    if status == "valid":
        return EmailVerificationResult("valid", "The provider reports this address as valid.")
    if status in {"invalid", "spamtrap", "abuse", "do_not_mail"}:
        return EmailVerificationResult("invalid", "The provider reports this address as undeliverable.")
    return EmailVerificationResult("unknown", "The provider could not confirm this address.")


def _common_status_error(response: httpx.Response) -> EmailVerificationResult | None:
    if response.status_code in (401, 403):
        return EmailVerificationResult(
            "unknown",
            "The email verification API key was rejected. Check EMAIL_VERIFICATION_API_KEY.",
        )
    if response.status_code == 429:
        return EmailVerificationResult("unknown", "Email verification rate limit reached.")
    return None


def _map_mailtester(payload: dict) -> EmailVerificationResult:
    """Map MailTester Ninja's live-SMTP verdict to our result type.

    The hosted service runs a real RCPT TO handshake: "ok" means the mailbox
    was accepted, "ko" + "Rejected" means it was explicitly rejected. Anything
    else (no MX, catch-all, quota, blocked connection) is not proof that the
    mailbox is missing, so it stays "unknown".
    """
    code = str(payload.get("code", "")).strip().lower()
    message = str(payload.get("message", "")).strip()
    if code == "ok":
        return EmailVerificationResult(
            "valid", "A live SMTP probe confirmed that this mailbox exists."
        )
    if code == "ko" and message.lower().startswith("rejected"):
        return EmailVerificationResult(
            "invalid", "A live SMTP probe confirmed that this mailbox does not exist."
        )
    return EmailVerificationResult(
        "unknown", f"Hosted SMTP check could not confirm this address: {message}." if message else "The hosted SMTP probe could not confirm this address."
    )


async def _verify_mailtester(email: str) -> EmailVerificationResult:
    # The free hosted tier allows only a few checks per day, so remember
    # definitive answers for a while instead of spending quota on repeats.
    cache_key = email.strip().lower()
    now = time.monotonic()
    cached = _MAILTESTER_CACHE.get(cache_key)
    if cached and cached[0] > now:
        return cached[1]

    key = (getattr(settings, "EMAIL_VERIFICATION_MAILTESTER_KEY", "free") or "free").strip()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings.EMAIL_VERIFICATION_TIMEOUT_SECONDS)
        ) as client:
            response = await client.get(
                MAILTESTER_URL,
                params={"email": email, "key": key},
                headers={"Accept": "application/json", "User-Agent": "ShadowWatch/1.0"},
            )
    except (httpx.HTTPError, ValueError):
        return EmailVerificationResult(
            "unknown", "The hosted SMTP verification service could not be reached."
        )

    if response.status_code == 429:
        return EmailVerificationResult(
            "unknown",
            "Hosted SMTP verification is rate limited; try again in about a minute.",
        )
    if response.status_code in (401, 403):
        return EmailVerificationResult(
            "unknown", "The hosted SMTP verification key was rejected."
        )
    if response.status_code >= 500:
        return EmailVerificationResult(
            "unknown", "The hosted SMTP verification service is temporarily unavailable."
        )
    try:
        payload = response.json()
    except ValueError:
        return EmailVerificationResult(
            "unknown", "The hosted SMTP verification service returned an invalid response."
        )
    if not isinstance(payload, dict):
        return EmailVerificationResult(
            "unknown", "The hosted SMTP verification service returned an invalid response."
        )
    result = _map_mailtester(payload)
    if result.status in ("valid", "invalid"):
        _MAILTESTER_CACHE[cache_key] = (now + _MAILTESTER_CACHE_TTL_SECONDS, result)
    return result


def _fallback_enabled() -> bool:
    return bool(getattr(settings, "EMAIL_VERIFICATION_FALLBACK_ENABLED", True))


async def _with_fallback(primary: EmailVerificationResult, email: str) -> EmailVerificationResult:
    """Use the hosted probe only when the direct probe could not decide."""
    if primary.status != "unknown" or not _fallback_enabled():
        return primary
    fallback = await _verify_mailtester(email)
    if fallback.status == "unknown" and primary.reason:
        # Keep the local reason but mention that the hosted probe also failed.
        return EmailVerificationResult(
            "unknown",
            f"{primary.reason} {fallback.reason}".strip(),
        )
    return fallback


async def _verify_abstract(client: httpx.AsyncClient, email: str, api_key: str) -> EmailVerificationResult:
    response = await client.get(
        "https://emailvalidation.abstractapi.com/v1/",
        params={"api_key": api_key, "email": email},
    )
    status_error = _common_status_error(response)
    if status_error:
        return status_error
    response.raise_for_status()
    return _map_abstract(response.json())


async def _verify_hunter(client: httpx.AsyncClient, email: str, api_key: str) -> EmailVerificationResult:
    response = await client.get(
        "https://api.hunter.io/v2/email-verifier",
        params={"email": email, "api_key": api_key},
    )
    status_error = _common_status_error(response)
    if status_error:
        return status_error
    response.raise_for_status()
    return _map_hunter(response.json())


async def _verify_zerobounce(client: httpx.AsyncClient, email: str, api_key: str) -> EmailVerificationResult:
    response = await client.get(
        "https://api.zerobounce.net/v2/validate",
        params={"api_key": api_key, "email": email},
    )
    status_error = _common_status_error(response)
    if status_error:
        return status_error
    response.raise_for_status()
    return _map_zerobounce(response.json())


async def verify_email(email: str) -> EmailVerificationResult:
    provider = (settings.EMAIL_VERIFICATION_PROVIDER or "auto").strip().lower()
    api_key = (settings.EMAIL_VERIFICATION_API_KEY or "").strip()

    # "auto": try the free direct SMTP probe first, then a hosted live-SMTP
    # probe when the local network blocks outbound port 25 (cloud hosting).
    if provider == "auto":
        return await _with_fallback(await _verify_smtp(email), email)

    if provider == "mailtester":
        return await _verify_mailtester(email)

    # An explicitly configured provider without a key cannot run; fall back to
    # the free probes rather than silently skipping verification.
    if provider == "smtp" or not api_key:
        return await _with_fallback(await _verify_smtp(email), email)

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings.EMAIL_VERIFICATION_TIMEOUT_SECONDS)
        ) as client:
            if provider == "abstract":
                return await _with_fallback(await _verify_abstract(client, email, api_key), email)
            if provider == "hunter":
                return await _with_fallback(await _verify_hunter(client, email, api_key), email)
            if provider == "zerobounce":
                return await _with_fallback(await _verify_zerobounce(client, email, api_key), email)
    except (httpx.HTTPError, ValueError):
        return EmailVerificationResult("unknown", "Email verification service is temporarily unavailable.")

    return EmailVerificationResult("unknown", f"Unsupported email verification provider: {provider}.")
