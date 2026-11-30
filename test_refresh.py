import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import refresh


class RefreshTests(unittest.TestCase):
    def test_partial_failure_preserves_success_and_backoff(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            success = {"rows":[{"name":"Weekly","remaining":0,"resetsAt":None}],"resets":0,"expiry":None}
            refresh.refresh(root, ["chatgpt-pro"], reader=lambda _: (success,None))
            first = json.loads((root/"usage.json").read_text())["accounts"]["chatgpt-pro"]
            refresh.refresh(root, ["chatgpt-pro"], reader=lambda _: self.fail("Already checked"))
            refresh.refresh(root, ["chatgpt-pro","cursor"], True, reader=lambda _: (None,"Sign in"))
            last = json.loads((root/"usage.json").read_text())["accounts"]
            self.assertEqual(last["chatgpt-pro"]["data"], success)
            self.assertEqual(last["chatgpt-pro"]["lastSuccess"], first["lastSuccess"])
            self.assertTrue(last["chatgpt-pro"]["error"])
            self.assertNotIn("data",last["cursor"])
            with refresh.single_writer(root) as held:
                self.assertTrue(held)
                refresh.refresh(root, ["cursor"], True, reader=lambda _: self.fail("Overlap"))

    def test_only_public_fields_and_valid_measurements(self):
        result = refresh.reading({"rows":[],"balance":"1 USD","unused":"private"})
        self.assertNotIn("unused",result)
        for val in (-1,101,float("nan"),True):
            with self.assertRaises(ValueError):
                refresh.reading({"rows":[{"name":"Weekly","remaining":val}]})
        self.assertNotIn("example-secret",refresh.public_error("cursor","login example-secret"))

    def test_reset_grants_are_optional_and_allowlisted(self):
        base = {"rows":[{"name":"Weekly","remaining":50,"resetsAt":None}],"resets":3,"expiry":"2026-11-30T20:01:13Z"}
        grants = [{"type":"Full","expiry":"2026-11-30T20:01:13Z","count":1},
                  {"type":"Reset","expiry":"2026-12-01T16:34:18-06:00","count":1},
                  {"type":"Full","expiry":None,"count":1,"id":"private"}]
        result = refresh.reading(dict(base, grants=grants))
        self.assertEqual(result["grants"], [grants[0], grants[1], {"type":"Full","expiry":None,"count":1}])
        self.assertEqual((result["resets"], result["expiry"]), (3, "2026-11-30T20:01:13Z"))
        self.assertNotIn("grants", refresh.reading(base))  # Unknown detail stays absent.
        self.assertNotIn("grants", refresh.reading(dict(base, grants=None)))
        self.assertEqual(refresh.reading(dict(base, resets=0, expiry=None, grants=[]))["grants"], [])
        partial = refresh.reading(dict(base, grants=grants[:1]))
        self.assertEqual((partial["resets"], len(partial["grants"])), (3, 1))

    def test_unfaithful_reset_grants_are_rejected(self):
        base = {"rows":[{"name":"Weekly","remaining":50,"resetsAt":None}],"resets":2,"expiry":None}
        good = {"type":"Full","expiry":"2026-11-30T20:01:13Z","count":1}
        bad = ({"grants":good}, {"grants":["Full"]}, {"grants":[good]*3}, {"resets":None,"grants":[good]},
               {"grants":[dict(good, type="Partial")]}, {"grants":[dict(good, type=None)]},
               {"grants":[dict(good, count=0)]}, {"grants":[dict(good, count=True)]},
               {"grants":[dict(good, count=1.0)]}, {"grants":[dict(good, expiry="2026-11-30T20:01:13")]},
               {"grants":[dict(good, expiry="soon")]}, {"grants":[dict(good, expiry=1796068873)]},
               {"resets":100,"grants":[good]*65}, {"grants":[]}, {"resets":None,"grants":[]},
               {"grants":[{"type":"Full","count":1}]})
        for change in bad:
            with self.assertRaises(ValueError, msg=change):
                refresh.reading(dict(base, **change))

    def test_grants_reach_state_and_old_data_survives(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            old = {"rows":[{"name":"Weekly","remaining":10,"resetsAt":None,"note":None}],"resets":2,"expiry":None}
            (root/"usage.json").write_text(json.dumps({"version":1,"accounts":{"chatgpt-pro":{"data":old}}}))
            refresh.refresh(root, ["chatgpt-pro"], True, reader=lambda _: (None,"Provider timed out"))
            self.assertEqual(json.loads((root/"usage.json").read_text())["accounts"]["chatgpt-pro"]["data"], old)
            new = refresh.reading(dict(old, grants=[{"type":"Full","expiry":"2026-11-30T20:01:13Z","count":2}]))
            refresh.refresh(root, ["chatgpt-pro"], True, reader=lambda _: (new,None))
            saved = json.loads((root/"usage.json").read_text())["accounts"]["chatgpt-pro"]["data"]
            self.assertEqual(saved["grants"], [{"type":"Full","expiry":"2026-11-30T20:01:13Z","count":2}])

    def test_credit_rows_keep_amounts_and_separate_expiries(self):
        # Synthetic placeholder values, not a real account.
        expiries = [{"at":"2031-08-12T00:00:00Z","amount":"24.75 USD"},{"at":"2031-08-15T00:00:00Z","amount":"30.00 USD"}]
        obj = {"rows":[{"name":"Monthly","remaining":95.0,"resetsAt":"2031-06-06T00:00:00Z","amount":"76.00 of 80.00 USD"},
                       {"name":"Promotional","remaining":78.2,"resetsAt":"2031-08-12T00:00:00Z","amount":"54.75 of 70.00 USD",
                        "expiries":[dict(expiries[0], id="private"), expiries[1]]}],"resets":None,"expiry":None}
        monthly, promotional = refresh.reading(obj)["rows"]
        self.assertEqual(monthly["amount"], "76.00 of 80.00 USD")
        self.assertNotIn("expiries", monthly)
        self.assertEqual(promotional["expiries"], expiries)
        self.assertEqual(refresh.reading(dict(obj, rows=[dict(obj["rows"][1], expiries=[])]))["rows"][0]["expiries"], [])
        for bad in ({"expiries":{"at":"2031-08-12T00:00:00Z"}}, {"expiries":[{"at":"2031-08-12T00:00:00","amount":"1 USD"}]},
                    {"expiries":[{"at":"2031-08-12T00:00:00Z"}]}, {"expiries":[expiries[0]]*9}):
            with self.assertRaises(ValueError, msg=bad):
                refresh.reading(dict(obj, rows=[dict(obj["rows"][1], **bad)]))
        self.assertEqual(refresh.public_error("anthropic-api", "Anthropic credit baseline is not valid JSON"),
                         "Credit baseline needs review")
        self.assertEqual(refresh.public_error("openai-api", "OpenAI credit baseline is too old to replay; record a new Billing reading"),
                         "Credit baseline needs review")

    def test_calendar_expiries_survive_poll_and_reach_state(self):
        expiry_dates = [{"on": "2032-02-29", "amount": "0.00 USD"}, {"on": "2032-03-02"}]
        snapshot = {"rows": [{"name": "Credit balance", "expiresOn": "2032-02-29"},
                             {"name": "Free credits", "expiryDates": [dict(expiry_dates[0], id="private"),
                                                                       expiry_dates[1]]},
                             {"name": "Billing period", "resetsAt": "2032-02-29T00:00:00Z",
                              "amount": "1,000 credits per cycle"}]}
        done = subprocess.CompletedProcess([], 0, json.dumps(snapshot).encode(), b"")
        invalid = subprocess.CompletedProcess([], 0, b'{"rows":[{"name":"Free credits","expiryDates":[{"on":"2031-02-29"}]}]}', b"")
        with tempfile.TemporaryDirectory() as d, patch.object(refresh.subprocess, "run", side_effect=[done, invalid]):
            root = Path(d)
            refresh.refresh(root, ["x-api"], True)
            path = root / "usage.json"
            data = json.loads(path.read_text())["accounts"]["x-api"]["data"]
            refresh.refresh(root, ["x-api"], True)
            after_failure = json.loads(path.read_text())["accounts"]["x-api"]
        credit, grants, monthly = data["rows"]
        self.assertEqual(credit["expiresOn"], "2032-02-29")
        self.assertIsNone(credit["resetsAt"])
        self.assertEqual(grants["expiryDates"], expiry_dates)
        self.assertNotIn("expiresOn", monthly)
        self.assertNotIn("expiryDates", monthly)
        self.assertEqual(monthly["resetsAt"], "2032-02-29T00:00:00Z")
        self.assertEqual(monthly["amount"], "1,000 credits per cycle")
        self.assertEqual(after_failure["data"], data)
        self.assertEqual(after_failure["error"], "Usage could not be verified")

    def test_malformed_calendar_expiries_fail_refresh_validation(self):
        bad_rows = ({"expiresOn": None}, {"expiresOn": 20310228}, {"expiresOn": "2031-02-29"},
                    {"expiresOn": "2031-02-28T00:00:00Z"}, {"expiryDates": None}, {"expiryDates": "2031-02-28"},
                    {"expiryDates": [{"amount": "1 USD"}]}, {"expiryDates": [{"on": "2031-02-29"}]},
                    *({"expiryDates": [{"on": "2031-02-28", "amount": value}]}
                      for value in (True, None, " ", "a\nb", "x" * 41)))
        for row in bad_rows:
            with self.subTest(row=row), self.assertRaises(ValueError):
                refresh.reading({"rows": [dict(row, name="Credit balance")]})

    def test_api_readers_receive_the_state_directory(self):
        done = subprocess.CompletedProcess([], 0, b'{"rows":[],"balance":"1 credit"}', b"")
        with tempfile.TemporaryDirectory() as d, patch.object(refresh.subprocess, "run", return_value=done) as run:
            refresh.poll("anthropic-api", Path(d))
            self.assertEqual(run.call_args.args[0][-3:], ["--state-dir", str(Path(d).resolve()), "anthropic-api"])
            refresh.poll("claude", Path(d))
            self.assertNotIn("--state-dir", run.call_args.args[0])
            self.assertTrue(run.call_args.args[0][-2].endswith("subscription_reader.py"))

    def test_second_google_account_is_polled_alone_and_never_disturbs_the_first(self):
        self.assertEqual(refresh.INTERVALS["google-secondary"], refresh.INTERVALS["google"], 1800)
        self.assertEqual(refresh.public_error("google-secondary", "agy-secondary is not installed in WSL"),
                         "Usage tool is not installed")
        self.assertEqual(refresh.public_error("google-secondary", "agy-secondary in WSL is signed out; run agy-secondary there to sign in"),
                         "Check the saved account sign-in or its permissions")
        done = subprocess.CompletedProcess([], 1, b'{"error": "agy-secondary is not installed in WSL"}', b"")
        with tempfile.TemporaryDirectory() as d, patch.object(refresh.subprocess, "run", return_value=done) as run:
            self.assertEqual(refresh.poll("google-secondary", Path(d)), (None, "Usage tool is not installed"))
            self.assertEqual(run.call_args.args[0][-1], "google-secondary")
            self.assertTrue(run.call_args.args[0][-2].endswith("subscription_reader.py"))
            self.assertEqual(run.call_args.kwargs["timeout"], 130)
            refresh.poll("google", Path(d))
            self.assertEqual(run.call_args.kwargs["timeout"], 130)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            good = {"rows":[{"name":"Weekly","remaining":80,"resetsAt":None}],"resets":None,"expiry":None}
            readings = {"google": (good, None), "google-secondary": (None, "Usage tool is not installed")}
            refresh.refresh(root, ["google", "google-secondary"], True, reader=readings.get)
            accounts = json.loads((root/"usage.json").read_text())["accounts"]
            self.assertEqual((accounts["google"]["data"], accounts["google"]["error"]), (good, None))
            self.assertEqual(accounts["google-secondary"]["error"], "Usage tool is not installed")
            self.assertNotIn("data", accounts["google-secondary"])
            self.assertEqual(accounts["google-secondary"]["intervalSeconds"], 1800)

    def test_bad_state_is_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"usage.json"
            path.write_text("broken")
            with self.assertRaises(ValueError):
                refresh.refresh(path.parent,["cursor"],True)
            self.assertEqual(path.read_text(),"broken")


if __name__ == "__main__":
    unittest.main()
