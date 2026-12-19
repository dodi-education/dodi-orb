"""The platform, dodi AI, the thinking model and a parent's app, as far as DODI can tell.

Enough to play a pairing, a conversation, a call and a removal without a server.
"""

import json
import queue
import re
import time
import uuid
from datetime import date

import httpx
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PublicKey

from platform_client import encryption as enc
from platform_client import pairing

UUID = r"[0-9a-f]{8}-[0-9a-f-]{27}"
PROMPTS = {
    "version": "v1",
    "voice": [
        {"text": "{{persona_soul}}"},
        {"when": "has_memory", "text": "Memory: {{memory}}"},
        {"text": "Child: {{child_name}}"},
    ],
    "greetings": {"long": "Greet me!", "short": "Say hi.", "birthday": "Happy birthday!"},
    "memory": [{"text": "Keep the memory. {{persona_soul}}"}],
    "languages": {"de": "German", "fallback": "English"},
}


def wait_for(check, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.005)
    raise AssertionError("timed out")


class _Events(httpx.SyncByteStream):
    def __init__(self, platform):
        self.lines = queue.Queue()
        self.lines.put("retry: 5000\nevent: ready\ndata: {}\n\n")
        self.platform = platform
        platform.streams.append(self)

    def __iter__(self):
        while (text := self.lines.get()) is not None:
            yield text.encode()


