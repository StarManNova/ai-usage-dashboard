# Set up your own dashboard

Run the commands from a clone of this repository. Keep the demo and live readings in separate folders.

## 1. Try one provider

Use a terminal with the account client or required credential available. For example, after signing in to Codex, set the expected ChatGPT email in that terminal:

```powershell
$env:DASHBOARD_CHATGPT_EMAIL = "you@example.com"
python refresh.py --state-dir .local --only chatgpt-pro --force
python serve.py --state-dir .local
```

Open [http://127.0.0.1:18812](http://127.0.0.1:18812). Stop the demo server first if it is using that port. Repeat `--only` to collect more than one provider. `--force` bypasses the refresh interval for a manual check. To diagnose one connection directly, run `python subscription_reader.py ACCOUNT_ID` or `python api_reader.py --state-dir .local ACCOUNT_ID`. These commands print local account usage fields to their terminal.

## 2. Connect the subscriptions you use

The server, manual entries and API readers are OS-independent. The supplied subscription workflow is Windows-oriented, with WSL for the readers listed below. On other platforms, use manual entries or adapt the corresponding CLI runner.

| Provider ID | Required setup |
| --- | --- |
| `chatgpt-pro` | Codex CLI on PATH, signed in with ChatGPT. Set `DASHBOARD_CHATGPT_EMAIL` to the identity you expect. The reader checks it before reading quotas. |
| `claude` | Claude Code signed in and CodexBar CLI in WSL with support for its Claude CLI usage source. |
| `google` | A signed-in, `/usage`-capable Antigravity CLI (`agy`) in WSL. The reader rejects a response that reports a model turn or tokens. |
| `google-secondary` | A separate signed-in Antigravity launcher in WSL. Set `DASHBOARD_WSL_AGY_SECONDARY` to its executable path. The reader uses only this launcher for the second account. |
| `devin` | The signed-in Windows Devin client with its bundled CLI. This reader depends on the client version and install layout. |
| `cursor` / `grokbot` | A WSL CodexBar build with Cursor account selection (`--account`) and saved logins. The GrokBot row expects a separate X-linked Cursor account that actually returns the Grok Bot pool. |
| `zai` | CodexBar CLI in WSL and a ZAI usage credential in `ZAI_API_KEY`. The reader uses a temporary CodexBar config for this call. |

The WSL runner uses the default distribution unless you set `DASHBOARD_WSL_DISTRO`. If tools are outside WSL’s non-interactive PATH, set `DASHBOARD_WSL_CODEXBAR` and `DASHBOARD_WSL_AGY` to their full **Linux** executable paths. The default secondary executable is `agy-secondary`, which you supply. Point it at an independently signed-in environment.

For Cursor, create `~/.config/codexbar/cursor-profiles.json` **inside WSL** with your account selection. This file maps logins. CodexBar manages sign-in separately.

```json
{"primary": "cursor@example.com", "secondary": "grok@example.com"}
```

Use just the primary entry if you only track Cursor. If your build lacks a listed usage source, leave that reader out of the refresh command and enter your quota manually in the dashboard.

## 3. Connect API accounts

Supply these variables to the refresh process through your secret manager or terminal environment. Use the narrowest permissions the provider offers for the usage, subscription or billing endpoint. Keep secrets out of `dashboard.json`, which the page sends to the browser.

| Provider ID | Environment variable |
| --- | --- |
| `openai-api` | `OPENAI_ADMIN_KEY` with organization costs access |
| `anthropic-api` | `ANTHROPIC_ADMIN_KEY` with organization cost-report access |
| `runway-api` | `RUNWAYML_API_SECRET` |
| `elevenlabs-api` | `ELEVENLABS_API_KEY` |
| `tavily-api` | `TAVILY_API_KEY` |
| `firecrawl-api` | `FIRECRAWL_API_KEY` |
| `x-api` | `X_BEARER_TOKEN` for the developer account |
| `x-app-api` | `X_APP_CLIENT_ID` and `X_APP_CLIENT_SECRET` for an optional second app |
| `v0-api` | `V0_API_KEY` |

For example, once your collector environment contains the keys you want to use:

```sh
python refresh.py --state-dir .local --only chatgpt-pro --only openai-api --only elevenlabs-api
```

The collector checks due subscriptions every 30 minutes, API balances every six hours and organization costs daily. For unattended updates, schedule that same command every five minutes under the account with the right CLI sessions and environment. Use absolute paths for the script, Python interpreter and state directory in the scheduler. On Windows, use Task Scheduler under your signed-in user for the desktop-backed readers. Keep `serve.py` running separately. The refresh lock prevents overlapping snapshot writes.

## 4. Customize what you see

Copy [the settings example](../examples/dashboard.example.json) to `.local/dashboard.json` and reload the page. Set display labels, choose an IANA time zone, and add provider IDs to `hiddenProviders` to hide them. Leave those IDs out of your scheduled `--only` arguments to stop collecting them too. The settings file can also record monthly credits, promo grants and expiration dates that a provider does not report automatically. The pencil editor stores overrides in the current browser only.

The server reads `usage.json` and `dashboard.json` from the directory passed to `--state-dir`. Back those files up privately if you need to move your setup. Avoid publishing either file or HTML generated with real account data. An optional `api-budgets.json` beside `api_reader.py` can set a monthly remaining percentage, for example `{"openai-api":{"monthlyUsd":50}}`. The linked [credit baselines guide](credit-baselines.md) covers estimated balances.


For more detailed display settings, use these optional fields:

- Under a provider ID, set `login` or `plan`. The top-level `loginAliases` object maps lowercase login addresses to display labels. A provider can have a `renewal` object with `status` set to `renews` or `cancels` and an `on` calendar date.
- A provider’s `monthlyRenewalDay` can record a recurring day of the month where the reader lacks a precise date. ChatGPT’s `creditBalanceExpiresOn` sets a calendar expiry for its reported credit balance. ChatGPT’s optional `grants` object can record `resets`, an `expiry` with a UTC offset and an `observedOn` date. For grouped grants, supply `items` containing `type`, `count` and an offset `expiry`.
- Entries in `monthlyCredits` and `oneTimeCredits` require `name`, `observedOn`, and a `provider` name or `accountId`. An existing API account ID also shows the credit on All APIs. Use `source` set to `provider` for an observation you checked against the provider. Optional fields include `grantAmount`, `observedRemaining`, `redeemBy`, `expiresOn`, `renewsOn` and `resetsAt`. Use YYYY-MM-DD for calendar dates and an ISO 8601 timestamp with an offset for `resetsAt`.
