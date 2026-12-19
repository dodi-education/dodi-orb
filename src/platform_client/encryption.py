"""Everything encrypted: this bot's keys, the family's keys, sealed values.

The formats are those of the dodi apps (docs/device-protocol.md in the dodi-app
repository). tests/vectors/ pins every byte, so that the two can't drift apart.
"""

import base64
import json
import os
import re
import uuid
from typing import Any, Optional

from cryptography.hazmat.primitives import hashes, hmac
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from nacl.bindings import (
    crypto_aead_xchacha20poly1305_ietf_decrypt as _aead_open,
    crypto_aead_xchacha20poly1305_ietf_encrypt as _aead_seal,
)

KEY_LENGTH = 32
FAMILY_KEY_ID = "k1"

_PREFIX = "enc:v1:"
_NONCE_LENGTH = 24
_DATA_KEY_ID = re.compile(r"(kid|persona)-[A-Za-z0-9_-]{8,40}")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]*")


class UnknownKeyError(Exception):
    """A value is sealed with a key we don't hold (yet). Never treat it as empty."""


# --------------------------------------------------------------------- bytes


def to_base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def from_base64url(text: str) -> bytes:
    # The standard decoder skips characters it doesn't know.
    if not _BASE64URL.fullmatch(text):
        raise ValueError("Invalid base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_id() -> str:
    return str(uuid.uuid4())


# ---------------------------------------------------------------- primitives


def derive_key(secret: bytes, info: str, length: int = KEY_LENGTH) -> bytes:
    return HKDF(hashes.SHA256(), length, None, info.encode("utf-8")).derive(secret)


def stretch(secret: str, salt: bytes) -> bytes:
    """A key out of a short secret: slow on purpose, for whoever wants to guess it."""
    return Argon2id(
        salt=salt, length=KEY_LENGTH, iterations=3, lanes=4, memory_cost=64 * 1024
    ).derive(secret.encode("utf-8"))


def sha256(data: bytes) -> bytes:
    digest = hashes.Hash(hashes.SHA256())
    digest.update(data)
    return digest.finalize()


def hmac_sha256(key: bytes, message: bytes) -> bytes:
    mac = hmac.HMAC(key, hashes.SHA256())
    mac.update(message)
    return mac.finalize()


def seal(key: bytes, plaintext: str, key_id: str) -> str:
    """``enc:v1:<key id>:<nonce>:<ciphertext>``"""
    nonce = os.urandom(_NONCE_LENGTH)
    ciphertext = _aead_seal(plaintext.encode("utf-8"), None, nonce, key)
    return f"{_PREFIX}{key_id}:{to_base64url(nonce)}:{to_base64url(ciphertext)}"


def _open(key: bytes, nonce: str, ciphertext: str) -> bytes:
    return _aead_open(from_base64url(ciphertext), None, from_base64url(nonce), key)


# ------------------------------------------------------------ this bot's keys


class DeviceKeys:
    """Both key pairs of this bot, rebuilt from the one seed it stores."""

    SEED_LENGTH = 32

    def __init__(self, seed: bytes):
        self._kem = MLKEM768PrivateKey.from_seed_bytes(derive_key(seed, "dodi/device-seed/kem/v1", 64))
        self._sign = MLDSA65PrivateKey.from_seed_bytes(derive_key(seed, "dodi/device-seed/sign/v1"))
        self.kem_public_key = to_base64url(self._kem.public_key().public_bytes_raw())
        self.sign_public_key = to_base64url(self._sign.public_key().public_bytes_raw())

    def sign(self, message: bytes) -> str:
        return to_base64url(self._sign.sign(message))

    def sign_own_keys(self, device_id: str) -> str:
        """Binds the key that receives secrets to the key that signs."""
        return self.sign(
            b"dodi/device-keys/v1\0" + device_id.encode("utf-8") + b"\0" + from_base64url(self.kem_public_key)
        )

    def unwrap(self, wrap: dict) -> bytes:
        """Open a key somebody wrapped to this bot."""
        if (wrap.get("v"), wrap.get("scheme"), wrap.get("alg")) != (1, "kem", "ml-kem-768"):
            raise ValueError("Unknown key wrap")
        shared = self._kem.decapsulate(from_base64url(wrap["kemCiphertext"]))
        key = _open(derive_key(shared, "dodi/kem-wrap/v1"), wrap["nonce"], wrap["ciphertext"])
        if len(key) != KEY_LENGTH:
            raise ValueError("Unexpected key length")
        return key


# ----------------------------------------------------------- the family's keys


class Vault:
    """Opens and seals a family's data.

    The family key opens one key per child and persona. A value's label says
    which key sealed it; a child's data is always sealed with the child's own.
    """

    def __init__(self, family_key: bytes):
        self._keys = {FAMILY_KEY_ID: family_key}
        self._current: dict[str, str] = {}  # child id -> label of the child's key

    def load_data_keys(self, rows: list[dict]) -> None:
        """Add the rows of ``GET /api/vault/data-keys``.

        Replaced keys stay: they still open what they sealed. A row whose content
        names someone else is left out, so nobody can swap two children's keys.
        """
        for row in rows:
            key = self._open_data_key(row)
            if key is None:
                continue
            self._keys[row["id"]] = key
            if row["kind"] == "kid" and row["is_current"]:
                self._current[row["subject_id"]] = row["id"]

    def _open_data_key(self, row: dict) -> Optional[bytes]:
        try:
            content = self.open_json(row["key_enc"])
            expected = (1, row["id"], row["kind"], row["subject_id"])
            if tuple(content.get(k) for k in ("v", "id", "kind", "subject")) != expected:
                return None
            key = from_base64url(content["key"])
        except Exception:
            return None
        return key if len(key) == KEY_LENGTH and _DATA_KEY_ID.fullmatch(row["id"]) else None

    def open(self, stored: Optional[str]) -> Optional[str]:
        """``None`` stays ``None``, plaintext (the built-in persona) stays as it is."""
        if stored is None or not stored.startswith(_PREFIX):
            return stored
        parts = stored.split(":")
        if len(parts) != 5 or not (parts[2] == FAMILY_KEY_ID or _DATA_KEY_ID.fullmatch(parts[2])):
            raise ValueError("Malformed sealed value")
        key = self._keys.get(parts[2])
        if key is None:
            raise UnknownKeyError(parts[2])
        return _open(key, parts[3], parts[4]).decode("utf-8")

    def open_json(self, stored: Optional[str]) -> Any:
        plain = self.open(stored)
        return None if plain is None else json.loads(plain)

    def seal_for(self, kid_id: str, plaintext: str) -> str:
        """Seal a child's data. Until the child has its own key, that is the family's."""
        key_id = self._current.get(kid_id, FAMILY_KEY_ID)
        return seal(self._keys[key_id], plaintext, key_id)

    def seal_for_family(self, plaintext: str) -> str:
        """Seal something every device of the family may open, such as a call's key."""
        return seal(self._keys[FAMILY_KEY_ID], plaintext, FAMILY_KEY_ID)

    def seal_json_for(self, kid_id: str, value: Any) -> str:
        return self.seal_for(kid_id, json.dumps(value, ensure_ascii=False, separators=(",", ":")))
