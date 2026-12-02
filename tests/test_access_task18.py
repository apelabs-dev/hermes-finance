"""TASK-18: the three access modes (access.py, the gate in web.py, `finance serve` / `finance access`): the one-time move
of today's Tailscale gate into "Behind your proxy login", the refusal to start when the app would be reachable with no
login, "This computer only" refusing every proxied or foreign-Host request, the proxy mode's settings, and the MCP
bearer tokens (valid, revoked, wrong, missing, never accepted on /api/*)."""

from __future__ import annotations

import json
import logging

import pytest

from hermes_finance import access, auth, cli, config, db, prefs, web
from hermes_finance.web import App

TS_HOST = "box.tail0000.ts.net"
PUBLIC_URL = f"https://{TS_HOST}"
USER = "owner@example.com"
LOCAL = {"Host": "127.0.0.1:8765"}
TAILNET = {"Host": TS_HOST, "Tailscale-User-Login": USER, "X-Forwarded-For": "100.64.0.7", "X-Forwarded-Proto": "https"}
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def call(app, method, path, headers, body=None):
    status, ctype, raw = app.handle(method, path, headers, json.dumps(body).encode() if body is not None else b"")
    return status, (json.loads(raw) if ctype.startswith("application/json") else raw.decode())


# --- the one-time migration ----------------------------------------------------------------------------------------

def test_an_install_started_with_public_urls_becomes_the_proxy_mode_with_its_logins(conn):
    assert access.migrate(conn, [PUBLIC_URL], ["Owner@Example.com"]) == "proxy"
    assert prefs.get_many(conn, ["access.mode", "access.allowed_identities", "access.public_urls"]) == {
        "access.mode": "proxy", "access.allowed_identities": [USER], "access.public_urls": [PUBLIC_URL]}
    # one time: a later start with other flags changes nothing saved (the flags still count, on top)
    assert access.migrate(conn, ["https://other.ts.net"], ["someone@else.example"]) is None
    assert prefs.get(conn, "access.allowed_identities") == [USER]
    acc = access.load(conn, ["https://other.ts.net"], ["someone@else.example"])
    assert acc.identities == {USER, "someone@else.example"} and acc.mode == "proxy"


def test_a_first_start_without_allow_user_is_seeded_by_the_next_that_has_one(conn):
    assert access.migrate(conn, [PUBLIC_URL], []) == "proxy"
    assert prefs.get(conn, "access.allowed_identities") == []
    assert access.migrate(conn, [PUBLIC_URL], [USER]) is None
    assert prefs.get(conn, "access.allowed_identities") == [USER]


def test_an_identity_allowed_before_the_first_start_survives_the_migration(conn):
    # the upgrade path the refusal message recommends: `finance access allow <login>`, then the unchanged
    # `finance serve --public-url ...` line. The first start must keep that identity, not overwrite it with [].
    prefs.save(conn, {"access.allowed_identities": [USER]}, allowed=["access.allowed_identities"])
    assert prefs.get(conn, "access.mode") is None
    assert access.migrate(conn, [PUBLIC_URL], []) == "proxy"
    assert prefs.get(conn, "access.allowed_identities") == [USER]
    assert access.startup_problems(access.load(conn, [PUBLIC_URL], []), "127.0.0.1", False) == []


def test_an_install_without_public_urls_is_this_computer_only(conn):
    assert access.migrate(conn, [], []) == "local"
    assert access.load(conn).mode == "local"


def test_identities_are_masked_everywhere_the_page_sees_them(conn):
    access.migrate(conn, [PUBLIC_URL], [USER])
    s = access.summary(conn, access.load(conn), "127.0.0.1", 8765)
    assert s["identities"] == [{"id": access.identity_id(USER), "masked": "ow•••@example.com"}]
    assert USER not in json.dumps(s)


# --- refusing to start ------------------------------------------------------------------------------------------------

@pytest.fixture
def no_run(monkeypatch):
    """The server is never actually started: make_server records the call instead."""
    started = []

    class Fake:
        server_address = ("127.0.0.1", 8799)

        def serve_forever(self):
            started.append(True)

        def server_close(self):
            pass

    monkeypatch.setattr(web, "make_server", lambda app, host, port: (setattr(app, "port", 8799), Fake())[1])
    return started


