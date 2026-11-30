"""Read quota fields from the signed-in Windows Devin CLI's native status cache."""

import base64
import binascii
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
import threading


class DevinUnavailable(ValueError):
    """An actionable, non-sensitive status for the dashboard."""


def fields(data):
    """Decode the scalar and length-delimited fields in Devin's bundled protobuf schema."""
    pos = 0
    result = {}

    def varint():
        nonlocal pos
        value = 0
        for shift in range(0, 70, 7):
            if pos >= len(data):
                break
            byte = data[pos]
            pos += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("Invalid status data")

    while pos < len(data):
        tag = varint()
        number, wire = divmod(tag, 8)
        if number == 0:
            raise ValueError("Invalid status field")
        if wire == 0:
            value = varint()
        elif wire in (1, 2, 5):
            size = varint() if wire == 2 else {1: 8, 5: 4}[wire]
            if size > len(data) - pos:
                raise ValueError("Truncated status")
            value = data[pos:pos + size]
            pos += size
        else:
            raise ValueError("Unsupported status format")
        result[number] = value
    return result


def quota(record, email, now):
    # UserStatus.email = 7, .plan_status = 13. PlanStatus and PlanInfo fields are
    # defined in the official desktop client's bundled exa.codeium_common_pb schema.
    stamp = record["fetched_at_secs"]
    if not isinstance(stamp, int) or not 0 <= now - stamp <= 900:
        return None
    payload = record["payload"]
    buf = base64.b64decode(payload, validate=True) if isinstance(payload, str) else bytes(payload)
    user = fields(buf)
    if user.get(7, b"").decode().casefold() != email.casefold():
        return None
    status = fields(user[13])
    plan = fields(status.get(1, b""))
    rows = []
    for name, percent, reset, hidden in (("Weekly", 15, 18, 37), ("Daily", 14, 17, 36)):
        if plan.get(hidden) or not isinstance(status.get(reset), int):
            continue
        if status[reset] <= now:
            continue
        # Native non-optional proto3 int32 encodes zero by omitting the field.
        remaining = status.get(percent, 0)
        if remaining is not None and (not isinstance(remaining, int) or not 0 <= remaining <= 100):
            continue
        when = datetime.fromtimestamp(status[reset], timezone.utc).isoformat()
        rows.append({"name": name, "remaining": remaining, "resetsAt": when})
    if not rows:
        return None
    return {"rows": rows, "resets": None, "expiry": None, "login": email}


def cached_result(root, email, started):
    candidates = []
    now = time.time()
    for path in (root / "devin/cli").glob("user_status.*.bin"):
        try:
            if path.stat().st_size > 3_000_000:
                continue
            record = json.loads(path.read_bytes())
            if record["fetched_at_secs"] < started:
                continue
            value = quota(record, email, now)
            if value:
                candidates.append((record["fetched_at_secs"], value))
        except (KeyError, ValueError, TypeError, OSError, OverflowError, AttributeError, binascii.Error):
            continue
    return max(candidates, key=lambda entry: entry[0])[1] if candidates else None


def read():
    if not os.environ.get("LOCALAPPDATA"):
        raise DevinUnavailable("The native Devin client is unavailable on this machine.")
    root = Path(os.environ["LOCALAPPDATA"])
    exe = root / "Programs/Devin/resources/app/extensions/windsurf/devin/bin/devin.exe"
    if not exe.is_file():
        raise DevinUnavailable("The native Devin client is unavailable on this machine.")
    options = dict(capture_output=True, timeout=12, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        auth = subprocess.run([exe, "auth", "status"], **options)
        text = auth.stdout.decode("utf-8", "replace")
        match = re.search(r"(?m)^\s*Email:[ \t]*([^\s@]+@[^\s@]+)[ \t\r]*$", text)
        if auth.returncode or not match:
            raise DevinUnavailable("Sign in to the native Devin client.")
        email = match[1]
        tier = re.search(r"(?m)^\s*Tier:[ \t]*([^\r\n]{1,70})", text)
        # ACP initialization alone warms UserStatus. No session/new or session/prompt.
        init = {"jsonrpc":"2.0","id":1,"method":"initialize","params":{
            "protocolVersion":1,"clientCapabilities":{},
            "clientInfo":{"name":"usage-dashboard","version":"1"}}}
        # Hold stdin open until the server replies; EOF before initialization can
        # cause the client to exit without updating its cache.
        started = int(time.time()) - 1
        with subprocess.Popen([exe, "acp", "--process-model", "in-process"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            timer = threading.Timer(12, proc.kill)
            timer.start()
            try:
                proc.stdin.write((json.dumps(init) + "\n").encode())
                proc.stdin.flush()
                for line in proc.stdout:
                    reply = json.loads(line)
                    if isinstance(reply, dict) and reply.get("id") == 1:
                        if not isinstance(reply.get("result"), dict):
                            raise DevinUnavailable("Devin could not initialize the local quota reader.")
                        break
                else:
                    raise DevinUnavailable("Devin did not answer the local quota check.")
                deadline = time.monotonic() + 6
                while True:
                    result = cached_result(root, email, started)
                    if result:
                        break
                    if time.monotonic() >= deadline or proc.poll() is not None:
                        raise DevinUnavailable("Devin did not return fresh quotas for its signed-in account.")
                    time.sleep(0.2)
            finally:
                timer.cancel()
                proc.terminate()
        if tier:
            result["plan"] = tier[1].strip()
        return result
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        raise DevinUnavailable("The native Devin usage check could not finish.") from exc
