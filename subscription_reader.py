#!/usr/bin/env python3
"""Read one subscription allowance for the usage dashboard.

Usage: python subscription_reader.py ACCOUNT_ID

ACCOUNT_ID is one of: chatgpt-pro, claude, google, google-secondary, devin,
grokbot, cursor, zai.

On success, stdout carries exactly one JSON object:
  {"rows": [{"name", "remaining", "resetsAt", "note"?}], "resets", "expiry",
   "grants"?: [{"type": "Full"|"Reset", "expiry", "count"}],
   "login"?, "balance"?, "plan"?}
"grants" (ChatGPT Pro only) is present when Codex returned usable reset-credit
detail ([] only for a zero count); see reset_grants for what its sum and null
expiry mean.
On an expected failure, stdout carries {"error": "short reason"} and the exit
status is nonzero. Provider responses, credentials and exception text are never
printed; every value is normalized before output.

Sources (all read-only, standard-library Python on Windows):
  chatgpt-pro  Native Windows `codex app-server`: account/read, then
               account/rateLimits/read only after the signed-in email matches
               the configured account. Reset credits are counted, never
               redeemed.
  claude       CodexBar's native Claude CLI usage command in WSL.
  devin        Windows Devin auth status and ACP initialization, via devin_usage.
  google       WSL `agy --print /usage`, a local slash command. The reader
               requires a /usage-capable agy and rejects any report with turns
               or tokens.
  google-secondary  The same /usage reading for the second Google AI Pro account
               through its own WSL launcher, agy-secondary. A missing launcher is
               reported as not installed; it never falls back to agy.
  cursor,      WSL CodexBar with its saved Cursor logins: the private
  grokbot      cursor-profiles.json primary slot is Cursor Pro; the secondary
               slot is the X-linked account whose Grok Bot pool is read.
  zai          WSL CodexBar with ZAI_API_KEY from the process environment
               and a fresh private CodexBar config for that command.

No reader signs in, opens a browser, refreshes credentials or starts a model turn.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import glob
import json
import math
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

import devin_usage


WSL_DISTRO = os.environ.get('DASHBOARD_WSL_DISTRO')
WSL_CODEXBAR = os.environ.get('DASHBOARD_WSL_CODEXBAR', 'codexbar')
WSL_AGY = os.environ.get('DASHBOARD_WSL_AGY', 'agy')
WSL_AGY_SECONDARY = os.environ.get('DASHBOARD_WSL_AGY_SECONDARY', 'agy-secondary')
COMMAND_NOT_RUN = (126, 127)  # timeout(1): the command could not be run or found
CURSOR_PROFILE_MAP = '$HOME/.config/codexbar/cursor-profiles.json'
AGY_MIN_USAGE_VERSION = (1, 1, 11)  # First agy release with the /usage report.
MAX_HTTP_BYTES = 64 * 1024 * 1024
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
EMAIL = re.compile(r'[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}')


class ReaderError(Exception):
    """An expected failure whose message is already safe to print."""


# --- normalization ---------------------------------------------------------

def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def percent(value):
    value = number(value)
    if value is None:
        return None
    value = round(min(100.0, max(0.0, float(value))), 1)
    return int(value) if value.is_integer() else value


def remaining_from_used(used):
    used = number(used)
    return None if used is None else percent(100 - used)


def iso_utc(value):
    """Return an explicit-UTC ISO 8601 instant, or None for anything ambiguous."""
    if isinstance(value, str) and re.fullmatch(r'\d{9,13}', value.strip()):
        value = int(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            return None
        seconds = value / 1000 if value > 1e11 else value
        if not 946684800 <= seconds <= 4102444800:  # 2000 through 2100
            return None
        moment = datetime.fromtimestamp(seconds, timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(('Z', 'z')):
            text = text[:-1] + '+00:00'
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        if moment.tzinfo is None:
            return None  # A device's local zone must never decide a reset.
    else:
        return None
    moment = moment.astimezone(timezone.utc)
    if moment.microsecond >= 500000:  # Report 20:59:59.9 as the 21:00 it means.
        moment += timedelta(seconds=1)
    return moment.replace(microsecond=0).strftime('%Y-%m-%dT%H:%M:%SZ')


def window_name(minutes):
    minutes = number(minutes)
    if minutes is None or minutes <= 0:
        return None
    minutes = int(round(minutes))
    named = {300: 'Five-hour', 1440: 'Daily', 10080: 'Weekly'}
    if minutes in named:
        return named[minutes]
    if 40320 <= minutes <= 44640:  # A 28- to 31-day billing cycle.
        return 'Monthly'
    if minutes % 1440 == 0:
        return f'{minutes // 1440}-day'
    if minutes % 60 == 0:
        return f'{minutes // 60}-hour'
    return f'{minutes}-minute'


def label(value, limit=60):
    """Provider display text, reduced to one short printable line."""
    if not isinstance(value, str):
        return None
    text = ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in value).split())
    if not text:
        return None
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def email(value):
    text = value.strip().lower() if isinstance(value, str) else ''
    return text if EMAIL.fullmatch(text) else None


def plan_label(value):
    text = label(value, 40)
    if not text:
        return None
    if text.islower() or '_' in text:
        text = ' '.join(part.capitalize() for part in re.split(r'[_\s]+', text) if part)
    return text


def row(name, remaining, resets_at, note=None):
    item = {'name': name, 'remaining': remaining, 'resetsAt': resets_at}
    if note:
        item['note'] = note
    return item


GRANT_TYPES = ('Full', 'Reset')


def clean_grants(grants, resets):
    """Validate per-credit reset details against the known total.

    An empty list is only the explicit zero; a positive total with no usable
    detail omits grants. A null expiry must be stated, never assumed.
    """
    if not isinstance(grants, list) or resets is None:
        raise ReaderError('Provider usage format changed (reset details without a count)')
    if not grants and resets:
        raise ReaderError('Provider usage format changed (empty reset details for a positive count)')
    clean = []
    for grant in grants:
        if not isinstance(grant, dict) or 'expiry' not in grant:
            raise ReaderError('Provider usage format changed (invalid reset credit)')
        kind, expiry, count = grant.get('type'), grant['expiry'], grant.get('count')
        if kind not in GRANT_TYPES or (expiry is not None and iso_utc(expiry) != expiry) \
                or not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise ReaderError('Provider usage format changed (invalid reset credit)')
        clean.append({'type': kind, 'expiry': expiry, 'count': count})
    if sum(grant['count'] for grant in clean) > resets:
        raise ReaderError('Provider usage format changed (more reset credits than available)')
    return clean


def finish(rows, *, resets=None, expiry=None, grants=None, login=None, balance=None, plan=None):
    """Validate the exchange contract before anything reaches stdout."""
    clean = []
    for item in rows:
        name = label(item.get('name'))
        if not name:
            raise ReaderError('Provider usage format changed (unnamed window)')
        remaining = item.get('remaining')
        if remaining is not None and percent(remaining) != remaining:
            raise ReaderError('Provider usage format changed (invalid percentage)')
        resets_at = item.get('resetsAt')
        if resets_at is not None and iso_utc(resets_at) != resets_at:
            raise ReaderError('Provider usage format changed (invalid reset time)')
        entry = row(name, remaining, resets_at, label(item.get('note'), 80))
        if entry not in clean:
            clean.append(entry)
    balance = label(balance, 60)
    if not clean and not balance:
        raise ReaderError('Provider returned no usage windows')
    out = {
        'rows': clean,
        'resets': resets if isinstance(resets, int) and not isinstance(resets, bool) and resets >= 0 else None,
        'expiry': iso_utc(expiry),
    }
    if grants is not None:
        out['grants'] = clean_grants(grants, out['resets'])
    if email(login):
        out['login'] = email(login)
    if balance:
        out['balance'] = balance
    if plan_label(plan):
        out['plan'] = plan_label(plan)
    return out


def decimal_amount(value, unit, places=2):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite():
        return None
    text = f'{amount:,.{places}f}'
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return f'{text} {unit}'


# --- process and HTTP helpers ----------------------------------------------

def run(command, timeout, what, *, env=None):
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=env,
            creationflags=NO_WINDOW,
        )
    except FileNotFoundError:
        raise ReaderError(f'{what} is not installed') from None
    except subprocess.TimeoutExpired:
        raise ReaderError(f'{what} timed out') from None
    except OSError:
        raise ReaderError(f'{what} could not start') from None
    return (result.returncode,
            result.stdout.decode('utf-8', 'replace'),
            result.stderr.decode('utf-8', 'replace'))


def wsl_executable():
    system = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'wsl.exe'
    return str(system) if system.is_file() else 'wsl.exe'


def wsl_command(args, timeout):
    """A Linux command in the WSL distro, bounded inside WSL as well as here."""
    distro = ['-d', WSL_DISTRO] if WSL_DISTRO else []
    return [wsl_executable(), *distro, '--cd', '/tmp', '--exec',
            'timeout', '-k', '5', str(timeout), *args]


def wsl(args, timeout, what):
    return run(wsl_command(args, timeout), timeout + 20, what)


def parse_json(text):
    """Parse a JSON document, tolerating notice lines printed before it."""
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for match in re.finditer(r'(?m)^[ \t]*[\[{]', text):
        try:
            value, _ = decoder.raw_decode(text, match.end() - 1)
        except json.JSONDecodeError:
            continue
        if isinstance(value, (dict, list)):
            return value
    return None


# --- ChatGPT Pro: native Codex app-server ------------------------------------

def codex_executable():
    found = shutil.which('codex.exe')
    if found:
        return found
    installs = glob.glob(os.path.expanduser('~/.local/share/codex-cli/*/bin/codex.exe'))
    versions = sorted(installs, key=lambda p: [int(x) for x in re.findall(r'\d+', Path(p).parts[-3])])
    return versions[-1] if versions else shutil.which('codex')


class AppServer:
    def __init__(self, command, deadline):
        self.deadline = deadline
        try:
            self.process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
            )
        except OSError:
            raise ReaderError('Codex app-server could not start') from None
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def request(self, request_id, method, params):
        self.send({'id': request_id, 'method': method, 'params': params})
        while True:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise ReaderError('Codex app-server timed out')
            try:
                line = self.lines.get(timeout=min(left, 1))
            except queue.Empty:
                continue
            if line is None:
                raise ReaderError('Codex app-server stopped unexpectedly')
            message = parse_json(line.decode('utf-8', 'replace'))
            if not isinstance(message, dict) or message.get('id') != request_id or 'method' in message:
                continue  # Notifications and unrelated server requests.
            if 'error' in message:
                raise ReaderError(f'Codex app-server rejected {method}')
            result = message.get('result')
            if not isinstance(result, dict):
                raise ReaderError(f'Codex app-server returned an unreadable {method} result')
            return result

    def send(self, message):
        try:
            self.process.stdin.write((json.dumps(message) + '\n').encode())
            self.process.stdin.flush()
        except OSError:
            raise ReaderError('Codex app-server stopped unexpectedly') from None

    def close(self):
        try:
            self.process.stdin.close()
            self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait(timeout=5)
        finally:
            self.process.stdout.close()


def read_chatgpt_pro(command=None):
    if command is None:
        executable = codex_executable()
        if not executable:
            raise ReaderError('Codex is not installed on Windows')
        command = [executable, 'app-server']
    expected = email(os.environ.get('DASHBOARD_CHATGPT_EMAIL'))
    if not expected:
        raise ReaderError('Set DASHBOARD_CHATGPT_EMAIL to the expected Codex account')
    server = AppServer(command, time.monotonic() + 60)
    try:
        server.request(1, 'initialize', {'clientInfo': {'name': 'usage_dashboard_reader', 'version': '1'}})
        server.send({'method': 'initialized'})
        account = server.request(2, 'account/read', {'refreshToken': False}).get('account')
        if not isinstance(account, dict) or account.get('type') != 'chatgpt':
            raise ReaderError('Codex is not signed in with ChatGPT')
        login = email(account.get('email'))
        if login != expected:
            raise ReaderError('Codex is signed in to a different ChatGPT account')
        limits = server.request(3, 'account/rateLimits/read', {})
    finally:
        server.close()
    return chatgpt_snapshot(account, limits)


def chatgpt_snapshot(account, limits):
    buckets = limits.get('rateLimitsByLimitId')
    if not isinstance(buckets, dict) or not buckets:
        buckets = {'codex': limits.get('rateLimits')}
    order = sorted(buckets, key=lambda key: (key != 'codex', str(key)))
    rows = []
    for key in order:
        bucket = buckets[key]
        if not isinstance(bucket, dict):
            continue
        note = None if key == 'codex' else label(bucket.get('limitName')) or label(str(key))
        for slot in ('primary', 'secondary'):
            window = bucket.get(slot)
            if not isinstance(window, dict):
                continue
            name = window_name(window.get('windowDurationMins')) or slot.capitalize()
            rows.append(row(name, remaining_from_used(window.get('usedPercent')),
                            iso_utc(window.get('resetsAt')), note))
        spend = bucket.get('individualLimit')
        if isinstance(spend, dict):
            rows.append(row('Spend limit', percent(spend.get('remainingPercent')),
                            iso_utc(spend.get('resetsAt')), note))
    resets = expiry = grants = None
    summary = limits.get('rateLimitResetCredits')
    if isinstance(summary, dict):
        count = summary.get('availableCount')
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            resets = count
        credits = summary.get('credits')
        if resets and isinstance(credits, list):
            times = [iso_utc(c.get('expiresAt')) for c in credits
                     if isinstance(c, dict) and c.get('status') == 'available']
            expiry = min((t for t in times if t), default=None)
        grants = reset_grants(credits, resets)
    balance = None
    main = buckets.get('codex') if isinstance(buckets.get('codex'), dict) else limits.get('rateLimits')
    credits = main.get('credits') if isinstance(main, dict) else None
    if isinstance(credits, dict):
        if credits.get('unlimited') is True:
            balance = 'Unlimited credits'
        elif credits.get('hasCredits') is True and credits.get('balance') is not None:
            balance = decimal_amount(credits.get('balance'), 'credits')
    plans = {'pro': 'Pro', 'prolite': 'Pro Lite', 'promax': 'Pro Max', 'plus': 'Plus', 'go': 'Go'}
    plan = account.get('planType')
    return finish(rows, resets=resets, expiry=expiry, grants=grants, login=account.get('email'),
                  balance=balance, plan=plans.get(plan, plan))


# Codex's structured reset kind; the provider titles these "Full reset" and
# redeeming one resets the account's Codex limits. Other kinds stay "Reset".
RESET_KINDS = {'codexRateLimits': 'Full'}


def reset_grants(credits, available):
    """Available reset credits grouped by kind and expiry, or None when unknown.

    Codex sends `credits: null` when only the count is known and may cap the
    list, so the grants can sum to less than `available`; the difference is the
    credits without usable details. A credit whose expiry is missing or
    unreadable stays in that difference rather than being shown as
    non-expiring. `expiresAt: null` is Codex's "does not expire". An empty
    list means exactly zero; a positive count with no usable detail is None.
    """
    if available is None:
        return None
    if not isinstance(credits, list):
        return [] if available == 0 else None
    counts = {}
    for credit in credits:
        if not isinstance(credit, dict) or credit.get('status') != 'available' \
                or 'expiresAt' not in credit:
            continue
        raw = credit['expiresAt']
        expiry = None if raw is None else iso_utc(raw)
        if raw is not None and expiry is None:
            continue
        reset_type = credit.get('resetType')
        kind = RESET_KINDS.get(reset_type, 'Reset') if isinstance(reset_type, str) else 'Reset'
        counts[kind, expiry] = counts.get((kind, expiry), 0) + 1
    if not counts:
        return [] if available == 0 else None  # Only the total is known.
    if sum(counts.values()) > available:
        return None  # The details disagree with the count; keep only the total.
    order = sorted(counts, key=lambda key: (key[1] is None, key[1] or '', GRANT_TYPES.index(key[0])))
    return [{'type': kind, 'expiry': expiry, 'count': counts[kind, expiry]} for kind, expiry in order]


# --- Native Claude and Devin clients ----------------------------------------

def read_claude():
    code, stdout, _ = wsl([WSL_CODEXBAR, 'usage', '--provider', 'claude', '--source', 'cli',
                           '--format', 'json', '--no-color'], 55, 'Claude Code usage')
    entry = codexbar_entry(stdout, 'claude', 'Claude Code')
    if code or codexbar_error(entry):
        raise ReaderError('Claude Code could not read its usage; check the signed-in WSL account')
    login, _ = codexbar_identity(entry)
    if not login:
        raise ReaderError('Claude Code did not identify the account for this reading')
    rows = []
    for item in codexbar_windows(entry):
        note = item['label'] if item['slot'] == 'extra' else None
        rows.append(codexbar_row(item, note, item['label'] or 'Usage'))
    return finish(rows, login=login)


def read_devin():
    try:
        return devin_usage.read()
    except devin_usage.DevinUnavailable as error:
        raise ReaderError(str(error)) from None


# --- Google AI Pro: WSL Antigravity /usage -------------------------------------

def read_agy_usage(executable, name):
    """One Antigravity account's /usage report from its own launcher; `name` labels messages."""
    code, stdout, _ = wsl([executable, '--version'], 30, f'{name} in WSL')
    if code in COMMAND_NOT_RUN and not stdout.strip():
        raise ReaderError(f'{name} is not installed in WSL')
    match = re.search(r'(\d+)\.(\d+)\.(\d+)', stdout)
    if code != 0 or not match:
        raise ReaderError(f'{name} in WSL did not report its version')
    if tuple(int(x) for x in match.groups()) < AGY_MIN_USAGE_VERSION:
        raise ReaderError(f'{name} in WSL is too old for /usage; update agy')
    code, stdout, stderr = wsl(
        ['env', 'BROWSER=/bin/false', executable, '--print', '/usage',
         '--output-format', 'json', '--print-timeout', '60s'], 90, f'{name} /usage')
    report = parse_json(stdout)
    if not isinstance(report, dict):
        text = (stdout + stderr).lower()
        if any(word in text for word in ('sign in', 'signed out', 'log in', 'login', 'auth')):
            raise ReaderError(f'{name} in WSL is signed out; run {name} there to sign in')
        raise ReaderError(f'{name} /usage failed')
    return google_snapshot(report)