def test_serve_refuses_a_proxy_mode_with_no_identity_and_logs_it(data_dir, cli_client, no_run, capsys, caplog):
    caplog.set_level(logging.ERROR)
    assert cli.main(["serve", "--port", "8799", "--public-url", PUBLIC_URL]) == 2
    err = capsys.readouterr().err
    assert "no allowed identity" in err and "--allow-user" in err and not no_run
    assert "refused to start" in caplog.text
    # the next start with the login works (and saves it)
    assert cli.main(["serve", "--port", "8799", "--public-url", PUBLIC_URL, "--allow-user", USER]) == 0
    out = capsys.readouterr().out
    assert no_run == [True] and "ow•••@example.com" in out and USER not in out


def test_serve_refuses_public_urls_in_this_computer_only(data_dir, cli_client, no_run, capsys):
    conn = db.connect()
    access.migrate(conn, [], [])                       # a mode was chosen: this computer only
    conn.close()
    assert cli.main(["serve", "--port", "8799", "--public-url", PUBLIC_URL, "--allow-user", USER]) == 2
    assert "This computer only" in capsys.readouterr().err and not no_run


@pytest.mark.parametrize("mode", ["local", "proxy"])
def test_serve_refuses_a_non_loopback_bind_without_the_built_in_login(data_dir, cli_client, no_run, capsys, mode):
    conn = db.connect()
    prefs.save(conn, {"access.mode": mode, "access.allowed_identities": [USER]}, allowed=list(prefs.SPEC))
    conn.close()
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "8799"]) == 2
    err = capsys.readouterr().err
    assert "refusing to listen on 0.0.0.0" in err and not no_run
    assert ("tailscale serve" in err) if mode == "local" else ("trusts the Tailscale-User-Login header" in err)


def test_serve_with_the_built_in_login_set_up_may_bind_any_address(data_dir, cli_client, no_run, capsys, monkeypatch):
    conn = db.connect()
    prefs.save(conn, {"access.mode": "builtin"}, allowed=["access.mode"])
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "8799"]) == 2          # not set up yet: refused
    assert "isn't finished" in capsys.readouterr().err
    conn.execute("INSERT INTO auth_users (username, password_hash, totp_secret, created_at, password_changed_at) "
                 "VALUES ('owner', 'x', 'y', 'z', 'z')")
    conn.commit()
    conn.close()
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "8799"]) == 0 and no_run == [True]
    # and make_server itself agrees
    app = App(config.db_path(), lambda: None, "0.0.0.0", 0)
    assert app.may_bind("0.0.0.0") and App(config.db_path(), lambda: None).may_bind("127.0.0.1")


def test_serve_starts_without_plaid_keys_for_first_run_setup(tmp_path, monkeypatch, no_run, capsys):
    monkeypatch.setenv("FINANCE_DATA_DIR", str(tmp_path / "data"))
    assert cli.main(["serve", "--port", "8799"]) == 0 and no_run == [True]
    assert "no Plaid keys yet" in capsys.readouterr().out


# --- this computer only --------------------------------------------------------------------------------------------

def test_this_computer_only_refuses_proxied_and_foreign_requests_and_says_why_in_the_log(conn, caplog, monkeypatch):
    caplog.set_level(logging.ERROR)
    monkeypatch.setattr(access, "_last_refusal", [0.0])
    access.migrate(conn, [], [])
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    assert call(app, "GET", "/api/status", LOCAL)[0] == 200
    assert call(app, "GET", "/api/status", {**LOCAL, "X-Forwarded-For": "100.64.0.7"}) == (403, {"error": "forbidden host"})
    assert call(app, "GET", "/api/status", TAILNET) == (403, {"error": "forbidden host"})
    assert call(app, "GET", "/api/status", {"Host": "evil.example"}) == (403, {"error": "forbidden host"})
    assert "This computer only" in caplog.text


# --- behind your proxy login -----------------------------------------------------------------------------------------

