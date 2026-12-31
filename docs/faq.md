# FAQ

## Do I need Hermes?

No. The dashboard, the CLI, the MCP server and the API-key Ask panel all work without it. Hermes adds native tools, Ask
through your Hermes model, and scheduled reports. See [AI modes](ai-modes.md).

## Can I try it without real banks?

Yes. Use Plaid **Sandbox** keys and *Try demo* in the setup wizard, then sign in to any bank in Link as `user_good` /
`pass_good`. See the [five-minute run](getting-started.md#the-five-minute-sandbox-run). The demo connection counts
toward the 10-connection limit of that database, so try it in a separate data directory if you'll connect real banks
in the same install later.

For a look with no Plaid account at all, build a synthetic database:

```sh
mkdir -p /tmp/hf-demo
uv run python tests/demo_data.py /tmp/hf-demo                       # writes /tmp/hf-demo/finance.db
FINANCE_DATA_DIR=/tmp/hf-demo uv run finance serve --port 8799      # http://127.0.0.1:8799/
```

## Does it work outside the US?

Yes. For European banks there is [Enable Banking](enablebanking.md), tested with synthetic data only so far. Plaid Link
is opened for US institutions only (`country_codes: ["US"]`). Accounts from anywhere can be added by hand or imported
from a file. Totals count only accounts in the display currency (Settings → Region); accounts in another currency are
listed apart. Nothing is converted.

## I pay for Plaid. Do I still get only 10 connections?

Yes, today. The limit is fixed in the code (`config.SLOT_LIMIT = 10`, the Trial plan's) and counts every Plaid
connection in the database, whatever the plan. The *Plaid plan* setting only changes the refresh rules. SimpleFIN and
Enable Banking connections don't count toward it.

## How do I disconnect a bank?

It depends on how it's connected. In every case the history stays.

- **SimpleFIN**: Settings → Connections → SimpleFIN → **Remove**. This removes it on this computer only, so remove the
  app at SimpleFIN Bridge too ([details](simplefin.md#disconnect-and-reconnect)).
- **A European bank**: Accounts, the dots at the end of the bank's row, **Disconnect**. The app also asks Enable Banking to close
  its access, and tells you when that isn't confirmed
  ([details](enablebanking.md#connect-renew-and-disconnect-in-the-dashboard)).
- **Plaid**: there is no remove for a connection you keep, and the app never calls Plaid's `/item/remove`. A bank that
  stops syncing needs **Reconnect**, never a second link of the same login
  ([details](plaid.md#reconnect)).

To keep a bank connected but stop counting an account, hide it: the next question.

## Can I leave an account out of my totals?

Yes. **Settings → Accounts in totals**, or `finance accounts hide ACCOUNT`, takes it out of every total, report and agent
answer. You can also leave it out of only some sections, such as Budgets. It keeps syncing and nothing is deleted. See
[Accounts in totals](guide.md#accounts-in-totals).

## Why isn't a transfer or my paycheck in "spending"?

Spending is every category except **Income** and **Transfers**, as on the dashboard. Refunds net against their
category. Money out is positive and money in is negative, following Plaid's sign.

## Can an agent change my data?

Only with your approval. MCP clients are read-only unless you allow writes, and even then each change waits in
Settings → Connect other agents. The Hermes plugin asks before each write, and refuses writes where nobody can
answer (scheduled jobs, unattended platforms). The Ask panel shows an approval card. `finance_sync` is the exception:
it pulls new data from your connected banks without asking, but never changes anything you entered.

## Is my data sent anywhere?

Your bank data is in a local SQLite file. What leaves the computer, and when, is listed in
[Security model](security.md#what-leaves-your-computer).

## Can I open it from my phone?

Yes, with *Behind your proxy login* (for example Tailscale Serve in front of the local server) or *Built-in login*.
`finance serve` refuses to start where it would be exposed without one of them. See
[Security model](security.md#access-modes).

## I'm locked out of the built-in login.

On the machine running the app: `finance access reset-login`. It removes the login (password, authenticator, recovery
codes, sessions) and goes back to *This computer only*.

## A command says "the database is at schema vN, these commands need vM".

Read-only commands never upgrade the database. Run `finance sync` (or start `finance serve`) once, and it upgrades
itself, keeping every row.

## What does "payment in transit" mean?

A card payment that left a connected bank account in the last 5 days, and that the card hasn't posted yet. Net worth
counts it once, as already paid. The stored balances don't change.

## How do I back up?

Stop `finance serve` and copy the `data/` directory: it has the database and the token backup. **Settings → Data →
Download backup** is a copy with every credential removed. It's safe to keep elsewhere, but after restoring from it you
reconnect each bank.

## Can I query the database myself?

`finance query "<SQL>"` runs read-only SQL (SELECT and introspection only; bank tokens read as `NULL`). For example:

```sh
uv run finance query "SELECT month, category, spend FROM v_monthly_category_spend ORDER BY month DESC LIMIT 12"
```

Writes go through the CLI's own commands (`set-category`, `add-rule`, `manual ...`), so their checks always apply.
