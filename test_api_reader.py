"""Synthetic tests for the API usage reader. No network or credentials."""
import dataclasses
import datetime as dt
from decimal import Decimal
import http.server
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import unittest.mock
from unittest.mock import patch
import urllib.error
import urllib.parse

spec = importlib.util.spec_from_file_location('api_reader', Path(__file__).with_name('api_reader.py'))
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)

SECRET = 'fixture-only-secret'
NOW = dt.datetime(2026, 11, 24, 15, 0, tzinfo=dt.timezone.utc)


def responses(*bodies):
    """Patch get_json to return bodies in order and record requests."""
    calls = []
    queue = list(bodies)

    def fake(provider, url, headers, auth_hint=None):
        calls.append((provider, url, headers))
        return queue.pop(0)
    return patch.object(reader, 'get_json', fake), calls


class ProviderParsing(unittest.TestCase):
    def test_x_grant_amounts_require_reconciliation(self):
        data = {'total_balance': 4.5, 'prepaid_balance': 0, 'free_balance': 4.5,
                'free_grants': [{'amount': 4.2, 'expires_at':'2031-07-01T10:00:00Z'},
                                {'amount': 0.3, 'expires_at':'2031-04-01T10:00:00Z'}]}
        good, _ = self.run_reader('x-api', {'data':data}, now=NOW)
        self.assertEqual([x['amount'] for x in good['rows'][0]['expiryDates']], ['0.30 USD','4.20 USD'])
        data['free_balance'] = 4
        other, _ = self.run_reader('x-api', {'data':data}, now=NOW)
        self.assertFalse(any('amount' in x for x in other['rows'][0]['expiryDates']))

    def test_v0_plan_and_on_demand_are_separate(self):
        result, _ = self.run_reader('v0-api', {'billingType': 'token', 'data': {
            'billingCycle': {'end': 1893456000000}, 'balance': {'remaining': 3, 'total': 12},
            'onDemand': {'balance': 8, 'blocks': [{'currentBalance': 8, 'expirationDate': 1900000000000}]}}})
        plan, extra = result['rows']
        self.assertEqual((plan['remaining'], plan['resetsAt']), (25.0, '2030-01-01T00:00:00.000Z'))
        self.assertEqual(extra['amount'], '8.00 USD')
        self.assertIsNone(extra['resetsAt'])
        self.assertEqual(extra['expiries'][0]['amount'], '8.00 USD')

    def test_publishing_x_exchanges_only_its_own_app_credentials(self):
        with patch.object(reader, 'get_json', return_value={'token_type': 'bearer', 'access_token': 'example'}) as auth:
            with patch.object(reader, 'read_x', return_value={}) as usage:
                reader.read_x_app('client', 'client-secret')
        self.assertEqual(auth.call_args.args[1], 'https://api.x.com/oauth2/token')
        self.assertEqual(auth.call_args.kwargs['form'], b'grant_type=client_credentials')
        usage.assert_called_once_with('example')

    def run_reader(self, account_id, *bodies, **kwargs):
        fake, calls = responses(*bodies)
        with fake:
            result = reader.READERS[account_id].read(SECRET, **kwargs)
        self.assertEqual(reader.normalize(result), result)
        return result, calls

    def test_runway_balance_without_invented_rows(self):
        result, calls = self.run_reader('runway-api', {'creditBalance': 49625, 'tier': {}, 'usage': {}})
        self.assertEqual(result, {'rows': [], 'resets': None, 'expiry': None, 'balance': '49,625 credits'})
        self.assertEqual(calls[0][2]['X-Runway-Version'], '2024-11-06')
        self.assertEqual(calls[0][2]['Authorization'], 'Bearer ' + SECRET)

    def test_elevenlabs_plan_percentage_and_reset(self):
        result, calls = self.run_reader('elevenlabs-api', {
            'tier': 'creator', 'character_count': 25000, 'character_limit': 100000,
            'next_character_count_reset_unix': 1798761600, 'character_refresh_period': 'monthly_period',
            'status': 'active'})
        self.assertEqual(result['plan'], 'Creator')
        self.assertEqual(result['rows'][0]['name'], 'Monthly')
        self.assertEqual(result['rows'][0]['remaining'], 75.0)
        self.assertEqual(result['rows'][0]['amount'], '75,000 credits remaining')
        self.assertEqual(result['rows'][0]['resetsAt'], '2027-01-01T00:00:00Z')
        self.assertNotIn('expiresOn', result['rows'][0])
        self.assertIn('account plan', result['rows'][0]['note'])
        self.assertEqual(calls[0][2], {'xi-api-key': SECRET})

    def test_elevenlabs_overage_is_zero_not_negative(self):
        usage = {'tier': 'creator', 'character_count': 120, 'character_limit': 100}
        result, _ = self.run_reader('elevenlabs-api', usage)
        self.assertEqual(result['rows'][0]['remaining'], 0.0)
        self.assertEqual(result['rows'][0]['name'], 'Billing period')
        self.assertIsNone(result['rows'][0]['resetsAt'])
        monthly, _ = self.run_reader('elevenlabs-api', dict(usage, character_refresh_period='monthly_period'))
        self.assertEqual(monthly['rows'][0]['amount'], '0 credits remaining')

    def test_elevenlabs_zero_quota_is_zero_remaining(self):
        result, _ = self.run_reader('elevenlabs-api', {'tier': 'free', 'character_count': 0, 'character_limit': 0})
        self.assertEqual(result['rows'][0]['remaining'], 0.0)
        self.assertIn('0 of 0 credits used', result['rows'][0]['note'])

    def test_tavily_separates_account_and_key_usage(self):
        result, _ = self.run_reader('tavily-api', {
            'key': {'usage': 150, 'limit': None},
            'account': {'current_plan': 'Bootstrap', 'plan_usage': 500, 'plan_limit': 15000,
                        'paygo_usage': 25, 'paygo_limit': 100}})
        names = [item['name'] for item in result['rows']]
        self.assertEqual(names, ['Billing cycle', 'Pay-as-you-go', 'This key'])
        self.assertAlmostEqual(result['rows'][0]['remaining'], 96.7)
        self.assertEqual(result['rows'][0]['amount'], '14,500 credits remaining')
        self.assertEqual(result['rows'][1]['remaining'], 75.0)
        self.assertIsNone(result['rows'][2]['remaining'], 'unlimited key has no denominator')
        self.assertTrue(all('amount' not in item for item in result['rows'][1:]))
        self.assertIn('no key limit', result['rows'][2]['note'])
        self.assertEqual(result['plan'], 'Bootstrap')

    def test_tavily_zero_limits_are_caps_not_unlimited(self):
        # Tavily documents only key.limit null as unlimited; 0 is a zero-credit cap.
        result, _ = self.run_reader('tavily-api', {
            'key': {'usage': 0, 'limit': 0},
            'account': {'plan_usage': 0, 'plan_limit': 0, 'paygo_usage': 3, 'paygo_limit': 0}})
        rows = {item['name']: item for item in result['rows']}
        self.assertEqual(list(rows), ['Billing cycle', 'Pay-as-you-go', 'This key'])
        self.assertEqual(rows['This key']['remaining'], 0.0)
        self.assertEqual(rows['This key']['note'], '0 of 0 credits used by this key')
        self.assertNotIn('no key limit', rows['This key']['note'])
        self.assertEqual(rows['Billing cycle']['remaining'], 0.0)
        self.assertEqual(rows['Billing cycle']['amount'], '0 credits remaining')
        self.assertIn('0 of 0 plan credits used', rows['Billing cycle']['note'])
        self.assertEqual(rows['Pay-as-you-go']['remaining'], 0.0)
        self.assertIn('3 of 0 credits used', rows['Pay-as-you-go']['note'])
        self.assertNotIn('no limit', rows['Pay-as-you-go']['note'])

    def test_tavily_zero_paygo_cap_without_usage_adds_no_row(self):
        result, _ = self.run_reader('tavily-api', {
            'key': {'usage': 4, 'limit': None},
            'account': {'plan_usage': 4, 'plan_limit': 1000, 'paygo_usage': 0, 'paygo_limit': 0}})
        self.assertEqual([item['name'] for item in result['rows']], ['Billing cycle', 'This key'])
        self.assertIn('no key limit', result['rows'][1]['note'])

    def test_tavily_unknown_cap_has_no_plan_amount(self):
        result, _ = self.run_reader('tavily-api', {
            'key': {'usage': 4}, 'account': {'plan_usage': 4, 'plan_limit': None}})
        self.assertIsNone(result['rows'][0]['remaining'])
        self.assertNotIn('amount', result['rows'][0])

    def test_firecrawl_team_balance_is_never_a_plan_percentage(self):
        # remainingCredits may include purchased extras, so even a balance below
        # the plan grant does not show how much of the plan is left.
        body = {'success': True, 'data': {'remainingCredits': 250, 'planCredits': 1000,
                                          'billingPeriodEnd': '2026-12-01T05:00:00.000Z'}}
        result, _ = self.run_reader('firecrawl-api', body)
        self.assertIsNone(result['rows'][0]['remaining'])
        self.assertEqual(result['rows'][0]['resetsAt'], '2026-12-01T05:00:00Z')
        self.assertEqual(result['rows'][0]['amount'], '1,000 credits per cycle')
        self.assertNotIn('expiresOn', result['rows'][0])
        self.assertNotIn('plan credits left', result['rows'][0]['note'])
        self.assertIn('extra credits', result['rows'][0]['note'])
        self.assertEqual(result['balance'], '250 credits')
        body['data']['remainingCredits'] = 30302
        result, _ = self.run_reader('firecrawl-api', body)
        self.assertIsNone(result['rows'][0]['remaining'])
        self.assertEqual(result['balance'], '30,302 credits')

    def test_firecrawl_signed_overage_balance_is_reported(self):
        body = {'success': True, 'data': {'remainingCredits': -25, 'planCredits': 1000,
                                          'billingPeriodEnd': '2026-12-01T05:00:00.000Z'}}
        result, _ = self.run_reader('firecrawl-api', body)
        self.assertEqual(result['balance'], '-25 credits')
        self.assertIsNone(result['rows'][0]['remaining'])
        self.assertIn('overage', result['rows'][0]['note'])
        body['data']['planCredits'] = None
        result, _ = self.run_reader('firecrawl-api', body)
        self.assertEqual(result, {'rows': [], 'resets': None, 'expiry': None, 'balance': '-25 credits'})

    def test_firecrawl_without_plan_is_balance_only(self):
        result, _ = self.run_reader('firecrawl-api', {'success': True, 'data': {'remainingCredits': 12.5, 'planCredits': None}})
        self.assertEqual(result['rows'], [])
        self.assertEqual(result['balance'], '12.50 credits')

    def test_x_balance_with_active_grant_expiries_and_reported_remaining(self):
        result, calls = self.run_reader('x-api', {'data': {
            'total_balance': 4.5, 'prepaid_balance': -0.5, 'free_balance': 5,
            'free_grants': [
                {'amount': 5, 'expires_at': '2027-01-03T23:00:00-06:00'},
                {'amount': 10, 'remaining': 2.5, 'expires_at': '2026-12-10T10:00:00Z'},
                {'remaining_amount': 0, 'expires_at': '2026-12-09T10:00:00Z'},
                {'remaining': '2.5', 'expires_at': '2026-12-09T09:00:00Z'},
                {'remaining': 1, 'expires_at': '2026-11-24T15:00:00Z'},
                {'remaining': 1, 'expires_at': '2026-02-30T10:00:00Z'},
                {'amount': 0}, None]}}, now=NOW)
        self.assertEqual(result['balance'], '4.50 USD')
        item = result['rows'][0]
        self.assertEqual(item['note'], '-0.50 USD prepaid · 5.00 USD free · developer account')
        self.assertEqual(item['expiryDates'], [
            {'on': '2026-12-09'}, {'on': '2026-12-09', 'amount': '0.00 USD'},
            {'on': '2026-12-10', 'amount': '2.50 USD'}, {'on': '2027-01-04'}])
        self.assertIsNone(item['remaining'])
        self.assertIsNone(item['resetsAt'])
        self.assertTrue(calls[0][1].startswith('https://api.x.com/2/usage/credits'))

    def test_x_without_a_dated_active_grant_has_no_expiry_field(self):
        result, _ = self.run_reader('x-api', {'data': {
            'total_balance': 5, 'prepaid_balance': 5, 'free_balance': 0,
            'free_grants': [{'expires_at': '2026-11-24T14:59:59Z'}, {'amount': 1}]}}, now=NOW)
        self.assertNotIn('expiryDates', result['rows'][0])

    def test_openai_spend_is_not_remaining_without_budget(self):
        page = {'data': [{'results': [{'amount': {'value': 1.25, 'currency': 'usd'}}]},
                         {'results': [{'amount': {'value': 0.5, 'currency': 'usd'}}]}],
                'has_more': False, 'next_page': None}
        with patch.object(reader, 'BUDGETS', Path(tempfile.gettempdir()) / 'absent-budgets-file.json'):
            result, calls = self.run_reader('openai-api', page, now=NOW)
        self.assertIsNone(result['rows'][0]['remaining'])
        self.assertIsNone(result['rows'][0]['resetsAt'])
        self.assertIn('1.75 USD spent', result['rows'][0]['note'])
        self.assertIn('start_time=1793491200', calls[0][1])

    def test_anthropic_cents_with_budget_and_pagination(self):
        first = {'data': [{'results': [{'amount': '12345.6', 'currency': 'USD'}]}], 'has_more': True, 'next_page': 'p2'}
        second = {'data': [{'results': []}, {'results': [{'amount': '654.4', 'currency': 'USD'}]}],
                  'has_more': False, 'next_page': None}
        with tempfile.TemporaryDirectory() as folder:
            budgets = Path(folder) / 'api-budgets.json'
            budgets.write_text(json.dumps({'anthropic-api': {'monthlyUsd': 260}}), encoding='utf-8')
            with patch.object(reader, 'BUDGETS', budgets):
                result, calls = self.run_reader('anthropic-api', first, second, now=NOW)
        item = result['rows'][0]
        self.assertEqual(item['remaining'], 50.0)  # $130 of $260
        self.assertEqual(item['resetsAt'], '2026-12-01T00:00:00Z')
        self.assertIn('130.00 USD of 260.00 USD', item['note'])
        self.assertIn('page=p2', calls[1][1])
        self.assertEqual(calls[0][2]['x-api-key'], SECRET)

    def test_malformed_provider_shape_is_sanitized(self):
        fake, _ = responses({'creditBalance': '9999 raw provider text'})
        with fake, self.assertRaises(reader.ReaderError) as caught:
            reader.read_runway(SECRET)
        self.assertNotIn('raw provider text', str(caught.exception))


