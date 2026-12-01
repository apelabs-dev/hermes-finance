"""Plaid Link flows: new-Item link token, exchange (one login per Item), update-mode reconnect.

Slot safety (Plaid Trial = 10 Items for the life of the account):
  * new link tokens are refused once 10 Items have been exchanged (removed ones still count);
  * each *login* is its own Item: a second, different login at a bank that is already connected is stored normally;
  * linking the *same* login again is undone: Link's accounts (mask, name, subtype) are compared with every live Item at
    that bank, and on a match the new Item is removed at Plaid and never stored (Plaid created it already, so the attempt
    still uses a slot, and the page says so);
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

_exchange_lock = threading.Lock()  # serialize exchanges: a double-click must not race the guard


class LinkRefused(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _record_attempt(conn, outcome, inst_id, inst_name, item_id=None, error=None) -> None:
    with conn:
        conn.execute(
            """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, error)
               VALUES (?,?,?,?,?,?)""", (now(), inst_id, inst_name, outcome, item_id, error))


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


def _clean(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def live_accounts(conn: sqlite3.Connection, institution_id: str) -> list[sqlite3.Row]:
    """The accounts of every connected (non-removed) Item at one institution: what a new link is compared with."""
    return conn.execute(
        """SELECT a.mask, a.name, a.subtype FROM accounts a JOIN items i ON i.item_id = a.item_id
           WHERE i.institution_id=? AND i.removed_at IS NULL""", (institution_id,)).fetchall()


def same_login(metadata_accounts: list[dict], live: list[sqlite3.Row]) -> bool:
    """True when an account Link just saw is already connected at this bank: same mask and, where Link sent them, the
    same name and subtype. That is the same login re-linked (a different login has its own account numbers), and it
    must not become a second Item: the accounts would start counting twice."""
    for meta in metadata_accounts:
        if not isinstance(meta, dict):
            continue
        mask = str(meta.get("mask") or "").strip()
        if not mask:
            continue
        name, subtype = _clean(meta.get("name")), _clean(meta.get("subtype"))
        for a in live:
            if mask != str(a["mask"] or "").strip():
                continue
            if name and name != _clean(a["name"]):
                continue
            if subtype and subtype != _clean(a["subtype"]):
                continue
            return True
    return False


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
        raise LinkRefused(f"All {config.SLOT_LIMIT} Plaid Trial slots are used ({used}/{config.SLOT_LIMIT}); "
                          "a new bank cannot be connected. Use Reconnect for existing banks.")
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


def _remove_duplicate(conn: sqlite3.Connection, client: PlaidClient, inst_id: str, inst_name: str | None,
                      item_id: str, access_token: str) -> None:
    """Undo a link that turned out to be the same login again, then refuse.

    Plaid creates the Item when the login finishes, before this code runs, so exchanging and removing is the only way to
    leave no orphan behind. The Item is never stored as a connection; the attempt still counts as a used Plaid slot.
    """
    remove_error = None
    try:
        client.item_remove(access_token)
    except Exception as e:   # noqa: BLE001 - the token must not be lost while the Item still exists at Plaid
        remove_error = getattr(e, "error_code", None) or type(e).__name__
        log.warning("could not remove duplicate item %s at Plaid: %s", item_id, remove_error)
        try:  # keep the token for a leftover Item someone has to remove by hand
            backup_token({"item_id": item_id, "access_token": access_token, "institution_id": inst_id,
                          "institution_name": inst_name, "created_at": now()})
        except OSError as be:
            log.error("token backup write failed for a duplicate: %s", be)
    _record_attempt(conn, "duplicate_removed", inst_id, inst_name, item_id, error=remove_error)
    message = (f"{inst_name or inst_id} is already connected — this login's accounts match an existing connection, "
               f"so the link was not added. To fix a broken connection, use Reconnect instead.")
    if remove_error:
        message += f" Removing it from Plaid failed ({remove_error}); its token is in the token backup file."
    else:
        message += " The attempt used one Plaid connection slot."
    raise LinkRefused(message)


def exchange(conn: sqlite3.Connection, client: PlaidClient, public_token: str, metadata: dict | None) -> dict:
    """Exchange -> duplicate check by accounts -> backup token -> store Item -> initial sync.

    A bank may hold several logins, so the institution alone cannot say "already connected": Link's accounts decide.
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
        live = live_accounts(conn, inst_id)

        try:
            resp = client.item_public_token_exchange(public_token)
        except PlaidError as e:
            _record_attempt(conn, "error", inst_id, inst_name, error=e.error_code)
            raise
        access_token, item_id = resp["access_token"], resp["item_id"]
        if same_login(accounts, live):
            _remove_duplicate(conn, client, inst_id, inst_name, item_id, access_token)
        created = now()
        backup_error = None
        try:
            backup_token({"item_id": item_id, "access_token": access_token, "institution_id": inst_id,
                          "institution_name": inst_name, "created_at": created})
        except OSError as e:  # still store it in the DB below; losing the token would waste a slot
            backup_error = e
            log.error("token backup write failed: %s", e)
        with conn:
            conn.execute(
                """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, created_at)
                   VALUES (?,?,?,?, 'active', ?)""", (item_id, inst_id, inst_name, access_token, created))
        _record_attempt(conn, "exchanged", inst_id, inst_name, item_id)
        log.info("exchanged new item %s (%s)", item_id, inst_name)

    item = conn.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
    result = sync_item(conn, client, item)
    classify.apply(conn)
    try:  # the bank's logo (free lookup, then its own site icon once): never fails the connection
        logos.refresh_institution(conn, client, inst_id)
    except Exception as e:
        log.warning("logo lookup failed for %s: %s", inst_id, e)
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
