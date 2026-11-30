"""Refresh due usage records. The state file contains only dashboard fields."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from api_reader import READERS as API_READERS, calendar_date, valid_expiry_date

SUBSCRIPTIONS = ("chatgpt-pro", "claude", "google", "google-secondary", "devin", "grokbot", "cursor", "zai")
ORDINARY_APIS = ("runway-api", "elevenlabs-api", "tavily-api", "firecrawl-api", "x-api", "x-app-api", "v0-api")
INTERVALS = dict.fromkeys(SUBSCRIPTIONS, 1800) | dict.fromkeys(ORDINARY_APIS, 21600) | dict.fromkeys(("openai-api", "anthropic-api"), 86400)


PROVIDER_SECRETS = {
    account: (reader.secret, *reader.extra_secrets) for account, reader in API_READERS.items()
} | {"zai": ("ZAI_API_KEY",)}
KNOWN_SECRETS = {name for names in PROVIDER_SECRETS.values() for name in names}


def utcnow():
    return datetime.now(timezone.utc)


def timestamp(text):
    if not isinstance(text, str):
        return None
    try:
        d = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return d if d.utcoffset() is not None else None
    except ValueError:
        return None


def due(record, seconds, now):
    prior = timestamp(record.get("lastAttempt"))
    if not prior:
        return True
    age = (now - prior).total_seconds()
    return age < 0 or age >= seconds


def short(value, size=220):
    if not isinstance(value, str):
        return None
    return " ".join(value.split())[:size] or None


def reading(obj):
    if not isinstance(obj, dict) or not isinstance(obj.get("rows"), list) or len(obj["rows"]) > 64:
        raise ValueError("Invalid rows")
    clean = {"rows": []}
    for key in ("balance", "login", "plan"):
        if value := short(obj.get(key)):
            clean[key] = value
    for row in obj["rows"]:
        if not isinstance(row, dict) or not (name := short(row.get("name"))):
            raise ValueError("Missing window")
        remaining = row.get("remaining")
        if remaining is not None and (type(remaining) not in (float, int) or not math.isfinite(remaining) or not 0 <= remaining <= 100):
            raise ValueError("Invalid percentage")
        resets_at = row.get("resetsAt")
        if resets_at is not None and not timestamp(resets_at):
            raise ValueError("Invalid reset date")
        item = {"name":name, "remaining":remaining, "resetsAt":resets_at, "note":short(row.get("note"))}
        if (amount := short(row.get("amount"))):
            item["amount"] = amount
        if (expiries := row.get("expiries")) is not None:
            item["expiries"] = credit_expiries(expiries)
        if "expiresOn" in row:
            if calendar_date(row["expiresOn"]) is None:
                raise ValueError("Invalid credit expiry date")
            item["expiresOn"] = row["expiresOn"]
        if "expiryDates" in row:
            dates = row["expiryDates"]
            if not isinstance(dates, list) or not all(valid_expiry_date(entry) for entry in dates):
                raise ValueError("Invalid credit expiry dates")
            item["expiryDates"] = [{key: entry[key] for key in ("on", "amount") if key in entry} for entry in dates]
        clean["rows"].append(item)
    if not clean["rows"] and not clean.get("balance"):
        raise ValueError("Empty reading")
    count, expiry = obj.get("resets"), obj.get("expiry")
    if count is not None and (type(count) is not int or count < 0):
        raise ValueError("Invalid reset count")
    if expiry is not None and not timestamp(expiry):
        raise ValueError("Invalid expiry")
    clean.update(resets=count, expiry=expiry)
    if (grants := obj.get("grants")) is not None:
        clean["grants"] = reset_grants(grants, count)
    return clean


def credit_expiries(items):
    # Separately expiring credit amounts shown together in one row.
    if not isinstance(items, list) or len(items) > 8:
        raise ValueError("Invalid credit expiries")
    clean = []
    for item in items:
        if not isinstance(item, dict) or not timestamp(item.get("at")) or not (amount := short(item.get("amount"), 40)):
            raise ValueError("Invalid credit expiry")
        clean.append({"at":item["at"], "amount":amount})
    return clean


def reset_grants(grants, count):
    # Optional per-credit detail; absent means unknown, [] only means an explicit zero,
    # null expiry must be stated (does not expire), and it never exceeds the known total.
    if type(count) is not int or not isinstance(grants, list) or len(grants) > 64 or (count and not grants):
        raise ValueError("Invalid reset grants")
    clean = []
    for grant in grants:
        if not isinstance(grant, dict) or grant.get("type") not in ("Full", "Reset") or "expiry" not in grant:
            raise ValueError("Invalid reset grant")
        expiry, number = grant["expiry"], grant.get("count")
        if (expiry is not None and not timestamp(expiry)) or type(number) is not int or number < 1:
            raise ValueError("Invalid reset grant")
        clean.append({"type":grant["type"], "expiry":expiry, "count":number})
    if sum(grant["count"] for grant in clean) > count:
        raise ValueError("Reset grants exceed count")
    return clean


def public_error(account, reason):
    # Only fixed public messages reach the served file, independent of reader stderr.
    lower = reason.lower() if isinstance(reason, str) else ""
    if "credit baseline" in lower:
        return "Credit baseline needs review"
    if "admin" in lower and account in ("openai-api", "anthropic-api"):
        return "Organization billing access required"
    if any(word in lower for word in ("sign in", "sign-in", "login", "signed in", "session expired", "401", "403")):
        return "Check the saved account sign-in or its permissions"
    if any(word in lower for word in ("credential", "secret", "profile")):
        return "Scoped credential unavailable"
    if "not installed" in lower:
        return "Usage tool is not installed"
    if any(word in lower for word in ("time out", "timeout", "timed out")):
        return "Provider timed out"
    if "429" in lower or "rate limit" in lower:
        return "Provider rate-limited this check"
    return "Usage could not be verified"


def poll(account, directory):
    if account in SUBSCRIPTIONS:
        command = [sys.executable, "-B", str(Path(__file__).with_name("subscription_reader.py")), account]
    else:
        # API readers may use private state such as a recorded credit baseline.
        command = [sys.executable, "-B", str(Path(__file__).with_name("api_reader.py")),
                   "--state-dir", str(Path(directory).resolve()), account]
    allowed = PROVIDER_SECRETS.get(account, ())
    env = {name: value for name, value in os.environ.items()
           if name.upper() not in KNOWN_SECRETS or name.upper() in allowed}
    try:
        run = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=130, env=env,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if len(run.stdout) > 1_000_000:
            return None, "Invalid provider response"
        obj = json.loads(run.stdout.decode("utf-8-sig"))
        if run.returncode or "error" in obj:
            return None, public_error(account, obj.get("error") if isinstance(obj, dict) else "")
        return reading(obj), None
    except subprocess.TimeoutExpired:
        return None, "Provider timed out"
    except (ValueError, TypeError, OverflowError, OSError):
        return None, "Usage could not be verified"


@contextmanager
def single_writer(directory):
    # Lock ownership follows the open handle, including after crashes or reboots.
    with (directory / "refresh.lock").open("a+b") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
            return
        yield True


def persist(path, state):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(state, f, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def refresh(directory, selected, force=False, reader=None):
    reader = reader or (lambda account: poll(account, directory))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "usage.json"
    with single_writer(directory) as acquired:
        if not acquired:
            return
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {"version":1, "accounts":{}}
        if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(state.get("accounts"), dict):
            raise ValueError("Unrecognized private usage state")
        for account in selected:
            item = state["accounts"].get(account, {})
            if not force and not due(item, INTERVALS[account], utcnow()):
                continue
            result, error = reader(account)
            when = utcnow().isoformat(timespec="seconds")
            record = dict(item, lastAttempt=when, error=error, intervalSeconds=INTERVALS[account])
            if result is not None:
                record.update(data=result, lastSuccess=when)
            state["accounts"][account] = record
            persist(path, state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--only", choices=INTERVALS, action="append", required=True,
                        help="Provider ID to collect. Repeat to collect several.")
    args = parser.parse_args()
    refresh(args.state_dir, dict.fromkeys(args.only), args.force)