def test_the_trusted_header_is_a_setting(conn):
    access.migrate(conn, [PUBLIC_URL], [USER])
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    assert call(app, "GET", "/api/status", TAILNET)[0] == 200
    access.set_proxy(conn, {"proxy_header": "Remote-User"})
    assert call(app, "GET", "/api/status", TAILNET)[0] == 403             # Tailscale's header no longer counts
    remote = {"Host": TS_HOST, "Remote-User": USER, "X-Forwarded-For": "100.64.0.7"}
    assert call(app, "GET", "/api/status", remote)[0] == 200
    s, body = call(app, "GET", "/api/status", {**remote, "Remote-User": ""})
    assert s == 403 and "Remote-User header is missing" in body["error"]
    # and on a localhost Host it's a proxy header like the others: refused
    assert call(app, "GET", "/api/status", {**LOCAL, "Remote-User": USER})[0] == 403
    with pytest.raises(access.AccessError):
        access.set_proxy(conn, {"proxy_header": "not a header!"})


def test_the_last_proxied_request_is_shown_masked(conn, monkeypatch):
    monkeypatch.setattr(access, "_last_proxy", {})
    access.migrate(conn, [PUBLIC_URL], [USER])
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    call(app, "GET", "/api/status", TAILNET)
    last = access.summary(conn, access.load(conn), "127.0.0.1", 8765)["last_proxy"]
    assert last["via"] == "Tailscale" and last["masked"] == "ow•••@example.com" and last["at"]


def test_choosing_the_proxy_mode_needs_an_identity_and_the_last_one_stays(conn):
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    h = {**LOCAL, "Content-Type": "application/json"}
    s, e = call(app, "POST", "/api/access", h, {"mode": "proxy"})
    assert s == 409 and e["field"] == "identity"
    assert call(app, "POST", "/api/access/identities", h, {"add": "Owner@Example.com"})[0] == 200
    s, a = call(app, "POST", "/api/access", h, {"mode": "proxy"})
    assert s == 200 and a["mode"] == "proxy" and a["identities"][0]["masked"] == "ow•••@example.com"
    s, e = call(app, "POST", "/api/access/identities", h, {"remove": a["identities"][0]["id"]})
    assert s == 409 and "last allowed identity" in e["error"]
    s, e = call(app, "POST", "/api/access", h, {"mode": "builtin"})
    assert s == 409 and "Set up the built-in login first" in e["error"]
    assert call(app, "POST", "/api/access", h, {"mode": "local"})[0] == 200


def test_finance_access_cli(data_dir, capsys):
    assert cli.main(["access", "allow", USER]) == 0
    assert cli.main(["access", "mode", "proxy"]) == 0
    out = capsys.readouterr().out
    assert "Behind your proxy login" in out and "ow•••@example.com" in out and USER not in out
    assert cli.main(["access", "mode", "builtin"]) == 2
    assert "Set up the built-in login first" in capsys.readouterr().err
    conn = db.connect()
    conn.execute("INSERT INTO auth_users (username, password_hash, totp_secret, created_at, password_changed_at) "
                 "VALUES ('owner', 'x', 'y', 'z', 'z')")
    conn.commit()
    prefs.save(conn, {"access.mode": "builtin"}, allowed=["access.mode"])
    conn.close()
    assert cli.main(["access", "reset-login"]) == 0
    out = capsys.readouterr().out
    assert "removed" in out and "This computer only" in out
    conn = db.connect()
    assert not auth.configured(conn) and prefs.get(conn, "access.mode") == "local"


# --- MCP tokens ------------------------------------------------------------------------------------------------------

@pytest.fixture
def token(conn):
    return auth.mcp_token_create(conn, "Claude Desktop")


def test_a_token_is_shown_once_and_stored_hashed(conn, token):
    assert token["token"].startswith("hfm_") and len(token["token"]) >= 4 + 43
    row = conn.execute("SELECT * FROM mcp_tokens").fetchone()
    assert row["token_hash"] == auth.sha256(token["token"]) and token["token"] not in json.dumps(dict(row))
    listed = auth.mcp_tokens(conn)
    assert listed == [{"id": token["id"], "name": "Claude Desktop", "masked": f"hfm_••••{token['token'][-4:]}",
                       "created_at": row["created_at"], "last_used_at": None}]