def read_google():
    return read_agy_usage(WSL_AGY, 'agy')


def read_google_secondary():
    return read_agy_usage(WSL_AGY_SECONDARY, 'agy-secondary')


def google_snapshot(report):
    command = report.get('command')
    usage = report.get('usage') if isinstance(report.get('usage'), dict) else {}
    if report.get('num_turns') not in (0, None) or usage.get('total_tokens') not in (0, None):
        raise ReaderError('agy answered /usage with a model turn; reader stopped')
    if not isinstance(command, dict) or command.get('name') != 'usage':
        raise ReaderError('agy did not return a /usage report')
    if report.get('status') not in ('SUCCESS', None):
        raise ReaderError('agy /usage did not succeed')
    data = command.get('data') if isinstance(command.get('data'), dict) else {}
    names = {'weekly': 'Weekly', '5h': 'Five-hour', 'daily': 'Daily', 'monthly': 'Monthly'}
    rows = []
    for group in data.get('groups') or []:
        if not isinstance(group, dict):
            continue
        note = label(group.get('name'))
        for bucket in group.get('buckets') or []:
            if not isinstance(bucket, dict):
                continue
            window = bucket.get('window')
            name = names.get(window) or label(window if isinstance(window, str) else None)
            fraction = number(bucket.get('remaining_fraction'))
            if not name or fraction is None:
                continue
            # An untouched window reports "now + window", not a real refresh time.
            resets_at = None if fraction >= 1 else iso_utc(bucket.get('reset_time'))
            rows.append(row(name, percent(fraction * 100), resets_at, note))
    return finish(rows)


