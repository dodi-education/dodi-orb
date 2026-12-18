"""Pairing: redeem the code a parent typed, wait for the app, take the key.

The code's first four characters are known to the platform, the other eight are
a secret between the app and this bot. Both sides prove with it who they are, so
the platform can neither pretend to be this bot nor hand it a key of its own.
"""

import hmac
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional

import httpx

from .api import platform_url
from .encryption import (
    FAMILY_KEY_ID,
    DeviceKeys,
    derive_key,
    from_base64url,
    hmac_sha256,
    new_id,
    sha256,
    stretch,
    to_base64url,
)

_CODE = re.compile(r"[A-HJKMNP-Z1-9]{12}")
_LOOKUP_LENGTH = 4
_CODE_MINUTES = 10
_POLL_SECONDS = 2.0

_REDEEM_ERRORS = {404: "unknown_code", 409: "code_used", 410: "expired", 429: "too_many_attempts"}


class PairingError(Exception):
    """``code``: ``invalid_code`` (no dodi code at all), ``unknown_code``, ``code_used``,
    ``expired``, ``too_many_attempts``, ``cancelled`` (the app refused this bot, usually a
    typing mistake), ``not_trusted`` (the answer isn't from the family), ``offline``, ``failed``.
    """

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ProofKeys(NamedTuple):
    device: bytes
    family: bytes


def parse_code(typed: str) -> Optional[tuple[str, str]]:
    """Lookup id and secret; forgiving about case, spaces and dashes."""
    code = re.sub(r"[\s-]", "", typed.upper())
    return (code[:_LOOKUP_LENGTH], code[_LOOKUP_LENGTH:]) if _CODE.fullmatch(code) else None


def derive_proof_keys(lookup_id: str, secret: str) -> ProofKeys:
    root = stretch(secret, sha256(f"dodi/pairing/salt/v1:{lookup_id}".encode("utf-8"))[:16])
    return ProofKeys(derive_key(root, "dodi/pairing/device/v1"), derive_key(root, "dodi/pairing/family/v1"))


def _message(*parts: str) -> bytes:
    """Each part preceded by its length, so no two lists of parts give the same bytes."""
    encoded = [part.encode("utf-8") for part in parts]
    return b"".join(len(part).to_bytes(4, "big") + part for part in encoded)


def prove_device(key: bytes, lookup_id: str, device_id: str, kem_key: str, sign_key: str, signature: str) -> str:
    parts = ("dodi/pairing/device-proof/v1", "globe", lookup_id, device_id, kem_key, sign_key, signature)
    return to_base64url(hmac_sha256(key, _message(*parts)))


def is_from_family(pairing: dict) -> bool:
    """Whether the delivered key was wrapped by the family's app, for this bot."""
    delivery = pairing["delivery"]
    wrap = delivery["wrap"]
    expected = hmac_sha256(
        from_base64url(pairing["family_proof_key"]),
        _message(
            "dodi/pairing/key-proof/v1",
            pairing["device_id"],
            pairing["account_id"],
            pairing["kid_id"],
            delivery["key_id"],
            wrap["kemCiphertext"],
            wrap["nonce"],
            wrap["ciphertext"],
        ),
    )
    try:
        return hmac.compare_digest(expected, from_base64url(delivery["proof"]))
    except ValueError:
        return False


def open_family_key(pairing: dict, keys: DeviceKeys) -> bytes:
    """Always from what pairing stored: a wrap fetched later could be anyone's."""
    if pairing["delivery"]["key_id"] != FAMILY_KEY_ID or not is_from_family(pairing):
        raise PairingError("not_trusted")
    return keys.unwrap(pairing["delivery"]["wrap"])


def redeem(http: httpx.Client, typed: str, name: str) -> dict:
    """Redeem a typed code. The result has to be stored before waiting for the app."""
    code = parse_code(typed)
    if code is None:
        raise PairingError("invalid_code")
    lookup_id, secret = code
    seed = os.urandom(DeviceKeys.SEED_LENGTH)
    keys = DeviceKeys(seed)
    device_id = new_id()
    signature = keys.sign_own_keys(device_id)
    proof_keys = derive_proof_keys(lookup_id, secret)
    public = (device_id, keys.kem_public_key, keys.sign_public_key, signature)
    try:
        response = http.post(
            f"{platform_url()}/api/device-setups/redeem",
            json={
                "kind": "globe",
                "lookup_id": lookup_id,
                "device_id": device_id,
                "kem_public_key": keys.kem_public_key,
                "sign_public_key": keys.sign_public_key,
                "kem_key_signature": signature,
                "proof": prove_device(proof_keys.device, lookup_id, *public),
                "name": name,
            },
        )
    except httpx.HTTPError:
        raise PairingError("offline") from None
    if not response.is_success:
        raise PairingError(_REDEEM_ERRORS.get(response.status_code, "failed"))
    return {
        "device_id": device_id,
        "seed": to_base64url(seed),
        "lookup_id": lookup_id,
        "family_proof_key": to_base64url(proof_keys.family),
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=_CODE_MINUTES)).isoformat(),
    }


def wait_for_app(
    http: httpx.Client, pending: dict, stop: threading.Event, poll_seconds: float = _POLL_SECONDS
) -> Optional[dict]:
    """The pairing to store, once the parent's app answered; ``None`` when stopped.

    Survives a lost connection: the code lives for a while.
    """
    expires = datetime.fromisoformat(pending["expires_at"])
    question = {"lookup_id": pending["lookup_id"], "device_id": pending["device_id"]}
    while datetime.now(timezone.utc) < expires:
        try:
            response = http.post(f"{platform_url()}/api/device-setups/status", json=question)
            answer = response.json() if response.is_success else {}
        except (httpx.HTTPError, ValueError):
            answer = {}
        if answer.get("status") == "cancelled":
            raise PairingError("cancelled")
        if answer.get("status") == "completed":
            return _accept(pending, answer)
        if stop.wait(poll_seconds):
            return None
    raise PairingError("expired")


def _accept(pending: dict, answer: dict) -> dict:
    pairing = {
        **{key: pending[key] for key in ("device_id", "seed", "family_proof_key")},
        "account_id": answer["account_id"],
        "kid_id": answer["kid_id"],
        "delivery": answer["delivery"],
    }
    if pairing["delivery"]["key_id"] != FAMILY_KEY_ID or not is_from_family(pairing):
        raise PairingError("not_trusted")
    return pairing
