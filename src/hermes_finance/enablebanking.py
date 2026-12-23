"""Enable Banking personal AIS. Only the consent exchange and account reads are exposed."""
import hashlib
import json
import math
import os
import secrets
import stat
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import HTTPServer  # noqa: F401 (ebconnect.py's listener)
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from . import classify, config, db

REDIRECT = "http://127.0.0.1:18765/enablebanking/callback"
CLOSE_TIMEOUT = 10     # seconds in all to close consents: the owner is looking at the result meanwhile


class Error(Exception):
    """A message that is safe to show. `code` names the cases the dashboard has its own words for."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class WrongTransactionsPeriod(Error):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(path, *, body=None, query=None, method=None):
    if os.getenv("HERMES_ENABLEBANKING") == "off":
        raise Error("Enable Banking is disabled.")
    try:
        import jwt
    except ImportError:
        raise Error("Install the enablebanking extra.") from None
    try:
        if config.hermes_credentials():
            kid = config.hermes_value("ENABLE_BANKING_APP_ID")
            pem = config.hermes_value("ENABLE_BANKING_PRIVATE_KEY")
            if not kid or not pem:
                raise Error("Configure the Enable Banking application ID and private key in Hermes.")
            key_data = pem.encode()
        else:
            key = Path(os.environ["ENABLE_BANKING_KEY_FILE"])
            kid = os.environ["ENABLE_BANKING_APP_ID"]
            with key.open("rb") as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode) or mode & 0o077:
                    raise Error("Use an owner-only private key file.")
                key_data = stream.read()
        now = int(time.time())
        token = jwt.encode({"iss": "enablebanking.com", "aud": "api.enablebanking.com",
                            "iat": now, "exp": now + 300}, key_data, algorithm="RS256", headers={"kid": kid})
        url = "https://api.enablebanking.com" + path
        if query:
            url += "?" + urlencode(query)
        req = Request(url, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"}, method=method)
        with build_opener(NoRedirect()).open(req, timeout=CLOSE_TIMEOUT if method == "DELETE" else 30) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise Error("Enable Banking response exceeds the page size limit.")
            return None if method == "DELETE" else json.loads(raw)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise Error(f"Enable Banking refused access (HTTP {exc.code}). Check the app key or renew consent.") from None
        if exc.code in (400, 422) and path.endswith("/transactions"):
            try:
                with exc:
                    detail = json.loads(exc.read(8192))
            except (ValueError, OSError, RecursionError):
                detail = None
            if isinstance(detail, dict) and detail.get("error") == "WRONG_TRANSACTIONS_PERIOD":
                raise WrongTransactionsPeriod("The bank rejected the transaction period.") from None
        raise Error(f"Enable Banking returned HTTP {exc.code}. Check consent and request limits.") from None
    except (KeyError, OSError, ValueError, RecursionError, URLError, jwt.PyJWTError):
        raise Error("Check Enable Banking configuration, connectivity and response format.") from None


def instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise Error("Consent expiry requires a time zone.")
    return parsed


def bank_id(country, name):
    """Our own id for a bank in the directory: its logo's key. Never one of Plaid's ids."""
    return "ins_eb_" + hashlib.sha256(json.dumps([country, name]).encode()).hexdigest()[:24]


def countries():
    """The two-letter countries this Enable Banking application may use."""
    found = request("/application").get("countries")
    out = sorted({c for c in found or [] if isinstance(c, str) and len(c) == 2 and c.isascii() and c.isalpha() and c.isupper()})
    if not out:
        raise Error("This Enable Banking application has no countries. Check it in the Enable Banking control panel.")
    return out


def banks(country):
    """The banks of one country for personal accounts: [{id, name, logo (its address or None)}], by name. A name listed
    twice is left out, because start() can't tell the two apart."""
    if not (isinstance(country, str) and len(country) == 2 and country.isascii() and country.isalpha() and country.isupper()):
        raise Error("Pick a country.", "country")
    rows = request("/aspsps", query={"country": country, "service": "AIS", "psu_type": "personal"})["aspsps"]
    names = [b["name"] for b in rows if b["country"] == country and isinstance(b["name"], str) and b["name"].strip()]
    return sorted(({"id": bank_id(country, b["name"]), "name": b["name"], "logo": b.get("logo")} for b in rows
                   if b["country"] == country and names.count(b["name"]) == 1), key=lambda b: b["name"].casefold())