# --- Cursor, Grokbot and ZAI: WSL CodexBar ------------------------------------

def codexbar_entry(stdout, provider, what):
    data = parse_json(stdout)
    entries = data if isinstance(data, list) else [data]
    entries = [e for e in entries if isinstance(e, dict) and e.get('provider') == provider]
    if not entries:
        raise ReaderError(f'CodexBar returned no readable {what} result')
    return entries[0]


def codexbar_error(entry):
    """Classify a CodexBar error without exposing its text."""
    error = entry.get('error')
    if error is None:
        return None
    text = str(error.get('message') if isinstance(error, dict) else error).lower()
    if any(word in text for word in ('not logged in', 'cookie', 'sign in', 'signed out',
                                      'unauthori', 'forbidden', '401', '403', 'expired')):
        return 'auth'
    if 'timed out' in text or 'timeout' in text:
        return 'timeout'
    return 'other'


def codexbar_windows(entry):
    usage = entry.get('usage') if isinstance(entry.get('usage'), dict) else {}
    labels = entry.get('rateWindowLabels') if isinstance(entry.get('rateWindowLabels'), dict) else {}
    windows = []
    for slot in ('primary', 'secondary', 'tertiary'):
        window = usage.get(slot)
        if isinstance(window, dict):
            windows.append({'slot': slot, 'id': None, 'label': labels.get(slot), 'window': window})
    for extra in usage.get('extraRateWindows') or []:
        if isinstance(extra, dict) and isinstance(extra.get('window'), dict):
            windows.append({'slot': 'extra', 'id': extra.get('id'), 'label': extra.get('title'),
                            'window': extra['window']})
    return windows


