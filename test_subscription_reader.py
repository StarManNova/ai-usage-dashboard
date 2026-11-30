"""Regression checks for subscription_reader.py.

Run: python -m unittest discover -s tools/usage-dashboard -p "test_*.py"
Fixtures are synthetic; no provider is contacted.
"""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import subscription_reader as reader  # noqa: E402


def run_main(argv):
    out = io.StringIO()
    with mock.patch('sys.stdout', out):
        code = reader.main(argv)
    lines = out.getvalue().splitlines()
    return code, lines


class NormalizationTests(unittest.TestCase):
    def test_instants_need_an_explicit_zone(self):
        self.assertEqual(reader.iso_utc('2026-11-24T21:00:00.202193+00:00'), '2026-11-24T21:00:00Z')
        self.assertEqual(reader.iso_utc('2026-11-24T20:59:59.900+00:00'), '2026-11-24T21:00:00Z')
        self.assertEqual(reader.iso_utc('2026-11-24T15:00:00-06:00'), '2026-11-24T21:00:00Z')
        self.assertEqual(reader.iso_utc(1795816826), '2026-11-27T22:00:26Z')
        self.assertEqual(reader.iso_utc(1795816826000), '2026-11-27T22:00:26Z')
        self.assertEqual(reader.iso_utc('1795816826'), '2026-11-27T22:00:26Z')
        for ambiguous in ('2026-11-24T21:00:00', 'soon', None, True, 12, float('nan')):
            self.assertIsNone(reader.iso_utc(ambiguous))

    def test_window_names_come_from_durations(self):
        self.assertEqual(reader.window_name(300), 'Five-hour')
        self.assertEqual(reader.window_name(10080), 'Weekly')
        self.assertEqual(reader.window_name(44640), 'Monthly')
        self.assertEqual(reader.window_name(43200), 'Monthly')
        self.assertEqual(reader.window_name(120), '2-hour')
        self.assertIsNone(reader.window_name(None))

    def test_percentages_are_bounded(self):
        self.assertEqual(reader.remaining_from_used(42), 58)
        self.assertEqual(reader.remaining_from_used(1.30462646484375), 98.7)
        self.assertEqual(reader.remaining_from_used(120), 0)
        self.assertIsNone(reader.remaining_from_used('42'))

    def test_finish_requires_windows_or_balance_and_dedupes(self):
        with self.assertRaises(reader.ReaderError):
            reader.finish([])
        self.assertEqual(reader.finish([], balance='5 credits')['rows'], [])
        rows = [reader.row('Weekly', 50, None)] * 2
        self.assertEqual(len(reader.finish(rows)['rows']), 1)
        with self.assertRaises(reader.ReaderError):
            reader.finish([{'name': 'Weekly', 'remaining': 50, 'resetsAt': '2026-11-24T21:00:00'}])

    def test_finish_keeps_only_valid_optional_labels(self):
        result = reader.finish([reader.row('Weekly', 1, None)], login='not an email', plan='max_5x')
        self.assertNotIn('login', result)
        self.assertEqual(result['plan'], 'Max 5x')
        self.assertEqual(list(result)[:3], ['rows', 'resets', 'expiry'])

    def test_json_after_notice_lines(self):
        self.assertEqual(reader.parse_json('Update available\n{\n "a": 1\n}\n'), {'a': 1})
        self.assertIsNone(reader.parse_json('no json here'))


class MainTests(unittest.TestCase):
    def test_unknown_id(self):
        code, lines = run_main(['nope'])
        self.assertEqual(code, 2)
        self.assertIn('error', json.loads(lines[0]))

    def test_expected_failure_is_one_json_object(self):
        with mock.patch.dict(reader.READERS, {'zai': mock.Mock(side_effect=reader.ReaderError('ZAI down'))}):
            code, lines = run_main(['zai'])
        self.assertEqual((code, lines), (1, ['{"error": "ZAI down"}']))

    def test_unexpected_exception_text_is_never_printed(self):
        boom = mock.Mock(side_effect=ValueError('token=sk-secret-value'))
        with mock.patch.dict(reader.READERS, {'zai': boom}):
            code, lines = run_main(['zai'])
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), 1)
        self.assertNotIn('secret', lines[0])
        self.assertIn('ValueError', lines[0])


