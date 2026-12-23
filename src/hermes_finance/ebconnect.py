"""Connecting, renewing and disconnecting an Enable Banking connection (issue #61): the dashboard's routes and
`finance enablebanking connect` share this file.

One attempt runs at a time. After the owner signs in, the bank sends the browser to enablebanking.REDIRECT with a code
and our random state. That address comes back in one of two ways, and both go through Connector._claim():
  * on the computer that runs the app, a listener on 127.0.0.1 picks it up. It is open only while an attempt waits;
  * anywhere else, the owner pastes the address. It is parsed, never fetched.

The state is random, works once and lasts 10 minutes. Attempts live in this process's memory only. Of the state just a
hash is kept, and the code goes straight to Enable Banking: neither is logged, saved to disk or put in a message. After a
restart no attempt is known, so an address from before it changes nothing.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import socket
import socketserver
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from . import api, config, db, doctor, logos, redact
from . import enablebanking as eb

log = logging.getLogger(__name__)

LIFETIME = 600.0           # seconds from the bank's page being ready to the address running out
MAX_ADDRESS = 4096
CLIENT_LIMIT = 3.0         # seconds one client of the return port gets in all
KEPT = 20                  # finished attempts remembered, to tell "already used" from "a different page"
DIRECTORY_TTL = 600.0      # a country's bank list is asked for again after this many seconds
LOGOS_KEPT = 400
PREFIX = "/api/enablebanking"
LIVE = ("starting", "waiting", "finishing")

# What the dashboard says. An enablebanking.Error with no code here is shown as it is (its texts are safe to show).
SAYS = {
    "wrong": "That's a different page. Copy the address of the page that didn't load. "
             "It starts with http://127.0.0.1:18765",
    "used": "This address was already used. If {bank} isn't on Accounts, start again at the bank.",
    "expired": "This address ran out after 10 minutes. Nothing was connected. "
               "Start again at the bank to get a new one.",
    "empty": "Paste the address of the page that didn't load.",
    "denied": "{bank} says you didn't approve it. Nothing was connected.",
    "bank_error": "{bank} couldn't finish the sign-in. Nothing was connected.",
    "busy": "Another bank is being connected. Finish or cancel that one first.",
    "restarted": "The app restarted while you were at the bank. Nothing was connected.",
    "cancelled": "This attempt was cancelled. Nothing was connected.",
    "no_accounts": "{bank} sent no accounts. Link them in the Enable Banking control panel, then start again.",
    "accounts": "Those aren't the accounts of this {bank} connection. Nothing was changed. "
                "Start again and choose the same accounts.",
    "several": "Those accounts belong to more than one connection here. Nothing was changed. "
               "Start again and choose the accounts of one connection.",
    "second_login": "{bank} is already here with other accounts. Nothing was changed. To add a second login, run "
                    "finance enablebanking connect with --new-connection on the computer that runs the app.",
    "gone": "This connection was removed. Nothing was changed.",
    "reconnected": "{bank} was connected again in the meantime. Nothing was changed.",
    "invalid": "Enable Banking sent an answer the app can't read. Nothing was connected.",
    "pick": "Pick the country and bank again to renew {bank}.",
}
# Added when a sign-in failed after the bank agreed and the app couldn't confirm that the unused consent was closed.
STILL_OPEN = "The bank may still show a consent for this app. End it on the bank's website or app."


def says(code: str, bank: str | None = None) -> str:
    return SAYS[code].format(bank=bank or "The bank")


class Refused(api.ApiError):
    def __init__(self, code: str, name: str | None = None, status: int = 409, field: str | None = None, **extra: Any):
        super().__init__(says(code, name), status, field, code, extra)


def parse_return(url: Any) -> tuple[str, str | None]:
    """(state, code) of a return address; the code is None when the bank sent an error instead. ValueError for any
    address but exactly ours. Only text is looked at: nothing here opens the address."""
    if not isinstance(url, str) or len(url) > MAX_ADDRESS or not url.isascii():
        raise ValueError
    url = url.strip()
    if re.search(r"[\s\x00-\x1f\x7f]", url):   # urlsplit would drop some of these without a word
        raise ValueError
    base, _, query = url.partition("?")
    if base != eb.REDIRECT or "#" in query:
        raise ValueError
    params = parse_qs(query, keep_blank_values=True)
    states, codes = params.get("state", []), params.get("code", [])
    if len(states) != 1 or not states[0]:
        raise ValueError
    if "error" in params:
        return states[0], None
    if len(codes) != 1 or not codes[0]:
        raise ValueError
    return states[0], codes[0]


def _digest(state: str) -> bytes:
    return hashlib.sha256(state.encode()).digest()


def _hang_up(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass       # it is already gone


class Attempt:
    """One trip to the bank. `status`: starting, waiting, finishing, then done, failed, expired or cancelled."""

    def __init__(self, bank: str, country: str, owner: str | None, renew: str | None, new_connection: bool, by_bank: bool):
        self.id = secrets.token_urlsafe(12)       # names the attempt to the page; it can't finish one
        self.bank, self.country, self.owner = bank, country, owner
        self.renew, self.new_connection, self.by_bank = renew, new_connection, by_bank
        self.state_hash = b""
        self.denied = False
        self.switches: dict[str, int] = {}        # eb.switches() from before this trip
        self.consent_open = False                 # the code came back, and its consent isn't known to be closed
        self.session_id: str | None = None        # that consent, as attach() stores it. Never in public()
        self.status = "starting"
        self.code: str | None = None              # a SAYS code, or None for an error with its own text
        self.error: str | None = None             # what the dashboard shows
        self.detail: str | None = None            # what the CLI prints
        self.listening = False
        self.item_id: str | None = None
        self.accounts = 0
        self.wall = self.mono = 0.0
        self.over = threading.Event()

    def start_clock(self) -> None:
        self.wall, self.mono = time.time() + LIFETIME, time.monotonic() + LIFETIME

    def late(self) -> bool:
        """Both clocks: the monotonic one stops while a Mac sleeps, and the wall clock can be set back."""
        return time.time() >= self.wall or time.monotonic() >= self.mono

    def public(self) -> dict[str, Any]:
        """For the page. Never the state, its hash or the bank's address."""
        return {"id": self.id, "bank": self.bank, "country": self.country, "status": self.status, "code": self.code,
                "error": self.error, "listening": self.listening, "renew": self.renew, "item_id": self.item_id,
                "accounts": self.accounts,
                "expires_at": datetime.fromtimestamp(self.wall, timezone.utc).isoformat(timespec="seconds")
                if self.wall else None}