def codexbar_row(item, note, fallback_name):
    window = item['window']
    return row(window_name(window.get('windowMinutes')) or fallback_name,
               remaining_from_used(window.get('usedPercent')), iso_utc(window.get('resetsAt')), note)


def codexbar_identity(entry):
    usage = entry.get('usage') if isinstance(entry.get('usage'), dict) else {}
    identity = usage.get('identity') if isinstance(usage.get('identity'), dict) else {}
    return (email(usage.get('accountEmail') or identity.get('accountEmail')),
            usage.get('loginMethod') or identity.get('loginMethod'))


def cursor_profile(slot):
    code, stdout, _ = wsl(['sh', '-c', f'cat "{CURSOR_PROFILE_MAP}"'], 20, 'CodexBar Cursor profile map')
    profiles = parse_json(stdout) if code == 0 else None
    login = email(profiles.get(slot)) if isinstance(profiles, dict) else None
    if not login:
        raise ReaderError(f'CodexBar has no saved {slot} Cursor login')
    return login


def read_cursor_slot(slot):
    expected = cursor_profile(slot)
    _, stdout, _ = wsl([WSL_CODEXBAR, 'usage', '--provider', 'cursor', '--account', expected,
                        '--format', 'json'], 60, 'CodexBar Cursor usage')
    entry = codexbar_entry(stdout, 'cursor', 'Cursor')
    if str(entry.get('account', expected)).strip().lower() != expected:
        raise ReaderError('CodexBar returned a different Cursor login')
    failure = codexbar_error(entry)
    if failure == 'auth':
        raise ReaderError(f'Saved Cursor {slot} login expired; sign in again through CodexBar')
    if failure:
        raise ReaderError('CodexBar could not read Cursor usage'
                          + (' (timed out)' if failure == 'timeout' else ''))
    login, method = codexbar_identity(entry)
    if login and login != expected:
        raise ReaderError('Saved Cursor login belongs to a different account')
    plan = re.sub(r'^Cursor\s+', '', method) if isinstance(method, str) else None
    return entry, login, plan