CHATGPT_LIMITS = {
    'rateLimits': {'limitId': 'codex', 'primary': {'usedPercent': 42, 'windowDurationMins': 10080,
                                                   'resetsAt': 1795816826}},
    'rateLimitsByLimitId': {
        'spark': {'limitId': 'spark', 'limitName': 'Fast model', 'primary': {
            'usedPercent': 10, 'windowDurationMins': 300, 'resetsAt': 1795600000}},
        'codex': {'limitId': 'codex', 'primary': {'usedPercent': 42, 'windowDurationMins': 10080,
                                                  'resetsAt': 1795816826},
                  'secondary': {'usedPercent': 5, 'windowDurationMins': 300, 'resetsAt': 1795580000},
                  'credits': {'hasCredits': True, 'unlimited': False, 'balance': '63526.7154300000'}},
    },
    'rateLimitResetCredits': {'availableCount': 2, 'credits': [
        {'id': 'a', 'status': 'redeemed', 'expiresAt': 1795000000},
        {'id': 'b', 'status': 'available', 'expiresAt': 1796164458},
        {'id': 'c', 'status': 'available', 'expiresAt': 1796068873},
        {'id': 'd', 'status': 'available', 'expiresAt': None},
    ]},
}


class ChatGptTests(unittest.TestCase):
    def test_all_windows_resets_and_earliest_available_expiry(self):
        result = reader.chatgpt_snapshot({'email': 'Pro@Example.com', 'planType': 'prolite'}, CHATGPT_LIMITS)
        self.assertEqual(result['rows'], [
            {'name': 'Weekly', 'remaining': 58, 'resetsAt': '2026-11-27T22:00:26Z'},
            {'name': 'Five-hour', 'remaining': 95, 'resetsAt': reader.iso_utc(1795580000)},
            {'name': 'Five-hour', 'remaining': 90, 'resetsAt': reader.iso_utc(1795600000), 'note': 'Fast model'},
        ])
        self.assertEqual(result['resets'], 2)
        self.assertEqual(result['expiry'], reader.iso_utc(1796068873))
        self.assertEqual(result['balance'], '63,526.72 credits')
        self.assertEqual(result['plan'], 'Pro Lite')
        self.assertEqual(result['login'], 'pro@example.com')

    def test_zero_resets_have_no_expiry(self):
        limits = dict(CHATGPT_LIMITS, rateLimitResetCredits={'availableCount': 0, 'credits': []})
        result = reader.chatgpt_snapshot({'email': 'pro@example.com', 'planType': 'pro'}, limits)
        self.assertEqual((result['resets'], result['expiry']), (0, None))
        self.assertEqual(result['grants'], [])


def reset_credit(expires_at, status='available', reset_type='codexRateLimits', **extra):
    # The shape account/rateLimits/read returned on 2026-11-24 (codex-cli 0.171).
    credit = {'id': 'opaque', 'resetType': reset_type, 'status': status, 'grantedAt': 1793500000,
              'expiresAt': expires_at, 'title': 'Full reset',
              'description': "Thanks for using Codex! You've been granted one free rate limit reset."}
    credit.update(extra)
    return credit


def snapshot_with(summary):
    limits = dict(CHATGPT_LIMITS, rateLimitResetCredits=summary)
    return reader.chatgpt_snapshot({'email': 'pro@example.com', 'planType': 'pro'}, limits)


NOV30, DEC01, DEC12 = 1796068873, 1796164458, 1797114852


