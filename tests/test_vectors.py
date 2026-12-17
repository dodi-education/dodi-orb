"""The bytes this bot makes and reads are exactly those of the dodi apps."""

import json
from datetime import date
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey

from platform_client import encryption as enc
from platform_client import pairing
from platform_client.prompts import PromptValues, render

VECTORS = Path(__file__).parent / "vectors"
APP_VECTORS = Path(__file__).resolve().parents[2] / "dodi-app" / "core" / "protocol" / "test-vectors"


def load(name):
    return json.loads((VECTORS / f"{name}.json").read_text(encoding="utf-8"))


DATA = load("device-data")
ROBOT = next(p for p in load("device-pairing")["pairings"] if p["setup"]["kind"] == "robot")


@pytest.mark.skipif(not APP_VECTORS.is_dir(), reason="dodi-app is not checked out beside this repository")
def test_the_copies_are_those_of_the_apps():
    for path in VECTORS.glob("*.json"):
        assert path.read_bytes() == (APP_VECTORS / path.name).read_bytes(), path.name


def test_identity_and_signatures():
    identity = DATA["identity"]
    keys = enc.DeviceKeys(enc.from_base64url(identity["seed"]))
    assert keys.kem_public_key == identity["kemPublicKey"]
    assert keys.sign_public_key == identity["signPublicKey"]
    public = MLDSA65PublicKey.from_public_bytes(enc.from_base64url(keys.sign_public_key))
    nonce = DATA["challenge"]["nonce"].encode()
    for signature in (DATA["challenge"]["signature"], keys.sign(nonce)):
        public.verify(enc.from_base64url(signature), nonce)
    message = b"dodi/device-keys/v1\0" + identity["deviceId"].encode() + b"\0"
    message += enc.from_base64url(identity["kemPublicKey"])
    for signature in (identity["kemKeySignature"], keys.sign_own_keys(identity["deviceId"])):
        public.verify(enc.from_base64url(signature), message)


def test_a_wrapped_key_opens_with_the_devices_key():
    keys = enc.DeviceKeys(enc.from_base64url(DATA["identity"]["seed"]))
    assert enc.to_base64url(keys.unwrap(DATA["kidKey"]["wrap"])) == DATA["kidKey"]["key"]


def test_sealed_values():
    vault = enc.Vault(b"\0" * 32)
    vault._keys[DATA["kidKey"]["keyId"]] = enc.from_base64url(DATA["kidKey"]["key"])
    vault._current["mia"] = DATA["kidKey"]["keyId"]
    for field in DATA["fields"]:
        assert vault.open(field["sealed"]) == field["plaintext"]
        again = vault.seal_for("mia", field["plaintext"])
        assert len(again) == len(field["sealed"]) and again.split(":")[:3] == field["sealed"].split(":")[:3]
        assert vault.open(again) == field["plaintext"]
    for case in DATA["notReadable"]:
        with pytest.raises(Exception):
            vault.open(case["sealed"])
    assert vault.open(None) is None
    assert vault.open("plain") == "plain"


def test_pairing_proofs():
    setup, device = ROBOT["setup"], ROBOT["device"]
    assert pairing.parse_code(ROBOT["code"]) == (setup["lookupId"], setup["secret"])
    assert pairing.parse_code(ROBOT["code"].lower().replace("-", " ")) == (setup["lookupId"], setup["secret"])
    assert pairing.parse_code("KPLX-4821-ABCD") is None  # no L in a code
    keys = pairing.derive_proof_keys(setup["lookupId"], setup["secret"])
    assert enc.to_base64url(keys.device) == ROBOT["deviceProofKey"]
    assert enc.to_base64url(keys.family) == ROBOT["familyProofKey"]
    public = [device[k] for k in ("deviceId", "kemPublicKey", "signPublicKey", "kemKeySignature")]
    assert pairing.prove_device(keys.device, setup["lookupId"], *public) == ROBOT["deviceProof"]


def test_only_the_familys_delivery_is_accepted():
    delivery = ROBOT["delivery"]
    stored = {
        "device_id": delivery["deviceId"],
        "account_id": delivery["accountId"],
        "kid_id": delivery["kidId"],
        "family_proof_key": ROBOT["familyProofKey"],
        "delivery": {"key_id": delivery["keyId"], "wrap": delivery["wrap"], "proof": ROBOT["familyProof"]},
    }
    assert pairing.is_from_family(stored)
    assert not pairing.is_from_family({**stored, "account_id": stored["kid_id"]})
    assert not pairing.is_from_family({**stored, "delivery": {**stored["delivery"], "proof": "AAAA"}})


PROMPTS = load("device-prompts")


@pytest.mark.parametrize("case", PROMPTS["cases"], ids=lambda case: case["values"]["personaName"])
def test_prompts(case):
    names = ("personaSoul", "personaName", "companionName", "childName", "childBirthdate",
             "childLanguage", "memory", "parentNotes")
    values = PromptValues(*(case["values"][name] for name in names))
    today = date.fromisoformat(PROMPTS["today"])
    assert render(PROMPTS["parts"], PROMPTS["languages"], values, today) == case["rendered"]


def test_a_key_that_names_someone_else_is_left_out():
    vault = enc.Vault(b"\7" * 32)
    content = {"v": 1, "id": "kid-AAAAAAAAAAAA", "kind": "kid", "subject": "ben", "key": enc.to_base64url(b"\1" * 32)}
    row = {"id": "kid-AAAAAAAAAAAA", "kind": "kid", "subject_id": "mia", "is_current": True}
    vault.load_data_keys([{**row, "key_enc": enc.seal(b"\7" * 32, json.dumps(content), "k1")}])
    assert vault.seal_for("mia", "x").startswith("enc:v1:k1:")
    with pytest.raises(enc.UnknownKeyError):
        vault.open(enc.seal(b"\1" * 32, "x", "kid-AAAAAAAAAAAA"))
