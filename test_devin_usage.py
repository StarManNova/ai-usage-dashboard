import base64
import unittest
from devin_usage import quota, cached_result
from pathlib import Path
import tempfile
import time
import json


def integer(value):
    encoded = bytearray()
    while value >= 128:
        encoded.append(value % 128 + 128)
        value //= 128
    encoded.append(value)
    return bytes(encoded)


def message(values):
    result = bytearray()
    for key, value in values:
        if isinstance(value, int):
            result += integer(key * 8) + integer(value)
        else:
            result += integer(key * 8 + 2) + integer(len(value)) + value
    return bytes(result)


def record(stamp, daily_hidden=True):
    plan = message([(36, int(daily_hidden))])
    status = message([(1, plan), (14, 90), (17, stamp + 10000), (18, stamp + 20000)])
    user = message([(7, b"test@example.com"), (13, status)])
    return {"fetched_at_secs": stamp, "payload": base64.b64encode(user).decode()}


class DevinTest(unittest.TestCase):
    def test_scoped_and_fresh(self):
        self.assertIsNone(quota(record(2000), "other@example.com", 2001))
        self.assertIsNone(quota(record(2000), "test@example.com", 3000))

    def test_client_cache_must_update_after_initialize(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache = root / "devin/cli/user_status.example.bin"
            cache.parent.mkdir(parents=True)
            now = int(time.time())
            cache.write_text(json.dumps(record(now - 20)))
            self.assertIsNone(cached_result(root, "test@example.com", now))
            cache.write_text(json.dumps(record(now)))
            self.assertIsNotNone(cached_result(root, "test@example.com", now))

    def test_hidden_window_and_zero(self):
        data = quota(record(2000), "test@example.com", 2100)
        self.assertEqual([(r["name"], r["remaining"]) for r in data["rows"]], [("Weekly", 0)])
        data = quota(record(2000, False), "test@example.com", 2100)
        self.assertEqual([r["name"] for r in data["rows"]], ["Weekly", "Daily"])


if __name__ == "__main__":
    unittest.main()