def read_cursor():
    entry, login, plan = read_cursor_slot('primary')
    return cursor_snapshot(entry, login, plan)


def cursor_snapshot(entry, login=None, plan=None):
    # CodexBar's Cursor lanes: primary "Total" plan percent, secondary "Cursor"
    # (Auto + Composer) and tertiary "Third Party" (named API models).
    rows = []
    for item in codexbar_windows(entry):
        text = str(item['label'] or '').lower()
        if item['slot'] == 'secondary':
            if not any(word in text for word in ('cursor', 'auto', 'composer')):
                raise ReaderError('Cursor usage format changed (unknown pool)')
            rows.append(codexbar_row(item, 'Cursor Models', 'Billing cycle'))
        elif item['slot'] == 'tertiary':
            if not any(word in text for word in ('third', 'api', 'other')):
                raise ReaderError('Cursor usage format changed (unknown pool)')
            rows.append(codexbar_row(item, 'Other Models', 'Billing cycle'))
    if not rows:
        primary = next((i for i in codexbar_windows(entry) if i['slot'] == 'primary'), None)
        text = str(primary['label'] or '').lower() if primary else ''
        if 'total' in text or 'request' in text:
            rows.append(codexbar_row(primary, 'Total plan', 'Billing cycle'))
        elif 'weekly' in text:
            rows.append(codexbar_row(primary, 'Shared weekly pool', 'Weekly'))
    if not rows:
        raise ReaderError('Cursor returned no recognised usage pools')
    return finish(rows, login=login, plan=plan)