class _ReturnServer(HTTPServer):
    def server_bind(self):
        # HTTPServer's own looks 127.0.0.1 up in reverse DNS (see web._Server). Connect answers after this bind, so where
        # the lookup stalls, "Opening the bank…" stayed up for as long as the resolver took to give up.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Connector:
    """The one attempt of this process, its listener, and the bank directory the page picks from."""

    def __init__(self, db_path=None):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._current: Attempt | None = None
        self._past: OrderedDict[str, Attempt] = OrderedDict()
        self._banks: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._logos: OrderedDict[str, tuple[str, bytes] | None] = OrderedDict()
        self._logo_slots = threading.BoundedSemaphore(4)
        self._listener: threading.Thread | None = None
        self.logo_job: threading.Thread | None = None

    # --- one attempt ------------------------------------------------------------------------------------

    def _end(self, attempt: Attempt, status: str, code: str | None = None, error: str | None = None,
             detail: str | None = None) -> None:
        with self._lock:
            attempt.status, attempt.code = status, code
            attempt.error = error or (says(code, attempt.bank) if code else None)
            attempt.detail = detail or attempt.error
            if self._current is attempt:
                self._current = None
            self._past[attempt.id] = attempt
            while len(self._past) > KEPT:
                self._past.popitem(last=False)
        attempt.over.set()

    def current(self) -> Attempt | None:
        """The live attempt. One whose time has run out ends here, so it never blocks the next."""
        with self._lock:
            a = self._current
            if a is not None and a.status == "waiting" and a.late():
                self._end(a, "expired", "expired")
                a = None
            return a

    def find(self, attempt_id: Any) -> Attempt | None:
        with self._lock:
            a = self.current()
            if a is not None and a.id == attempt_id:
                return a
            return self._past.get(attempt_id) if isinstance(attempt_id, str) else None

    def begin(self, bank: str, country: str, owner: str | None = None, *, renew: str | None = None,
              new_connection: bool = False, by_bank: bool = True, must_listen: bool = False) -> tuple[Attempt, str]:
        """Start at the bank: (the attempt, the bank's page to open). must_listen (the CLI, which has no paste box):
        a port in use is an OSError instead of an attempt that waits for a pasted address."""
        # First of all, so whatever the owner decides from here on counts as later than this trip. It is read from the
        # database because the command line and the dashboard's Disconnect are two processes.
        try:
            with closing(db.connect(self.db_path)) as conn:
                switches = eb.switches(conn)
        except (OSError, sqlite3.Error):
            raise eb.Error("The app couldn't read its database. Nothing was connected.") from None
        with self._lock:
            other = self.current()
            if other is not None:
                raise Refused("busy", attempt=other.id, bank=other.bank)
            attempt = self._current = Attempt(bank, country, owner, renew, new_connection, by_bank)
            attempt.switches = switches
        server, before = None, self._listener
        try:
            if before is not None:
                before.join(5)        # the last attempt's listener may still be closing the port
            try:
                server = self._reserve(attempt)
            except OSError as e:
                if must_listen:
                    raise
                log.info("Enable Banking: the return port isn't free (%s), waiting for a pasted address", type(e).__name__)
            state = secrets.token_urlsafe(32)
            attempt.state_hash = _digest(state)
            url = eb.start(country, bank, state)
            with self._lock:
                if attempt.status != "starting":      # cancelled while Enable Banking was answering
                    raise Refused("cancelled", bank)
                attempt.start_clock()
                attempt.status = "waiting"
                if server is not None:
                    try:
                        server.server_activate()      # the port opens here, and _listen closes it
                    except OSError:                   # on Linux another program can have bound it too, and be first
                        if must_listen:
                            raise
                        server.server_close()
                        server = None
                attempt.listening = server is not None
            if server is not None:
                self._listener = threading.Thread(target=self._listen, args=(server, attempt), daemon=True, name="eb-return")
                self._listener.start()
        except BaseException:
            if server is not None:
                server.server_close()
            with self._lock:
                if attempt.status in LIVE:
                    self._end(attempt, "failed", None, "Nothing was connected.")
            raise
        return attempt, url

    def cancel(self, attempt_id: Any) -> Attempt | None:
        """Stop waiting. An attempt that is already being saved can't be stopped any more."""
        with self._lock:
            a = self.current()
            if a is None or a.id != attempt_id:
                return self.find(attempt_id)
            if a.status == "finishing":
                raise api.ApiError(f"{a.bank} is being connected right now. Wait a moment.", 409, code="finishing")
            self._end(a, "cancelled", "cancelled")
            return a

    def _claim(self, attempt: Attempt, url: Any) -> str:
        """The one check of a return address, for both ways it comes back. The code, once: Refused otherwise. A wrong
        address leaves the attempt waiting."""
        try:
            state, code = parse_return(url)
        except ValueError:
            raise Refused("wrong", status=400, field="url") from None
        seen = _digest(state)
        with self._lock:
            self.current()      # ends an attempt whose time is up
            if not attempt.state_hash or not hmac.compare_digest(seen, attempt.state_hash):
                old = next((a for a in self._past.values() if a.state_hash and hmac.compare_digest(seen, a.state_hash)), None)
                if old is None:
                    raise Refused("wrong", status=400, field="url")
                attempt = old
            if attempt.status != "waiting":
                raise Refused(attempt.status if attempt.status in ("expired", "cancelled") else "used", attempt.bank,
                              field="url")
            if code is None:
                denied = "access_denied" in parse_qs(url.partition("?")[2]).get("error", [])
                self._end(attempt, "failed", "denied" if denied else "bank_error")
                raise Refused(attempt.code, attempt.bank)
            attempt.status, attempt.consent_open = "finishing", True
            return code

    def _exchange(self, attempt: Attempt, code: str) -> None:
        """Trade the code for a session and save the connection. Always ends the attempt, and only once a consent that
        nothing here uses was closed: the command line exits when the attempt is over, and takes this thread with it."""
        redact.register(code)
        session_id = item = name = error = detail = failed = None
        try:
            session = eb.request("/sessions", body={"code": code})
            session_id = session.get("session_id")
            redact.register(session_id if isinstance(session_id, str) else None)
            if session_id:                    # before it is saved, so Disconnect can tell whether it closed this one
                with self._lock:
                    attempt.session_id = str(UUID(session_id))
            with closing(db.connect(self.db_path)) as conn:
                item = eb.attach(conn, attempt.bank, attempt.country, session, renew=attempt.renew,
                                 new_connection=attempt.new_connection, by_bank=attempt.by_bank,
                                 seen_switches=attempt.switches)
        except eb.Error as e:
            detail = str(e)
            name, error = (e.code, None) if e.code in SAYS else (None, detail)
        except (TypeError, KeyError, ValueError, AttributeError, OverflowError):
            name, detail = "invalid", "Enable Banking returned invalid session data."
        except Exception as e:    # the type only: a message could quote the bank's answer
            failed = type(e).__name__
        if item is not None:      # saved: from here on the consent is Disconnect's to close
            attempt.item_id, attempt.accounts = item, len(session["accounts"])
            try:
                if eb.bank_id(attempt.country, attempt.bank) in self._logos:
                    self._keep_logo(attempt)          # the picker fetched it: the page finds it at its next look
                else:
                    self.logo_job = threading.Thread(target=self._keep_logo, args=(attempt,), daemon=True, name="eb-logo")
                    self.logo_job.start()
            finally:
                self._end(attempt, "done")
            return
        if failed:                # logged out here: inside the except, a broken log handler prints the exception too
            log.error("Enable Banking: saving the connection failed (%s)", failed)
            error = "The app couldn't save the connection. Nothing was connected."
        error = error or says(name, attempt.bank)
        detail = detail or error
        closed = bool(session_id) and eb.close_session(session_id)
        if not closed:
            error, detail = f"{error} {STILL_OPEN}", f"{detail} {STILL_OPEN}"
        with self._lock:
            attempt.consent_open = not closed
            self._end(attempt, "failed", name, error, detail)

    def finish(self, attempt_id: Any, url: Any, owner: str | None) -> Attempt:
        """The pasted address."""
        if not isinstance(url, str) or not url.strip():
            raise Refused("empty", status=400, field="url")
        attempt = self.find(attempt_id)
        if attempt is None:
            raise Refused("restarted")
        if attempt.owner != owner:
            raise Refused("busy", attempt=attempt.id, bank=attempt.bank)
        self._exchange(attempt, self._claim(attempt, url))
        return attempt

    # --- the listener -----------------------------------------------------------------------------------

    def _reserve(self, attempt: Attempt):
        """The return port, taken but still closed: nothing can connect to it before the attempt waits."""
        server = _ReturnServer(("127.0.0.1", urlsplit(eb.REDIRECT).port), self._handler(attempt), bind_and_activate=False)
        try:
            server.server_bind()
        except OSError:
            server.server_close()
            raise
        return server

    def _handler(self, attempt: Attempt) -> type[BaseHTTPRequestHandler]:
        connector = self

        class Return(BaseHTTPRequestHandler):
            timeout = 3

            def handle(self):
                # `timeout` starts again with every byte. This one doesn't, so no client holds the port past a cancel.
                limit = threading.Timer(CLIENT_LIMIT, _hang_up, (self.connection,))
                limit.daemon = True
                limit.start()
                try:
                    super().handle()
                finally:
                    limit.cancel()

            def do_GET(self):
                try:
                    netloc = urlsplit(eb.REDIRECT).netloc
                    if self.headers.get_all("Host") != [netloc]:
                        raise Refused("wrong", status=400)
                    self.server.code = connector._claim(attempt, f"http://{netloc}{self.path}")
                    status, message = 200, "Authorization returned. You can close this tab."
                except Refused as e:
                    status, message = 400, str(e) if e.code != "wrong" else "Invalid callback."
                body = message.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass  # the address holds the authorization code

        return Return

    def _listen(self, server, attempt: Attempt) -> None:
        """Answer on the return port until the attempt is over, close the port, then save the connection."""
        server.code, server.timeout = None, 0.5
        server.handle_error = lambda *args: None      # a broken client isn't worth a traceback with its request in it
        try:
            while server.code is None:
                with self._lock:
                    if self.current() is not attempt or attempt.status != "waiting":
                        break
                server.handle_request()
        except Exception as e:
            log.warning("Enable Banking: the return listener stopped (%s)", type(e).__name__)
            attempt.listening = False
        finally:
            server.server_close()
        if server.code is not None:
            self._exchange(attempt, server.code)

    # --- the bank directory and its logos ---------------------------------------------------------------

    def banks(self, country: str) -> list[dict[str, Any]]:
        with self._lock:
            at, found = self._banks.get(country, (0.0, None))
        if found is None or time.monotonic() - at > DIRECTORY_TTL:
            found = eb.banks(country)
            with self._lock:
                self._banks[country] = (time.monotonic(), found)
        return found

    def _listed(self, bank_id: Any) -> dict[str, Any] | None:
        with self._lock:
            return next((b for _, rows in self._banks.values() for b in rows if b["id"] == bank_id), None)

    def logo(self, bank_id: Any) -> tuple[str, bytes] | None:
        """(content type, image) of a bank in a list this process has shown, fetched once. None: draw initials."""
        bank = self._listed(bank_id)
        if bank is None:
            return None
        with self._lock:
            if bank_id in self._logos:
                self._logos.move_to_end(bank_id)
                return self._logos[bank_id]
        found = None
        with self._logo_slots:
            try:
                body = logos.bank_logo(bank["logo"])
                found = (logos.sniff(body) or "", body)
            except logos.FetchError:
                return None       # the network, not the answer: the next look asks again
            except logos.LogoError:
                pass
        with self._lock:
            self._logos[bank_id] = found
            while len(self._logos) > LOGOS_KEPT:
                self._logos.popitem(last=False)
        return found

    def _keep_logo(self, attempt: Attempt) -> None:
        """Save the connected bank's logo. Whatever goes wrong here, the connection stays and the row draws initials."""
        try:
            bank_id = eb.bank_id(attempt.country, attempt.bank)
            bank = self._listed(bank_id)
            if bank is None:      # the CLI, or a renewal: no list was shown
                bank = next((b for b in self.banks(attempt.country) if b["id"] == bank_id), None)
            found = self.logo(bank_id)
            with closing(db.connect(self.db_path)) as conn:
                logos.save_bank_logo(conn, bank_id, attempt.bank, bank and bank["logo"], found and found[1])
        except Exception as e:
            log.info("Enable Banking: the bank's logo wasn't saved (%s)", type(e).__name__)

    # --- renew and disconnect ---------------------------------------------------------------------------

    def renew(self, item_id: Any, owner: str | None, country: Any = None, bank: Any = None) -> tuple[Attempt, str]:
        """The same trip for a connection that is here. One from before 0.9 has no stored country, and a bank can be
        renamed in the directory: the owner then picks the bank again."""
        with closing(db.connect(self.db_path)) as conn:
            row = conn.execute("SELECT institution_name FROM items WHERE item_id=? AND provider='enablebanking' "
                               "AND removed_at IS NULL", (str(item_id),)).fetchone()
            if row is None:
                raise Refused("gone", status=404)
            name = row["institution_name"]
            if not country:
                got = conn.execute("SELECT country FROM ais_sessions WHERE item_id=? AND country IS NOT NULL "
                                   "ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
                country, bank = (got["country"], name) if got else (None, None)
        if not country:
            raise Refused("pick", name)
        try:
            return self.begin(bank, country, owner, renew=item_id)
        except eb.Error as e:
            if e.code == "bank":
                raise Refused("pick", name) from None
            raise

    def disconnect(self, item_id: Any) -> dict[str, Any]:
        """eb.disconnect() and what the owner reads. at_bank is `saving` when a sign-in at the same bank was under way and
        the consent it brought isn't known to be closed. Whose sign-in that is, the answer doesn't say."""
        with self._lock:
            a = self.current()
            # A renewal that comes back later must not undo this. One that is being saved right now can't be cancelled, and
            # Disconnect doesn't wait for it: whichever of the two writes second sees the other (eb.switches).
            if a is not None and a.renew == item_id and a.status != "finishing":
                self.cancel(a.id)
        with closing(db.connect(self.db_path)) as conn:
            out = eb.disconnect(conn, str(item_id))
            country = eb.consent(conn, item_id)["consent_country"]
            closed = {r[0] for r in conn.execute("SELECT session_id FROM ais_sessions WHERE session_id IS NOT NULL "
                                                 "AND closed_at IS NOT NULL")}
        # A renewal of this connection, or a plain Connect at its bank. An older connection may have no stored country.
        if a is not None and (a.renew == item_id or (a.bank == out["bank"] and country in (None, a.country))):
            with self._lock:
                # If it was saved before eb.disconnect(), its consent was closed there with the others.
                if a.consent_open and a.session_id not in closed:
                    out["at_bank"] = "saving"
        out["message"] = {
            "saving": f"Disconnected {out['bank']} here. A sign-in at this bank was still being saved, so the app's access "
                      "may still be open. Check the bank's website or app, and end any consent you find there.",
            # Enable Banking ends the consent at the bank only "if possible", and doesn't say whether it did.
            "closed": f"Disconnected {out['bank']}. Enable Banking closed the app's access. Check the bank's website or "
                      "app to make sure the consent ended there too.",
            "manual": f"Disconnected {out['bank']} here. End the consent on the bank's website or app too.",
            "failed": "Disconnected here, but the bank didn't confirm. End the consent on the bank's website or app.",
        }[out["at_bank"]]
        return out


# --- the dashboard's routes ------------------------------------------------------------------------------

def setup_state() -> dict[str, Any]:
    """Whether the app can talk to Enable Banking: ok, off, package, keys (names not set) or key_file. Names only,
    never a value or the key file's path."""
    check = doctor.enablebanking_check()
    state = {"off": "off", "ok": "ok", "error": "key_file"}.get(check.status) or ("keys" if check.missing_keys else "package")
    return {"state": state, "missing": list(check.missing_keys), "hermes": config.hermes_credentials()}


def handles(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


def _text(data: dict[str, Any], name: str, message: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > 300:
        raise api.ApiError(message, field=name)
    return value


def _country(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z]{2}", value):
        raise api.ApiError("Pick a country.", field="country")
    return value


def route(app, req, owner: str | None) -> tuple[int, str, bytes]:
    """web.App calls this after its access gate (and, with the built-in login, the session and CSRF check)."""
    connector, action = app.enablebanking, req.path[len(PREFIX) + 1:]
    try:
        if req.method == "GET":
            return _get(app, connector, action, req, owner)
        if req.method != "POST":
            return app._json(404, {"error": "not found"})
        data = req.data()
        if action in ("connect", "renew"):
            if action == "connect":
                attempt, url = connector.begin(_text(data, "bank", "Pick a bank."), _country(data.get("country")), owner)
            else:
                country = _country(data["country"]) if data.get("country") else None
                attempt, url = connector.renew(_text(data, "item_id", "item_id is required"), owner, country,
                                               _text(data, "bank", "Pick a bank.") if country else None)
            return app._json(200, {"attempt": attempt.public(), "url": url})
        if action == "finish":
            attempt = connector.finish(data.get("attempt"), data.get("url"), owner)
            if attempt.status != "done":
                # Always a code: the page takes a 409 without one for a gateway's, and keeps asking.
                raise api.ApiError(attempt.error or says("invalid"), 409, code=attempt.code or "failed")
            return app._json(200, {"attempt": attempt.public()})
        if action == "cancel":
            # Any session may cancel, not only the one that started it. Everyone who can open this dashboard can already
            # disconnect any bank, and an attempt left on the laptop would lock the owner's phone out for 10 minutes.
            attempt = connector.cancel(_text(data, "attempt", "attempt is required"))
            return app._json(200, {"attempt": attempt.public() if attempt else None})
        if action == "disconnect":
            return app._json(200, connector.disconnect(_text(data, "item_id", "item_id is required")))
    except eb.Error as e:
        text = says(e.code) if e.code == "gone" else str(e)
        raise api.ApiError(text, 404 if e.code == "gone" else 502, code=e.code) from None
    except (KeyError, TypeError, AttributeError):   # an answer without the documented fields
        raise api.ApiError(says("invalid"), 502, code="invalid") from None
    return app._json(404, {"error": "not found"})


def _get(app, connector: Connector, action: str, req, owner: str | None) -> tuple[int, str, bytes]:
    params = req.params()
    if action == "":
        return app._json(200, setup_state())
    if action == "countries":
        return app._json(200, {"countries": eb.countries()})
    if action == "banks":
        country = _country(params.get("country"))
        return app._json(200, {"country": country, "banks": [
            {"id": b["id"], "name": b["name"], "logo": logos.brand_url(b["logo"]) is not None}
            for b in connector.banks(country)]})
    if action == "attempt":
        attempt = connector.find(params.get("id"))
        if attempt is None or attempt.owner != owner:
            raise Refused("restarted")
        return app._json(200, {"attempt": attempt.public()})
    if action == "logo":
        found = connector.logo(params.get("bank"))
        return (200, *found) if found else app._json(404, {"error": "not found"})
    return app._json(404, {"error": "not found"})


# --- finance enablebanking connect -----------------------------------------------------------------------

def command(args) -> int:
    connector = Connector()
    try:
        attempt, url = connector.begin(args.bank, args.country, renew=args.renew, new_connection=args.new_connection,
                                       by_bank=False, must_listen=True)
    except eb.Error as e:
        print(str(e))
        return 1
    except OSError:
        print("Check that the registered loopback callback port is available. "
              "The dashboard may be waiting for a bank right now.")
        return 1
    except (TypeError, KeyError, ValueError, AttributeError, OverflowError):
        print("Enable Banking returned invalid session data.")
        return 1
    print("Open this URL in your browser:", url, flush=True)
    while not attempt.over.wait(1):
        connector.current()       # ends the attempt when its time is up, even if the listener died
    if attempt.status != "done":
        print("Authorization attempt expired. Start again." if attempt.status == "expired" else attempt.detail)
        return 1
    if connector.logo_job is not None:
        connector.logo_job.join(40)
    print("Consent connected. Run finance sync to fetch balances and transactions.")
    return 0
