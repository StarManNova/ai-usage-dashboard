"""Build an offline demo with representative usage and billing examples."""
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

    def day(offset):
        return (now.date() + timedelta(days=offset)).isoformat()

    def window(name, remaining, hours=None, **fields):
        return {"name": name, "remaining": remaining,
                "resetsAt": later(hours) if hours is not None else None, **fields}

    def record(account, *rows, **fields):
        return {
            "lastAttempt": iso(now), "lastSuccess": iso(now),
            "error": None, "intervalSeconds": INTERVALS[account],
            "data": {"rows": list(rows), **fields},
        }

    def google(account, gemini_week, gemini_short, weekly_hours, short_hours):
        return record(account,
                      window("Weekly", gemini_week, weekly_hours, note="Gemini Models"),
                      window("Five-hour", gemini_short, short_hours, note="Gemini Models"),
                      window("Weekly", 100, note="Claude and GPT models"),
                      window("Five-hour", 100, note="Claude and GPT models"),
                      plan="AI Pro")

    def credit(name, **fields):
        return {"name": name, "observedOn": day(-6), **fields}

    def cloud_offer(number, days, amount):
        return credit(f"Grant offer {number}", accountId="google-cloud-api",
                      provider="Google Cloud / Gemini API", source="provider",
                      grantAmount=amount, expiresOn=day(days))

    codex_grants = [{"type": "Full", "count": 1, "expiry": later(hours)}
                    for hours in (5, 32, 296, 611)]
    accounts = {
        "chatgpt-pro": record("chatgpt-pro", window("Weekly", 55, 103), plan="Pro Lite",
                              balance="63,526.72 credits", resets=4, expiry=codex_grants[0]["expiry"],
                              grants=codex_grants),
        "claude": record("claude", window("Weekly", 85, 63),
                         window("Weekly", 99, 63, note="Fable only"),
                         window("Five-hour", 97, 2), plan="Max 5×"),
        "google": google("google", 19, 85.7, 72, 1),
        "google-secondary": google("google-secondary", 98.5, 99.9, 79, 2),
        "grokbot": record("grokbot", window("Weekly", 93.3, 35, note="Grok Bot")),
        "cursor": record("cursor", window("Monthly", 100, 385, note="Cursor Models"),
                         window("Monthly", 100, 385, note="Other Models"), plan="Pro"),
        "zai": record("zai", window("Five-hour", 100),
                      window("Monthly", 100, 115, note="MCP tools"), plan="Lite"),
        "openai-api": record(
            "openai-api",
            window("Credit balance", None, note="Estimated from org spend",
                   amount=f"Billing reading 109.04 USD on {day(-6)}"),
            window("Monthly", 100, note="Estimated · assumes eligible spend uses monthly credit first",
                   amount="99.99 USD of 100.00 USD", expiresOn=day(6)),
            window("Other grant", 27, note="Included in total · estimated after monthly credit",
                   amount="4.05 USD of 15.00 USD", expiresOn=day(243)),
            window("Other grant", 100, note="Included in total · estimated after monthly credit",
                   amount="5.00 USD of 5.00 USD", expiresOn=day(252)),
            window("Month to date", None, note="0.01 USD spent · organization; no budget configured"),
            balance="109.04 USD",
        ),
        "anthropic-api": record(
            "anthropic-api",
            window("Monthly", 100, 417, note="Estimated from reported cost · no carryover",
                   amount="100.00 of 100.00 USD"),
            window("Promotional", 100, note="Estimated · used after monthly, earliest expiry first",
                   amount="100.00 of 100.00 USD",
                   expiries=[{"at": later(24 * days), "amount": "50.00 USD"} for days in (146, 149)]),
        ),
        "v0-api": record(
            "v0-api",
            window("Monthly", 100, 636, note="Plan credits", amount="5.00 USD of 5.00 USD"),
            window("On-demand", None, amount="20.00 USD",
                   expiries=[{"at": later(591), "amount": "20.00 USD"}]),
        ),
        "x-api": record(
            "x-api",
            window("Credit balance", None, note="0.00 USD prepaid · 37.17 USD free · developer account",
                   expiryDates=[{"on": day(34), "amount": "17.19 USD"},
                                {"on": day(309), "amount": "19.98 USD"}]),
            balance="37.17 USD",
        ),
        "x-app-api": record(
            "x-app-api",
            window("Credit balance", None, note="6.78 USD prepaid · 7.56 USD free · developer account",
                   expiryDates=[{"on": day(309), "amount": "7.56 USD"}]),
            balance="14.34 USD",
        ),
        "elevenlabs-api": record(
            "elevenlabs-api",
            window("Monthly", 97.3, 508, note="6,742 of 254,113 credits used · account plan, not this key",
                   amount="247,371 credits remaining"),
            plan="Creator",
        ),
        "runway-api": record("runway-api", balance="49,625 credits"),
        "tavily-api": record(
            "tavily-api",
            window("Billing cycle", 85.7, note="143 of 1,000 plan credits used · account",
                   amount="857 credits remaining"),
            window("This key", 99.8, note="2 of 1,000 credits used by this key"),
            plan="Researcher",
        ),
        "firecrawl-api": record(
            "firecrawl-api",
            window("Billing period", None, 589, note="balance includes any extra credits · team",
                   amount="1,000 credits per cycle"),
            balance="31,154 credits",
        ),
    }
    config = {
        "demo": True,
        "timeZone": "America/Mexico_City",
        "hiddenProviders": ["devin"],
        "chatgpt-pro": {"login": "Demo account", "creditBalanceExpiresOn": day(31)},
        "claude": {"login": "Demo account"},
        "google": {"login": "Example account 1"},
        "google-secondary": {"login": "Example account 2"},
        "monthlyCredits": [
            credit("Free plan credits", provider="ElevenLabs", accountId="elevenlabs-free-a-api",
                   plan="Free", login="Example account A", grantAmount="10,000 credits", renewsOn=day(1)),
            credit("Free plan credits", provider="ElevenLabs", accountId="elevenlabs-free-b-api",
                   plan="Free", login="Example account B", grantAmount="10,000 credits", renewsOn=day(1)),
            credit("Video credits", provider="Google Flow", grantAmount="1,000 credits",
                   source="provider", resetsAt=later(531)),
            credit("AI credits", provider="Descript", plan="Creator", grantAmount="800 credits",
                   source="provider", observedRemaining="~749 credits", renewsOn=day(7)),
            credit("Media minutes", provider="Descript", plan="Creator", grantAmount="1,800 minutes",
                   source="provider", observedRemaining="~1,800 minutes", renewsOn=day(7)),
            credit("API credits", provider="Google Cloud / Gemini API", accountId="google-cloud-api",
                   source="provider", grantAmount="$10"),
            credit("Compute units", provider="Google Colab", plan="Google AI Pro benefit",
                   grantAmount="200 compute units",
                   source="provider", observedRemaining="0 compute units"),
            credit("Monthly", accountId="openai-api", grantAmount="$100", renewsOn=day(6)),
        ],
        "oneTimeCredits": [
            credit("API credits", provider="OpenAI", accountId="openai-secondary-api",
                   login="Example account 2", observedRemaining="$10", expiresOn=day(151)),
            credit("Cloud credits", provider="Amazon AWS", accountId="aws-api",
                   observedRemaining="$100", expiresOn=day(171)),
            credit("Cash balance", provider="Cursor", observedRemaining="$14.92"),
            credit("Redemption code", provider="Higgsfield", redeemBy=day(59)),
            credit("Redemption code", provider="Runway", redeemBy=day(59)),
            cloud_offer(1, 176, "$10"), cloud_offer(2, 207, "$10"),
            cloud_offer("3A", 237, "$10"), cloud_offer("3B", 237, "$10"),
            cloud_offer(4, 268, "$10"),
            cloud_offer(5, 299, "$10"), cloud_offer(6, 329, "$10"),
        ],
    }
    directory.mkdir(parents=True, exist_ok=True)
    persist(directory / "usage.json", {"version": 1, "accounts": accounts})
    persist(directory / "dashboard.json", config)


if __name__ == "__main__":
    make_demo()
    print("Demo ready. Run python serve.py --state-dir .local/demo")