def utc(*parts):
    return dt.datetime(*parts, tzinfo=dt.timezone.utc)


def iso(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


DAY = dt.timedelta(days=1)
# Synthetic placeholder account: not any real Console observation.
OBSERVED = '2031-03-09T19:15:00Z'  # 13:15 in Mexico City
BASELINE = {
    'version': 1,
    'observedAt': OBSERVED,
    'costBeforeObservationUsd': 0,
    'monthly': {'amountUsd': 80, 'remainingUsd': 80, 'renewsAt': '2031-04-06T00:00:00Z'},
    'promotional': [{'amountUsd': 30, 'remainingUsd': 30, 'expiresAt': '2031-08-15T00:00:00Z'},
                    {'amountUsd': 40, 'remainingUsd': 40, 'expiresAt': '2031-08-12T00:00:00Z'}],
}


class CostReport:
    """A synthetic daily cost report: whole UTC days, oldest first, empty days
    included, paginated by ``limit``, and today's bucket while it is open."""

    def __init__(self, now, usd_by_day=None, drop=(), repeat=(), cursor=True, page_size=31):
        self.now, self.cents, self.calls = now, {}, []
        self.drop, self.repeat, self.cursor, self.page_size = set(drop), set(repeat), cursor, page_size
        for day, value in (usd_by_day or {}).items():
            self.cents[day] = Decimal(str(value)) * 100

    def __call__(self, provider, url, headers, auth_hint=None):
        parts = urllib.parse.urlsplit(url)
        assert (parts.scheme, parts.netloc, parts.path) == ('https', 'api.anthropic.com', '/v1/organizations/cost_report')
        query = {key: values[0] for key, values in urllib.parse.parse_qs(parts.query).items()}
        self.calls.append(query)
        start = reader.instant(query['starting_at'])
        assert start == reader.day_start(start), 'cost report starts are whole UTC days'
        end = reader.instant(query['ending_at']) if 'ending_at' in query else self.now
        assert end <= self.now
        buckets, day = [], start
        while day < end:
            if day.date() not in self.drop:
                amount = self.cents.get(day.date())
                results = [{'amount': str(amount), 'currency': 'USD', 'cost_type': 'tokens'}] if amount else []
                bucket = {'starting_at': iso(day), 'ending_at': iso(day + DAY), 'results': results}
                buckets.extend([bucket] * (2 if day.date() in self.repeat else 1))
            day += DAY
        offset, limit = int(query.get('page', 0)), min(int(query['limit']), self.page_size)
        more = offset + limit < len(buckets)
        return {'data': buckets[offset:offset + limit], 'has_more': more,
                'next_page': str(offset + limit) if more and self.cursor else None}


class CreditBalances(unittest.TestCase):
    def read(self, now, baseline=BASELINE, **report):
        provider = CostReport(now, **report)
        with tempfile.TemporaryDirectory() as folder:
            if baseline is not None:
                (Path(folder) / 'anthropic-credits.json').write_text(json.dumps(baseline), encoding='utf-8')
            with patch.object(reader, 'get_json', provider):
                result = reader.read_anthropic(SECRET, now=now, state_dir=Path(folder))
        self.assertEqual(reader.normalize(result), result)
        return result, provider.calls

    def failure(self, now, baseline=BASELINE, **report):
        with self.assertRaises(reader.ReaderError) as caught:
            self.read(now, baseline, **report)
        return str(caught.exception)

    def test_observation_day_shows_exactly_two_full_rows(self):
        result, calls = self.read(utc(2031, 3, 9, 23, 0), usd_by_day={dt.date(2031, 3, 8): 9})
        self.assertEqual(result, {'resets': None, 'expiry': None, 'rows': [
            {'name': 'Monthly', 'remaining': 100.0, 'resetsAt': '2031-04-06T00:00:00Z',
             'note': 'Estimated from reported cost · no carryover', 'amount': '80.00 of 80.00 USD'},
            {'name': 'Promotional', 'remaining': 100.0, 'resetsAt': None,
             'note': 'Estimated · used after monthly, earliest expiry first', 'amount': '70.00 of 70.00 USD',
             'expiries': [{'at': '2031-08-12T00:00:00Z', 'amount': '40.00 USD'},
                          {'at': '2031-08-15T00:00:00Z', 'amount': '30.00 USD'}]}]})
        self.assertEqual(calls, [{'starting_at': '2031-03-08T00:00:00Z', 'bucket_width': '1d', 'limit': '31'}])

    def test_mid_day_observation_removes_only_the_recorded_earlier_cost(self):
        baseline = dict(BASELINE, costBeforeObservationUsd=2)
        result, _ = self.read(utc(2031, 3, 10, 12), baseline,
                              usd_by_day={dt.date(2031, 3, 9): 5, dt.date(2031, 3, 10): 1.25})
        self.assertEqual(result['rows'][0]['amount'], '75.75 of 80.00 USD')  # 3 + 1.25 after observedAt
        self.assertEqual(result['rows'][0]['remaining'], 94.7)
        message = self.failure(utc(2031, 3, 10, 12), baseline, usd_by_day={dt.date(2031, 3, 9): 1})
        self.assertIn('costBeforeObservationUsd exceeds', message)

    def test_renewals_replace_monthly_credit_and_overflow_uses_earliest_grant(self):
        now = utc(2031, 5, 8, 6)
        spend = {dt.date(2031, 3, 20): 95, dt.date(2031, 4, 5): 0.25, dt.date(2031, 4, 6): 30, dt.date(2031, 5, 6): 4}
        result, calls = self.read(now, usd_by_day=spend)
        monthly, promotional = result['rows']
        # Cycle 1 spent 95.25: monthly 80, then 15.25 from the Aug 12 grant.
        # Apr 6 restores 80 (nothing carried); 30 spent. May 6 restores 80; 4 spent.
        self.assertEqual((monthly['amount'], monthly['remaining'], monthly['resetsAt']),
                         ('76.00 of 80.00 USD', 95.0, '2031-06-06T00:00:00Z'))
        self.assertEqual((promotional['amount'], promotional['remaining']), ('54.75 of 70.00 USD', 78.2))
        self.assertEqual(promotional['expiries'], [{'at': '2031-08-12T00:00:00Z', 'amount': '24.75 USD'},
                                                   {'at': '2031-08-15T00:00:00Z', 'amount': '30.00 USD'}])
        self.assertEqual([(call['starting_at'], call.get('ending_at')) for call in calls], [
            ('2031-03-09T00:00:00Z', '2031-04-06T00:00:00Z'),
            ('2031-04-06T00:00:00Z', '2031-05-06T00:00:00Z'),
            ('2031-05-06T00:00:00Z', None)])
        paged, calls = self.read(now, usd_by_day=spend, page_size=10)
        self.assertEqual(paged, result)
        self.assertEqual([call.get('page') for call in calls[:3]], [None, '10', '20'])

    def test_each_expiry_splits_spend_and_discards_only_its_own_grant(self):
        now = utc(2031, 8, 18, 12)
        result, calls = self.read(now, usd_by_day={dt.date(2031, 8, 8): 90, dt.date(2031, 8, 13): 20,
                                                   dt.date(2031, 8, 17): 5})
        monthly, promotional = result['rows']
        # Aug 6-11: monthly 80 then 10 from the Aug 12 grant, whose other 30 expire.
        # Aug 12-14: 20 from the Aug 15 grant, whose other 10 expire. Aug 17: no credit left.
        self.assertEqual(monthly['amount'], '0.00 of 80.00 USD')
        self.assertEqual(monthly['resetsAt'], '2031-09-06T00:00:00Z')
        self.assertIn('5.00 USD reported beyond these credits this cycle', monthly['note'])
        self.assertEqual((promotional['remaining'], promotional['amount'], promotional['expiries'], promotional['resetsAt']),
                         (0.0, '0.00 USD', [], None))
        self.assertIn('no unexpired promotional credit', promotional['note'])
        self.assertEqual([(call['starting_at'], call.get('ending_at')) for call in calls[-3:]], [
            ('2031-08-06T00:00:00Z', '2031-08-12T00:00:00Z'),
            ('2031-08-12T00:00:00Z', '2031-08-15T00:00:00Z'),
            ('2031-08-15T00:00:00Z', None)])
        self.assertEqual(len(calls), 8)  # five renewals and two expiries since the observation

    def test_one_grant_expired_leaves_the_other(self):
        result, _ = self.read(utc(2031, 8, 13, 1), usd_by_day={dt.date(2031, 8, 8): 81})
        promotional = result['rows'][1]
        self.assertEqual((promotional['amount'], promotional['remaining'], promotional['resetsAt']),
                         ('30.00 of 30.00 USD', 100.0, None))
        self.assertEqual(promotional['expiries'], [{'at': '2031-08-15T00:00:00Z', 'amount': '30.00 USD'}])

    def test_reruns_and_missed_refreshes_never_subtract_twice(self):
        spend = {dt.date(2031, 3, 20): 7, dt.date(2031, 4, 8): 3}
        first, _ = self.read(utc(2031, 4, 9, 1), usd_by_day=spend)
        again, _ = self.read(utc(2031, 4, 9, 1), usd_by_day=spend)
        later, _ = self.read(utc(2031, 4, 9, 23), usd_by_day=spend)
        self.assertEqual(first, again)
        self.assertEqual(first, later)
        self.assertEqual(first['rows'][0]['amount'], '77.00 of 80.00 USD')

    def test_today_counts_when_reported_and_waits_when_not(self):
        spend = {dt.date(2031, 3, 11): 10}
        result, _ = self.read(utc(2031, 3, 11, 12), usd_by_day=spend)
        self.assertEqual(result['rows'][0]['amount'], '70.00 of 80.00 USD')
        result, _ = self.read(utc(2031, 3, 11, 12), usd_by_day=spend, drop={dt.date(2031, 3, 11)})
        self.assertEqual(result['rows'][0]['amount'], '80.00 of 80.00 USD')

    def test_partial_or_repeated_reports_fail_closed(self):
        now = utc(2031, 4, 20)
        self.assertIn('incomplete', self.failure(now, drop={dt.date(2031, 3, 25)}))
        self.assertIn('incomplete', self.failure(now, drop={dt.date(2031, 4, 19)}))
        self.assertIn('repeated a day', self.failure(now, repeat={dt.date(2031, 4, 10)}))
        self.assertIn('incomplete', self.failure(now, cursor=False, page_size=10))
        self.assertIn('too many pages', self.failure(now, page_size=2))  # 28 days > five pages

    def test_malformed_buckets_fail_closed(self):
        def report(*buckets):
            def fake(provider, url, headers, auth_hint=None):
                return {'data': list(buckets), 'has_more': False, 'next_page': None}
            return fake
        day = {'starting_at': '2031-03-09T00:00:00Z', 'ending_at': '2031-03-10T00:00:00Z'}
        baseline = reader.CreditBaseline(utc(2031, 3, 9), Decimal(0), Decimal(80), Decimal(80),
                                         utc(2031, 4, 6), ())
        for bucket in (dict(day, results=[{'amount': 'NaN', 'currency': 'USD'}]),
                       dict(day, results=[{'amount': '-5', 'currency': 'USD'}]),
                       dict(day, results=[{'amount': '5', 'currency': 'EUR'}]),
                       dict(day, results=[{'amount': True, 'currency': 'USD'}]),
                       dict(day, starting_at='2031-03-09T00:00:00', results=[]),
                       dict(day, ending_at='2031-03-11T00:00:00Z', results=[])):
            with self.subTest(bucket=bucket), patch.object(reader, 'get_json', report(bucket)):
                with self.assertRaises(reader.ReaderError):
                    reader.read_anthropic_credits(SECRET, baseline, utc(2031, 3, 10, 6))
        with patch.object(reader, 'get_json', lambda *args, **kwargs: {'data': [], 'next_page': None}):
            with self.assertRaises(reader.ReaderError):
                reader.read_anthropic_credits(SECRET, baseline, utc(2031, 3, 10, 6))

    def test_invalid_baselines_fail_closed_before_any_request(self):
        def changed(**fields):
            value = json.loads(json.dumps(BASELINE))
            for path, item in fields.items():
                target, *rest = path.split('__')
                if rest:
                    container = value[target] if not target.startswith('promo') else value['promotional'][0]
                    container[rest[0]] = item
                elif item is None:
                    value.pop(target)
                else:
                    value[target] = item
            return value
        cases = [changed(version=2), changed(observedAt='2031-03-09T19:15:00'), changed(costBeforeObservationUsd=None),
                 changed(observedAt='2031-03-09T00:00:00Z', costBeforeObservationUsd=1),
                 changed(observedAt='2031-04-07T00:00:00Z'), changed(monthly__renewsAt='2031-05-06T00:00:00Z'),
                 changed(monthly__renewsAt='2031-04-06T06:00:00Z'), changed(monthly__remainingUsd=81),
                 changed(monthly__amountUsd=0), changed(monthly__remainingUsd=True), changed(monthly__extra=1),
                 changed(promo__expiresAt='2031-08-14T00:00:00-06:00'), changed(promo__remainingUsd=31),
                 changed(promo__expiresAt='2031-03-05T00:00:00Z'), changed(promotional={}), changed(note='x'),
                 changed(promotional=[BASELINE['promotional'][0]] * 9)]
        for baseline in cases:
            with self.subTest(baseline=baseline):
                message = self.failure(utc(2031, 3, 10), baseline)
                self.assertTrue(message.startswith('Anthropic credit baseline'), message)
                self.assertTrue(reader.SAFE_TEXT.match(message), message)
        self.assertIn('in the future', self.failure(utc(2031, 3, 9, 12)))
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'anthropic-credits.json').write_text('{', encoding='utf-8')
            with patch.object(reader, 'get_json') as request, self.assertRaises(reader.ReaderError):
                reader.read_anthropic(SECRET, now=NOW, state_dir=Path(folder))
            request.assert_not_called()

    def test_mexico_city_offsets_name_the_same_utc_boundaries(self):
        baseline = json.loads(json.dumps(BASELINE))
        baseline['monthly']['renewsAt'] = '2031-04-05T18:00:00-06:00'
        baseline['promotional'][1]['expiresAt'] = '2031-08-11T18:00:00-06:00'
        self.assertEqual(self.read(utc(2031, 3, 10), baseline)[0], self.read(utc(2031, 3, 10))[0])

    def test_midnight_observation_needs_no_offset_and_month_ends_clamp(self):
        baseline = dict(BASELINE, observedAt='2031-01-30T00:00:00Z')
        baseline.pop('costBeforeObservationUsd')
        baseline['monthly'] = {'amountUsd': 80, 'remainingUsd': 40, 'renewsAt': '2031-01-31T00:00:00Z'}
        result, calls = self.read(utc(2031, 3, 2), baseline)
        self.assertEqual(result['rows'][0]['resetsAt'], '2031-03-31T00:00:00Z')
        self.assertEqual([call.get('ending_at') for call in calls], ['2031-01-31T00:00:00Z', '2031-02-28T00:00:00Z', None])

    def test_first_renewal_on_a_longer_month_end_follows_a_short_month(self):
        # Observed after the clamped Feb 28 renewal of a 31st-day cycle: Mar 31 is the first renewal.
        baseline = dict(BASELINE, observedAt='2031-02-28T12:00:00Z')
        baseline['monthly'] = {'amountUsd': 80, 'remainingUsd': 60, 'renewsAt': '2031-03-31T00:00:00Z'}
        result, calls = self.read(utc(2031, 5, 1), baseline)
        self.assertEqual(result['rows'][0]['resetsAt'], '2031-05-31T00:00:00Z')
        self.assertEqual([call.get('ending_at') for call in calls], ['2031-03-31T00:00:00Z', '2031-04-30T00:00:00Z', None])
        for later in ('2031-04-30T00:00:00Z', '2031-02-28T00:00:00Z'):  # a second renewal, or one already past
            baseline['monthly']['renewsAt'] = later
            self.assertIn('first renewal', self.failure(utc(2031, 5, 1), baseline))

    def test_stale_baseline_asks_for_a_new_observation(self):
        message = self.failure(utc(2033, 4, 1))
        self.assertIn('record a new Console observation', message)

    def test_without_baseline_the_month_to_date_row_is_unchanged(self):
        page = {'data': [{'results': [{'amount': '250', 'currency': 'USD'}]}], 'has_more': False, 'next_page': None}
        fake, calls = responses(page)
        with tempfile.TemporaryDirectory() as folder, fake, \
                patch.object(reader, 'BUDGETS', Path(folder) / 'absent-budgets.json'):
            result = reader.read_anthropic(SECRET, now=NOW, state_dir=Path(folder))
        self.assertEqual([item['name'] for item in result['rows']], ['Month to date'])
        self.assertIn('2.50 USD spent since 01 Nov UTC', result['rows'][0]['note'])
        self.assertIn('starting_at=2026-11-01T00%3A00%3A00Z', calls[0][1])