def start(country, bank, state):
    banks = request("/aspsps", query={"country": country, "service": "AIS", "psu_type": "personal"})["aspsps"]
    match = [b for b in banks if b["country"] == country and b["name"] == bank]
    if len(match) != 1:
        raise Error("Select the bank's exact directory name and country.", "bank")
    seconds = int(match[0]["maximum_consent_validity"])
    until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    result = request("/auth", body={"access": {"valid_until": until.isoformat()},
                     "aspsp": {"name": bank, "country": country}, "psu_type": "personal",
                     "redirect_url": REDIRECT, "state": state})
    url = result["url"]
    try:
        parts = urlsplit(url)
        plain = parts.scheme == "https" and bool(parts.hostname) and "@" not in parts.netloc and "\\" not in url
        parts.port     # a ValueError when it isn't a port
    except ValueError:
        plain = False
    if not plain or not url.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise Error("Invalid authorization URL.")
    return url


def digest(*parts):
    if not all(isinstance(p, str) and p.strip() for p in parts):
        raise Error("Missing stable bank identity.")
    return "ais:" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def connection_for_consent(conn, accounts, renew, new_connection, bank=None):
    # Recover historical primary identities using the existing per-item digest scheme.
    known = {}
    for item, aid in conn.execute("SELECT i.item_id,a.account_id FROM items i LEFT JOIN accounts a "
                                  "ON a.item_id=i.item_id WHERE i.provider='enablebanking'"):
        known.setdefault(item, set()).add(aid)
    matches = [item for item, ids in known.items()
               if any(digest(item, account["identification_hash"]) in ids for account in accounts)]
    if len(matches) > 1:
        raise Error("Accounts match multiple connections. Reconnect one connection at a time, "
                    "selecting only accounts previously authorized together.", "several")
    if matches:
        item = matches[0]
        if new_connection or (renew is not None and renew != item):
            raise Error("Accounts do not match the selected connection intent. Reconnect with "
                        "--renew and the matching item ID from finance status --json.", "accounts")
        return item
    if bank is not None and renew is None:   # the dashboard: a separate bank is the normal case, a second login isn't
        if conn.execute("SELECT 1 FROM items WHERE provider='enablebanking' AND institution_name=? "
                        "AND removed_at IS NULL", (bank,)).fetchone():
            raise Error("This bank is already connected with other accounts.", "second_login")
        new_connection = True
    if renew is not None or (known and not new_connection):
        raise Error("The consent contains only unidentified accounts. Reconnect including a previously linked "
                    "account with its original primary identity. Use --new-connection only for a separate bank.", "accounts")
    return digest(secrets.token_hex(32))


def switches(conn):
    """How often each connection was disconnected or brought back: {item_id: count}. One that isn't here counts as 0."""
    return {r[0]: r[1] for r in conn.execute("SELECT item_id,switches FROM ais_connections")}


def _switched(conn, item):
    conn.execute("INSERT INTO ais_connections(item_id,switches) VALUES(?,1) "
                 "ON CONFLICT(item_id) DO UPDATE SET switches=switches+1", (item,))


