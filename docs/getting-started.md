# Getting started

There are two ways to install:

- **Standalone**: the dashboard and the `finance` CLI. Use the Ask panel with an API key, or with no AI at all.
- **With Hermes**: install the app the same way, then add the Hermes plugin. Hermes gets the `finance_*` tools, the
  Ask panel can use Hermes's model, and Hermes can run scheduled reports.

Both start with the same steps.

## What you need

- **Python 3.12** and **[uv](https://docs.astral.sh/uv/)**. The project pins 3.12 (`.python-version`,
  `requires-python = ">=3.12"`) and is built and locked with uv (`uv.lock`).
- **A way to connect a bank**, any of these:
    - a **Plaid** account. Sandbox keys are enough to try it with fake banks. Production keys connect real banks.
    - a **SimpleFIN Bridge** setup token, with no Plaid keys: [SimpleFIN setup](simplefin.md).
    - an **Enable Banking** application, for European banks: [European bank setup](enablebanking.md). It has been tested
      with synthetic data only.

    You can also start with none of them, and add accounts by hand or import files.
- Optional: **Hermes**, for the plugin mode.
- Optional: **Google Chrome with remote debugging on port 9222**, only if you want car values from Carfax (they are
  off by default).

## Install

```sh
git clone https://github.com/apelabs-dev/hermes-finance.git
cd hermes-finance
uv sync                      # creates .venv on Python 3.12
uv run finance serve         # http://127.0.0.1:8765/
```

`finance serve` binds `127.0.0.1:8765` (`--port` changes the port). Without Plaid keys it starts anyway and prints:

```text
hermes-finance serving on http://127.0.0.1:8765/  (Ctrl-C to stop)
access: set to This computer only (the first start of this version; change it in Settings)
no Plaid keys yet: open http://127.0.0.1:8765/ to set up (they're saved in /home/you/.config/hermes-finance/secrets.env)
```

There is no `finance setup` command: first-run setup happens in the browser.

Optional extras:

