"""Plaid Link flows: new-Item link token, exchange (one login per Item), update-mode reconnect.

Slot safety (Plaid Trial = 10 Items for the life of the account):
  * new link tokens are refused once 10 Items have been exchanged (removed ones still count);
  * each *login* is its own Item: a second, different login at a bank that is already connected is stored normally;
  * a suspected duplicate is never exchanged: Link's accounts (mask, name, subtype) are compared with the accounts of
    every live Item at that bank (and with the accounts Link reported for Items that have not synced yet), and an
    overlap asks the owner first — 409 possible_same_login, nothing sent to Plaid's token exchange;
  * "Connect anyway" re-posts the same public token with confirm_overlap=true: an overlap is ambiguous (two logins can
    share a joint account), so the owner decides, and only then is the Item stored;
  * Reconnect uses update mode (link token with access_token) and never calls exchange;
  * demo mode (first-run "Try demo", TASK-18) only ever talks to Plaid Sandbox: with a client for any other
    environment, no link token is made and nothing is exchanged, so no Production Item can appear.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading

from . import classify, config, logos, prefs
from .db import now, slots_used
from .plaid import PlaidClient, PlaidError
from .sync import sync_item

log = logging.getLogger(__name__)

_exchange_lock = threading.Lock()  # serialize exchanges: a double-click must not race the comparison

MAX_REPORTED_ACCOUNTS = 100        # browser-posted metadata is untrusted: keep the stored copy small
MAX_TEXT = 120


class LinkRefused(Exception):
    def __init__(self, message: str, status: int = 409, code: str | None = None,
                 extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = dict(extra or {})


def _insert_attempt(conn, outcome, inst_id, inst_name, item_id=None, error=None, accounts=None) -> None:
    """One link_attempts row on the caller's transaction (the exchange path writes it with the Item, atomically)."""
    conn.execute(
        """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, error, accounts)
           VALUES (?,?,?,?,?,?,?)""",
        (now(), inst_id, inst_name, outcome, item_id, error,
         json.dumps(accounts) if accounts is not None else None))


def _record_attempt(conn, outcome, inst_id, inst_name, item_id=None, error=None, accounts=None) -> None:
    with conn:
        _insert_attempt(conn, outcome, inst_id, inst_name, item_id, error, accounts)


def backup_token(record: dict) -> None:
    """Append-only, fsync'd, 0600. Written before anything else touches the new token."""
    path = config.token_backup_path()
    config.ensure_data_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _text(value) -> str:
    """A metadata string as stored: trimmed, bounded, and only ever a string (browser-posted metadata is untrusted)."""
    return value.strip()[:MAX_TEXT] if isinstance(value, str) else ""


def live_accounts(conn: sqlite3.Connection, institution_id: str) -> list[sqlite3.Row]:
    """The accounts of every connected (non-removed) Item at one institution: what a new link is compared with."""
    return conn.execute(
        """SELECT a.item_id, a.mask, a.name, a.subtype FROM accounts a JOIN items i ON i.item_id = a.item_id
           WHERE i.institution_id=? AND i.removed_at IS NULL""", (institution_id,)).fetchall()


def link_accounts(metadata_accounts: list[dict]) -> list[dict]:
    """The accounts Link reported, reduced to what tells one login from another: name, mask and subtype. No ids."""
    out: list[dict] = []
    for meta in metadata_accounts or []:
        if not isinstance(meta, dict):
            continue
        out.append({"name": _text(meta.get("name")), "mask": _text(meta.get("mask")),
                    "subtype": _text(meta.get("subtype"))})
        if len(out) >= MAX_REPORTED_ACCOUNTS:
            break
    return out


def reported_accounts(conn: sqlite3.Connection, institution_id: str) -> list[dict]:
    """What Link reported for Items at this bank: stored on the exchanged attempt inside the exchange lock, so a
    second completion in another tab (or a re-link after a failed first sync) is compared with it too."""
    out: list[dict] = []
    for r in conn.execute(
            """SELECT la.item_id, la.accounts FROM link_attempts la JOIN items i ON i.item_id = la.item_id
               WHERE la.outcome = 'exchanged' AND la.accounts IS NOT NULL
                 AND i.institution_id = ? AND i.removed_at IS NULL""", (institution_id,)):
        try:
            reported = json.loads(r["accounts"])
        except (TypeError, ValueError):
            continue
        if not isinstance(reported, list):
            continue
        for a in reported:
            if isinstance(a, dict):
                out.append({"item_id": r["item_id"], "name": _text(a.get("name")),
                            "mask": _text(a.get("mask")), "subtype": _text(a.get("subtype"))})
    return out