def attach(conn, bank, country, session, *, renew=None, new_connection=False, by_bank=False, seen_switches=None):
    """Save one consent and return its item id. by_bank (the dashboard): accounts seen before go back to their
    connection, another bank gets a new one, and unknown accounts at a bank already here are refused. seen_switches: what
    switches() said before the owner went to the bank. A connection with another count now was disconnected or brought
    back since then, and that later decision stands."""
    if (session["aspsp"]["name"], session["aspsp"]["country"]) != (bank, country) or session.get("psu_type") != "personal":
        raise Error("Unexpected institution or account access type.")
    until = session["access"]["valid_until"]
    if not session["accounts"]:
        raise Error("No authorized accounts returned. For restricted production access, link each account "
                    "in the Enable Banking control panel, then authorize again.", "no_accounts")
    if instant(until) <= datetime.now(timezone.utc):
        raise Error("The returned consent has expired. Authorize again.")
    session_id = str(UUID(session["session_id"])) if session.get("session_id") else None
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        item = connection_for_consent(conn, session["accounts"], renew, new_connection,
                                      bank if by_bank else None)
        row = conn.execute("SELECT removed_at FROM items WHERE item_id=?", (item,)).fetchone()
        gone = row is not None and row[0] is not None
        decided_since = switches(conn).get(item, 0) != (seen_switches or {}).get(item, 0)
        if gone and (decided_since or (by_bank and renew is not None)):
            raise Error("This connection was removed.", "gone")
        if decided_since:
            raise Error("This bank was connected again in the meantime. Nothing was changed.", "reconnected")
        conn.execute("INSERT INTO items(item_id,institution_id,institution_name,access_token,status,created_at,provider) "
                     "VALUES(?,?,?,'','active',?,'enablebanking') ON CONFLICT(item_id) DO UPDATE SET "
                     "institution_id=excluded.institution_id,institution_name=excluded.institution_name,status='active',removed_at=NULL,error_code=NULL,error_message=NULL",
                     (item, bank_id(country, bank), bank, db.now()))
        if gone:
            _switched(conn, item)
        conn.execute("INSERT INTO ais_sessions(item_id,session_id,country,valid_until,created_at) VALUES(?,?,?,?,?)",
                     (item, session_id, country, until, db.now()))
        prior = {r[0] for r in conn.execute("SELECT account_id FROM accounts WHERE item_id=?", (item,))}
        seen = set()
        for account in session["accounts"]:
            if account.get("usage") == "ORGA":
                raise Error("Use personal accounts with this connection.")
            aid = digest(item, account["identification_hash"])
            if aid in seen:
                raise Error("Ambiguous account identity. Reconnect selecting the original accounts individually.")
            seen.add(aid)
            old = conn.execute("SELECT iso_currency FROM accounts WHERE account_id=? AND "
                               "(current_balance IS NOT NULL OR available_balance IS NOT NULL)", (aid,)).fetchone()
            if old and old[0] != account["currency"]:
                raise Error("Account currency changed. Previous balances were preserved; check the account currency.")
            uid = str(UUID(account["uid"])) if account.get("uid") else None
            cash_type = account.get("cash_account_type")
            kind = {"CACC": "depository", "CASH": "depository", "SVGS": "depository", "LOAN": "loan"}.get(cash_type, "other")
            subtype = {"CACC": "checking", "SVGS": "savings"}.get(cash_type)
            conn.execute("INSERT INTO accounts(account_id,item_id,name,type,subtype,iso_currency,updated_at) "
                         "VALUES(?,?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET name=excluded.name,"
                         "type=excluded.type,subtype=excluded.subtype,iso_currency=excluded.iso_currency",
                         (aid, item, account.get("product") or account.get("details") or bank,
                          kind, subtype, account["currency"], db.now()))
            conn.execute("INSERT INTO ais_accounts(account_id,uid,valid_until) VALUES(?,?,?) ON CONFLICT(account_id) DO UPDATE SET "
                         "uid=excluded.uid,valid_until=excluded.valid_until,revision=ais_accounts.revision+1", (aid, uid, until))
        if prior - seen and seen - prior:
            raise Error("Renewal replaced an unidentified account. Reconnect including the original accounts before adding new ones.", "accounts")
        conn.executemany("INSERT INTO ais_balance_state(account_id) VALUES(?) ON CONFLICT(account_id) DO UPDATE SET "
                         "booked_observed=0,available_observed=0", [(a,) for a in prior | seen])
        conn.executemany("UPDATE ais_accounts SET uid=NULL WHERE account_id=?", [(a,) for a in prior - seen])
        if prior:
            conn.execute("UPDATE items SET error_message='Renewed consent: balances await refresh.' "
                         "WHERE item_id=? AND EXISTS(SELECT 1 FROM accounts WHERE item_id=? AND "
                         "(current_balance IS NOT NULL OR available_balance IS NOT NULL))", (item, item))
    return item