| Extra | What it adds |
|---|---|
| `uv sync --extra mcp` | The MCP server (`finance mcp`, `/mcp`). Without it `/mcp` answers 501 and every other command works. The dev dependency group, which a plain `uv sync` installs, includes it too. |
| `uv sync --extra photos` | Background removal for car photos (rembg's `birefnet-general` model, about 973 MB, downloaded once). Without it a photo is shown as it is. |
| `uv sync --extra pdf` | [PDF statement import](pdf-import.md). Without it CSV, OFX and QFX still import. The dev group includes it too. |
| `uv sync --extra enablebanking` | Signs the requests to [Enable Banking](enablebanking.md), for European banks. |

`uv sync` removes the extras you don't name, so put all of yours in one command:
`uv sync --extra photos --extra enablebanking`.

## First run: the setup wizard

Open <http://127.0.0.1:8765/>. A new install opens on the setup page (`#/setup`) and shows it until you have Plaid keys,
a bank, or an account added by hand, or until you finish or skip it. It has six steps. You can skip the Plaid keys too,
and add them later in Settings.

1. **Welcome.** Paste your Plaid client ID and secret, and choose how AI should work: Hermes (preselected when
   `~/.hermes` exists), an API key, or none.
2. **Who can open this app?** This computer only, Behind your proxy login, or Built-in login. See
   [Security model](security.md#access-modes).
3. **Try demo or connect real banks.** *Try demo* uses Plaid Sandbox and fake data. *Connect real banks* uses
   Production.
4. **Alpaca** (real banks only, optional). A read-only key for an Alpaca brokerage account.
5. **Connect the first bank** with Plaid Link, or add an account by hand. Without Plaid keys it offers SimpleFIN instead.
6. **Suggested budgets** from the last 60 days. Tap *Use* on a row to save it as that category's monthly cap.

The keys are written to the secrets file (`~/.config/hermes-finance/secrets.env`, mode 0600 in a 0700 directory) and
never sent back to the browser.

## The five-minute Sandbox run

1. Get the **client ID** and the **Sandbox secret** from your Plaid account.
2. `uv sync`, then `uv run finance serve`, then open <http://127.0.0.1:8765/>.
3. Step 1: paste both keys. For AI, pick *No AI for now* if you just want to look around.
4. Step 2: keep **This computer only**.
5. Step 3: **Try demo** (Sandbox, fake data).
6. Step 5: **Connect a bank**. Plaid Link opens. Pick any bank and sign in as `user_good`, password `pass_good`
   (the wizard shows these in demo mode).
7. The app exchanges the token, stores the connection and runs the first sync. Your dashboard has data.

Then try the terminal (in another shell, from the checkout):

```sh
uv run finance status                 # banks, accounts, balances, slots used
uv run finance sync                   # pull what's new
uv run finance spend --by category    # this month's spending by category
uv run finance networth               # assets, debts, net worth
uv run finance bills --next 14d       # recurring bills coming up
```

From another directory, use `uv run --project /path/to/hermes-finance finance <command>`.

If you'd rather keep the keys in a file than paste them, put them in the env file (`~/.hermes/.env` by default, or
the file `HERMES_ENV_FILE` names):

```sh
PLAID_CLIENT_ID=<your client id>
PLAID_SECRET=<your sandbox secret>
PLAID_ENV=sandbox            # production (the default) or sandbox
```

With keys present, the wizard doesn't open. Connect a bank from **Add account** instead. The secrets file's values
win over the env file's.

## Where your data lives

| What | Where | Change it with |
|---|---|---|
| The database | `data/finance.db` in the checkout (directory 0700, file 0600, WAL mode) | `FINANCE_DATA_DIR` |
| Bank token backup | `data/tokens.backup.jsonl` (0600): a line per active connection, written once the connection is active in the database; the app can rewrite it when it cleans up | `FINANCE_DATA_DIR` |
| Unverified bank token | `data/tokens.pending.jsonl` (0600): the recovery copy of a token whose connection isn't active yet, from an interrupted first connect or one waiting for **Check again**. Look here first for a token that never became active | `FINANCE_DATA_DIR` |
| Car and home pictures | `data/images/` | `FINANCE_DATA_DIR` |
| Keys pasted in the app | `~/.config/hermes-finance/secrets.env` | `FINANCE_SECRETS_FILE` |
| Keys in an env file | `~/.hermes/.env` | `HERMES_ENV_FILE` |
| Alpaca's read-only key | `~/.config/hermes-finance/alpaca-live.env` | `HERMES_ALPACA_KEY_FILE` |

`data/`, `*.db` and `.env*` are in `.gitignore`.

## Keeping it up to date

The app doesn't schedule anything itself. Something has to run `finance sync` regularly:

- **With Hermes:** `hermes finance crons` sets up a daily job (sync, payment matching, valuations, the classification
  queue, alerts) and a weekly summary. See [Scheduled reports](plugin-crons.md).
- **Without Hermes:** run `uv run --project /path/to/hermes-finance finance sync` from your own scheduler (cron,
  launchd, systemd). Add `finance match-payments` after it if you track manual loans or cards by a match pattern. `finance sync` exits 1 when any bank failed, also when the others synced, so run the next command with `;`, not `&&`.

You can also tap **Sync now** in the dashboard header at any time.

## Install the Hermes plugin

The plugin lives in `hermes_plugin/`. It loads the app from your checkout, so install the app first (above).
Hermes runs plugins on its own Python (3.11 at the time of writing). The app needs 3.12, so installing the app
package into Hermes's environment isn't supported. Point the plugin at the checkout instead.

1. **Put the plugin where Hermes looks for it.** Copy or symlink `hermes_plugin/` to
   `$HERMES_HOME/plugins/hermes-finance` (`~/.hermes/plugins/hermes-finance` by default).

    ```sh
    mkdir -p ~/.hermes/plugins
    ln -s "$PWD/hermes_plugin" ~/.hermes/plugins/hermes-finance    # run from the checkout
    ```

2. **Enable and configure it** in the profile's `config.yaml`. Add `hermes-finance` to `plugins.enabled`, and set
   its settings:

    ```yaml
    plugins:
      enabled: [hermes-finance]
      entries:
        hermes-finance:
          settings:
            HERMES_FINANCE_APP_DIR: /path/to/hermes-finance   # the checkout (its src/ is loaded)
            HERMES_FINANCE_DATA_DIR: ""                       # empty: the app's own choice (FINANCE_DATA_DIR, else data/)
    ```

3. **Check it.** `doctor` loads the plugin in an isolated home, so it reads the app directory from the environment:

    ```sh
    HERMES_FINANCE_APP_DIR=/path/to/hermes-finance hermes plugins doctor ~/.hermes/plugins/hermes-finance --ci
    hermes plugins list --plain
    ```

    `doctor` should report that registration passed, with 25 tools and 1 hook.

4. **Use Hermes in the Ask panel** (optional): Settings → AI provider → **Hermes**. This is the default. See
   [Ask through Hermes](ask-hermes-bridge.md).
5. **Scheduled reports** (optional): `hermes finance crons status`, then `plan`, then `apply`. See
   [Scheduled reports](plugin-crons.md).

The plugin's reads open the database read-only. Its write tools ask for your approval in Hermes first. See
[AI modes](ai-modes.md#hermes-plugin).

## Upgrading

1. Stop `finance serve`, and anything else that uses the database (a scheduled sync, `finance mcp`).
2. Back up. Copy the whole `data/` directory: only that copy keeps your bank connections. `finance backup --out PATH`
   and **Settings → Data → Download backup** take the bank tokens, the login and the MCP tokens out, so after restoring
   one of those you [connect each bank again](backup-restore.md#restoring).
3. Update the code. Name every [optional extra](#install) you use, because `uv sync` removes the ones you don't:

    ```sh
    git pull
    uv sync                      # for example: uv sync --extra photos --extra enablebanking
    ```

4. Run `uv run finance sync`, or start `uv run finance serve`. Either one upgrades the database and keeps every row.
5. With the Hermes plugin: restart Hermes so it loads the new version. If you copied `hermes_plugin/` instead of linking
   it, copy it again first.

`finance doctor --json` shows the version of your database (`schema_version`) and the one the code needs
(`code_schema_version`). `finance status` upgrades the database too. The [read commands](guide.md#agent-read-commands)
and the agent tools never do. On an older one they stop with
"run `finance sync` once to upgrade it".

### From 0.8.1 to 0.9

The database goes from schema 28 to 32. What you may notice:

- **Accounts you had left out** with `finance account-policy` stay out, so your totals don't move. They are now listed
  under **Settings → Accounts in totals**, as hidden everywhere or as a duplicate copy. New there: leaving an account out
  of only some sections ([Accounts in totals](guide.md#accounts-in-totals)).
- **SimpleFIN accounts** that were all listed under one bank called *SimpleFIN* move to their own banks at the next sync,
  if your provider names the bank on each account. Their history, categories and settings stay.
- **A Plaid login with an account that has no last-4 digits** (PayPal's balance, for example) now connects, when it's
  your only login at that bank ([Duplicates](plaid.md#duplicates)).
- **A synced loan or mortgage** can be linked to a car or a home, to show its equity
  ([the car / property page](guide.md#the-car-property-page)).
- **Forecast** has **Manage inflows**: choose which paychecks count, and add money you expect
  ([Manage inflows](guide.md#manage-inflows)). Paychecks are also read in a new way, so expected paydays can move, mostly
  for twice-a-month pay. If your pay changed lately or Forecast isn't sure about a deposit, the page says so.
- **European banks** can be connected through [Enable Banking](enablebanking.md). It needs the `enablebanking` extra and
  has been tested with synthetic data only.

**Going back to 0.8.1.** Downgrading the database isn't supported, so go back with the copy from step 2: stop the app,
check out `v0.8.1`, run `uv sync` with your extras except `enablebanking` (0.8.1 doesn't have it), and put the `data/`
copy back. A backup file made before the upgrade
works too, with `finance restore --force PATH`. 0.8.1 refuses to restore a backup made by 0.9.

0.8.1 does open a database that 0.9 has upgraded, but it doesn't know that the ID of a European bank consent is private.
It doesn't remove that ID from a backup, and `finance query` can show it. If you had connected a European bank, don't
share a backup that 0.8.1 made from the upgraded database.
