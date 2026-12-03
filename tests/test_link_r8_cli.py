"""Round 8 Minor: `finance sync` runs the same token-journal sweep as the dashboard's Sync now.

The promotion warning points the owner at the dashboard's Sync now because that path certainly sweeps. The CLI can
do it for the same low cost (syncnow.begin -> link.sweep_journals), so a scheduled `finance sync` repairs the
recovery file too. This test fails on c823c4a, where cmd_sync calls sync_all directly and never sweeps.
"""

from __future__ import annotations

from types import SimpleNamespace

from hermes_finance import cli, link


def test_finance_sync_sweeps_the_token_journals(cli_client, data_dir, monkeypatch):
    swept = []
    monkeypatch.setattr(link, "sweep_journals", lambda conn: swept.append(conn))

    assert cli.cmd_sync(SimpleNamespace(item=None, scheduled=False)) == 0
    assert len(swept) == 1, "finance sync did not run the token-journal sweep the dashboard's Sync now runs"