def read_grokbot():
    entry, login, plan = read_cursor_slot('secondary')
    return grokbot_snapshot(entry, login, plan)


def grokbot_snapshot(entry, login=None, plan=None):
    windows = codexbar_windows(entry)
    grok = [i for i in windows if i['slot'] == 'extra'
            and (i['id'] == 'cursor-grok-bot' or 'grok' in str(i['label'] or '').lower())]
    rows = [codexbar_row(item, 'Grok Bot', 'Included') for item in grok]
    if not rows:
        # A unified X subscription pool replaces the primary lane with Grok Bot's weekly pool.
        primary = next((i for i in windows if i['slot'] == 'primary'), None)
        if primary and 'weekly' in str(primary['label'] or '').lower():
            rows.append(codexbar_row(primary, 'Grok Bot · shared pool', 'Weekly'))
    if not rows:
        raise ReaderError('The linked Cursor account returned no Grok Bot allowance')
    return finish(rows, login=login, plan=plan)


# CodexBar prefers a saved config apiKey (or token account) over Z_AI_API_KEY, so
# the scoped key only decides the account when CodexBar sees no saved ZAI
# credential. CODEXBAR_CONFIG, which outranks XDG and ~/.config, points this one
# command at a fresh private config holding only the Global ZAI entry; the saved
# config is never read or changed. Unset host overrides keep the key on api.z.ai.
ZAI_ISOLATED_CONFIG = json.dumps(
    {'version': 1, 'providers': [{'id': 'zai', 'enabled': True, 'region': 'global'}]},
    separators=(',', ':'))
