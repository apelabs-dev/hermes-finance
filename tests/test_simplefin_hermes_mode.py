"""The Hermes daily job reads the saved SimpleFIN access link (issue #39).

The daily Hermes pre-run exports `HERMES_FINANCE_CREDENTIAL_SOURCE=hermes` (hermes_plugin/crons/templates/entry.sh)
before it runs `finance sync --scheduled`. In that mode the Plaid, Alpaca and AI keys come from Hermes only and the
local secrets file is never their source. The SimpleFIN access link has no Hermes credential name, so it keeps its only
home in that file: reading it even in Hermes mode is what makes the daily SimpleFIN request happen.

No network: the module's transport and resolver are injected (tests/conftest.py sets HERMES_SIMPLEFIN=off for every
real call, in this process and every process a test starts).
"""

from __future__ import annotations

import json

import pytest

from conftest import TOKEN_B, add_item
from hermes_finance import cli, config, cronpipe, secretstore, simplefin, simplefin_sync
from test_simplefin_sync import ACCESS, PUBLIC, TODAY, Bridge, account_set, card, confirmed, tx

# What Hermes holds for a report job (the profile's keys in the environment), never the decoy file's values.
HERMES = {"PLAID_CLIENT_ID": "hermes-client-id", "PLAID_SECRET": "hermes-plaid-secret", "PLAID_ENV": "production",
          "APCA_API_KEY_ID": "AKHERMESKEYID01", "APCA_API_SECRET_KEY": "hermes-alpaca-secret",
          "AI_API_KEY": "hermes-ai-key"}
FILE = {"PLAID_CLIENT_ID": "file-client-id", "PLAID_SECRET": "file-plaid-secret", "PLAID_ENV": "sandbox",
        "AI_API_KEY": "file-ai-key"}
FLAG = config.CREDENTIAL_SOURCE_ENV


def hermes_mode(monkeypatch) -> None:
    """The report job's environment: entry.sh's flag, and the keys Hermes runs the job with."""
    for name, value in HERMES.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(FLAG, "hermes")
    assert config.hermes_credentials() is True


def every_key_in_the_file(monkeypatch) -> None:
    """Written in file mode, as the app's Settings page does; the report job then runs in Hermes mode."""
    secretstore.write({**FILE, secretstore.SIMPLEFIN: ACCESS})
    hermes_mode(monkeypatch)


def test_simplefin_url_is_read_in_hermes_credential_mode(conn, data_dir, monkeypatch):
    every_key_in_the_file(monkeypatch)
    assert secretstore.simplefin_url() == ACCESS
    assert secretstore.status()["simplefin"] == {"set": True, "where": secretstore.shown_path()}


def test_hermes_mode_never_takes_a_plaid_or_ai_key_from_the_file(conn, data_dir, monkeypatch):
    every_key_in_the_file(monkeypatch)
    assert secretstore.read() == {secretstore.SIMPLEFIN: ACCESS}     # the link only: never a key's value
    settings = config.load_settings()
    assert (settings.client_id, settings.secret, settings.env) == (
        HERMES["PLAID_CLIENT_ID"], HERMES["PLAID_SECRET"], "production")
    values = config.key_values()
    assert values["PLAID_CLIENT_ID"] == HERMES["PLAID_CLIENT_ID"] and values["AI_API_KEY"] == HERMES["AI_API_KEY"]
    status = secretstore.status()
    assert status["plaid"] == {"set": True, "env": "production", "where": "Hermes"}
    assert status["ai_key"] == {"set": True, "where": "Hermes"}
    shown = json.dumps(status) + json.dumps(values)
    assert not any(value in shown for value in FILE.values()), shown


def test_the_scheduled_cli_sync_makes_the_simplefin_request_in_hermes_mode(conn, data_dir, monkeypatch, capsys):
    """What the entry script runs: the flag it exports, then `finance sync --scheduled` with SimpleFIN connected."""
    bridge = Bridge(account_set([card()]))
    confirmed(conn, bridge)                              # the app connects in file mode, as it does
    assert secretstore.simplefin_url() == ACCESS
    bridge.calls.clear()
    bridge.payload = account_set([card(txs=[tx("T1", TODAY, "-5.00", "Coffee shop")])])
    hermes_mode(monkeypatch)
    for name in ("PLAID_CLIENT_ID", "PLAID_SECRET", "PLAID_ENV"):
        monkeypatch.delenv(name, raising=False)          # SimpleFIN alone needs no Plaid keys
    monkeypatch.setattr(simplefin, "urllib_transport", bridge)
    monkeypatch.setattr(simplefin.socket, "getaddrinfo", PUBLIC)
    monkeypatch.setattr(simplefin_sync.time, "sleep", lambda seconds: None)   # no daily jitter wait in a test

    assert cli.main(["sync", "--scheduled"]) == 0
    out = capsys.readouterr().out
    assert [c for c in bridge.calls if c[0] == "accounts"], bridge.calls     # the daily SimpleFIN request happened
    assert "SimpleFIN: +" in out and "not connected" not in out.lower()
    status = simplefin_sync.status(conn)
    assert status["connected"] is True and status["state"] == "connected"
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE source = 'simplefin'").fetchone()[0] == 1

    # A Plaid bank beside it has no keys to sync with: SimpleFIN still runs, and the run says so and fails
    add_item(conn)
    bridge.payload = account_set([card(balance="95.00")])   # a moved balance adds the "what changed" line
    assert cli.main(["sync"]) == 1
    out = capsys.readouterr().out
    assert "synced 1/2 item(s)" in out and "what changed: " in out, out
    kept = out.strip().splitlines()[-cronpipe.WEEKLY_SYNC_TAIL:]     # all the weekly report shows of a sync
    assert any("1 Plaid connection not synced: Plaid not configured in Hermes" in line for line in kept), out


def test_a_plaid_bank_without_keys_fails_the_sync_and_says_why(conn, data_dir, monkeypatch, capsys):
    hermes_mode(monkeypatch)
    for name in ("PLAID_CLIENT_ID", "PLAID_SECRET", "PLAID_ENV"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(["sync"]) == 0 and "No active Items to sync." in capsys.readouterr().out   # nothing connected
    add_item(conn, removed=True)
    assert cli.main(["sync"]) == 0 and "No active Items to sync." in capsys.readouterr().out   # nor any more

    add_item(conn, "item_b", token=TOKEN_B)
    for args in (["sync"], ["sync", "--scheduled"], ["sync", "--item", "item_b"]):
        assert cli.main(args) == 1, args
        out = capsys.readouterr().out
        assert "1 Plaid connection not synced: Plaid not configured in Hermes" in out and "No active Items" not in out, out
