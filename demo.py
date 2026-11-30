"""Generate a local demo from fictional readings. No credentials or network calls."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from refresh import INTERVALS, persist

DEMO_DIR = Path(".local/demo")


def iso(at):
    return at.isoformat(timespec="seconds").replace("+00:00", "Z")


def make_demo(directory=DEMO_DIR):
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def later(hours):
        return iso(now + timedelta(hours=hours))

    def window(name, remaining, hours=None, **fields):
        return {"name": name, "remaining": remaining,
                "resetsAt": later(hours) if hours is not None else None, **fields}

    def record(account, *rows, **fields):
        return {
            "lastAttempt": iso(now), "lastSuccess": iso(now),
            "error": None, "intervalSeconds": INTERVALS[account],
            "data": {"rows": list(rows), **fields},
        }

    accounts = {
        "chatgpt-pro": record("chatgpt-pro", window("Weekly", 72, 104), window("Five-hour", 91, 3),
                              plan="Pro", resets=2, expiry=later(142),
                              grants=[{"type": "Full", "count": 2, "expiry": later(142)}]),
        "claude": record("claude", window("Weekly", 23, 39), window("Five-hour", 88, 4), plan="Max"),
        "google": record("google", window("Weekly", 66, 129, note="Gemini"),
                         window("Weekly", 18, 129, note="Claude and GPT"),
                         window("Five-hour", 88, 4, note="Gemini"), plan="AI Pro"),
        "grokbot": record("grokbot", window("Weekly", 81, 156)),
        "cursor": record("cursor", window("Monthly", 45, 260, note="Cursor Models"),
                         window("Monthly", 20, 260, note="Other Models"), plan="Pro"),
        "zai": record("zai", window("Weekly", 94, 171), window("Monthly", 79, 320, note="MCP tools")),
        "openai-api": record("openai-api", window("Month to date", None, 380, amount="12.35 USD")),
        "anthropic-api": record("anthropic-api",
                                window("Monthly", 58, 260, amount="29.00 of 50.00 USD"),
                                window("Promotional", None, amount="15.25 USD",
                                       expiries=[{"at": later(114), "amount": "15.25 USD"}])),
        "v0-api": record("v0-api", window("Monthly", 64, 220, amount="3.20 of 5.00 USD"),
                         window("On-demand", None, amount="8.00 USD")),
        "x-api": record("x-api", window("Credit balance", None, amount="27.50 USD")),
        "elevenlabs-api": record("elevenlabs-api", window("Characters / credits", 59, 330,
                                   note="Creator plan", amount="59,000 of 100,000 credits")),
        "runway-api": record("runway-api", window("Credits", None), balance="120 credits"),
        "tavily-api": record("tavily-api", window("Current plan", 71, 380, amount="710 of 1,000 credits")),
        "firecrawl-api": record("firecrawl-api", window("Team credits", 82, 510, amount="820 of 1,000 credits")),
    }
    config = {
        "demo": True,
        "timeZone": "America/Mexico_City",
        "hiddenProviders": ["devin", "google-secondary", "x-app-api"],
        "chatgpt-pro": {"login": "Demo account"},
        "claude": {"login": "Demo account"},
        "google": {"login": "Demo account"},
        "monthlyCredits": [{"provider": "Google Colab", "name": "Compute units",
                            "grantAmount": "200 compute units", "observedRemaining": "140 compute units",
                            "observedOn": now.date().isoformat()}],
        "oneTimeCredits": [{"provider": "Example cloud platform", "name": "Trial grant",
                            "grantAmount": "20 USD", "observedRemaining": "10 USD",
                            "observedOn": now.date().isoformat(), "expiresOn": (now + timedelta(days=18)).date().isoformat()}],
    }
    directory.mkdir(parents=True, exist_ok=True)
    persist(directory / "usage.json", {"version": 1, "accounts": accounts})
    persist(directory / "dashboard.json", config)


if __name__ == "__main__":
    make_demo()
    print("Demo ready. Run python serve.py --state-dir .local/demo")