def test_a_token_opens_mcp_through_the_proxy_without_a_browser_login(conn, token):
    access.migrate(conn, [PUBLIC_URL], [USER])
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    agent = {"Host": TS_HOST, "X-Forwarded-For": "100.64.0.7", **MCP_HEADERS}
    bearer = {**agent, "Authorization": f"Bearer {token['token']}"}
    assert call(app, "POST", "/mcp", bearer, PING)[0] not in (401, 403)             # valid: through to the MCP server
    assert conn.execute("SELECT last_used_at FROM mcp_tokens").fetchone()[0]
    assert call(app, "POST", "/mcp", agent, PING)[0] == 403                          # missing
    assert call(app, "POST", "/mcp", {**agent, "Authorization": "Bearer hfm_wrong"}, PING)[0] == 403   # wrong
    assert call(app, "POST", "/mcp", {**agent, "Authorization": f"Basic {token['token']}"}, PING)[0] == 403
    # never on /api/*: the token is for agents on /mcp only
    assert call(app, "GET", "/api/overview", bearer)[0] == 403
    auth.mcp_token_revoke(conn, token["id"])
    assert call(app, "POST", "/mcp", bearer, PING)[0] == 403                         # revoked


def test_tokens_with_the_built_in_login(conn, token):
    prefs.save(conn, {"access.mode": "builtin"}, allowed=["access.mode"])
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    bearer = {**LOCAL, **MCP_HEADERS, "Authorization": f"Bearer {token['token']}"}
    assert call(app, "POST", "/mcp", bearer, PING)[0] not in (401, 403)
    assert call(app, "POST", "/mcp", {**LOCAL, **MCP_HEADERS}, PING)[0] == 401
    assert call(app, "POST", "/mcp", {**LOCAL, **MCP_HEADERS, "Authorization": "Bearer hfm_x"}, PING)[0] == 401
    assert call(app, "GET", "/api/overview", bearer)[0] == 401                       # not a session
    auth.mcp_token_revoke(conn, token["id"])
    assert call(app, "POST", "/mcp", bearer, PING)[0] == 401


def test_this_computer_only_keeps_mcp_open_on_localhost(conn):
    access.migrate(conn, [], [])
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    assert call(app, "POST", "/mcp", {**LOCAL, **MCP_HEADERS}, PING)[0] not in (401, 403)


def test_token_routes(conn):
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    h = {**LOCAL, "Content-Type": "application/json"}
    s, t = call(app, "POST", "/api/mcp/tokens", h, {"name": "Cursor"})
    assert s == 200 and t["token"].startswith("hfm_")
    s, lst = call(app, "GET", "/api/mcp/tokens", LOCAL)
    assert [x["name"] for x in lst["tokens"]] == ["Cursor"] and t["token"] not in json.dumps(lst)
    assert call(app, "POST", "/api/mcp/tokens", h, {"name": "  "})[0] == 400
    assert call(app, "POST", "/api/mcp/tokens/revoke", h, {"id": t["id"]})[1]["tokens"] == []
    assert call(app, "POST", "/api/mcp/tokens/revoke", h, {"id": t["id"]})[0] == 404


def test_the_mcp_switch_turns_mcp_off(conn, data_dir, capsys):
    app = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    prefs.save(conn, {"mcp.enabled": False}, allowed=["mcp.enabled"])
    s, e = call(app, "POST", "/mcp", {**LOCAL, **MCP_HEADERS}, PING)
    assert s == 404 and "switched off" in e["error"] and app._mcp_bridge is None
    assert cli.main(["mcp"]) == 2 and "switched off" in capsys.readouterr().err


# --- proxy peers -----------------------------------------------------------------------------------------------------

def _call_from(app, method, path, headers, client_ip, body=None):
    """Drive App.handle with an explicit TCP client IP so proxy-peer checks can be exercised without sockets."""
    raw_body = json.dumps(body).encode() if body is not None else b""
    status, ctype, raw = app.handle(method, path, headers, raw_body, client_ip=client_ip)
    return status, (json.loads(raw) if ctype.startswith("application/json") else raw.decode())