class FakePlatform:
    def __init__(self):
        self.account_id = str(uuid.uuid4())
        self.family_key = b"\7" * 32
        self.mia, self.ben = str(uuid.uuid4()), str(uuid.uuid4())
        self.names = {self.mia: "Mia", self.ben: "Ben"}
        self.allowed = [self.mia]
        self.keys = []
        self.vault = enc.Vault(self.family_key)
        for kid in self.names:
            self.new_key(kid)
        self.requests = []
        self.streams = []
        self.is_online, self.is_removed, self.has_credit = True, False, True
        self.memory, self.memory_version, self.birthdate = "Loves mangos", 1, None
        self.days = []
        self.memories = []
        self.syncs = []
        self.answers = []  # what the thinking model says, in order
        self.questions = []
        self.tamper = None  # changes the delivered key: a lying platform
        self.always = None  # one answer to everything: a broken platform
        self.setup = None
        # Calls: this device's row, the family's other Orb, and the one call there can be.
        self.client_id, self.other_id, self.app_id = (str(uuid.uuid4()) for _ in range(3))
        self.calls_enabled, self.can_take_calls = True, None
        self.other_takes_calls, self.other_kids = True, [self.ben]
        self.call = None
        self.call_key = None  # the key of a call the other side started
        self.declined = []  # (call id, reason)

    # -------------------------------------------------------- a parent's app

    def new_key(self, kid):
        key_id, key = f"kid-{enc.to_base64url(uuid.uuid4().bytes[:12])}", uuid.uuid4().bytes * 2
        content = {"v": 1, "id": key_id, "kind": "kid", "subject": kid, "key": enc.to_base64url(key)}
        for row in self.keys:
            row["is_current"] = row["is_current"] and row["subject_id"] != kid
        self.keys.append({
            "id": key_id, "kind": "kid", "subject_id": kid, "is_current": True,
            "key_enc": enc.seal(self.family_key, json.dumps(content), enc.FAMILY_KEY_ID),
        })
        self.vault.load_data_keys(self.keys)

    def create_code(self):
        self.setup = {"lookup_id": "KPHX", "secret": "4821ABCD", "device": None, "answer": None}
        return "KPHX-4821-ABCD"

    def answer_device(self):
        """Check the device that redeemed the code, then hand it the key."""
        wait_for(lambda: self.setup["device"])
        device = self.setup["device"]
        keys = pairing.derive_proof_keys(self.setup["lookup_id"], self.setup["secret"])
        public = [device[k] for k in ("device_id", "kem_public_key", "sign_public_key", "kem_key_signature")]
        if pairing.prove_device(keys.device, self.setup["lookup_id"], *public) != device["proof"]:
            self.setup["answer"] = {"status": "cancelled"}
            return "cancelled"
        kem_key = MLKEM768PublicKey.from_public_bytes(enc.from_base64url(device["kem_public_key"]))
        shared, ciphertext = kem_key.encapsulate()
        nonce = b"\1" * 24
        sealed = enc._aead_seal(self.family_key, None, nonce, enc.derive_key(shared, "dodi/kem-wrap/v1"))
        wrap = {
            "v": 1, "scheme": "kem", "alg": "ml-kem-768", "kemCiphertext": enc.to_base64url(ciphertext),
            "nonce": enc.to_base64url(nonce), "ciphertext": enc.to_base64url(sealed),
        }
        parts = [device["device_id"], self.account_id, self.mia, "k1", *list(wrap.values())[3:]]
        proof = enc.hmac_sha256(keys.family, pairing._message("dodi/pairing/key-proof/v1", *parts))
        delivery = {"key_id": "k1", "wrap": wrap, "proof": enc.to_base64url(proof)}
        if self.tamper:
            self.tamper(delivery)
        self.setup["answer"] = {
            "status": "completed", "account_id": self.account_id, "kid_id": self.mia, "delivery": delivery,
        }
        return "connected"

    def announce(self, event):
        for stream in self.streams:
            stream.lines.put(f"event: {event}\ndata: {{}}\n\n")

    # ------------------------------------------------------- the other device

    def _new_call(self, caller, kind, callee, sealed):
        self.call = {
            "id": str(uuid.uuid4()), "status": "ringing", "caller_client_id": caller, "caller_kind": kind,
            "callee_client_ids": [callee], "sealed_call_key": sealed,
            "created_at": "2026-12-18T10:00:00.000Z", "answered_at": None, "ended_at": None,
        }
        return self.call

    def ring(self, from_app=False, key=None, announce=True):
        """Somebody calls this device: the family's other Orb, or a parent in the app."""
        self.call_key = enc.to_base64url(uuid.uuid4().bytes * 2)
        sealed = enc.seal(key or self.family_key, self.call_key, enc.FAMILY_KEY_ID)
        caller, kind = (self.app_id, "app") if from_app else (self.other_id, "orb")
        call = self._new_call(caller, kind, self.client_id, sealed)
        if announce:
            self.announce("call")
        return call

    def change_call(self, status):
        """What the other side or the platform does: ``answered``, ``declined``, ``cancelled``, ``ended``, ``missed``."""
        self.call["status"] = status
        if status != "answered":
            self.call["sealed_call_key"] = None
        self.announce("call")

    def hang_up(self):
        streams, self.streams = self.streams, []
        for stream in streams:
            stream.lines.put(None)

    def add_day(self, day, *turns, kid=None):
        """``turns``: (role, text)"""
        entries = [
            {"id": str(uuid.uuid4()), "role": role, "text": text, "occurred_at": f"2026-01-01T06:00:0{n}.000Z"}
            for n, (role, text) in enumerate(turns)
        ]
        sealed = self.vault.seal_json_for(kid or self.mia, {"v": 1, "entries": entries})
        row = {"id": str(uuid.uuid4()), "local_date": day, "version": 4, "content_enc": sealed, "status": "open"}
        self.days.append(row)
        return row, entries

    def said(self, day=None):
        day = day or date.today().isoformat()
        row = next((d for d in self.days if d["local_date"] == day), None)
        return [e["text"] for e in self.vault.open_json(row["content_enc"])["entries"]] if row else []

    def count(self, request):
        return sum(1 for r in self.requests if r == request)

    # ------------------------------------------------------------ the server

    def http(self):
        return httpx.Client(transport=httpx.MockTransport(self._handle))

    def _handle(self, request):
        path = re.sub(UUID, "<id>", request.url.path)
        name = f"{request.method} {path}"
        self.requests.append(name)
        if not self.is_online:
            raise httpx.ConnectError("no network")
        if self.always:
            return self.always()
        body = json.loads(request.content) if request.content else {}
        if request.url.host == "api.venice.ai":
            self.questions.append(body)
            answer = self.answers.pop(0)
            if isinstance(answer, int):
                return httpx.Response(answer)
            return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})
        setup = self.setup
        if path == "/api/device-setups/redeem":
            if not setup or setup["lookup_id"] != body["lookup_id"]:
                return httpx.Response(404, json={"code": "NOT_FOUND"})
            if setup["device"]:
                return httpx.Response(409, json={"code": "CODE_USED"})
            setup["device"] = body
            return httpx.Response(200, json={"status": "waiting"})
        if path == "/api/device-setups/status":
            return httpx.Response(200, json=setup["answer"] or {"status": "waiting"})
        if self.is_removed:
            return httpx.Response(401, json={"error": "removed", "code": "DEVICE_UNPAIRED"})
        if path.endswith("/challenge"):
            return httpx.Response(200, json={"nonce": "nonce"})
        if path.endswith("/token"):
            return httpx.Response(200, json={"token": f"t{len(self.requests)}"})
        assert request.headers["authorization"].startswith("Bearer t")
        return self._signed_in(name, request, body)

    def _signed_in(self, name, request, body):
        found, params = re.search(UUID, request.url.path), request.url.params
        kid = found[0] if found else params.get("kid")

        def reply(value, status=200):
            return httpx.Response(status, content=json.dumps(value))  # json=None would send nothing

        if name == "GET /api/authorized-clients/self":
            return reply({"id": self.client_id, "kind": "orb", "kid_ids": self.allowed})
        if "/api/calls" in name:
            return self._calls(name, body, reply)
        if name == "DELETE /api/authorized-clients/self":
            self.is_removed = True
            return reply({"ok": True})
        if name == "GET /api/authorized-clients/self/events":
            return httpx.Response(200, stream=_Events(self))
        if name == "GET /api/authorized-clients/self/context":
            seal = self.vault.seal_for
            return reply({
                "kid": {
                    "id": kid,
                    "display_name": seal(kid, self.names[kid]),
                    "birthdate": self.birthdate and seal(kid, self.birthdate),
                    "language": "de",
                    "parent_notes": None,
                    "memory": seal(kid, self.memory),
                    "memory_version": self.memory_version,
                },
                "companion_name_enc": None,
                "persona": {"id": str(uuid.uuid4()), "name": "Dodi", "soul": "Be a pirate."},
                "models": {
                    "voice": {"provider": "xai", "model": "grok-voice", "voice": "eve"},
                    "thinking": {"provider": "venice", "model": "thinker"},
                },
                "prompts": {"version": "v1"} if params.get("prompts") == "v1" else PROMPTS,
            })
        if name == "GET /api/vault/data-keys":
            return reply({"keys": [k for k in self.keys if k["subject_id"] in self.allowed]})
        if name == "GET /api/kids":
            return reply([
                {"id": k, "display_name": self.vault.seal_for(k, n)}
                for k, n in self.names.items() if k in self.allowed
            ])
        if name == "GET /api/kids/<id>/transcripts":
            if "date" in params:
                return reply(next((d for d in self.days if d["local_date"] == params["date"]), None))
            return reply([d for d in self.days if d["status"] == "open"])
        if name == "POST /api/kids/<id>/transcripts":
            return self._save_day(kid, body)
        if name == "GET /api/kids/<id>/memories":
            return reply(self.memories)
        if name == "POST /api/kids/<id>/memory-sync":
            if body.get("expectedMemoryVersion", self.memory_version) != self.memory_version:
                return reply({"code": "MEMORY_CHANGED"}, 409)
            self.syncs.append(body)
            closed = {d["id"] for d in body["processedTranscripts"]}
            self.days = [{**d, "status": "processed"} if d["id"] in closed else d for d in self.days]
            return reply({"memoryVersion": self.memory_version + 1})
        if name == "POST /api/device/voice-token":
            if not self.has_credit:
                return reply({"error": "insufficient_balance"}, 402)
            return reply({"provider": "xai", "token": "eph-1"})
        if name == "POST /api/device/thinking-key":
            return reply({"provider": "venice", "apiKey": "vk-short"})
        raise AssertionError(f"no route {name}")

    def _calls(self, name, body, reply):
        call = self.call
        is_live = call is not None and call["status"] in ("ringing", "answered")

        def refuse(code):
            return reply({"error": code.lower(), "code": code}, 409)

        if name == "GET /api/calls/targets":
            other = {"id": self.other_id, "kind": "orb", "name": "dodi-living-room", "kid_ids": self.other_kids}
            return reply({"is_enabled": self.calls_enabled, "targets": [other] if self.other_takes_calls else []})
        if name == "PUT /api/calls/availability":
            self.can_take_calls = body["can_take_calls"]
            return reply({"can_take_calls": self.can_take_calls})
        if name == "POST /api/calls":
            if not self.calls_enabled:
                return refuse("NOT_ENABLED")
            if is_live:
                return refuse("BUSY")
            if body["callee_client_id"] != self.other_id or not self.other_takes_calls:
                return refuse("NOT_REACHABLE")
            call = self._new_call(self.client_id, "orb", self.other_id, body["sealed_call_key"])
            return reply({"call": call, "rtc": {"url": "wss://rtc.test", "token": "room-token"}}, 201)
        if name == "GET /api/calls/current":
            return reply(call) if is_live else httpx.Response(204)
        if name == "POST /api/calls/<id>/accept":
            if not is_live or call["status"] != "ringing" or call["caller_client_id"] == self.client_id:
                return refuse("NOT_RINGING")
            call["status"] = "answered"
            return reply({"call": call, "rtc": {"url": "wss://rtc.test", "token": "room-token"}})
        if name == "POST /api/calls/<id>/decline":
            self.declined.append((call["id"], body.get("reason")))
            if is_live:
                call.update(status="declined", sealed_call_key=None)
            return httpx.Response(204)
        if name == "POST /api/calls/<id>/end":
            if is_live:
                call.update(status="cancelled" if call["status"] == "ringing" else "ended", sealed_call_key=None)
            return httpx.Response(204)
        raise AssertionError(f"no route {name}")

    def _save_day(self, kid, body):
        current = next(k["id"] for k in self.keys if k["subject_id"] == kid and k["is_current"])
        if body["contentEnc"].split(":")[2] != current:
            return httpx.Response(409, json={"code": "KEY_OUTDATED"})
        known = next((d for d in self.days if d["local_date"] == body["localDate"]), None)
        if (known["version"] if known else 0) != body["expectedVersion"]:
            return httpx.Response(409, json={"code": "VERSION_CONFLICT", "transcript": known})
        day = {
            "id": known["id"] if known else str(uuid.uuid4()),
            "local_date": body["localDate"],
            "version": body["expectedVersion"] + 1,
            "content_enc": body["contentEnc"],
            "status": "open",
        }
        self.days = [*(d for d in self.days if d is not known), day]
        return httpx.Response(201, json={"transcript": day})