# Synthetic placeholder Billing reading: not any real OpenAI account.
OPENAI_READING = {
    'version': 1,
    'observedAt': '2031-03-20T13:15:00-06:00',  # 19:15 UTC
    'balanceUsd': 50,
    'reportedMonthCostUsd': 6.5,  # what the report showed for March at observedAt
    'nextGrantExpiresOn': '2031-09-01',
}
MARCH_SEEN = {dt.date(2031, 3, 5): 4, dt.date(2031, 3, 20): 2.5}


class OpenAICosts:
    """A synthetic OpenAI cost report: one bucket per UTC day from start_time
    through today, empty days included, paginated by ``limit``."""

    def __init__(self, now, usd_by_day=None, repeat=(), page_size=31):
        self.now, self.costs, self.repeat, self.page_size, self.calls = now, dict(usd_by_day or {}), set(repeat), page_size, []

    def __call__(self, provider, url, headers, auth_hint=None):
        parts = urllib.parse.urlsplit(url)
        assert (parts.scheme, parts.netloc, parts.path) == ('https', 'api.openai.com', '/v1/organization/costs')
        assert headers == {'Authorization': 'Bearer ' + SECRET}
        query = {key: values[0] for key, values in urllib.parse.parse_qs(parts.query).items()}
        self.calls.append(query)
        day, buckets = dt.datetime.fromtimestamp(int(query['start_time']), dt.timezone.utc), []
        while day <= self.now:
            values = self.costs.get(day.date(), [])
            results = [{'object': 'organization.costs.result', 'amount': {'value': value, 'currency': 'usd'},
                        'line_item': None, 'project_id': None} for value in (values if isinstance(values, list) else [values])]
            bucket = {'object': 'bucket', 'start_time': int(day.timestamp()), 'end_time': int((day + DAY).timestamp()),
                      'results': results}
            buckets.extend([bucket] * (2 if day.date() in self.repeat else 1))
            day += DAY
        offset, limit = int(query.get('page', 0)), min(int(query['limit']), self.page_size)
        more = offset + limit < len(buckets)
        return {'object': 'page', 'data': buckets[offset:offset + limit], 'has_more': more,
                'next_page': str(offset + limit) if more else None}


