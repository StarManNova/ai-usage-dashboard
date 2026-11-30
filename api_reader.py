#!/usr/bin/env python3
"""Read-only API balance and usage reader for the private usage dashboard.

Usage: python api_reader.py [--state-dir DIR] ACCOUNT_ID

ACCOUNT_ID is one dashboard API record: openai-api, anthropic-api, runway-api,
elevenlabs-api, tavily-api, firecrawl-api, x-api, x-app-api or v0-api. Supply credentials through the process environment.

stdout carries exactly one JSON object. Success:
  {"rows":[{"name","remaining","resetsAt","note"?,"amount"?,"expiries"?,"expiresOn"?,"expiryDates"?}],
   "resets","expiry","balance"?,"plan"?,"login"?}
``remaining`` is a 0..100 percentage computed only from a provider-reported
limit or a recorded credit balance, or null. ``expiresOn`` is a calendar date;
``expiryDates`` lists calendar dates as {"on","amount"?} entries.
Failure: {"error":"short reason"}
with a nonzero exit status. Errors are fixed sanitized strings; provider bodies
and exception text are never emitted.

OpenAI and Anthropic spend needs an organization billing credential, which project or
workspace keys cannot replace. Set OPENAI_ADMIN_KEY or ANTHROPIC_ADMIN_KEY
in the process environment. Spend becomes a
remaining percentage only with a configured monthly budget in an optional
api-budgets.json beside this file, for example {"openai-api":{"monthlyUsd":50}}.

Anthropic credit balances replace that month-to-date row when the private
deployment state holds DIR/anthropic-credits.json (see docs/credit-baselines.md). The reader
then replays every billing segment since the recorded Console observation from
the provider's daily cost report on each run, so reruns and missed refreshes
never subtract the same spend twice.

An OpenAI credit balance is estimated the same way from DIR/openai-credits.json,
a private Billing reading: each run subtracts only the organization cost
reported since that reading (see docs/credit-baselines.md).
"""
import calendar
from dataclasses import dataclass
import datetime as dt
from decimal import Decimal, InvalidOperation
import http.client
import base64
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import sys
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request

BUDGETS = Path(__file__).resolve().with_name('api-budgets.json')
STATE_OPTION = '--state-dir'
REQUEST_TIMEOUT = 20
MAX_RESPONSE_BYTES = 1_000_000
MAX_PAGES = 5
RUNWAY_VERSION = '2024-11-06'
ANTHROPIC_VERSION = '2026-10-21'
ISO_PATTERN = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$')
SAFE_TEXT = re.compile(r"^[\w .,;:()'/+%@-]{1,200}$")


class ReaderError(Exception):
    """An expected failure whose message is safe to show."""


@dataclass(frozen=True)
class Reader:
    provider: str
    secret: str
    read: Callable[..., dict]
    auth_hint: str = 'check that the key is active'
    uses_state: bool = False  # read() also receives the private state directory
    extra_secrets: tuple[str, ...] = ()


# ---------------------------------------------------------------- HTTP

class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ReaderError('provider redirected the request; credentials were not forwarded')