ZAI_CONFIG_FAILED = 70  # The private config could not be prepared.


def zai_script(codexbar=WSL_CODEXBAR):
    return '\n'.join([
        'umask 077',
        f'dir=$(mktemp -d) || exit {ZAI_CONFIG_FAILED}',
        "trap 'rm -rf \"$dir\"' EXIT",
        f"printf '%s\\n' '{ZAI_ISOLATED_CONFIG}' > \"$dir/config.json\" || exit {ZAI_CONFIG_FAILED}",
        'Z_AI_API_KEY="$ZAI_API_KEY" CODEXBAR_CONFIG="$dir/config.json" env -u ZAI_API_KEY'
        ' -u XDG_CONFIG_HOME -u Z_AI_API_HOST -u Z_AI_QUOTA_URL '
        f'{shlex.quote(codexbar)} usage --provider zai --format json',
    ])


def read_zai():
    if not os.environ.get('ZAI_API_KEY'):
        raise ReaderError('Configure credential ZAI_API_KEY in the environment')
    env = os.environ.copy()
    shared = [option for option in env.get('WSLENV', '').split(':')
              if option and option.split('/')[0] != 'ZAI_API_KEY']
    env['WSLENV'] = ':'.join([*shared, 'ZAI_API_KEY/u'])
    command = wsl_command(['sh', '-c', zai_script()], 60)
    code, stdout, _ = run(command, 100, 'ZAI usage', env=env)
    if code == ZAI_CONFIG_FAILED and not stdout.strip():
        raise ReaderError('Could not prepare a private CodexBar config for ZAI in WSL')
    entry = codexbar_entry(stdout, 'zai', 'ZAI')
    failure = codexbar_error(entry)
    if failure == 'auth':
        raise ReaderError('ZAI rejected ZAI_API_KEY')
    if failure:
        raise ReaderError('CodexBar could not read ZAI usage'
                          + (' (timed out)' if failure == 'timeout' else ''))
    return zai_snapshot(entry)


def zai_snapshot(entry):
    rows = []
    for item in codexbar_windows(entry):
        text = label(item['label'])
        # Labels such as "5-hour" only restate the window; keep real pool names.
        if text and window_name(item['window'].get('windowMinutes')) and re.fullmatch(
                r'(?i)\d+-hour|five-hour|session|daily|weekly|monthly', text):
            text = None
        if item['id'] == 'zai-mcp' or (text or '').upper() == 'MCP':
            text = 'MCP tools'
        rows.append(codexbar_row(item, text, label(item['label']) or 'Allowance'))
    _, method = codexbar_identity(entry)
    return finish(rows, plan=method)


READERS = {
    'chatgpt-pro': read_chatgpt_pro,
    'claude': read_claude,
    'google': read_google,
    'google-secondary': read_google_secondary,
    'devin': read_devin,
    'grokbot': read_grokbot,
    'cursor': read_cursor,
    'zai': read_zai,
}


def main(argv):
    if len(argv) != 1 or argv[0] not in READERS:
        print(json.dumps({'error': 'Expected one account ID: ' + ', '.join(READERS)}))
        return 2
    try:
        result = READERS[argv[0]]()
    except ReaderError as error:
        print(json.dumps({'error': str(error)}))
        return 1
    except Exception as error:  # Never print provider data from an unexpected failure.
        print(json.dumps({'error': f'Unexpected reader failure ({type(error).__name__})'}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