class OpenAICreditBalance(unittest.TestCase):
    def test_optional_grants_partition_the_estimate_and_stop_at_expiry(self):
        baseline = dict(OPENAI_READING, grants=[
            {'kind':'other','amountUsd':25,'remainingUsd':20,'expiresOn':'2031-10-01'},
            {'kind':'monthly','amountUsd':35,'remainingUsd':30,'expiresOn':'2031-09-01'}])
        result, _ = self.read(utc(2031,3,24), baseline, usd_by_day={**MARCH_SEEN,dt.date(2031,3,22):32})
        self.assertEqual(result['balance'],'18.00 USD')
        self.assertEqual([(r['name'],r['amount'],r['expiresOn']) for r in result['rows'][1:-1]],
                         [('Monthly','0.00 USD of 35.00 USD','2031-09-01'),
                          ('Other grant','18.00 USD of 25.00 USD','2031-10-01')])
        result, _ = self.read(utc(2031,9,1), baseline, usd_by_day=MARCH_SEEN)
        self.assertNotIn('Monthly', [r['name'] for r in result['rows']])
        with self.assertRaises(reader.ReaderError):
            reader.openai_grants(baseline['grants'], Decimal(49), dt.date(2031,9,1))

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        budgets = patch.object(reader, 'BUDGETS', self.state / 'absent-budgets.json')
        budgets.start()
        self.addCleanup(budgets.stop)

    def read(self, now, reading=OPENAI_READING, text=None, **report):
        path = self.state / 'openai-credits.json'
        path.unlink(missing_ok=True)
        if text is not None or reading is not None:
            path.write_text(text if text is not None else json.dumps(reading), encoding='utf-8')
        provider = OpenAICosts(now, **report)
        with patch.object(reader, 'get_json', provider):
            result = reader.READERS['openai-api'].read(SECRET, now=now, state_dir=self.state)
        self.assertEqual(reader.normalize(result), result)
        return result, provider.calls

    def failure(self, now, reading=OPENAI_READING, text=None, **report):
        with self.assertRaises(reader.ReaderError) as caught:
            self.read(now, reading, text, **report)
        return str(caught.exception)

    def test_reading_is_the_anchor_and_only_later_reported_cost_is_subtracted(self):
        now = utc(2031, 3, 22, 12)
        result, calls = self.read(now, usd_by_day={**MARCH_SEEN, dt.date(2031, 3, 21): 1.25, dt.date(2031, 3, 22): 0.5})
        self.assertEqual(result, {'resets': None, 'expiry': None, 'balance': '48.25 USD', 'rows': [
            {'name': 'Credit balance', 'remaining': None, 'resetsAt': None,
             'note': 'Estimated from org spend', 'expiresOn': '2031-09-01',
             'amount': 'Billing reading 50.00 USD on 2031-03-20'},
            {'name': 'Month to date', 'remaining': None, 'resetsAt': None,
             'note': '8.25 USD spent since 01 Mar UTC · organization; no budget configured'}]})
        self.assertEqual(calls, [{'start_time': str(int(utc(2031, 3, 1).timestamp())), 'bucket_width': '1d', 'limit': '31'}])

    def test_late_reported_earlier_usage_and_refunds_count_net(self):
        # After the reading, the report adds Mar 19 usage it had not shown yet
        # and a Mar 21 adjustment line: 0.75 + 2 - 0.5 is newly reported.
        spend = {**MARCH_SEEN, dt.date(2031, 3, 19): 0.75, dt.date(2031, 3, 21): [2, -0.5]}
        result, _ = self.read(utc(2031, 3, 22, 12), usd_by_day=spend)
        self.assertEqual(result['balance'], '47.75 USD')

    def test_month_ends_keep_subtracting_without_reset_or_double_count(self):
        now = utc(2031, 5, 3, 6)
        spend = {**MARCH_SEEN, dt.date(2031, 3, 25): 3, dt.date(2031, 4, 10): 10, dt.date(2031, 5, 2): 1.5}
        result, calls = self.read(now, usd_by_day=spend)
        credit, month = result['rows']
        self.assertEqual(result['balance'], '35.50 USD')  # 3 + 10 + 1.5 since the reading
        self.assertEqual(month['note'], '1.50 USD spent since 01 May UTC · organization; no budget configured')
        self.assertEqual([call['start_time'] for call in calls], [str(int(utc(2031, 3, 1).timestamp()))] * 3)
        self.assertEqual([call.get('page') for call in calls], [None, '31', '62'])
        budgets = self.state / 'api-budgets.json'
        budgets.write_text(json.dumps({'openai-api': {'monthlyUsd': 20}}), encoding='utf-8')
        with patch.object(reader, 'BUDGETS', budgets):
            budgeted, _ = self.read(now, usd_by_day=spend)
        self.assertEqual(budgeted['rows'][0], credit)
        self.assertEqual((budgeted['rows'][1]['name'], budgeted['rows'][1]['remaining'], budgeted['rows'][1]['resetsAt']),
                         ('Monthly budget', 92.5, '2031-06-01T00:00:00Z'))

    def test_reruns_and_missed_refreshes_never_subtract_twice(self):
        spend = {**MARCH_SEEN, dt.date(2031, 3, 28): 7}
        first, _ = self.read(utc(2031, 4, 2, 1), usd_by_day=spend)
        again, _ = self.read(utc(2031, 4, 2, 1), usd_by_day=spend)
        later, _ = self.read(utc(2031, 4, 9, 23), usd_by_day=spend)
        self.assertEqual(first, again)
        self.assertEqual((first['balance'], later['balance']), ('43.00 USD', '43.00 USD'))

    def test_sub_cent_costs_are_not_rounded_before_subtraction(self):
        spend = {**MARCH_SEEN, dt.date(2031, 3, 21): 0.004, dt.date(2031, 3, 22): 0.004, dt.date(2031, 3, 23): 0.004}
        self.assertEqual(self.read(utc(2031, 3, 23, 12), usd_by_day=spend)[0]['balance'], '49.99 USD')
        exact = json.dumps(OPENAI_READING).replace('"reportedMonthCostUsd": 6.5', '"reportedMonthCostUsd": 6.4880000000000000001')
        self.assertEqual(self.read(utc(2031, 3, 21, 12), text=exact, usd_by_day=MARCH_SEEN)[0]['balance'], '49.99 USD')

    def test_month_cost_copied_in_cents_is_accepted_and_a_larger_one_fails(self):
        copied = dict(OPENAI_READING, reportedMonthCostUsd=6.504)
        self.assertEqual(self.read(utc(2031, 3, 21), copied, usd_by_day=MARCH_SEEN)[0]['balance'], '50.00 USD')
        message = self.failure(utc(2031, 3, 21), dict(OPENAI_READING, reportedMonthCostUsd=6.51), usd_by_day=MARCH_SEEN)
        self.assertIn('reportedMonthCostUsd exceeds', message)

    def test_from_the_expiry_date_the_reading_is_dated_and_spend_stays_live(self):
        reading = dict(OPENAI_READING, nextGrantExpiresOn='2031-04-02')
        spend = {**MARCH_SEEN, dt.date(2031, 3, 30): 2, dt.date(2031, 4, 1): 1}
        before, _ = self.read(utc(2031, 4, 1, 23, 59), reading, usd_by_day=spend)
        self.assertEqual(before['balance'], '47.00 USD')
        self.assertEqual(before['rows'][0]['expiresOn'], '2031-04-02')
        result, _ = self.read(utc(2031, 4, 2), reading, usd_by_day=spend)
        self.assertNotIn('balance', result)
        self.assertEqual(result['rows'], [
            {'name': 'Credit balance', 'remaining': None, 'resetsAt': None,
             'note': 'Grant expiry 2031-04-02 reached; record a new Billing reading · 3.00 USD reported since that reading',
             'amount': 'Billing reading 50.00 USD on 2031-03-20'},
            {'name': 'Month to date', 'remaining': None, 'resetsAt': None,
             'note': '1.00 USD spent since 01 Apr UTC · organization; no budget configured'}])
        self.assertIsNone(result['expiry'])

    def test_auto_recharge_threshold_asks_for_billing_without_predicting_a_top_up(self):
        reading = dict(OPENAI_READING, autoRechargeThresholdUsd=10)
        for later, balance, flagged in ((39.99, '10.01 USD', False), (40, '10.00 USD', True), (46, '4.00 USD', True)):
            with self.subTest(later=later):
                result, _ = self.read(utc(2031, 3, 22), reading, usd_by_day={**MARCH_SEEN, dt.date(2031, 3, 21): later})
                self.assertEqual(result['balance'], balance)
                self.assertEqual('auto-recharge threshold 10.00 USD reached; check Billing' in result['rows'][0]['note'], flagged)
        result, _ = self.read(utc(2031, 3, 22), usd_by_day={**MARCH_SEEN, dt.date(2031, 3, 21): 46})
        self.assertEqual(result['rows'][0]['note'], 'Estimated from org spend')

    def test_spend_beyond_the_reading_shows_zero_and_asks_for_billing(self):
        result, _ = self.read(utc(2031, 3, 22), usd_by_day={**MARCH_SEEN, dt.date(2031, 3, 21): 52})
        self.assertEqual(result['balance'], '0.00 USD')
        self.assertIn('reported spend reached the reading; check Billing', result['rows'][0]['note'])

    def test_without_a_listed_expiry_the_estimate_continues(self):
        result, _ = self.read(utc(2032, 1, 10), dict(OPENAI_READING, nextGrantExpiresOn=None),
                              usd_by_day={**MARCH_SEEN, dt.date(2031, 12, 1): 5})
        self.assertEqual((result['balance'], result['rows'][0]['note']), ('45.00 USD', 'Estimated from org spend'))
        self.assertNotIn('expiresOn', result['rows'][0])

    def test_month_is_the_readings_utc_month_and_its_written_date_is_shown(self):
        reading = dict(OPENAI_READING, observedAt='2031-03-31T20:00:00-06:00', reportedMonthCostUsd=0.1)
        result, calls = self.read(utc(2031, 4, 2, 12), reading,
                                  usd_by_day={dt.date(2031, 3, 30): 5, dt.date(2031, 4, 1): 0.1, dt.date(2031, 4, 2): 1})
        self.assertEqual(calls[0]['start_time'], str(int(utc(2031, 4, 1).timestamp())))
        self.assertEqual(result['balance'], '49.00 USD')
        self.assertEqual(result['rows'][0]['amount'], 'Billing reading 50.00 USD on 2031-03-31')

    def test_invalid_readings_fail_closed_before_any_request(self):
        good = json.dumps(OPENAI_READING)
        cases = [json.dumps(dict(OPENAI_READING, **change)) for change in (
            {'version': 2}, {'version': True}, {'observedAt': '2031-03-20T13:15:00'}, {'balanceUsd': -1},
            {'balanceUsd': '50'}, {'balanceUsd': True}, {'reportedMonthCostUsd': None}, {'nextGrantExpiresOn': '2031-9-1'},
            {'nextGrantExpiresOn': '2031-02-30'}, {'nextGrantExpiresOn': '2031-03-19'},
            {'nextGrantExpiresOn': '2031-09-01T00:00:00Z'}, {'autoRechargeThresholdUsd': 0},
            {'autoRechargeThresholdUsd': None}, {'note': 'x'})]
        cases += [json.dumps({key: value for key, value in OPENAI_READING.items() if key != 'nextGrantExpiresOn'}),
                  good.replace('"version": 1', '"version": 1.0'), good.replace('50', 'NaN'), '[]', '{']
        for text in cases:
            with self.subTest(text=text), patch.object(reader, 'get_json') as request:
                message = self.failure(utc(2031, 3, 21), text=text)
                request.assert_not_called()
            self.assertTrue(message.startswith('OpenAI credit baseline'), message)
            self.assertTrue(reader.SAFE_TEXT.match(message), message)
        self.assertIn('in the future', self.failure(utc(2031, 3, 20, 19)))
        with patch.object(reader, 'get_json') as request:
            self.assertIn('record a new Billing reading', self.failure(utc(2032, 4, 8), dict(OPENAI_READING, nextGrantExpiresOn=None)))
            request.assert_not_called()

    def test_repeated_or_malformed_buckets_fail_closed(self):
        now = utc(2031, 3, 22)
        self.assertIn('repeated a day', self.failure(now, usd_by_day=MARCH_SEEN, repeat={dt.date(2031, 3, 10)}))

        def report(bucket, **page):
            return lambda *args, **kwargs: dict({'data': [bucket], 'has_more': False, 'next_page': None}, **page)
        start = int(utc(2031, 3, 1).timestamp())
        for bucket, page in (({'start_time': start - 86400, 'results': []}, {}), ({'start_time': str(start), 'results': []}, {}),
                             ({'start_time': start, 'results': {}}, {}), ({'results': []}, {}),
                             ({'start_time': start, 'results': [{'amount': {'value': 1, 'currency': 'eur'}}]}, {}),
                             ({'start_time': start, 'results': []}, {'has_more': True})):
            with self.subTest(bucket=bucket, page=page), patch.object(reader, 'get_json', report(bucket, **page)):
                with self.assertRaises(reader.ReaderError):
                    reader.read_openai_credits(SECRET, reader.openai_reading(self.write(OPENAI_READING)), now)

    def write(self, reading):
        (self.state / 'openai-credits.json').write_text(json.dumps(reading), encoding='utf-8')
        return self.state

    def test_without_a_reading_the_month_to_date_row_is_unchanged(self):
        page = {'data': [{'results': [{'amount': {'value': 1.75, 'currency': 'usd'}}]}], 'has_more': False, 'next_page': None}
        fake, calls = responses(page)
        with fake:
            result = reader.read_openai(SECRET, now=NOW, state_dir=self.state)
        self.assertEqual(result, {'resets': None, 'expiry': None, 'rows': [
            {'name': 'Month to date', 'remaining': None, 'resetsAt': None,
             'note': '1.75 USD spent since 01 Nov UTC · organization; no budget configured'}]})
        self.assertIn('start_time=1793491200', calls[0][1])