def open_sessions(conn, item):
    """The consents of a connection that are neither closed nor over, newest first: rows of (id, session_id)."""
    now = datetime.now(timezone.utc)
    return [(r["id"], r["session_id"]) for r in conn.execute(
        "SELECT id,session_id,valid_until FROM ais_sessions WHERE item_id=? AND closed_at IS NULL ORDER BY id DESC", (item,))
        if instant(r["valid_until"]) > now]


def consent(conn, item):
    """What the connection row shows: when the consent ends, whether Disconnect can close it at the bank too, and the
    bank's country (None before 0.9: the first renewal asks for it)."""
    untils = [r[0] for r in conn.execute("SELECT s.valid_until FROM ais_accounts s JOIN accounts a USING(account_id) "
                                         "WHERE a.item_id=? AND s.uid IS NOT NULL", (item,))]
    country = conn.execute("SELECT country FROM ais_sessions WHERE item_id=? AND country IS NOT NULL ORDER BY id DESC LIMIT 1",
                           (item,)).fetchone()
    return {"consent_until": min(untils, key=instant) if untils else None, "consent_country": country and country[0],
            "closes_at_bank": all(sid for _, sid in open_sessions(conn, item))}


def close_session(session_id):
    """Ask Enable Banking to end one consent. True only when it confirms within CLOSE_TIMEOUT."""
    return close_sessions([session_id])[0]


def close_sessions(session_ids):
    """Ask Enable Banking to end these consents, all at once: for each, whether it confirmed. CLOSE_TIMEOUT is for all of
    them together. It never raises: a caller still has to say how it went. An answer after that is dropped, so its
    thread touches neither the database nor the result, and doesn't keep the process alive."""
    confirmed, threads = [False] * len(session_ids), []

    def close(n):
        try:
            request("/sessions/" + str(UUID(session_ids[n])), method="DELETE")
            confirmed[n] = True
        except Exception:
            pass       # not confirmed

    until = time.monotonic() + CLOSE_TIMEOUT
    for n in range(len(session_ids)):
        thread = threading.Thread(target=close, args=(n,), daemon=True, name="eb-close")
        try:
            thread.start()
        except RuntimeError:       # no more threads
            continue
        threads.append(thread)
    for thread in threads:
        thread.join(max(0, until - time.monotonic()))
    return list(confirmed)


def disconnect(conn, item):
    """Stop using a connection and keep its history. This computer comes first, so a bank that doesn't answer never
    keeps a connection alive. -> {bank, at_bank}: closed, manual (no session id was stored) or failed."""
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT institution_name FROM items WHERE item_id=? AND provider='enablebanking' "
                           "AND removed_at IS NULL", (item,)).fetchone()
        if row is None:
            raise Error("This connection was already removed.", "gone")
        sessions = open_sessions(conn, item)
        conn.execute("UPDATE items SET removed_at=?,status='error',error_code='ENABLEBANKING_DISCONNECTED',"
                     "error_message='Disconnected on this computer.' WHERE item_id=?", (db.now(), item))
        _switched(conn, item)
        # A sync that is still reading the bank finds another revision and saves nothing.
        conn.execute("UPDATE ais_accounts SET uid=NULL,revision=revision+1 WHERE account_id IN "
                     "(SELECT account_id FROM accounts WHERE item_id=?)", (item,))
    known = [s for s in sessions if s[1] is not None]
    confirmed = close_sessions([session_id for _, session_id in known])
    with conn:
        conn.executemany("UPDATE ais_sessions SET closed_at=? WHERE id=?",
                         [(db.now(), row_id) for (row_id, _), ok in zip(known, confirmed) if ok])
    at_bank = "failed" if not all(confirmed) else "closed" if len(known) == len(sessions) else "manual"
    return {"bank": row["institution_name"], "at_bank": at_bank}


def connect_command(args):
    from . import ebconnect   # it imports this module
    return ebconnect.command(args)