class ResetGrantTests(unittest.TestCase):
    def test_each_available_credit_keeps_its_own_expiry(self):
        result = snapshot_with({'availableCount': 3, 'credits': [
            reset_credit(DEC12), reset_credit(1795000000, status='redeemed'),
            reset_credit(NOV30), reset_credit(DEC01)]})
        self.assertEqual(result['resets'], 3)
        self.assertEqual(result['expiry'], '2026-11-30T20:01:13Z')
        self.assertEqual(result['grants'], [
            {'type': 'Full', 'expiry': '2026-11-30T20:01:13Z', 'count': 1},
            {'type': 'Full', 'expiry': '2026-12-01T22:34:18Z', 'count': 1},
            {'type': 'Full', 'expiry': '2026-12-12T22:34:12Z', 'count': 1},
        ])
        self.assertEqual(list(result)[:4], ['rows', 'resets', 'expiry', 'grants'])
        self.assertNotIn('opaque', json.dumps(result))

    def test_matching_expiries_are_counted_together(self):
        result = snapshot_with({'availableCount': 2, 'credits': [reset_credit(NOV30), reset_credit(NOV30)]})
        self.assertEqual(result['grants'], [{'type': 'Full', 'expiry': '2026-11-30T20:01:13Z', 'count': 2}])

    def test_unclassified_kinds_are_plain_resets(self):
        result = snapshot_with({'availableCount': 3, 'credits': [
            reset_credit(NOV30, reset_type='unknown'), reset_credit(NOV30),
            reset_credit(NOV30, reset_type=None)]})
        self.assertEqual(result['grants'], [
            {'type': 'Full', 'expiry': '2026-11-30T20:01:13Z', 'count': 1},
            {'type': 'Reset', 'expiry': '2026-11-30T20:01:13Z', 'count': 2},
        ])

    def test_non_expiring_credit_is_null_and_last(self):
        result = snapshot_with({'availableCount': 2, 'credits': [reset_credit(None), reset_credit(DEC01)]})
        self.assertEqual(result['grants'], [
            {'type': 'Full', 'expiry': '2026-12-01T22:34:18Z', 'count': 1},
            {'type': 'Full', 'expiry': None, 'count': 1},
        ])
        self.assertEqual(result['expiry'], '2026-12-01T22:34:18Z')

    def test_partial_details_keep_the_full_count(self):
        # A capped list, a missing expiry and an unreadable expiry are never given a date.
        missing = reset_credit(NOV30)
        del missing['expiresAt']
        result = snapshot_with({'availableCount': 5, 'credits': [
            reset_credit(DEC01), missing, reset_credit('soon'), reset_credit(12)]})
        self.assertEqual(result['resets'], 5)
        self.assertEqual(result['grants'], [{'type': 'Full', 'expiry': '2026-12-01T22:34:18Z', 'count': 1}])
        self.assertEqual(result['expiry'], '2026-12-01T22:34:18Z')

    def test_count_only_reading_falls_back_to_the_total(self):
        result = snapshot_with({'availableCount': 2, 'credits': None})
        self.assertEqual((result['resets'], result['expiry']), (2, None))
        self.assertNotIn('grants', result)
        self.assertEqual(snapshot_with({'availableCount': 0, 'credits': None})['grants'], [])

    def test_positive_count_without_usable_detail_omits_grants(self):
        missing = reset_credit(NOV30)
        del missing['expiresAt']
        for credits in ([], [reset_credit(NOV30, status='redeemed')], [missing], [reset_credit('soon')],
                        ['opaque', None]):
            result = snapshot_with({'availableCount': 2, 'credits': credits})
            self.assertEqual(result['resets'], 2, msg=credits)
            self.assertNotIn('grants', result, msg=credits)
        result = snapshot_with({'availableCount': 0, 'credits': [reset_credit(NOV30, status='redeemed')]})
        self.assertEqual((result['resets'], result['grants']), (0, []))

    def test_unhashable_reset_type_is_a_plain_reset(self):
        result = snapshot_with({'availableCount': 2, 'credits': [
            reset_credit(NOV30, reset_type={'kind': 'codexRateLimits'}), reset_credit(NOV30, reset_type=[])]})
        self.assertEqual(result['grants'], [{'type': 'Reset', 'expiry': '2026-11-30T20:01:13Z', 'count': 2}])

    def test_unknown_or_contradicted_count_has_no_grants(self):
        for summary in ({'availableCount': None, 'credits': [reset_credit(NOV30)]},
                        {'availableCount': True, 'credits': [reset_credit(NOV30)]},
                        {'credits': [reset_credit(NOV30)]}):
            result = snapshot_with(summary)
            self.assertIsNone(result['resets'])
            self.assertNotIn('grants', result)
        result = snapshot_with({'availableCount': 1, 'credits': [reset_credit(NOV30), reset_credit(DEC01)]})
        self.assertEqual((result['resets'], result['expiry']), (1, '2026-11-30T20:01:13Z'))
        self.assertNotIn('grants', result)
        self.assertNotIn('grants', snapshot_with(None))
        self.assertNotIn('grants', reader.finish([reader.row('Weekly', 1, None)]))

    def test_finish_rejects_unfaithful_grants(self):
        rows = [reader.row('Weekly', 1, None)]
        good = {'type': 'Full', 'expiry': '2026-11-30T20:01:13Z', 'count': 1}
        self.assertEqual(reader.finish(rows, resets=1, grants=[dict(good, extra='x')])['grants'], [good])
        self.assertEqual(reader.finish(rows, resets=0, grants=[])['grants'], [])
        no_expiry = {'type': 'Full', 'count': 1}
        for resets, grants in ((None, [good]), (0, [good]), (2, good), (2, [dict(good, type='Partial')]),
                               (2, [dict(good, count=0)]), (2, [dict(good, count=True)]),
                               (2, [dict(good, expiry='2026-11-30T20:01:13')]), (2, ['Full']),
                               (2, []), (None, []), (2, [no_expiry])):
            with self.assertRaises(reader.ReaderError):
                reader.finish(rows, resets=resets, grants=grants)