class Contract(unittest.TestCase):
    def base(self, **rows):
        return {'rows': [dict({'name': 'Weekly', 'remaining': 50, 'resetsAt': None}, **rows)], 'resets': None, 'expiry': None}

    def test_rejects_out_of_range_naive_times_and_extra_keys(self):
        for bad in (self.base(remaining=101), self.base(remaining=True), self.base(resetsAt='2026-12-01T00:00:00'),
                    dict(self.base(), raw={'x': 1}), {'rows': [], 'resets': None, 'expiry': None},
                    dict(self.base(), resets=-1)):
            with self.assertRaises(reader.ReaderError):
                reader.normalize(bad)
        self.assertTrue(reader.normalize(self.base(resetsAt='2026-12-01T00:00:00-06:00')))
        self.assertTrue(reader.normalize({'rows': [], 'resets': None, 'expiry': None, 'balance': '1 credit'}))


class Http(unittest.TestCase):
    def serve(self, handler):
        server = http.server.HTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def test_redirect_is_refused_and_credential_not_forwarded(self):
        seen = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get('Authorization'))
                self.send_response(200); self.end_headers(); self.wfile.write(b'{}')

            def log_message(self, *args):
                pass
        target = self.serve(Target)

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302); self.send_header('Location', target + '/steal'); self.end_headers()

            def log_message(self, *args):
                pass
        origin = self.serve(Redirect)
        with self.assertRaises(reader.ReaderError) as caught:
            reader.get_json('Test', origin + '/usage', {'Authorization': 'Bearer ' + SECRET})
        self.assertIn('redirected', str(caught.exception))
        self.assertEqual(seen, [])

    def test_http_error_body_is_never_reported(self):
        class Denied(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"detail":"key ' + SECRET.encode() + b' is invalid"}'
                self.send_response(401); self.send_header('Content-Length', str(len(body))); self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        url = self.serve(Denied)
        with self.assertRaises(reader.ReaderError) as caught:
            reader.get_json('Test', url, {}, 'check the key')
        self.assertEqual(str(caught.exception), 'Test rejected the key (HTTP 401); check the key')

    def test_timeout_is_bounded_and_sanitized(self):
        error = urllib.error.URLError(TimeoutError('raw socket detail'))
        with patch.object(reader, '_opener') as opener:
            opener.return_value.open.side_effect = error
            with self.assertRaises(reader.ReaderError) as caught:
                reader.get_json('Test', 'https://example.invalid', {})
        self.assertEqual(str(caught.exception), 'Test request timed out')
        self.assertEqual(opener.return_value.open.call_args.kwargs['timeout'], reader.REQUEST_TIMEOUT)