def fetch(account):
    base = "/accounts/" + str(UUID(account["uid"]))
    balance_rows = request(base + "/balances")["balances"]
    balances = {b["balance_type"]: money(b["balance_amount"]["amount"]) for b in balance_rows
                if account["iso_currency"] != "XXX" and b["balance_amount"]["currency"] == account["iso_currency"]}
    query = {"transaction_status": "BOOK", "date_from": (date.today() - timedelta(days=90)).isoformat()}
    keys = set()
    entries = {}
    skipped = 0
    while True:
        try:
            page = request(base + "/transactions", query=query)
        except WrongTransactionsPeriod:
            if keys or "strategy" in query:
                raise
            query["strategy"] = "longest"
            continue
        for txn in page["transactions"]:
            if txn["status"] != "BOOK":
                continue
            ref = txn.get("entry_reference")
            day = txn.get("booking_date") or txn.get("value_date")
            if not ref or not day:
                skipped += 1
                continue
            direction = {"DBIT": 1, "CRDT": -1}[txn["credit_debit_indicator"]]
            amount = txn["transaction_amount"]
            value = money(amount["amount"])
            if value < 0:
                raise Error("Invalid booked amount.")
            row = (date.fromisoformat(day).isoformat(), value * direction, amount["currency"],
                   " ".join(txn.get("remittance_information") or []) or "Bank transaction")
            tid = digest(account["account_id"], ref)
            if tid in entries:
                raise Error("Duplicate booked entry reference in the account feed. Import paused.")
            entries[tid] = row
        key = page.get("continuation_key")
        if not key:
            break
        if key in keys:
            raise Error("Enable Banking repeated a pagination key.")
        keys.add(key)
        query["continuation_key"] = key
    current = next((balances[k] for k in ("ITBD", "CLBD") if k in balances), None)
    available = next((balances[k] for k in ("ITAV", "CLAV") if k in balances), None)
    if account["type"] == "loan" and current is not None:
        current = -current  # Hermes stores outstanding debt as a positive liability.
    return current, available, entries, skipped


def money(value):
    number = float(value)
    if not math.isfinite(number):
        raise Error("Invalid bank amount.")
    return number


def items(conn, item_id=None):
    return [r[0] for r in conn.execute("SELECT item_id FROM items WHERE provider='enablebanking' "
                                       "AND removed_at IS NULL AND (? IS NULL OR item_id=?)", (item_id, item_id))]


def expired(conn):
    """The accounts whose consent has run out, by sync()'s rule: at the deadline or past it, and one that can't be read
    counts too, because sync() refuses it. Worked out from the clock on each read, so it holds before any sync has run.
    A consent gives every account it shares the same deadline. Plaid and SimpleFIN accounts are never in here."""
    if conn.execute("PRAGMA user_version").fetchone()[0] < 29:   # not upgraded yet: no such table
        return set()
    now, out = datetime.now(timezone.utc), set()
    for account_id, until in conn.execute("SELECT account_id, valid_until FROM ais_accounts"):
        try:
            over = instant(until) <= now
        except (Error, TypeError, ValueError, OverflowError):
            over = True
        if over:
            out.add(account_id)
    return out