FAKE_APP_SERVER = textwrap.dedent('''
    import json, sys
    log = open(sys.argv[1], "a")
    email = sys.argv[2]
    for line in sys.stdin:
        message = json.loads(line)
        log.write(message.get("method", "") + "\\n"); log.flush()
        if "id" not in message:
            continue
        print(json.dumps({"method": "account/updated", "params": {}}), flush=True)
        if message["method"] == "initialize":
            result = {"codexHome": "x"}
        elif message["method"] == "account/read":
            result = {"account": {"type": "chatgpt", "email": email, "planType": "pro"}}
        elif message["method"] == "account/rateLimits/read":
            result = {"rateLimits": {"primary": {"usedPercent": 1, "windowDurationMins": 10080}},
                      "rateLimitResetCredits": {"availableCount": 1, "credits": [
                          {"id": "opaque", "resetType": "codexRateLimits", "status": "available",
                           "grantedAt": 1793500000, "expiresAt": 1796068873, "title": "Full reset",
                           "description": None}]}}
        else:
            result = None
        print(json.dumps({"id": message["id"], "result": result}), flush=True)
''')


class AppServerTests(unittest.TestCase):
    @mock.patch.dict(os.environ, {"DASHBOARD_CHATGPT_EMAIL": "reader@example.com"})
    def run_fake(self, signed_in_email):
        with tempfile.TemporaryDirectory() as folder:
            script, log = Path(folder, 'server.py'), Path(folder, 'methods.txt')
            script.write_text(FAKE_APP_SERVER, encoding='utf-8')
            command = [sys.executable, str(script), str(log), signed_in_email]
            try:
                return reader.read_chatgpt_pro(command), None
            except reader.ReaderError as error:
                return None, str(error)
            finally:
                methods = log.read_text(encoding='utf-8').split() if log.exists() else []
                self.methods = methods

    def test_rate_limits_follow_identity_verification(self):
        result, error = self.run_fake('reader@example.com')
        self.assertIsNone(error)
        self.assertEqual(result['rows'], [{'name': 'Weekly', 'remaining': 99, 'resetsAt': None}])
        self.assertEqual((result['resets'], result['grants']),
                         (1, [{'type': 'Full', 'expiry': '2026-11-30T20:01:13Z', 'count': 1}]))
        self.assertEqual(self.methods, ['initialize', 'initialized', 'account/read', 'account/rateLimits/read'])

    def test_other_account_never_reads_limits_or_redeems(self):
        result, error = self.run_fake('someone@example.com')
        self.assertIsNone(result)
        self.assertEqual(error, 'Codex is signed in to a different ChatGPT account')
        self.assertNotIn('someone', error)
        self.assertNotIn('account/rateLimits/read', self.methods)
        self.assertFalse(any('consume' in m for m in self.methods))


class NativeReaderTests(unittest.TestCase):
    def test_claude_uses_native_cli_and_preserves_scoped_window(self):
        sample = [{'provider':'claude', 'usage':{
            'identity':{'accountEmail':'test@example.com'},
            'primary':{'usedPercent':7, 'windowMinutes':300},
            'secondary':{'usedPercent':10, 'windowMinutes':10080},
            'extraRateWindows':[{'title':'Fable only','window':{'usedPercent':0,'windowMinutes':10080}}]
        }}]
        with mock.patch.object(reader, 'wsl', return_value=(0,json.dumps(sample),'')) as command:
            result = reader.read_claude()
        self.assertIn('cli', command.call_args.args[0])
        self.assertEqual(result['login'], 'test@example.com')
        self.assertEqual([r['remaining'] for r in result['rows']], [93,90,100])
        self.assertEqual(result['rows'][-1]['note'], 'Fable only')
        self.assertIsNone(result['resets'])

    def test_devin_error_is_actionable(self):
        with mock.patch.object(reader.devin_usage,'read',side_effect=reader.devin_usage.DevinUnavailable('Sign in to Devin.')):
            with self.assertRaisesRegex(reader.ReaderError, 'Sign in to Devin'):
                reader.read_devin()