class ContractDetails(unittest.TestCase):
    def test_credit_rows_pass_the_contract_and_bad_expiries_do_not(self):
        rows = [{'name': 'Promotional', 'remaining': 78.6, 'resetsAt': '2031-08-12T00:00:00Z', 'amount': '55.00 of 70.00 USD',
                 'expiries': [{'at': '2031-08-12T00:00:00Z', 'amount': '25.00 USD'}]}]
        good = {'rows': rows, 'resets': None, 'expiry': None}
        self.assertEqual(reader.normalize(good), good)
        for change in ({'expiries': [{'at': None, 'amount': '1 USD'}]}, {'expiries': [{'at': '2031-08-12T00:00:00'}]},
                       {'expiries': {'at': '2031-08-12T00:00:00Z'}}, {'amount': ''}, {'amount': 'x' * 81}):
            with self.subTest(change=change), self.assertRaises(reader.ReaderError):
                reader.normalize({'rows': [dict(rows[0], **change)], 'resets': None, 'expiry': None})

    def test_calendar_expiries_pass_the_contract(self):
        rows = [{'name': 'Credit balance', 'remaining': None, 'resetsAt': None, 'expiresOn': '2032-02-29'},
                {'name': 'Free credits', 'expiryDates': [{'on': '2031-01-01'},
                                                        {'on': '2031-01-02', 'amount': '2.00 USD'}]}]
        good = {'rows': rows, 'resets': None, 'expiry': None}
        self.assertEqual(reader.normalize(good), good)

    def test_malformed_calendar_expiries_are_rejected(self):
        for change in ({'expiresOn': None}, {'expiresOn': '2031-02-29'}, {'expiresOn': '2031-1-02'},
                       {'expiresOn': '2031-01-02T00:00:00Z'}, {'expiryDates': None},
                       {'expiryDates': {'on': '2031-01-02'}}, {'expiryDates': ['2031-01-02']},
                       {'expiryDates': [{'on': '2031-02-29'}]},
                       {'expiryDates': [{'on': '2031-01-02', 'id': SECRET}]},
                       *({'expiryDates': [{'on': '2031-01-02', 'amount': value}]}
                         for value in (2, None, ' ', 'a\nb', 'x' * 41))):
            with self.subTest(change=change), self.assertRaises(reader.ReaderError):
                reader.normalize({'rows': [dict({'name': 'Credit balance'}, **change)], 'resets': None, 'expiry': None})