def known_accounts(conn: sqlite3.Connection, institution_id: str) -> list[dict]:
    """Every account a new link at this bank can be compared with: the synced ones and the reported-but-unsynced."""
    out = [{"item_id": a["item_id"], "name": a["name"], "mask": a["mask"], "subtype": a["subtype"]}
           for a in live_accounts(conn, institution_id)]
    out.extend(reported_accounts(conn, institution_id))
    return out


def find_overlap(conn: sqlite3.Connection, reported: list[dict], known: list[dict]) -> tuple[list[dict], list[str]]:
    """-> (the overlapping accounts as display labels, the labels of the connections they already belong to).

    An equal mask is an overlap, not proof of the same login: Plaid documents that masks are not unique, and two
    logins at one bank can both see the same joint account. So this only ever asks the owner (nothing is exchanged,
    removed or revoked on the strength of browser-posted metadata)."""
    from .report import connection_labels   # one source for a connection's display label (report.py)
    labels = connection_labels(conn)
    accounts_out: list[dict] = []
    connections_out: list[str] = []
    for meta in reported:
        mask = str(meta.get("mask") or "").strip()
        if not mask:
            continue
        for a in known:
            if mask != str(a.get("mask") or "").strip():
                continue
            entry = {"name": meta.get("name") or _text(a.get("name")) or "Account", "mask": mask}
            if entry not in accounts_out:
                accounts_out.append(entry)
            label = labels.get(a.get("item_id"))
            if label and label not in connections_out:
                connections_out.append(label)
            break
    return accounts_out, connections_out


def demo_guard(conn: sqlite3.Connection, client: PlaidClient) -> None:
    """Demo mode is Sandbox only: refuse before any Plaid call when the client would reach another environment."""
    if prefs.get(conn, "plaid.demo") and (client.settings.env != "sandbox"
                                          or not client.base_url.startswith("https://sandbox.plaid.com")):
        raise LinkRefused("Demo mode only uses Plaid Sandbox, and the saved keys are for Production. To connect real "
                          "banks, choose \u201cConnect real banks\u201d in Settings \u2192 Connections.", 409)


def new_link_token(conn: sqlite3.Connection, client: PlaidClient) -> dict:
    demo_guard(conn, client)
    used = slots_used(conn)
    if used >= config.SLOT_LIMIT:
        raise LinkRefused(f"All {config.SLOT_LIMIT} Plaid Trial slots are used ({used}/{config.SLOT_LIMIT}, "
                          "estimated); a new bank cannot be connected. Use Reconnect for existing banks.")
    resp = client.link_token_create()
    return {"link_token": resp["link_token"], "expiration": resp.get("expiration")}


def update_link_token(conn: sqlite3.Connection, client: PlaidClient, item_id: str) -> dict:
    item = conn.execute("SELECT access_token FROM items WHERE item_id=? AND removed_at IS NULL",
                        (item_id,)).fetchone()
    if not item:
        raise LinkRefused(f"unknown item {item_id!r}", 404)
    demo_guard(conn, client)
    resp = client.link_token_create_update(item["access_token"])
    return {"link_token": resp["link_token"], "expiration": resp.get("expiration")}