def _opener():
    return urllib.request.build_opener(_RefuseRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def http_failure(provider, status, auth_hint):
    if status in (401, 403):
        return f'{provider} rejected the key (HTTP {status}); {auth_hint}'
    if status == 404:
        return f'{provider} usage endpoint not found for this account (HTTP 404)'
    if status == 429:
        return f'{provider} rate limited the request (HTTP 429); retry later'
    if 500 <= status <= 599:
        return f'{provider} is unavailable (HTTP {status}); retry later'
    return f'{provider} request failed (HTTP {status})'


def get_json(provider, url, headers, auth_hint='check that the key is active', *, form=None):
    request = urllib.request.Request(url, data=form, headers={
        **headers, 'Accept': 'application/json', 'User-Agent': 'ai-usage-dashboard/1'})
    try:
        with _opener().open(request, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except ReaderError:
        raise
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        raise ReaderError(http_failure(provider, status, auth_hint)) from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            raise ReaderError(f'{provider} request timed out') from None
        if isinstance(error.reason, ssl.SSLError):
            raise ReaderError(f'{provider} TLS verification failed') from None
        raise ReaderError(f'{provider} could not be reached') from None
    except (TimeoutError, socket.timeout):
        raise ReaderError(f'{provider} request timed out') from None
    except (OSError, http.client.HTTPException):
        raise ReaderError(f'{provider} connection failed') from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise ReaderError(f'{provider} response was too large')
    try:
        return json.loads(body)
    except ValueError:
        raise ReaderError(f'{provider} returned an unreadable response') from None


# ---------------------------------------------------------------- values

def unexpected(provider):
    return ReaderError(f'{provider} returned an unexpected response shape')


def field(data, key, provider):
    if not isinstance(data, dict) or key not in data:
        raise unexpected(provider)
    return data[key]


def amount(value, provider, *, optional=False, signed=False):
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise unexpected(provider)
    if value < 0 and not signed:
        raise unexpected(provider)
    return value


def percent_left(used, limit):
    """Percent of a provider-reported limit left; a reported zero cap leaves nothing."""
    if limit is None or limit < 0:
        return None
    if limit == 0:
        return 0.0
    return round(min(100.0, max(0.0, (limit - used) * 100 / limit)), 1)


def units(value):
    return f'{int(value):,}' if float(value).is_integer() else f'{value:,.2f}'


def dollars(value):
    return f'{Decimal(str(value)).quantize(Decimal("0.01")):,}'


def usd(value):
    return dollars(value) + ' USD'


def stamp(moment):
    return moment.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def instant(value):
    """An aware UTC datetime from an ISO text with an explicit offset, else None."""
    if not isinstance(value, str) or not ISO_PATTERN.match(value):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def iso_utc(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return stamp(parsed)


def unix_utc(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def row(name, remaining=None, resets_at=None, note=None, amount=None, expiries=None, *, expires_on=None,
        expiry_dates=None):
    item = {'name': name, 'remaining': remaining, 'resetsAt': resets_at}
    if note:
        item['note'] = note
    if amount:
        item['amount'] = amount
    if expiries is not None:
        item['expiries'] = expiries
    if expires_on is not None:
        item['expiresOn'] = expires_on.isoformat()
    if expiry_dates is not None:
        item['expiryDates'] = expiry_dates
    return item


def snapshot(rows, **extra):
    result = {'rows': rows, 'resets': None, 'expiry': None}
    result.update({key: value for key, value in extra.items() if value})
    return result


# ---------------------------------------------------------------- providers

def read_runway(key):
    data = get_json('Runway', 'https://api.dev.runwayml.com/v1/organization',
                    {'Authorization': 'Bearer ' + key, 'X-Runway-Version': RUNWAY_VERSION})
    credits = field(data, 'creditBalance', 'Runway')
    if isinstance(credits, bool) or not isinstance(credits, int) or credits < 0:
        raise unexpected('Runway')
    return snapshot([], balance=f'{credits:,} credits')


ELEVENLABS_PERIODS = {'monthly_period': 'Monthly', '3_month_period': 'Three-month',
                      '6_month_period': 'Six-month', 'annual_period': 'Annual'}


def read_elevenlabs(key):
    provider = 'ElevenLabs'
    data = get_json(provider, 'https://api.elevenlabs.io/v1/user/subscription', {'xi-api-key': key},
                    'the key needs user_read permission')
    used = amount(field(data, 'character_count', provider), provider)
    limit = amount(field(data, 'character_limit', provider), provider)
    tier = field(data, 'tier', provider)
    if not isinstance(tier, str):
        raise unexpected(provider)
    note = f'{units(used)} of {units(limit)} credits used · account plan, not this key'
    status = data.get('status')
    if status in ('incomplete', 'past_due', 'free_disabled'):
        note += f' · subscription {status.replace("_", " ")}'
    name = ELEVENLABS_PERIODS.get(data.get('character_refresh_period'), 'Billing period')
    plan = tier.replace('_', ' ').title()[:40] if re.fullmatch(r'[a-z0-9_.]{1,40}', tier) else None
    plan_amount = f'{units(max(0, limit - used))} credits remaining' if name == 'Monthly' else None
    return snapshot([row(name, percent_left(used, limit), unix_utc(data.get('next_character_count_reset_unix')),
                         note, plan_amount)], plan=plan)


def read_tavily(key):
    provider = 'Tavily'
    data = get_json(provider, 'https://api.tavily.com/usage', {'Authorization': 'Bearer ' + key})
    account = field(data, 'account', provider)
    key_usage = field(data, 'key', provider)
    plan_used = amount(field(account, 'plan_usage', provider), provider)
    plan_limit = amount(field(account, 'plan_limit', provider), provider, optional=True)
    # Limits are compared with None, never truthiness: a reported 0 is a real
    # zero-credit cap. Tavily documents only key.limit null as unlimited.
    note = f'{units(plan_used)} plan credits used · account'
    plan_amount = None
    if plan_limit is not None:
        note = f'{units(plan_used)} of {units(plan_limit)} plan credits used · account'
        plan_amount = f'{units(max(0, plan_limit - plan_used))} credits remaining'
    rows = [row('Billing cycle', percent_left(plan_used, plan_limit), note=note, amount=plan_amount)]
    paygo_used = amount(account.get('paygo_usage'), provider, optional=True)
    paygo_limit = amount(account.get('paygo_limit'), provider, optional=True)
    if paygo_limit is not None:
        # A zero pay-as-you-go cap with no usage is pay-as-you-go switched off.
        if paygo_limit or paygo_used:
            rows.append(row('Pay-as-you-go', percent_left(paygo_used or 0, paygo_limit), None,
                            f'{units(paygo_used or 0)} of {units(paygo_limit)} credits used · account'))
    elif paygo_used:
        rows.append(row('Pay-as-you-go', None, None, f'{units(paygo_used)} credits used · account, no limit'))
    used = amount(field(key_usage, 'usage', provider), provider)
    limit = amount(key_usage.get('limit'), provider, optional=True)
    rows.append(row('This key', percent_left(used, limit), None,
                    f'{units(used)} of {units(limit)} credits used by this key' if limit is not None
                    else f'{units(used)} credits used by this key this cycle · no key limit'))
    plan = account.get('current_plan')
    return snapshot(rows, plan=plan[:40] if isinstance(plan, str) and SAFE_TEXT.match(plan) else None)


def read_firecrawl(key):
    provider = 'Firecrawl'
    body = get_json(provider, 'https://api.firecrawl.dev/v2/team/credit-usage', {'Authorization': 'Bearer ' + key})
    if field(body, 'success', provider) is not True:
        raise unexpected(provider)
    data = field(body, 'data', provider)
    # remainingCredits is the signed team balance (granted - usage): it includes
    # purchased and other extra credits and goes negative in overage. planCredits
    # is only the plan's grant, and no plan-only remaining figure is reported, so
    # a plan percentage cannot be derived.
    left = amount(field(data, 'remainingCredits', provider), provider, signed=True)
    plan = amount(data.get('planCredits'), provider, optional=True)
    rows = []
    if plan:
        note = 'balance includes any extra credits · team'
        if left < 0:
            note = 'in overage · ' + note
        rows.append(row('Billing period', None, iso_utc(data.get('billingPeriodEnd')), note,
                        f'{units(plan)} credits per cycle'))
    return snapshot(rows, balance=f'{units(left)} credits')


def read_x(key, now=None):
    provider = 'X'
    body = get_json(provider, 'https://api.x.com/2/usage/credits', {'Authorization': 'Bearer ' + key},
                    'check the developer app bearer token')
    data = field(body, 'data', provider)
    total = amount(field(data, 'total_balance', provider), provider)
    prepaid = amount(field(data, 'prepaid_balance', provider), provider, signed=True)
    free = amount(field(data, 'free_balance', provider), provider)
    grants = field(data, 'free_grants', provider)
    if not isinstance(grants, list):
        raise unexpected(provider)
    note = f'{usd(prepaid)} prepaid · {usd(free)} free · developer account'
    now = now or dt.datetime.now(dt.timezone.utc)
    dated_grants = []
    # Some X apps receive only per-grant amount. Use it when every grant is
    # active and the amounts reconcile exactly to the separate free balance.
    amounts = []
    for grant in grants:
        if not isinstance(grant, dict) or (expires := instant(grant.get('expires_at'))) is None or expires <= now:
            continue
        entry = {'on': expires.date().isoformat()}
        # The grant's face value and the aggregate free balance do not tell us what is left on this grant.
        try:
            left = amount(grant.get('remaining', grant.get('remaining_amount')), provider, optional=True)
            if left is not None and short_text(text := usd(left), 40):
                entry['amount'] = text
        except (ReaderError, InvalidOperation, OverflowError):
            pass  # The expiry still applies when its optional remaining amount is unusable.
        if 'remaining' not in grant and 'remaining_amount' not in grant:
            value = grant.get('amount')
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                amounts.append(Decimal(str(value)))
        dated_grants.append((expires, entry))
    if len(amounts) == len(grants) and sum(amounts) == Decimal(str(free)):
        for (_, entry), value in zip(dated_grants, amounts):
            entry['amount'] = usd(value)
    expiry_dates = [entry for _, entry in sorted(dated_grants, key=lambda item: item[0])]
    return snapshot([row('Credit balance', note=note, expiry_dates=expiry_dates or None)], balance=usd(total))


def month_start(now):
    return now.astimezone(dt.timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month(start):
    return start.replace(year=start.year + start.month // 12, month=start.month % 12 + 1)


def configured_budget(account_id):
    try:
        text = BUDGETS.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    except OSError:
        raise ReaderError('api-budgets.json could not be read') from None
    try:
        entry = json.loads(text).get(account_id)
        if entry is None:
            return None
        value = entry['monthlyUsd']
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError
    except (ValueError, AttributeError, KeyError, TypeError):
        raise ReaderError(f'api-budgets.json needs a positive monthlyUsd for {account_id}') from None
    return Decimal(str(value))


def spend_snapshot(account_id, spent, now):
    start = month_start(now)
    budget = configured_budget(account_id)
    if budget is None:
        return snapshot([row('Month to date', None, None,
                             f'{usd(spent)} spent since {start:%d %b} UTC · organization; no budget configured')])
    left = float(max(Decimal(0), (budget - spent) * 100 / budget))
    return snapshot([row('Monthly budget', round(min(100.0, left), 1), next_month(start).strftime('%Y-%m-%dT%H:%M:%SZ'),
                         f'{usd(spent)} of {usd(budget)} budget spent · organization')])


def paged(provider, base, params, headers, cursor_param='page', max_pages=MAX_PAGES):
    pages, cursor = [], None
    for _ in range(max_pages):
        query = dict(params, **({cursor_param: cursor} if cursor else {}))
        body = get_json(provider, base + '?' + urllib.parse.urlencode(query), headers,
                        'an organization admin key is required')
        buckets = field(body, 'data', provider)
        if not isinstance(buckets, list):
            raise unexpected(provider)
        pages.extend(buckets)
        more, cursor = body.get('has_more'), body.get('next_page')
        if not isinstance(more, bool):
            raise unexpected(provider)
        if not more:
            return pages
        if not isinstance(cursor, str) or not cursor:
            # More pages exist but cannot be fetched: never total a partial report.
            raise ReaderError(f'{provider} cost report was incomplete')
    raise ReaderError(f'{provider} cost report had too many pages')


def bucket_results(buckets, provider):
    for bucket in buckets:
        results = field(bucket, 'results', provider)
        if not isinstance(results, list):
            raise unexpected(provider)
        yield from results


OPENAI_COSTS = 'https://api.openai.com/v1/organization/costs'


def openai_cost(result):
    """One cost result in USD as reported; adjustments may be negative."""
    cost = field(result, 'amount', 'OpenAI')
    if not isinstance(cost, dict) or str(cost.get('currency', '')).lower() != 'usd':
        raise ReaderError('OpenAI reported a non-USD cost')
    return Decimal(str(amount(cost.get('value'), 'OpenAI', signed=True)))


def read_openai(key, now=None, state_dir=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    reading = openai_reading(state_dir)
    if reading is not None:
        return read_openai_credits(key, reading, now)
    buckets = paged('OpenAI', OPENAI_COSTS,
                    {'start_time': int(month_start(now).timestamp()), 'bucket_width': '1d', 'limit': 31},
                    {'Authorization': 'Bearer ' + key})
    spent = sum((openai_cost(result) for result in bucket_results(buckets, 'OpenAI')), Decimal(0))
    return spend_snapshot('openai-api', spent, now)


# ---------------------------------------------------------------- OpenAI credits
#
# OpenAI reports organization cost but no credit balance. A private Billing
# reading records the exact balance, the date-only next grant expiry and the
# cost the report already showed for that UTC month at that instant. Each run
# sums the report again from that month's start, so only cost reported since the
# reading (late-reported earlier usage included) reduces the balance; month ends
# reset nothing and a rerun cannot subtract twice. The report shows no top-ups or
# new grants, so nothing is ever added, and from the expiry date the reading is
# shown only as a dated observation.

OPENAI_CREDITS_FILE = 'openai-credits.json'
OPENAI_PAGE_DAYS = 31
OPENAI_MAX_PAGES = 13  # a one-year grant plus its reading month; then ask for a new reading
COPIED_ROUNDING = Decimal('0.005')  # a month cost copied from the dashboard's cent display
DATE_PATTERN = re.compile(r'^\d{4}-\d{2}-\d{2}$')


@dataclass(frozen=True)
class OpenAIGrant:
    kind: str
    amount: Decimal
    left: Decimal
    expiry: dt.date


@dataclass(frozen=True)
class OpenAIReading:
    observed: dt.datetime
    observed_on: str  # the calendar date as written in observedAt
    balance: Decimal
    month_cost: Decimal  # cost the report showed at observedAt since its UTC month start
    expires_on: dt.date | None  # earliest grant expiry; None when Billing listed none
    threshold: Decimal | None  # verified auto-recharge threshold
    grants: tuple[OpenAIGrant, ...] = ()


def openai_error(detail):
    return ReaderError('OpenAI credit baseline ' + detail)


def calendar_date(value):
    if not isinstance(value, str) or not DATE_PATTERN.match(value):
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None


def reading_usd(data, key, positive=False):
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or not Decimal(value).is_finite() \
            or value < 0 or (positive and value == 0):
        raise openai_error(f'needs {key} as a {"positive" if positive else "non-negative"} USD amount')
    return Decimal(value)


def openai_grants(items, balance, first_expiry):
    if not isinstance(items, list) or not 1 <= len(items) <= 8:  # ten rows including total and month-to-date
        raise openai_error('needs a list of grant balances')
    grants = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {'kind', 'amountUsd', 'remainingUsd', 'expiresOn'}:
            raise openai_error('needs the documented grant fields')
        expiry = calendar_date(item['expiresOn'])
        size = reading_usd(item, 'amountUsd', positive=True)
        left = reading_usd(item, 'remainingUsd')
        if item['kind'] not in ('monthly', 'other') or not expiry or left > size:
            raise openai_error('has an invalid grant')
        grants.append(OpenAIGrant(item['kind'], size, left, expiry))
    if sum(g.left for g in grants) != balance or min(g.expiry for g in grants) != first_expiry:
        raise openai_error('grants must match the total and earliest expiry')
    if sum(g.kind == 'monthly' for g in grants) != 1:
        raise openai_error('needs one monthly grant')
    return tuple(sorted(grants, key=lambda g: (g.kind != 'monthly', g.expiry)))


def openai_reading(state_dir):
    """The private Billing reading for OpenAI credits, or None when absent."""
    if state_dir is None:
        return None
    try:
        text = (Path(state_dir) / OPENAI_CREDITS_FILE).read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    except OSError:
        raise openai_error('could not be read') from None
    try:
        data = json.loads(text, parse_float=Decimal)  # keep every recorded digit
    except ValueError:
        raise openai_error('is not valid JSON') from None
    required = {'version', 'observedAt', 'balanceUsd', 'reportedMonthCostUsd', 'nextGrantExpiresOn'}
    if not isinstance(data, dict) or not required <= set(data) or set(data) - required - {'autoRechargeThresholdUsd', 'grants'}:
        raise openai_error('needs exactly the documented fields')
    if type(data['version']) is not int or data['version'] != 1:
        raise openai_error('version must be 1')
    observed = instant(data['observedAt'])
    if observed is None:
        raise openai_error('needs observedAt as an ISO time with an offset')
    observed_on = data['observedAt'][:10]
    expires = data['nextGrantExpiresOn']
    if expires is not None:
        expires = calendar_date(expires)
        if expires is None:
            raise openai_error('needs nextGrantExpiresOn as a YYYY-MM-DD date or null')
        if expires < dt.date.fromisoformat(observed_on):
            raise openai_error('nextGrantExpiresOn is before observedAt')
    threshold = reading_usd(data, 'autoRechargeThresholdUsd', positive=True) if 'autoRechargeThresholdUsd' in data else None
    balance = reading_usd(data, 'balanceUsd')
    grants = openai_grants(data['grants'], balance, expires) if 'grants' in data else ()
    return OpenAIReading(observed, observed_on, balance, reading_usd(data, 'reportedMonthCostUsd'),
                         expires, threshold, grants)


def openai_daily_costs(key, start, now):
    """Net reported USD per daily bucket (keyed by its Unix start) from start to now."""
    if (day_start(now) - start).days >= OPENAI_PAGE_DAYS * OPENAI_MAX_PAGES:
        raise openai_error('is too old to replay; record a new Billing reading')
    first = int(start.timestamp())
    buckets = paged('OpenAI', OPENAI_COSTS, {'start_time': first, 'bucket_width': '1d', 'limit': OPENAI_PAGE_DAYS},
                    {'Authorization': 'Bearer ' + key}, max_pages=OPENAI_MAX_PAGES)
    days = {}
    for bucket in buckets:
        begin = field(bucket, 'start_time', 'OpenAI')
        if isinstance(begin, bool) or not isinstance(begin, int) or begin < first:
            raise unexpected('OpenAI')
        if begin in days:
            raise ReaderError('OpenAI cost report repeated a day; credits were not estimated')
        results = field(bucket, 'results', 'OpenAI')
        if not isinstance(results, list):
            raise unexpected('OpenAI')
        days[begin] = sum((openai_cost(result) for result in results), Decimal(0))
    return days


def read_openai_credits(key, reading, now):
    if now < reading.observed:
        raise openai_error('observedAt is in the future')
    days = openai_daily_costs(key, month_start(reading.observed), now)
    spent = sum(days.values(), Decimal(0)) - reading.month_cost
    if spent < -COPIED_ROUNDING:
        raise openai_error('reportedMonthCostUsd exceeds the cost now reported since that month began')
    spent = max(spent, Decimal(0))
    current = int(month_start(now).timestamp())
    month = spend_snapshot('openai-api', sum((cost for begin, cost in days.items() if begin >= current), Decimal(0)),
                           now)['rows'][0]
    observed = f'Billing reading {usd(reading.balance)} on {reading.observed_on}'
    if reading.expires_on is not None and now.astimezone(dt.timezone.utc).date() >= reading.expires_on:
        # The report cannot show what expired or what was added: stop estimating.
        note = (f'Grant expiry {reading.expires_on} reached; record a new Billing reading · '
                f'{usd(spent)} reported since that reading')
        return snapshot([row('Credit balance', None, None, note, observed), month])
    left = reading.balance - spent
    note = 'Estimated from org spend'
    if left <= 0:
        note += ' · reported spend reached the reading; check Billing'
    elif reading.threshold is not None and left <= reading.threshold:
        note += f' · auto-recharge threshold {usd(reading.threshold)} reached; check Billing'
    credit = row('Credit balance', note=note, amount=observed, expires_on=None if reading.grants else reading.expires_on)
    rows = [credit]
    for grant in reading.grants:
        charged = min(spent, grant.left)
        available = grant.left - charged
        spent -= charged
        monthly = grant.kind == 'monthly'
        rows.append(row('Monthly' if monthly else 'Other grant',
                        remaining=round(float(100 * available / grant.amount), 1),
                        amount=usd(available) + ' of ' + usd(grant.amount), expires_on=grant.expiry,
                        note='Estimated · assumes eligible spend uses monthly credit first' if monthly
                             else 'Included in total · estimated after monthly credit'))
    return snapshot([*rows, month], balance=usd(max(left, Decimal(0))))


def anthropic_cents(results):
    """Total of one cost bucket's results, in cents (the report's lowest unit)."""
    if not isinstance(results, list):
        raise unexpected('Anthropic')
    cents = Decimal(0)
    for result in results:
        if field(result, 'currency', 'Anthropic') != 'USD':
            raise ReaderError('Anthropic reported a non-USD cost')
        value = field(result, 'amount', 'Anthropic')
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise unexpected('Anthropic')
        try:
            value = Decimal(str(value))
        except InvalidOperation:
            raise unexpected('Anthropic') from None
        if not value.is_finite():
            raise unexpected('Anthropic')
        cents += value
    return cents


def anthropic_report(key, params):
    # The legacy cost report remains supported and needs no beta header. It has
    # daily buckets only (UTC days, oldest first, empty days included).
    return paged('Anthropic', ANTHROPIC_COST_REPORT, params, {'x-api-key': key, 'anthropic-version': ANTHROPIC_VERSION})


def read_anthropic(key, now=None, state_dir=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    baseline = credit_baseline(state_dir)
    if baseline is not None:
        return read_anthropic_credits(key, baseline, now)
    buckets = anthropic_report(key, {'starting_at': stamp(month_start(now)), 'bucket_width': '1d', 'limit': 31})
    cents = sum((anthropic_cents(field(bucket, 'results', 'Anthropic')) for bucket in buckets), Decimal(0))
    return spend_snapshot('anthropic-api', cents / 100, now)


# ---------------------------------------------------------------- Anthropic credits
#
# A Console observation records each credit's remaining USD at one instant. Every
# run replays the organization cost reported since then, segment by segment:
# segments end at each monthly renewal and each distinct promotional expiry, all
# at 00:00 UTC so they coincide with the report's daily buckets. Spend draws the
# monthly credit first, then unexpired promotional grants in expiry order. A
# renewal restores the monthly amount (no carryover); an expiry discards what
# that grant still held. Spend beyond every credit is reported, not hidden.

ANTHROPIC_COST_REPORT = 'https://api.anthropic.com/v1/organizations/cost_report'
CREDITS_FILE = 'anthropic-credits.json'
DAY = dt.timedelta(days=1)
MAX_CREDIT_SEGMENTS = 24  # about two years of renewals; then record a new observation
MAX_PROMOTIONAL_GRANTS = 8


@dataclass(frozen=True)
class Grant:
    amount: Decimal
    remaining: Decimal
    expires: dt.datetime


@dataclass(frozen=True)
class CreditBaseline:
    observed: dt.datetime
    earlier_day_cost: Decimal  # USD the report counts on observedAt's UTC day before observedAt
    monthly: Decimal
    monthly_remaining: Decimal
    renews: dt.datetime  # first renewal after observedAt; later ones repeat on its UTC day
    grants: tuple  # Grant, earliest expiry first


def baseline_error(detail):
    return ReaderError('Anthropic credit baseline ' + detail)


def day_start(moment):
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def add_months(moment, count):
    index = moment.month - 1 + count
    year, month = moment.year + index // 12, index % 12 + 1
    return moment.replace(year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1]))


def exact_keys(data, required, optional, where):
    if not isinstance(data, dict) or not required <= set(data) or set(data) - required - optional:
        raise baseline_error(f'{where} needs exactly the documented fields')
    return data


def baseline_time(data, key, where, midnight=False):
    moment = instant(data.get(key))
    if moment is None:
        raise baseline_error(f'needs {where}{key} as an ISO time with an offset')
    if midnight and moment != day_start(moment):
        raise baseline_error(f'{where}{key} must be at 00:00 UTC to match daily cost buckets')
    return moment


def baseline_usd(data, key, where, positive=False):
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value < 0 or (positive and value == 0):
        raise baseline_error(f'needs {where}{key} as a {"positive" if positive else "non-negative"} USD amount')
    return Decimal(str(value))


def credit_grant(data, where):
    exact_keys(data, {'amountUsd', 'remainingUsd', 'expiresAt'}, set(), where)
    amount = baseline_usd(data, 'amountUsd', where + '.', positive=True)
    remaining = baseline_usd(data, 'remainingUsd', where + '.')
    if remaining > amount:
        raise baseline_error(f'{where}.remainingUsd exceeds amountUsd')
    return Grant(amount, remaining, baseline_time(data, 'expiresAt', where + '.', midnight=True))


def credit_baseline(state_dir):
    """The private Console observation for Anthropic credits, or None when absent."""
    if state_dir is None:
        return None
    try:
        text = (Path(state_dir) / CREDITS_FILE).read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    except OSError:
        raise baseline_error('could not be read') from None
    try:
        data = json.loads(text)
    except ValueError:
        raise baseline_error('is not valid JSON') from None
    exact_keys(data, {'version', 'observedAt', 'monthly', 'promotional'}, {'costBeforeObservationUsd'}, 'file')
    if data['version'] != 1 or isinstance(data['version'], bool):
        raise baseline_error('version must be 1')
    observed = baseline_time(data, 'observedAt', '')
    if observed == day_start(observed):
        earlier = baseline_usd(data, 'costBeforeObservationUsd', '') if 'costBeforeObservationUsd' in data else Decimal(0)
        if earlier:
            raise baseline_error('costBeforeObservationUsd must be 0 when observedAt is 00:00 UTC')
    elif 'costBeforeObservationUsd' in data:
        earlier = baseline_usd(data, 'costBeforeObservationUsd', '')
    else:
        raise baseline_error('needs costBeforeObservationUsd when observedAt is not 00:00 UTC')
    monthly = exact_keys(data['monthly'], {'amountUsd', 'remainingUsd', 'renewsAt'}, set(), 'monthly')
    amount = baseline_usd(monthly, 'amountUsd', 'monthly.', positive=True)
    remaining = baseline_usd(monthly, 'remainingUsd', 'monthly.')
    if remaining > amount:
        raise baseline_error('monthly.remainingUsd exceeds amountUsd')
    renews = baseline_time(monthly, 'renewsAt', 'monthly.', midnight=True)
    # Step back from renewsAt rather than forward from observedAt, so a renewal
    # on day 29-31 after a shorter month's end is still the first renewal.
    if not add_months(renews, -1) <= observed < renews:
        raise baseline_error('monthly.renewsAt must be the first renewal after observedAt')
    promotional = data['promotional']
    if not isinstance(promotional, list) or len(promotional) > MAX_PROMOTIONAL_GRANTS:
        raise baseline_error(f'promotional must be a list of at most {MAX_PROMOTIONAL_GRANTS} grants')
    grants = [credit_grant(item, f'promotional {index + 1}') for index, item in enumerate(promotional)]
    if any(grant.expires <= observed for grant in grants):
        raise baseline_error('lists a promotional grant that expired before observedAt')
    return CreditBaseline(observed, earlier, amount, remaining, renews,
                          tuple(sorted(grants, key=lambda grant: grant.expires)))


def segment_cost(key, start, end, closed, now, baseline):
    """Reported organization cost in USD for [start, end).

    A closed segment ends at a renewal or expiry (00:00 UTC) and needs every one
    of its days; the open segment ends now and also counts today's bucket when
    the report already has it. Missing, repeated or malformed days fail closed.
    """
    first = day_start(start)
    # Anthropic rounds the open end down to UTC midnight and rejects an empty
    # range. On the first day of a segment, request yesterday as well. The
    # segment filter below excludes that preceding day's spend.
    query_start = first - DAY if not closed and first == day_start(now) else first
    params = {'starting_at': stamp(query_start), 'bucket_width': '1d', 'limit': 31}
    if closed:
        params['ending_at'] = stamp(end)
    accepted_end = end if closed else day_start(now) + DAY
    complete_end = end if closed else day_start(now)
    days = {}
    for bucket in anthropic_report(key, params):
        begin = instant(field(bucket, 'starting_at', 'Anthropic'))
        finish = instant(field(bucket, 'ending_at', 'Anthropic'))
        if begin is None or finish is None or begin != day_start(begin) or not begin < finish <= begin + DAY:
            raise unexpected('Anthropic')
        if not first <= begin < accepted_end:
            continue  # outside this segment; a neighbouring segment owns that day
        if begin in days:
            raise ReaderError('Anthropic cost report repeated a day; credits were not estimated')
        if begin < complete_end and finish != begin + DAY:
            raise ReaderError('Anthropic cost report was incomplete; credits were not estimated')
        cents = anthropic_cents(field(bucket, 'results', 'Anthropic'))
        if cents < 0:
            raise ReaderError('Anthropic reported a negative daily cost; credits were not estimated')
        days[begin] = cents
    day = first
    while day < complete_end:
        if day not in days:
            raise ReaderError('Anthropic cost report was incomplete; credits were not estimated')
        day += DAY
    if start == baseline.observed and first < start and first in days:
        # The report cannot start mid-day; remove that day's cost already reflected
        # in the Console balances at observedAt.
        days[first] -= baseline.earlier_day_cost * 100
        if days[first] < 0:
            raise baseline_error('costBeforeObservationUsd exceeds the cost reported for that day')
    return sum(days.values(), Decimal(0)) / 100


def share(left, total):
    if total <= 0:
        return 0.0
    return round(min(100.0, max(0.0, float(left * 100 / total))), 1)


def read_anthropic_credits(key, baseline, now):
    if now < baseline.observed:
        raise baseline_error('observedAt is in the future')
    renewals = []
    while (moment := add_months(baseline.renews, len(renewals))) <= now:
        renewals.append(moment)
        if len(renewals) >= MAX_CREDIT_SEGMENTS:
            break
    boundaries = sorted(set(renewals) | {grant.expires for grant in baseline.grants if grant.expires <= now})
    if len(boundaries) >= MAX_CREDIT_SEGMENTS:
        raise baseline_error('is too old to replay; record a new Console observation')
    monthly, beyond = baseline.monthly_remaining, Decimal(0)
    grants = [grant.remaining for grant in baseline.grants]
    starts, ends = [baseline.observed, *boundaries], [*boundaries, now]
    for index, (start, end) in enumerate(zip(starts, ends)):
        if start in renewals:
            monthly, beyond = baseline.monthly, Decimal(0)
        grants = [Decimal(0) if grant.expires <= start else left for grant, left in zip(baseline.grants, grants)]
        if end <= start:
            continue
        spent = segment_cost(key, start, end, index < len(boundaries), now, baseline)
        used = min(monthly, spent)
        monthly, spent = monthly - used, spent - used
        for position, left in enumerate(grants):
            used = min(left, spent)
            grants[position], spent = left - used, spent - used
        beyond += spent
    next_renewal = add_months(baseline.renews, len(renewals))
    note = 'Estimated from reported cost · no carryover'
    if beyond > 0:
        note += f' · {usd(beyond)} reported beyond these credits this cycle'
    rows = [row('Monthly', share(monthly, baseline.monthly), stamp(next_renewal), note,
                f'{dollars(monthly)} of {usd(baseline.monthly)}')]
    active = [(grant, left) for grant, left in zip(baseline.grants, grants) if grant.expires > now]
    total = sum((grant.amount for grant, _ in active), Decimal(0))
    left = sum((value for _, value in active), Decimal(0))
    rows.append(row('Promotional', share(left, total),
                    note='Estimated · used after monthly, earliest expiry first' if active
                    else 'Estimated · no unexpired promotional credit',
                    amount=f'{dollars(left)} of {usd(total)}' if active else usd(0),
                    expiries=[{'at': stamp(grant.expires), 'amount': usd(value)} for grant, value in active]))
    return snapshot(rows)


def read_x_app(client_id, client_secret):
    # An app-only token reads this developer account's credits; no user publishing token is used.
    encoded = ':'.join(urllib.parse.quote(value, safe='') for value in (client_id, client_secret))
    headers = {'Authorization': 'Basic ' + base64.b64encode(encoded.encode('ascii')).decode('ascii'),
               'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8'}
    response = get_json('X', 'https://api.x.com/oauth2/token', headers, form=b'grant_type=client_credentials')
    token = field(response, 'access_token', 'X')
    if response.get('token_type') != 'bearer' or not isinstance(token, str) or not token:
        raise unexpected('X')
    return read_x(token)


def v0_time(value):
    if type(value) is not int or not 0 < value < 253402300800000:
        raise unexpected('v0')
    return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def read_v0(key):
    response = get_json('v0', 'https://api.v0.dev/v1/user/billing', {'Authorization': 'Bearer ' + key})
    if field(response, 'billingType', 'v0') != 'token':
        raise ReaderError('v0 did not return a credit-based billing plan')
    data = field(response, 'data', 'v0')
    balance = field(data, 'balance', 'v0')
    left = amount(field(balance, 'remaining', 'v0'), 'v0')
    total = amount(field(balance, 'total', 'v0'), 'v0')
    end = v0_time(field(field(data, 'billingCycle', 'v0'), 'end', 'v0'))
    rows = [row('Monthly', percent_left(total - left, total), end, 'Plan credits', usd(left) + ' of ' + usd(total))]
    extra = data.get('onDemand')
    if extra is not None:
        extra_left = amount(field(extra, 'balance', 'v0'), 'v0')
        expiries = []
        blocks = extra.get('blocks', [])
        if not isinstance(blocks, list):
            raise unexpected('v0')
        for block in blocks:
            active = amount(field(block, 'currentBalance', 'v0'), 'v0')
            if active and block.get('expirationDate') is not None:
                expiries.append({'at': v0_time(block['expirationDate']), 'amount': usd(active)})
        rows.append(row('On-demand', amount=usd(extra_left), expiries=sorted(expiries, key=lambda item: item['at'])))
    return snapshot(rows)


READERS = {
    'v0-api': Reader('v0', 'V0_API_KEY', read_v0),
    'x-app-api': Reader('X', 'X_APP_CLIENT_ID', read_x_app, extra_secrets=('X_APP_CLIENT_SECRET',)),
    'openai-api': Reader('OpenAI', 'OPENAI_ADMIN_KEY', read_openai, uses_state=True),
    'anthropic-api': Reader('Anthropic', 'ANTHROPIC_ADMIN_KEY', read_anthropic, uses_state=True),
    'runway-api': Reader('Runway', 'RUNWAYML_API_SECRET', read_runway),
    'elevenlabs-api': Reader('ElevenLabs', 'ELEVENLABS_API_KEY', read_elevenlabs),
    'tavily-api': Reader('Tavily', 'TAVILY_API_KEY', read_tavily),
    'firecrawl-api': Reader('Firecrawl', 'FIRECRAWL_API_KEY', read_firecrawl),
    'x-api': Reader('X', 'X_BEARER_TOKEN', read_x),
}


# ---------------------------------------------------------------- contract

def valid_time(value):
    return value is None or (isinstance(value, str) and bool(ISO_PATTERN.match(value)) and iso_utc(value) is not None)


def short_text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


def valid_expiries(items):
    return isinstance(items, list) and len(items) <= MAX_PROMOTIONAL_GRANTS and all(
        isinstance(item, dict) and set(item) == {'at', 'amount'} and item['at'] is not None
        and valid_time(item['at']) and short_text(item['amount'], 40) for item in items)


def valid_expiry_date(item):
    return isinstance(item, dict) and calendar_date(item.get('on')) is not None and (
        'amount' not in item or (short_text(item['amount'], 40) and bool(item['amount'].strip())))


def normalize(result):
    """Return the result if it meets the exchange contract, else raise."""
    allowed = {'rows', 'resets', 'expiry', 'login', 'balance', 'plan'}
    if not isinstance(result, dict) or set(result) - allowed or not {'rows', 'resets', 'expiry'} <= set(result):
        raise ReaderError('reader produced an invalid snapshot')
    rows = result['rows']
    if not isinstance(rows, list) or len(rows) > 10 or (not rows and 'balance' not in result):
        raise ReaderError('reader produced an invalid snapshot')
    row_fields = {'name', 'remaining', 'resetsAt', 'note', 'amount', 'expiries', 'expiresOn', 'expiryDates'}
    for item in rows:
        if not isinstance(item, dict) or set(item) - row_fields:
            raise ReaderError('reader produced an invalid snapshot')
        remaining = item.get('remaining')
        if not short_text(item.get('name'), 60) or not valid_time(item.get('resetsAt')) \
                or ('note' in item and not short_text(item['note'], 200)) \
                or ('amount' in item and not short_text(item['amount'], 80)) \
                or ('expiries' in item and not valid_expiries(item['expiries'])) \
                or ('expiresOn' in item and calendar_date(item['expiresOn']) is None) \
                or not (remaining is None or (not isinstance(remaining, bool) and isinstance(remaining, (int, float))
                                              and 0 <= remaining <= 100)):
            raise ReaderError('reader produced an invalid snapshot')
        if 'expiryDates' in item:
            dates = item['expiryDates']
            if not isinstance(dates, list) or not all(valid_expiry_date(entry) and not set(entry) - {'on', 'amount'}
                                                      for entry in dates):
                raise ReaderError('reader produced an invalid snapshot')
    resets = result['resets']
    if not (resets is None or (isinstance(resets, int) and not isinstance(resets, bool) and resets >= 0)) \
            or not valid_time(result['expiry']) \
            or any(key in result and not short_text(result[key], 80) for key in ('login', 'balance', 'plan')):
        raise ReaderError('reader produced an invalid snapshot')
    return result


def read_account(account_id, state_dir=None):
    reader = READERS[account_id]
    keys = []
    for name in (reader.secret, *reader.extra_secrets):
        if not (key := os.environ.get(name)):
            raise ReaderError(f'Configure credential {name} in the environment')
        keys.append(key)
    options = {'state_dir': state_dir} if reader.uses_state else {}
    return normalize(reader.read(*keys, **options))


def emit(value):
    sys.stdout.write(json.dumps(value, separators=(',', ':')) + '\n')
    sys.stdout.flush()


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    state_dir = None
    if len(args) == 3 and args[0] == STATE_OPTION and args[1]:
        state_dir, args = Path(args[1]), args[2:]
    if len(args) != 1:
        emit({'error': 'usage: api_reader.py [--state-dir DIR] ACCOUNT_ID'})
        return 2
    account_id = args[0]
    if account_id not in READERS:
        emit({'error': 'unknown API account ID; expected one of ' + ', '.join(READERS)})
        return 2
    try:
        result = read_account(account_id, state_dir)
    except ReaderError as error:
        emit({'error': str(error)})
        return 1
    except Exception:
        emit({'error': 'reader failed unexpectedly'})
        return 1
    emit(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
