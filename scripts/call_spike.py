#!/usr/bin/env python3
"""Try a call's audio on a real Orb, before calls are switched on for anybody.

Calls have never run on the hardware. This script answers the three open
questions with the same code a call uses (``src/calls/rtc.py``):

1. Does the rtc library load on this Pi?
2. Does a call connect, encrypted, with echo cancellation between the speaker
   and the microphone? Join the same room from a laptop with headphones and
   talk: if you hear yourself coming back from the Orb, the echo is not gone.
   Run it again with ``--no-echo-cancellation`` to hear the difference.
3. How warm does the Pi get? Temperature and load are printed every few
   seconds. Throttling starts at 80 °C; run it for ten minutes inside the plush.

Usage (stop the service first, it holds the sound card)::

    sudo systemctl stop dodi
    venv/bin/python scripts/call_spike.py URL TOKEN KEY [--seconds 600]

``URL`` is the rtc server (``ws://192.168.1.10:7880`` for a local dev server),
``TOKEN`` opens one room for one participant, ``KEY`` is the shared key both
sides type in (any text; the laptop must use the same one, with encryption
switched on).

For a local dev server (``livekit-server --dev``, key ``devkey`` / ``secret``)
the script can make the tokens itself::

    venv/bin/python scripts/call_spike.py --dev-token spike orb      # for the Orb
    venv/bin/python scripts/call_spike.py --dev-token spike laptop   # for the laptop

Nothing here talks to the dodi platform, and nothing is recorded.
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import platform
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR / "src"))

REPORT_SECONDS = 5.0
THERMAL_FILE = Path("/sys/class/thermal/thermal_zone0/temp")
FREQUENCY_FILE = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")


def dev_token(room: str, identity: str, key: str = "devkey", secret: str = "secret") -> str:
    """A token for a dev server, valid for an hour. Never use those keys anywhere else."""

    def part(value: bytes) -> bytes:
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    now = int(time.time())
    grant = {"room": room, "roomJoin": True, "canPublish": True, "canSubscribe": True}
    claims = {"iss": key, "sub": identity, "nbf": now - 10, "exp": now + 3600, "video": grant}
    signed = part(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()) + b"." + part(json.dumps(claims).encode())
    return (signed + b"." + part(hmac.new(secret.encode(), signed, hashlib.sha256).digest())).decode()


def temperature() -> str:
    try:
        return f"{int(THERMAL_FILE.read_text()) / 1000:.1f} °C"
    except (OSError, ValueError):
        return "no sensor"


def frequency() -> str:
    try:
        return f"{int(FREQUENCY_FILE.read_text()) / 1000:.0f} MHz"
    except (OSError, ValueError):
        return "?"


def check_library() -> bool:
    print(f"[1] rtc library on {platform.machine()}, Python {platform.python_version()}")
    try:
        from livekit import rtc
    except Exception as error:
        print(f"    FAILED: {type(error).__name__}: {error}")
        print("    Run scripts/install.sh again, or: venv/bin/pip install -r requirements.txt")
        return False
    print(f"    OK: livekit {getattr(rtc, '__version__', '?')}")
    return True


def show_devices(input_name, output_name) -> None:
    import sounddevice as sd

    from calls.rtc import find_device

    print("[2] sound devices (found by name, never by number)")
    for index, device in enumerate(sd.query_devices()):
        ins, outs = device.get("max_input_channels", 0), device.get("max_output_channels", 0)
        print(f"    {index}: {device.get('name')}  (in {ins}, out {outs})")
    chosen_in, chosen_out = find_device(input_name, "input"), find_device(output_name, "output")
    print(f"    microphone: {input_name!r} -> {'default' if chosen_in is None else chosen_in}")
    print(f"    speaker:    {output_name!r} -> {'default' if chosen_out is None else chosen_out}")


async def call(args, input_name, output_name) -> int:
    from calls.rtc import LiveKitRoom

    echo = "on" if not args.no_echo_cancellation else "OFF"
    print(f"[3] joining {args.url} (encrypted, echo cancellation {echo})")
    room = LiveKitRoom(
        input_device=input_name,
        output_device=output_name,
        echo_cancellation=not args.no_echo_cancellation,
    )
    started = time.monotonic()
    try:
        await room.connect(args.url, args.token, args.key)
    except Exception as error:
        print(f"    FAILED: {type(error).__name__}: {error}")
        return 1
    print(f"    OK: in the room after {time.monotonic() - started:.1f} s. The microphone is ON.")
    print("    Join from the laptop now, with headphones, the same key and encryption on.")
    print(f"[4] temperature and load every {REPORT_SECONDS:.0f} s (Ctrl+C ends the call)")
    hottest = 0.0
    try:
        while room.is_connected and time.monotonic() - started < args.seconds:
            await asyncio.sleep(REPORT_SECONDS)
            load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
            try:
                hottest = max(hottest, int(THERMAL_FILE.read_text()) / 1000)
            except (OSError, ValueError):
                pass
            peers = len(room._room.remote_participants) if room._room is not None else 0
            print(
                f"    {time.monotonic() - started:5.0f} s  {temperature():>9}  load {load:4.2f}  "
                f"cpu {frequency():>8}  others in the room: {peers}"
            )
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await room.close()
    print(f"    Call ended. The microphone is off. Hottest: {hottest:.1f} °C (throttling starts at 80 °C).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Try a call's audio on a real Orb.")
    parser.add_argument("url", nargs="?", help="rtc server, e.g. ws://192.168.1.10:7880")
    parser.add_argument("token", nargs="?", help="token for one room and one participant")
    parser.add_argument("key", nargs="?", help="shared key, the same text on both sides")
    parser.add_argument("--seconds", type=float, default=600.0, help="how long to stay (default: ten minutes)")
    parser.add_argument("--no-echo-cancellation", action="store_true", help="to hear what it is good for")
    parser.add_argument("--input-device", help="microphone name (default: audio.input_device of the settings)")
    parser.add_argument("--output-device", help="speaker name (default: the system's default output)")
    parser.add_argument("--dev-token", nargs=2, metavar=("ROOM", "IDENTITY"),
                        help="print a token for a local dev server (devkey/secret) and exit")
    args = parser.parse_args()

    if args.dev_token:
        print(dev_token(*args.dev_token))
        return 0
    if not (args.url and args.token and args.key):
        parser.error("URL, TOKEN and KEY are needed (or --dev-token ROOM IDENTITY)")

    audio = {}
    for name in ("settings.json", "default_settings.json"):
        try:
            audio = json.loads((PROJECT_DIR / "config" / name).read_text()).get("audio", {})
            break
        except (OSError, ValueError):
            continue
    input_name = args.input_device or audio.get("input_device")
    output_name = args.output_device or audio.get("output_device")

    if not check_library():
        return 1
    show_devices(input_name, output_name)
    try:
        return asyncio.run(call(args, input_name, output_name))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