def sync(conn, item):
    accounts = conn.execute("SELECT a.*, s.uid, s.valid_until, s.revision FROM accounts a JOIN ais_accounts s USING(account_id) "
                            "WHERE a.item_id=? AND s.uid IS NOT NULL", (item,)).fetchall()
    try:
        if not accounts:
            raise Error("No accessible accounts. Renew the consent.")
        if any(instant(a["valid_until"]) <= datetime.now(timezone.utc) for a in accounts):
            with conn:
                conn.execute("UPDATE items SET status='login_required' WHERE item_id=? AND EXISTS("
                             "SELECT 1 FROM ais_accounts s JOIN accounts a USING(account_id) WHERE a.item_id=? "
                             "AND s.uid IS NOT NULL AND julianday(s.valid_until)<=julianday('now'))", (item, item))
            raise Error("Consent expired. Renew it to sync again.")
        payloads = [(a, fetch(a)) for a in accounts]
        added = modified = skipped = incomplete = 0
        with conn:
            ts = db.now()
            incomplete += conn.execute("SELECT COUNT(*) FROM ais_accounts s JOIN accounts a USING(account_id) "
                                       "WHERE a.item_id=? AND s.uid IS NULL", (item,)).fetchone()[0]
            for account, (current, available, entries, omitted) in payloads:
                aid = account["account_id"]
                changed = conn.execute("UPDATE ais_accounts SET revision=revision+1 "
                                       "WHERE account_id=? AND uid=? AND revision=?",
                                       (aid, account["uid"], account["revision"]))
                if not changed.rowcount:
                    raise Error("Another sync or consent update finished first. Retry.")
                if current is None or (available is None and account["available_balance"] is not None):
                    incomplete += 1
                conn.execute("UPDATE ais_balance_state SET booked_as_of=COALESCE(?,booked_as_of),"
                             "available_as_of=COALESCE(?,available_as_of),booked_observed=?,available_observed=? "
                             "WHERE account_id=?", (ts if current is not None else None, ts if available is not None else None,
                                                   current is not None, available is not None, aid))
                if current is not None or available is not None:
                    conn.execute("UPDATE accounts SET current_balance=COALESCE(?,current_balance),"
                                 "available_balance=COALESCE(?,available_balance),"
                                 "updated_at=CASE WHEN ? IS NULL THEN updated_at ELSE ? END WHERE account_id=?",
                                 (current, available, current, ts, aid))
                    conn.execute("INSERT INTO balance_snapshots(account_id,date,current,available,iso_currency) "
                                 "VALUES(?,?,?,?,?) ON CONFLICT(account_id,date) DO UPDATE SET "
                                 "current=COALESCE(excluded.current,balance_snapshots.current),"
                                 "available=COALESCE(excluded.available,balance_snapshots.available)",
                                 (aid, date.today().isoformat(), current, available, account["iso_currency"]))
                known_type = account["type"] in ("depository", "loan", "credit")
                if not known_type:
                    # Older AIS imports supplied deposit hints even for cards and unknown account types.
                    conn.execute("UPDATE transactions SET pfc_primary=NULL,pfc_detailed=NULL WHERE account_id=? "
                                 "AND source='enablebanking' AND pfc_primary=?",
                                 (aid, classify.INCOME_HINT[0]))
                for tid, (day, amount, currency, name) in entries.items():
                    previous = conn.execute("SELECT date,amount,iso_currency,name FROM transactions "
                                            "WHERE transaction_id=?", (tid,)).fetchone()
                    if previous is not None and tuple(previous) == (day, amount, currency, name):
                        continue
                    if previous is not None and tuple(previous)[:3] != (day, amount, currency):
                        raise Error("A booked entry reference changed date, amount or currency. Import paused.")
                    hint = classify.inflow_hint(name, account["type"], amount)
                    if not known_type and hint[0] == classify.INCOME_HINT[0]:
                        hint = (None, None)
                    added += previous is None
                    modified += previous is not None
                    conn.execute("INSERT INTO transactions(transaction_id,item_id,account_id,date,amount,iso_currency,"
                                 "name,pfc_primary,pfc_detailed,first_seen_at,updated_at,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,'enablebanking') "
                                 "ON CONFLICT(transaction_id) DO UPDATE SET name=excluded.name,amount=excluded.amount,"
                                 "date=excluded.date,iso_currency=excluded.iso_currency,pfc_primary=excluded.pfc_primary,"
                                 "pfc_detailed=excluded.pfc_detailed,updated_at=excluded.updated_at",
                                 (tid, item, aid, day, amount, currency, name, *hint, ts, ts))
                skipped += omitted
            classify.apply(conn)
            warning = f"Partial sync: incomplete balances for {incomplete} account(s)." if incomplete else ""
            conn.execute("UPDATE items SET last_sync_at=?,status='active',error_message=? WHERE item_id=?",
                         (ts, warning or None, item))
        return {"ok": True, "partial": bool(incomplete), "added": added, "modified": modified, "skipped": skipped,
                "message": f"Enable Banking synced: {added} new, {modified} updated. "
                           f"Booked entries without a reference or date: {skipped}." + (" " + warning if warning else "")}
    except Error as exc:
        return {"ok": False, "message": str(exc)}
    except (TypeError, KeyError, ValueError, AttributeError, OverflowError):
        return {"ok": False, "message": "Invalid Enable Banking account data."}
