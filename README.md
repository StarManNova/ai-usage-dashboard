# AI Usage Dashboard

A self-hosted dashboard for checking AI subscription allowances, API balances, credits and reset dates in one place. Start with the included demo, then add the providers you use.

## Try it in two commands

Use Python 3.10 or newer. The server and demo use only the Python standard library. Use a recent browser.

```sh
python demo.py
python serve.py --state-dir .local/demo
```

Open [http://127.0.0.1:18812](http://127.0.0.1:18812). The demo runs without sign-ins or API calls. Its generated settings in `.local/demo/dashboard.json` include examples you can reuse for your own display labels and credit records. To start a separate live instance on another port, run `python serve.py --state-dir .local --port 18813`.

## How it works

1. **Read.** The collector runs the selected provider readers. Subscription readers use signed-in desktop or CLI sessions. API readers use billing endpoints and credentials supplied to the collector process.
2. **Store.** Successful readings go into a local JSON snapshot alongside the time they were checked. If a provider check fails, its last successful reading stays visible with an error and its original timestamp.
3. **Display.** The local server embeds the snapshot and optional display settings into a single HTML page on demand. Reload for new readings. Countdown timers update in the open page. Where a provider lacks a usable reading, the pencil lets you fill gaps in that browser.

The browser receives display data. API calls run in the collector, and the page has no browser-side keys. The intended deployment is local or behind private access you set up yourself. The server listens on loopback and has no built-in authentication.

## Dashboard examples

The screenshots and offline demo use anonymized examples based on recorded quotas and balances. Demo dates are set relative to when you run it so countdowns stay useful. The figures are examples and do not update from provider accounts.

The examples show separate Google accounts and model pools, expiring Codex reset credits, estimated monthly balances and separate promotional grants, account versus key usage, and plan allowances versus larger team balances. The monthly and one-time tables also show manual observations, credits with unknown balances, and offers awaiting redemption.

The Google Cloud example lists grants separately because monthly grants can accumulate and each expires a year after issue. The example keeps the remaining balance unknown for offers awaiting a billing account. [Google’s guide to monthly Cloud credits](https://blog.google/innovation-and-ai/technology/developers-tools/google-cloud-credits-gdp-ai-studio/)

**Subscriptions and monthly credits**

![Subscriptions and monthly credits](docs/screenshots/subscriptions.png)

**All APIs**

![API allowances, balances and expiration dates](docs/screenshots/all-apis.png)

## Connect your accounts

The [setup guide](docs/setup.md) lists provider IDs, credentials, Windows and WSL requirements, display settings and scheduling. [Credit baselines](docs/credit-baselines.md) explains optional OpenAI and Anthropic estimates from dated billing observations.

The included readers cover ChatGPT/Codex, Claude, Google AI Pro, Cursor, X/GrokBot and ZAI subscriptions, plus OpenAI, Anthropic, Runway, ElevenLabs, Tavily, Firecrawl, X and Vercel v0 API accounts. Other credits, such as Google Colab, can be recorded manually. Collection is opt-in per provider. Reader compatibility depends on the tools and account plans you use.

## Checks

```sh
python -m unittest discover
node --test test_display.cjs
```

The tests use mocked provider responses. Node.js is needed only for the display tests.