def test_proxy_peer_enables_network_bind(conn):
    """Proxy mode may bind 0.0.0.0 only after a trusted peer is added, while loopback is always allowed."""
    access.migrate(conn, [PUBLIC_URL], [USER])
    app = App(config.db_path(), lambda: None, "0.0.0.0", 8765)
    acc = access.load(conn)
    problems = access.startup_problems(acc, "0.0.0.0", False)
    assert len(problems) == 1 and "finance access peer" in problems[0] and "127.0.0.1" in problems[0]
    assert access.startup_problems(acc, "127.0.0.1", False) == []
    assert app.may_bind("127.0.0.1") is True
    assert app.may_bind("0.0.0.0") is False

    access.add_peer(conn, "192.168.101.9")
    acc = access.load(conn)
    assert access.startup_problems(acc, "0.0.0.0", False) == []
    assert app.may_bind("0.0.0.0") is True
    assert app.may_bind("127.0.0.1") is True
    assert access.summary(conn, acc, "0.0.0.0", 8765)["peers"] == ["192.168.101.9/32"]


def test_proxy_peer_gate_allows_peer_and_loopback_and_blocks_foreign_and_spoofed_xff(conn):
    """Requests on a public Host pass only from a named peer or loopback, ignoring forged X-Forwarded-For."""
    access.migrate(conn, [PUBLIC_URL], [USER])
    access.set_proxy(conn, {"proxy_header": "Remote-User", "peers": ["192.168.101.9"]})
    app = App(config.db_path(), lambda: None, "0.0.0.0", 8765)
    headers = {"Host": TS_HOST, "Remote-User": USER}

    assert _call_from(app, "GET", "/api/status", headers, "192.168.101.9")[0] == 200
    assert _call_from(app, "GET", "/api/status", headers, "::ffff:192.168.101.9")[0] == 200

    status, body = _call_from(app, "GET", "/api/status", headers, "192.168.101.50")
    assert status == 403 and "not from your proxy" in body["error"]

    forged = {**headers, "X-Forwarded-For": "192.168.101.9"}
    status, body = _call_from(app, "GET", "/api/status", forged, "192.168.101.50")
    assert status == 403 and "not from your proxy" in body["error"]

    # Missing TCP peer fails closed even with a forged X-Forwarded-For header
    status, body = _call_from(app, "GET", "/api/status", forged, None)
    assert status == 403 and "not from your proxy" in body["error"]

    # Loopback works both directly and as a local proxy (e.g. Tailscale Serve) that sets X-Forwarded-For
    assert _call_from(app, "GET", "/api/status", headers, "127.0.0.1")[0] == 200
    assert _call_from(app, "GET", "/api/status", {**headers, "X-Forwarded-For": "100.64.0.7"}, "127.0.0.1")[0] == 200
    assert _call_from(app, "GET", "/api/status", headers, "::ffff:127.0.0.1")[0] == 200


def test_network_bind_blocks_localhost_host_spoof_and_fails_closed_when_unpeered(conn):
    """A remote caller on a 0.0.0.0 bind cannot bypass proxy auth by sending a localhost Host, and removing the last
    peer at runtime fails closed rather than opening the port to the network."""
    access.migrate(conn, [PUBLIC_URL], [USER])
    access.set_proxy(conn, {"proxy_header": "Remote-User", "peers": ["192.168.101.9"]})
    app = App(config.db_path(), lambda: None, "0.0.0.0", 8765)

    for spoof_host in ("127.0.0.1:8765", "localhost:8765", "0.0.0.0:8765"):
        for remote in ("192.168.101.50", "192.168.101.9"):
            status, body = _call_from(app, "GET", "/api/status", {"Host": spoof_host}, remote)
            assert status == 403 and body == {"error": "forbidden host"}

    # A real loopback caller on the same machine still gets localhost access
    assert _call_from(app, "GET", "/api/status", LOCAL, "127.0.0.1")[0] == 200

    # Removing the last peer while the server is bound to 0.0.0.0 fails closed for network callers
    access.remove_peer(conn, "192.168.101.9")
    headers = {"Host": TS_HOST, "Remote-User": USER}
    status, body = _call_from(app, "GET", "/api/status", headers, "192.168.101.9")
    assert status == 403 and "not from your proxy" in body["error"]
    assert _call_from(app, "GET", "/api/status", headers, "127.0.0.1")[0] == 200


