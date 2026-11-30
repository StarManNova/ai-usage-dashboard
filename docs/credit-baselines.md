# Optional API credit baselines

## Anthropic API credit balances

The reader uses the organization cost report. [Anthropic Usage and Cost API](https://platform.claude.com/docs/en/manage-claude/usage-cost-api)

Without a baseline, `anthropic-api` shows organization spending for the month to date (with an optional `api-budgets.json` budget). With a baseline, it shows two estimated rows: **Monthly** and **Promotional**. Each row shows the USD amount and percent left. Monthly shows its next renewal. Promotional combines its grants and lists each grant's amount and expiry separately.

The baseline is private account data. Keep it outside Git at `DIR/anthropic-credits.json`, beside `usage.json` in the deployment state (`--state-dir DIR`). Record the Console figures at one instant. This example uses placeholder values, not a real account:

```json
{
  "version": 1,
  "observedAt": "2031-03-09T19:15:00Z",
  "costBeforeObservationUsd": 0,
  "monthly": {"amountUsd": 80, "remainingUsd": 80, "renewsAt": "2031-04-06T00:00:00Z"},
  "promotional": [
    {"amountUsd": 40, "remainingUsd": 40, "expiresAt": "2031-08-12T00:00:00Z"},
    {"amountUsd": 30, "remainingUsd": 30, "expiresAt": "2031-08-15T00:00:00Z"}
  ]
}
```

- Every time needs an explicit offset. For example, `2031-04-05T18:00:00-06:00` (18:00 at UTC−06:00) is the same as `2031-04-06T00:00:00Z`. `renewsAt` is the first renewal after `observedAt`. Later renewals fall on the same UTC day each month, moved to the month's last day when that day does not exist. Renewals and expiries must fall at 00:00 UTC because the cost report has only daily UTC buckets.
- `amountUsd` is a credit's full size and `remainingUsd` is what the Console showed at `observedAt`. A grant's amount must be positive and its remaining value cannot exceed it. Unknown fields are rejected.
- The cost report cannot start in the middle of a day. If `observedAt` is not at 00:00 UTC, `costBeforeObservationUsd` is required: the cost the report counts for that UTC day up to `observedAt`, which the Console balances already include. It is subtracted from that day's cost. Entering 0 counts that whole day's cost, which can only underestimate the remaining credit.

Each run replays all reported organization cost since `observedAt`. Nothing is cached, so a rerun or a missed refresh cannot subtract the same spend twice. Queries end at each monthly renewal and each distinct expiry. Spend uses the monthly credit first, then unexpired promotional grants by earliest expiry. A renewal resets the monthly credit to its amount; unused credit does not carry over. An expiry discards that grant's remaining amount. Spend beyond all credit appears in the Monthly note for the current cycle.

The reader fails closed on a missing, repeated or malformed day, an unfinished page sequence, or more than five pages per query. The dashboard then keeps the last good reading and shows the error under its time in **Updated**. A baseline error shows **Credit baseline needs review**. Replays stop after 24 segments, about two years, and then ask for a new Console observation. Recording a new observation also corrects drift, such as cost the report does not include. Estimates follow the provider's reporting delay and the daily refresh. A query without an end stops at the current UTC midnight, so the current day's spend may count only after that day ends.

## OpenAI API credit balance

For a verified grant breakdown, optionally add a `grants` list to the private billing reading. Each item contains `kind` (`monthly` or `other`), `amountUsd`, `remainingUsd` and the calendar date `expiresOn`. Record all the grants in the same observation, with exactly one entry of kind monthly. Their remaining amounts must sum to the observed total and their earliest expiry must match the reported next expiry. The estimate applies new spend to the monthly grant first and then to other grants in expiry order. Purchases ineligible for the monthly benefit can change the actual split. The combined balance counts each charge once. At the next expiry, record new grants from Billing.

OpenAI's API reports organization cost (`/v1/organization/costs`) but no remaining balance. Without a reading, `openai-api` shows month-to-date spending as before. With a reading, it shows a **Credit balance** row with the estimated USD balance, marked **Estimated**, and the date and amount of the Billing reading, followed by the live month-to-date row (with any `api-budgets.json` budget).

The reading is private account data. Keep it outside Git at `DIR/openai-credits.json` beside `usage.json`. Record it at one instant: read the balance from the signed-in Billing overview and the earliest expiry from its credit grants, then run `refresh.py --state-dir DIR --only openai-api --force` straight away and copy the **Month to date** spend it reports. Placeholder values, not a real account:

```json
{
  "version": 1,
  "observedAt": "2031-03-20T13:15:00-06:00",
  "balanceUsd": 50.00,
  "reportedMonthCostUsd": 6.50,
  "nextGrantExpiresOn": "2031-09-01",
  "autoRechargeThresholdUsd": 10
}
```

- `observedAt` is the time of the Billing reading with an explicit offset. The dashboard shows the date as written.
- `balanceUsd` is the exact Billing credit balance. `reportedMonthCostUsd` is the organization cost the report had shown at that moment for the UTC month containing `observedAt`, counted from 00:00 UTC on the 1st. A reading taken late in the end of the displayed month in your local zone falls in the next UTC month, where this cost is usually near 0. Values keep all their decimal places. A figure copied from the dashboard's cent display may exceed the exact cost by up to half a cent.
- `nextGrantExpiresOn` is the earliest grant expiry date shown in Billing, as `YYYY-MM-DD`, or `null` when no grant lists one. No time is added.
- `autoRechargeThresholdUsd` is optional. Add it only after verifying an enabled auto-recharge threshold in Billing. Unknown fields are rejected.

Each run sums the cost report again from the reading month's first day and subtracts only the increase over `reportedMonthCostUsd`. Usage reported late for days before the reading counts, negative adjustments reduce the total and month ends reset nothing. Nothing is cached, so reruns and missed refreshes never subtract twice. The report records no top-ups or new grants, so nothing is added: the estimate never exceeds the reading. If an earlier reading already fails, move it aside before the forced refresh that supplies the new month cost.

- From 00:00 UTC on `nextGrantExpiresOn`, the reader no longer estimates the balance because it cannot tell how much expired. The row shows the dated Billing reading, asks for a new one and keeps the reported spend since then live.
- At or below the auto-recharge threshold, the note asks for a check in Billing. No top-up is predicted. When reported spend reaches the reading, the balance shows 0.00 USD with the same request.
- A reading older than about 13 months (13 pages of 31 days from the reading month) asks for a new reading. A malformed reading, a repeated day, or a current month cost lower than `reportedMonthCostUsd` by more than half a cent fails closed with **Credit baseline needs review**, and the dashboard keeps its last good value. A new reading also corrects drift, such as differences between Billing and the cost report.