def agy_report(**overrides):
    report = {'status': 'SUCCESS', 'num_turns': 0, 'usage': {'total_tokens': 0}, 'command': {
        'name': 'usage', 'data': {'groups': [
            {'name': 'Gemini Models', 'buckets': [
                {'window': 'weekly', 'remaining_fraction': 0.9757992, 'reset_time': '2026-11-30T20:19:26Z'},
                {'window': '5h', 'remaining_fraction': 0.985, 'reset_time': '2026-11-25T00:00:33Z'}]},
            {'name': 'Claude and GPT models', 'buckets': [
                {'window': 'weekly', 'remaining_fraction': 1, 'reset_time': '2026-12-01T19:04:12Z'}]},
        ]}}}
    report.update(overrides)
    return report


class GoogleTests(unittest.TestCase):
    def test_usage_report(self):
        result = reader.google_snapshot(agy_report())
        self.assertEqual(result['rows'], [
            {'name': 'Weekly', 'remaining': 97.6, 'resetsAt': '2026-11-30T20:19:26Z', 'note': 'Gemini Models'},
            {'name': 'Five-hour', 'remaining': 98.5, 'resetsAt': '2026-11-25T00:00:33Z', 'note': 'Gemini Models'},
            {'name': 'Weekly', 'remaining': 100, 'resetsAt': None, 'note': 'Claude and GPT models'},
        ])

    def test_any_model_turn_is_rejected(self):
        for bad in ({'num_turns': 1}, {'usage': {'total_tokens': 12}},
                    {'command': {'name': 'chat'}}, {'command': None}):
            with self.assertRaises(reader.ReaderError):
                reader.google_snapshot(agy_report(**bad))

    def test_old_agy_never_receives_usage_prompt(self):
        calls = []

        def fake_wsl(args, timeout, what):
            calls.append(args)
            return 0, 'agy 1.1.10\n', ''
        with mock.patch.object(reader, 'wsl', fake_wsl):
            with self.assertRaisesRegex(reader.ReaderError, 'too old'):
                reader.read_google()
        self.assertEqual(len(calls), 1)
        self.assertNotIn('/usage', calls[0])

    def test_usage_command_is_print_mode_json(self):
        calls = []

        def fake_wsl(args, timeout, what):
            calls.append(args)
            return (0, '1.5.16', '') if '--version' in args else (0, json.dumps(agy_report()), '')
        with mock.patch.object(reader, 'wsl', fake_wsl):
            reader.read_google()
        self.assertEqual(calls[1][-6:], ['--print', '/usage', '--output-format', 'json', '--print-timeout', '60s'])