def test_a_network_bind_never_gives_a_lan_caller_the_localhost_path(conn):
    """In local mode on a network bind, LAN callers cannot use either the bound Host or localhost Host."""
    prefs.save(conn, {"access.mode": "local"}, allowed=["access.mode"])
    app = App(config.db_path(), lambda: None, "192.168.1.10", 8765)
    for host in ("192.168.1.10:8765", "127.0.0.1:8765"):
        assert _call_from(app, "GET", "/api/status", {"Host": host}, "192.168.1.50")[0] == 403
    assert _call_from(app, "GET", "/api/status", {"Host": "127.0.0.1:8765"}, "127.0.0.1")[0] == 200


def test_builtin_mode_counts_only_a_loopback_client_as_plain_local(conn):
    """In built-in login mode on a network bind, a LAN client does not get plain-local setup or non-Secure cookies."""
    prefs.save(conn, {"access.mode": "builtin"}, allowed=["access.mode"])
    app = App(config.db_path(), lambda: None, "192.168.1.10", 8765)
    lan_state = _call_from(app, "GET", "/api/auth/state", {"Host": "192.168.1.10:8765"}, "192.168.1.50")[1]
    assert lan_state["https"] is True and lan_state["setup_allowed"] is False
    local_state = _call_from(app, "GET", "/api/auth/state", {"Host": "127.0.0.1:8765"}, "127.0.0.1")[1]
    assert local_state["https"] is False and local_state["setup_allowed"] is True


def test_proxy_peer_with_disallowed_identity_is_refused(conn):
    """A request from a trusted proxy peer still fails with 403 when its identity is not on the allowed list."""
    access.migrate(conn, [PUBLIC_URL], [USER])
    access.set_proxy(conn, {"proxy_header": "Remote-User", "peers": ["192.168.101.9"]})
    app = App(config.db_path(), lambda: None, "0.0.0.0", 8765)
    headers = {"Host": TS_HOST, "Remote-User": "intruder@example.com"}

    status, body = _call_from(app, "GET", "/api/status", headers, "192.168.101.9")
    assert status == 403 and "not allowed to use this page" in body["error"]


def test_proxy_peer_validation_dedupe_and_removal(conn, caplog):
    """Peer helpers validate input, reject zero-prefix and host-bits CIDRs, normalize IPv4-mapped peers, collapse
    duplicates, enforce MAX_LIST, reject unknown removals, and tolerate corrupt saved rows on load and edits."""
    for bad in ("not-an-ip", "0.0.0.0/0", "::/0", "::ffff:0.0.0.0/96", "192.168.101.9/0", "192.168.101.9/24"):
        with pytest.raises(access.AccessError) as exc:
            access.add_peer(conn, bad)
        assert exc.value.field == "peer", bad

    with pytest.raises(access.AccessError) as exc:
        access.set_proxy(conn, {"peers": "192.168.101.9"})
    assert exc.value.field == "peers"

    access.add_peer(conn, "192.168.101.9")
    access.add_peer(conn, "192.168.101.9/32")
    access.add_peer(conn, "::ffff:192.168.101.9")
    access.add_peer(conn, " 192.168.101.9 ")
    assert prefs.get(conn, "access.proxy_peers") == ["192.168.101.9/32"]

    access.set_proxy(conn, {"peers": ["192.168.101.9", "192.168.101.9/32", "10.0.0.0/24"]})
    assert prefs.get(conn, "access.proxy_peers") == ["192.168.101.9/32", "10.0.0.0/24"]

    with pytest.raises(access.AccessError) as exc:
        access.remove_peer(conn, "192.168.101.99")
    assert exc.value.status == 404 and exc.value.field == "peer"

    access.remove_peer(conn, "192.168.101.9")
    assert prefs.get(conn, "access.proxy_peers") == ["10.0.0.0/24"]

    # peer_allows refuses None and unparseable values and supports CIDR ranges
    acc = access.load(conn)
    assert access.peer_allows(acc, None) is False
    assert access.peer_allows(acc, "not-an-ip") is False
    assert access.peer_allows(acc, "10.0.0.42") is True
    assert access.peer_allows(acc, "10.0.1.1") is False

    # MAX_LIST is enforced when adding peers
    access.set_proxy(conn, {"peers": [f"10.0.0.{i}" for i in range(prefs.MAX_LIST)]})
    with pytest.raises(access.AccessError) as exc:
        access.add_peer(conn, "10.0.1.1")
    assert exc.value.field == "peer"

    # load(), add_peer(), and remove_peer() all skip corrupt saved entries without losing valid peers
    caplog.set_level(logging.WARNING)
    conn.execute("UPDATE settings SET value = ? WHERE key = 'access.proxy_peers'",
                 (json.dumps(["bad-entry", "0.0.0.0/0", "192.168.101.9/32"]),))
    conn.commit()
    loaded = access.load(conn)
    assert [str(p) for p in loaded.peers] == ["192.168.101.9/32"]
    assert "ignoring unparseable proxy peer" in caplog.text

    access.add_peer(conn, "10.0.0.0/24")
    assert prefs.get(conn, "access.proxy_peers") == ["192.168.101.9/32", "10.0.0.0/24"]

    conn.execute("UPDATE settings SET value = ? WHERE key = 'access.proxy_peers'",
                 (json.dumps(["bad-entry", "192.168.101.9/32", "10.0.0.0/24"]),))
    conn.commit()
    access.remove_peer(conn, "192.168.101.9")
    assert prefs.get(conn, "access.proxy_peers") == ["10.0.0.0/24"]

    caplog.clear()
    conn.execute("UPDATE settings SET value = 'not-json' WHERE key = 'access.proxy_peers'")
    conn.commit()
    assert access.load(conn).peers == ()
    assert "ignoring unparseable access.proxy_peers row" in caplog.text