class Main(unittest.TestCase):
    def run_main(self, args, env=None):
        out = io.StringIO()
        with patch('sys.stdout', out), patch.dict(reader.os.environ, env or {}, clear=env is not None):
            code = reader.main(args)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        return code, json.loads(lines[0])

    def test_usage_and_unknown_id(self):
        self.assertEqual(self.run_main([])[0], 2)
        self.assertEqual(self.run_main(['a', 'b'])[0], 2)
        code, body = self.run_main(['openai'])
        self.assertEqual(code, 2)
        self.assertIn('openai-api', body['error'])

    def test_missing_credentials_are_reported_before_a_request(self):
        with patch.object(reader, 'get_json') as request:
            code, body = self.run_main(['tavily-api'], {})
            request.assert_not_called()
        self.assertEqual((code, body), (1, {'error': 'Configure credential TAVILY_API_KEY in the environment'}))

    def test_state_directory_option_reaches_the_reader(self):
        with patch.object(reader, 'read_account', return_value={'rows': [], 'resets': None, 'expiry': None, 'balance': '1'}) as run:
            self.assertEqual(self.run_main(['--state-dir', 'C:/state', 'anthropic-api'])[0], 0)
        self.assertEqual(run.call_args.args, ('anthropic-api', Path('C:/state')))
        read = unittest.mock.Mock(return_value={'rows': [], 'resets': None, 'expiry': None, 'balance': '1'})
        stub = dataclasses.replace(reader.READERS['anthropic-api'], read=read)
        with patch.dict(reader.READERS, {'anthropic-api': stub}):
            code, _ = self.run_main(['--state-dir', 'C:/state', 'anthropic-api'],
                                    {'ANTHROPIC_ADMIN_KEY': SECRET})
        self.assertEqual(code, 0)
        self.assertEqual(read.call_args.kwargs, {'state_dir': Path('C:/state')})
        self.assertEqual(self.run_main(['--state-dir', 'anthropic-api'])[0], 2)
        self.assertEqual(self.run_main(['--state-dir', '', 'anthropic-api'])[0], 2)

    def test_unexpected_exception_is_generic(self):
        with patch.object(reader, 'read_account', side_effect=RuntimeError(SECRET)):
            code, body = self.run_main(['runway-api'])
        self.assertEqual((code, body), (1, {'error': 'reader failed unexpectedly'}))

    def test_environment_success_prints_one_normalized_object(self):
        fake, calls = responses({'creditBalance': 7})
        with fake:
            code, body = self.run_main(['runway-api'], {'RUNWAYML_API_SECRET': SECRET})
        self.assertEqual(code, 0)
        self.assertEqual(body['balance'], '7 credits')
        self.assertNotIn(SECRET, json.dumps(body))


class Budgets(unittest.TestCase):
    def test_invalid_budget_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'api-budgets.json'
            for text in ('{"openai-api":{"monthlyUsd":0}}', '{"openai-api":{"monthlyUsd":true}}', 'not json'):
                path.write_text(text, encoding='utf-8')
                with patch.object(reader, 'BUDGETS', path), self.assertRaises(reader.ReaderError):
                    reader.spend_snapshot('openai-api', Decimal(1), NOW)
            path.write_text('{"anthropic-api":{"monthlyUsd":5}}', encoding='utf-8')
            with patch.object(reader, 'BUDGETS', path):
                self.assertIsNone(reader.spend_snapshot('openai-api', Decimal(1), NOW)['rows'][0]['remaining'])

    def test_december_rolls_to_january(self):
        start = reader.month_start(dt.datetime(2026, 12, 31, 23, tzinfo=dt.timezone.utc))
        self.assertEqual(reader.next_month(start), dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc))


if __name__ == '__main__':
    unittest.main()