class GoogleSecondaryTests(unittest.TestCase):
    """The second AI Pro account: its own launcher, the same /usage guard and timeouts, no fallback to agy."""

    def record(self, account, answer):
        calls = []

        def fake_wsl(args, timeout, what):
            calls.append((args, timeout))
            return answer(args)
        with mock.patch.object(reader, 'wsl', fake_wsl):
            code, lines = run_main([account])
        return code, json.loads(lines[0]), calls

    def healthy(self, args):
        return (0, 'agy 1.5.16\n', '') if '--version' in args else (0, json.dumps(agy_report()), '')

    def test_reads_only_its_own_launcher_with_the_primary_timeouts(self):
        code, result, calls = self.record('google-secondary', self.healthy)
        self.assertEqual(code, 0)
        self.assertEqual(result['rows'], reader.google_snapshot(agy_report())['rows'])
        self.assertNotIn('login', result)  # The login label comes from the private template.
        executables = [arg for args, _ in calls for arg in args if arg == reader.WSL_AGY_SECONDARY]
        self.assertEqual(executables, [reader.WSL_AGY_SECONDARY] * 2)
        self.assertNotIn(reader.WSL_AGY, executables)
        _, _, primary = self.record('google', self.healthy)
        self.assertEqual([t for _, t in calls], [t for _, t in primary])
        self.assertEqual([[a for a in args if a != reader.WSL_AGY_SECONDARY] for args, _ in calls],
                         [[a for a in args if a != reader.WSL_AGY] for args, _ in primary])

    def test_missing_launcher_fails_closed_without_usage_or_agy(self):
        for code in reader.COMMAND_NOT_RUN:
            with self.subTest(code=code):
                status, result, calls = self.record(
                    'google-secondary', lambda args: (code, '', f"timeout: failed to run command '{args[0]}'"))
                self.assertEqual(status, 1)
                self.assertEqual(result, {'error': 'agy-secondary is not installed in WSL'})
                self.assertEqual(len(calls), 1)
                self.assertNotIn(reader.WSL_AGY, calls[0][0])

    def test_signed_out_account_never_prints_provider_text(self):
        url = 'https://accounts.google.com/o/oauth2/auth?client_id=secret-client'

        def signed_out(args):
            if '--version' in args:
                return 0, 'agy 1.5.16\n', ''
            return 1, '', f'Please sign in to continue: {url}\n'
        status, result, _ = self.record('google-secondary', signed_out)
        self.assertEqual(status, 1)
        self.assertEqual(result, {'error': 'agy-secondary in WSL is signed out; run agy-secondary there to sign in'})
        self.assertNotIn('accounts.google', json.dumps(result))

    def test_model_turn_is_rejected_for_the_second_account(self):
        status, result, _ = self.record('google-secondary', lambda args: (
            (0, 'agy 1.5.16', '') if '--version' in args else (0, json.dumps(agy_report(num_turns=1)), '')))
        self.assertEqual((status, result), (1, {'error': 'agy answered /usage with a model turn; reader stopped'}))

    def test_primary_messages_are_unchanged(self):
        status, result, _ = self.record('google', lambda args: (1, 'not a version', ''))
        self.assertEqual((status, result), (1, {'error': 'agy in WSL did not report its version'}))


def codexbar(provider, usage=None, labels=None, error=None, account=None):
    entry = {'provider': provider, 'source': 'auto'}
    if account:
        entry['account'] = account
    if error:
        entry['error'] = {'kind': 'provider', 'message': error, 'code': 1}
    else:
        entry['usage'] = usage
        entry['rateWindowLabels'] = labels or {}
    return entry


CYCLE = {'windowMinutes': 44640, 'resetsAt': '2026-11-29T21:40:28Z'}
CURSOR_USAGE = {
    'primary': dict(CYCLE, usedPercent=30), 'secondary': dict(CYCLE, usedPercent=20),
    'tertiary': dict(CYCLE, usedPercent=60),
    'extraRateWindows': [{'id': 'cursor-grok-bot', 'title': 'Grok Bot', 'window': {
        'usedPercent': 25, 'windowMinutes': 10080, 'resetsAt': '2026-11-28T00:00:00Z'}}],
    'identity': {'accountEmail': 'pro@example.com', 'loginMethod': 'Cursor Pro'},
}
CURSOR_LABELS = {'primary': 'Total', 'secondary': 'Cursor', 'tertiary': 'Third Party'}