def exchange(conn: sqlite3.Connection, client: PlaidClient, public_token: str, metadata: dict | None,
             confirm_overlap: bool = False) -> dict:
    """Compare Link's accounts -> exchange -> backup token -> store Item -> initial sync.

    A bank may hold several logins, so the institution alone cannot say "already connected": Link's accounts decide.
    The comparison runs before the token exchange, as Plaid asks: a suspected duplicate is never exchanged (the
    public token stays unused), and an overlap is a question for the owner, not a decision.
    """
    inst = (metadata or {}).get("institution") or {}
    inst_id, inst_name = inst.get("institution_id"), inst.get("name")
    accounts = (metadata or {}).get("accounts")
    demo_guard(conn, client)
    with _exchange_lock:
        if not public_token:
            raise LinkRefused("missing public_token", 400)
        if not inst_id:
            _record_attempt(conn, "rejected", None, inst_name, error="no institution_id in Link metadata")
            raise LinkRefused("Link did not report which institution this is, so the duplicate check "
                              "cannot run; refusing to exchange.", 400)
        if not isinstance(accounts, list) or not accounts:
            _record_attempt(conn, "rejected", inst_id, inst_name, error="no accounts in Link metadata")
            raise LinkRefused("Link did not report the accounts of this login, so an existing connection cannot "
                              "be told apart; refusing to exchange.", 400)
        reported = link_accounts(accounts)
        if not reported:
            _record_attempt(conn, "rejected", inst_id, inst_name, error="no usable accounts in Link metadata")
            raise LinkRefused("Link did not report the accounts of this login, so an existing connection cannot "
                              "be told apart; refusing to exchange.", 400)
        overlaps, connections = find_overlap(conn, reported, known_accounts(conn, inst_id))
        if overlaps and confirm_overlap is not True:
            _record_attempt(conn, "possible_same_login", inst_id, inst_name, accounts=reported)
            label = connections[0] if connections else "an existing connection"
            raise LinkRefused(
                f"These accounts are already connected through {label}. If this is a different login "
                f"(e.g. a joint account), connect it anyway; otherwise use Reconnect.",
                409, code="possible_same_login",
                extra={"overlapping": overlaps, "connection_label": label})

        try:
            resp = client.item_public_token_exchange(public_token)
        except PlaidError as e:
            _record_attempt(conn, "error", inst_id, inst_name, error=e.error_code)
            raise
        access_token, item_id = resp["access_token"], resp["item_id"]
        # Provider identity wins: the institution comes from the Item Plaid made, never from browser-posted metadata.
        provider_inst_id = None
        try:
            candidate = (client.item_get(access_token).get("item") or {}).get("institution_id")
            if isinstance(candidate, str) and candidate:
                provider_inst_id = candidate
        except Exception as e:   # a free lookup: its failure must not cost the token (or the slot)
            log.warning("item/get after exchange failed for %s: %s", item_id, e)
        stored_inst_id = provider_inst_id or inst_id
        created = now()
        backup_error = None
        try:
            backup_token({"item_id": item_id, "access_token": access_token, "institution_id": stored_inst_id,
                          "institution_name": inst_name, "created_at": created})
        except OSError as e:  # still store it in the DB below; losing the token would waste a slot
            backup_error = e
            log.error("token backup write failed: %s", e)
        with conn:   # the Item and the accounts Link reported land together (the next link compares with them)
            conn.execute(
                """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, created_at)
                   VALUES (?,?,?,?, 'active', ?)""", (item_id, stored_inst_id, inst_name, access_token, created))
            _insert_attempt(conn, "exchanged", stored_inst_id, inst_name, item_id, accounts=reported)
        log.info("exchanged new item %s (%s)", item_id, inst_name)

    item = conn.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
    result = sync_item(conn, client, item)
    classify.apply(conn)
    try:  # the bank's logo (free lookup, then its own site icon once): never fails the connection
        logos.refresh_institution(conn, client, stored_inst_id)
    except Exception as e:
        log.warning("logo lookup failed for %s: %s", stored_inst_id, e)
    out = {"item_id": item_id, "institution_name": inst_name, "sync": result.summary(), "sync_ok": result.ok}
    if backup_error:
        out["warning"] = "token backup file could not be written; token is stored in the DB only"
    return out


def reconnected(conn: sqlite3.Connection, client: PlaidClient, item_id: str) -> dict:
    """After update-mode Link succeeds: the access_token is unchanged, so just clear + re-sync."""
    item = conn.execute("SELECT * FROM items WHERE item_id=? AND removed_at IS NULL", (item_id,)).fetchone()
    if not item:
        raise LinkRefused(f"unknown item {item_id!r}", 404)
    with conn:
        conn.execute("UPDATE items SET status='active', error_code=NULL, error_message=NULL WHERE item_id=?",
                     (item_id,))
    result = sync_item(conn, client, item)
    classify.apply(conn)
    return {"item_id": item_id, "sync": result.summary(), "sync_ok": result.ok}