def test_a_refused_peer_says_what_is_wrong(conn):
    """The peer refusals name the value and the reason: a typo with host bits, or a catch-all prefix."""
    with pytest.raises(access.AccessError) as exc:
        access.add_peer(conn, "192.168.101.9/24")
    message = str(exc.value)
    assert "192.168.101.9/24" in message and "host bits" in message
    assert "name one address (192.168.101.9)" in message

    with pytest.raises(access.AccessError) as exc:
        access.add_peer(conn, "0.0.0.0/0")
    message = str(exc.value)
    assert "0.0.0.0/0" in message and "can't be every address" in message
    assert "That isn't an IP address or CIDR network" not in message

    with pytest.raises(access.AccessError) as exc:
        access.remove_peer(conn, "192.168.101.9/24")
    assert "192.168.101.9/24" in str(exc.value) and "host bits" in str(exc.value)


def test_a_blank_peer_is_quoted_in_the_refusal(conn):
    """A blank, whitespace-only or non-printing peer is shown quoted, so the refusal names exactly what was sent."""
    for blank in ("", "   ", "\t\n"):
        for refuse in (access.add_peer, access.remove_peer):
            with pytest.raises(access.AccessError) as exc:
                refuse(conn, blank)
            message = str(exc.value)
            assert f"Proxy peer {blank!r}:" in message, (refuse.__name__, blank)
            assert "must be an IP address or CIDR network" in message

    # A normal-looking value is quoted the same way, so the format does not depend on the value
    with pytest.raises(access.AccessError) as exc:
        access.add_peer(conn, "192.168.101.9/24")
    assert "Proxy peer '192.168.101.9/24':" in str(exc.value)


def test_finance_access_peer_refuses_a_blank_address_by_name(data_dir, capsys):
    """`finance access peer ""` prints the submitted value quoted instead of `Proxy peer : ...`."""
    assert cli.main(["access", "peer", ""]) == 2
    assert "error: Proxy peer '': must be an IP address or CIDR network" in capsys.readouterr().err

    assert cli.main(["access", "unpeer", "   "]) == 2
    assert "error: Proxy peer '   ': must be an IP address or CIDR network" in capsys.readouterr().err


def test_finance_access_peer_cli(data_dir, capsys):
    """CLI `finance access peer` prints normalized /32, rejects junk with exit 2, and `unpeer` prints none."""
    assert cli.main(["access", "peer", "192.168.101.9"]) == 0
    out = capsys.readouterr().out
    assert "192.168.101.9/32" in out

    assert cli.main(["access", "peer", "not-an-ip"]) == 2
    assert "error:" in capsys.readouterr().err

    assert cli.main(["access", "unpeer", "192.168.101.9"]) == 0
    out = capsys.readouterr().out
    assert "none (this computer only)" in out
