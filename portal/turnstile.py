"""Cloudflare Turnstile verification for the magic link login form.

Registered as a `MAGICLINK_SPAM_CHECKS` callable: returning a string rejects the
request and shows it as a form error; returning None lets it through.
"""

import logging

import requests
from django.conf import settings
from django.http import HttpRequest

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
LOGIN_ACTION = "login"
FAILED = "Could not verify that you are human. Please try again."


def turnstile_context(request: HttpRequest) -> dict:
    return {"turnstile_site_key": settings.TURNSTILE_SITE_KEY}


def verify_login_turnstile(request: HttpRequest, email: str, form) -> str | None:
    token = request.POST.get("cf-turnstile-response", "")
    if not token or len(token) > 2048:
        return FAILED

    try:
        response = requests.post(
            SITEVERIFY_URL,
            data={"secret": settings.TURNSTILE_SECRET_KEY, "response": token},
            timeout=10,
        )
        response.raise_for_status()
        result = response.json()
    except (requests.RequestException, ValueError):
        logger.exception("Turnstile siteverify request failed")
        return FAILED

    if not result.get("success"):
        logger.info("Turnstile rejected login: %s", result.get("error-codes"))
        return FAILED

    # Cloudflare's test keys report hostname "example.com" and omit `action`,
    # so these checks only run outside development.
    if not settings.DEBUG:
        if result.get("action") != LOGIN_ACTION:
            logger.warning("Turnstile action mismatch: %s", result.get("action"))
            return FAILED
        if result.get("hostname") not in settings.TURNSTILE_ALLOWED_HOSTNAMES:
            logger.warning("Turnstile hostname mismatch: %s", result.get("hostname"))
            return FAILED

    return None