class CursorTests(unittest.TestCase):
    def test_pools_without_total_or_grok(self):
        result = reader.cursor_snapshot(codexbar('cursor', CURSOR_USAGE, CURSOR_LABELS), plan='Pro')
        self.assertEqual(result['rows'], [
            {'name': 'Monthly', 'remaining': 80, 'resetsAt': '2026-11-29T21:40:28Z', 'note': 'Cursor Models'},
            {'name': 'Monthly', 'remaining': 40, 'resetsAt': '2026-11-29T21:40:28Z', 'note': 'Other Models'},
        ])

    def test_unknown_pool_label_is_a_format_change(self):
        labels = dict(CURSOR_LABELS, secondary='Mystery')
        with self.assertRaisesRegex(reader.ReaderError, 'format changed'):
            reader.cursor_snapshot(codexbar('cursor', CURSOR_USAGE, labels))

    def test_request_plan_uses_total(self):
        usage = {'primary': dict(CYCLE, usedPercent=10)}
        result = reader.cursor_snapshot(codexbar('cursor', usage, {'primary': 'Total'}))
        self.assertEqual(result['rows'][0]['note'], 'Total plan')

    def test_grokbot_extra_window(self):
        result = reader.grokbot_snapshot(codexbar('cursor', CURSOR_USAGE, CURSOR_LABELS))
        self.assertEqual(result['rows'], [
            {'name': 'Weekly', 'remaining': 75, 'resetsAt': '2026-11-28T00:00:00Z', 'note': 'Grok Bot'}])

    def test_grokbot_unified_weekly_pool(self):
        usage = {'primary': {'usedPercent': 5, 'windowMinutes': 10080, 'resetsAt': '2026-11-28T00:00:00Z'}}
        result = reader.grokbot_snapshot(codexbar('cursor', usage, {'primary': 'Weekly'}))
        self.assertEqual(result['rows'][0]['note'], 'Grok Bot · shared pool')

    def test_grokbot_without_pool(self):
        usage = {'primary': dict(CYCLE, usedPercent=10)}
        with self.assertRaisesRegex(reader.ReaderError, 'Grok Bot'):
            reader.grokbot_snapshot(codexbar('cursor', usage, {'primary': 'Total'}))

    def fake_wsl(self, profile, entry):
        calls = []

        def fake(args, timeout, what):
            calls.append(args)
            if args[0] == 'sh':
                return 0, json.dumps(profile), ''
            return 1, json.dumps([entry]), ''
        return fake, calls

    def test_slot_login_is_selected_and_verified(self):
        profile = {'primary': 'pro@example.com', 'secondary': 'linked@example.com'}
        entry = codexbar('cursor', CURSOR_USAGE, CURSOR_LABELS, account='linked@example.com')
        fake, calls = self.fake_wsl(profile, entry)
        with mock.patch.object(reader, 'wsl', fake):
            with self.assertRaisesRegex(reader.ReaderError, 'different account'):
                reader.read_grokbot()  # The response identity is the primary account.
        self.assertIn('linked@example.com', calls[1])

    def test_expired_session_is_actionable_and_sanitized(self):
        profile = {'primary': 'pro@example.com', 'secondary': 'linked@example.com'}
        entry = codexbar('cursor', error='Not logged in to Cursor. Paste a Cookie header', account='pro@example.com')
        fake, _ = self.fake_wsl(profile, entry)
        with mock.patch.object(reader, 'wsl', fake):
            with self.assertRaises(reader.ReaderError) as caught:
                reader.read_cursor()
        message = str(caught.exception)
        self.assertIn('sign in again through CodexBar', message)
        self.assertNotIn('Cookie', message)
        self.assertNotIn('example.com', message)


ZAI_ENTRY = codexbar('zai', {
    'primary': {'usedPercent': 1, 'windowMinutes': 300, 'resetsAt': '2026-11-24T23:58:27Z'},
    'extraRateWindows': [{'id': 'zai-mcp', 'title': 'MCP', 'window': {
        'usedPercent': 0, 'windowMinutes': 43200, 'resetsAt': '2026-12-05T02:14:51Z'}}],
    'loginMethod': 'lite', 'identity': {'loginMethod': 'lite'},
}, {'primary': '5-hour'})


# Follows CodexBar 0.66.0's documented order: CODEXBAR_CONFIG, then XDG, then
# ~/.config; a config apiKey outranks Z_AI_API_KEY.
FAKE_CODEXBAR = textwrap.dedent('''\
    #!/bin/sh
    if [ -n "${CODEXBAR_CONFIG:-}" ]; then cfg=$CODEXBAR_CONFIG
    elif [ -n "${XDG_CONFIG_HOME:-}" ]; then cfg=$XDG_CONFIG_HOME/codexbar/config.json
    else cfg=$HOME/.config/codexbar/config.json; fi
    dirname "$cfg" > "$FAKE_RECORD"
    if grep -q apiKey "$cfg"; then key=saved; else key=${Z_AI_API_KEY:-none}; fi
    printf '{"key":"%s","legacyVar":"%s","host":"%s","args":"%s","config":%s}\\n' \\
        "$key" "${ZAI_API_KEY:-}" "${Z_AI_API_HOST:-}" "$*" "$(cat "$cfg")"
''')


