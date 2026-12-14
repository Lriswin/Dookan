"""PIN hashing and Sparrow SMS delivery helpers."""

from __future__ import annotations

import json
import os
import secrets
from hashlib import pbkdf2_hmac
from hmac import compare_digest
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import current_app

PIN_HASH_ITERATIONS = 260_000
PIN_HASH_PREFIX = "pbkdf2_sha256"
SPARROW_SMS_URL = "https://api.sparrowsms.com/v2/sms/"


def hash_pin(pin: str) -> str:
    salt = os.urandom(16)
    digest = pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PIN_HASH_ITERATIONS)
    return f"{PIN_HASH_PREFIX}${PIN_HASH_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    if not stored_hash.startswith(f"{PIN_HASH_PREFIX}$"):
        return compare_digest(pin, stored_hash)

    try:
        _, iterations, salt_hex, digest_hex = stored_hash.split("$", 3)
        expected = bytes.fromhex(digest_hex)
        actual = pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
    except (ValueError, TypeError, OverflowError):
        return False
    return compare_digest(actual, expected)


def hash_code(code: str, salt: bytes) -> str:
    digest = pbkdf2_hmac("sha256", code.encode("utf-8"), salt, PIN_HASH_ITERATIONS)
    return digest.hex()


def sms_is_configured() -> bool:
    return bool(
        current_app.config.get("SPARROW_SMS_TOKEN")
        and current_app.config.get("SPARROW_SMS_SENDER")
    )


def send_sms(mobile: str, message: str) -> bool:
    token = current_app.config.get("SPARROW_SMS_TOKEN", "")
    sender = current_app.config.get("SPARROW_SMS_SENDER", "")
    if not token or not sender:
        current_app.logger.warning("Sparrow SMS is not configured.")
        return False

    body = urlencode({"token": token, "from": sender, "to": mobile, "text": message}).encode("utf-8")
    request = Request(SPARROW_SMS_URL, data=body, method="POST")
    try:
        with urlopen(request, timeout=10) as response:
            response_body = response.read()
            status = response.status
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        current_app.logger.error("Sparrow SMS delivery failed: %s", exc)
        return False

    try:
        result = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        current_app.logger.error("Sparrow SMS returned an invalid response: %s", exc)
        return False

    if not isinstance(result, dict) or status != 200 or result.get("response_code") != 200:
        current_app.logger.error(
            "Sparrow SMS rejected the message (HTTP %s, response_code %s).",
            status,
            result.get("response_code") if isinstance(result, dict) else "invalid response",
        )
        return False
    return True


def generate_reset_code() -> str:
    return f"{secrets.randbelow(900_000) + 100_000:06d}"