class ZaiTests(unittest.TestCase):
    def test_windows_and_plan(self):
        result = reader.zai_snapshot(ZAI_ENTRY)
        self.assertEqual(result['rows'], [
            {'name': 'Five-hour', 'remaining': 99, 'resetsAt': '2026-11-24T23:58:27Z'},
            {'name': 'Monthly', 'remaining': 100, 'resetsAt': '2026-12-05T02:14:51Z', 'note': 'MCP tools'},
        ])
        self.assertEqual(result['plan'], 'Lite')

    def test_zai_key_reaches_wsl_by_environment_only(self):
        with mock.patch.dict(os.environ, {'ZAI_API_KEY': 'synthetic-key', 'WSLENV': 'EXAMPLE/p:ZAI_API_KEY'}), \
                mock.patch.object(reader, 'run', return_value=(0, json.dumps([ZAI_ENTRY]), '')) as run:
            reader.read_zai()
        self.assertNotIn('synthetic-key', ' '.join(run.call_args.args[0]))
        self.assertEqual(run.call_args.kwargs['env']['WSLENV'], 'EXAMPLE/p:ZAI_API_KEY/u')

    def test_private_config_holds_no_credential(self):
        config = json.loads(reader.ZAI_ISOLATED_CONFIG)
        self.assertEqual(config, {'version': 1, 'providers': [{'id': 'zai', 'enabled': True, 'region': 'global'}]})
        self.assertNotIn("'", reader.ZAI_ISOLATED_CONFIG)  # It is single-quoted in the script.

    def test_saved_key_cannot_outrank_the_scoped_key(self):
        sh = shutil.which('sh')
        if not sh:
            self.skipTest('needs a POSIX sh')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).as_posix()
            saved = json.dumps({'version': 1, 'providers': [{'id': 'zai', 'apiKey': 'saved-conflict'}]})
            for base in ('home/.config', 'xdg'):
                Path(folder, base, 'codexbar').mkdir(parents=True)
                Path(folder, base, 'codexbar', 'config.json').write_text(saved, encoding='utf-8')
            fake = Path(folder, 'codexbar')
            fake.write_text(FAKE_CODEXBAR, encoding='utf-8', newline='\n')
            fake.chmod(0o755)
            record = f'{root}/config-dir.txt'
            env = dict(os.environ, HOME=f'{root}/home', XDG_CONFIG_HOME=f'{root}/xdg', FAKE_RECORD=record,
                       ZAI_API_KEY='scoped-key', Z_AI_API_HOST='https://elsewhere.example')
            env['PATH'] = str(Path(sh).parent) + os.pathsep + env.get('PATH', '')
            env.pop('CODEXBAR_CONFIG', None)

            def sh_run(*args):
                result = subprocess.run([sh, *args], env=env, capture_output=True, timeout=30)
                return result.returncode, result.stdout.decode()

            code, out = sh_run(f'{root}/codexbar', 'usage')
            self.assertEqual((code, json.loads(out)['key']), (0, 'saved'))  # The conflict is real.
            code, out = sh_run('-c', reader.zai_script(f'{root}/codexbar'))
            self.assertEqual(code, 0)
            seen = json.loads(out)
            self.assertEqual(seen['key'], 'scoped-key')
            self.assertEqual(seen['config'], json.loads(reader.ZAI_ISOLATED_CONFIG))
            self.assertEqual((seen['legacyVar'], seen['host']), ('', ''))
            self.assertEqual(seen['args'], 'usage --provider zai --format json')
            private_dir = Path(record).read_text(encoding='utf-8').strip()
            self.assertEqual(sh_run('-c', 'test ! -e "$1"', 'sh', private_dir)[0], 0)  # Removed afterwards.
            self.assertEqual(json.loads(Path(folder, 'home/.config/codexbar/config.json').read_text()),
                             json.loads(saved))  # The saved config is untouched.

    @mock.patch.dict(os.environ, {"ZAI_API_KEY": "synthetic-key"})
    def test_private_config_failure_is_scoped(self):
        with mock.patch.object(reader, 'run', return_value=(reader.ZAI_CONFIG_FAILED, '', '')):
            with self.assertRaisesRegex(reader.ReaderError, 'private CodexBar config'):
                reader.read_zai()

    def test_missing_zai_key_does_not_start_wsl(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(reader, 'run') as run:
            with self.assertRaisesRegex(reader.ReaderError, 'Configure credential ZAI_API_KEY'):
                reader.read_zai()
        run.assert_not_called()

    @mock.patch.dict(os.environ, {"ZAI_API_KEY": "synthetic-key"})
    def test_rejected_key(self):
        entry = codexbar('zai', error='HTTP 401 Unauthorized: {"msg":"token invalid"}')
        with mock.patch.object(reader, 'run', return_value=(1, json.dumps([entry]), '')):
            with self.assertRaises(reader.ReaderError) as caught:
                reader.read_zai()
        self.assertNotIn('token invalid', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
