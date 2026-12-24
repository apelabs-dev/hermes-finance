"""Payment in transit (TASK-22): a card payment that has left a bank account but that the card hasn't posted yet.

For a day or two after a card payment, the money is gone from checking while the card still shows the whole balance owed,
so net worth dips by the payment for no reason (the case that prompted this: a card payment left a checking account on day
D; the card still showed it owed on D+1). Each entry here is counted as reducing that card's balance, by
insights.net_worth, until the card posts the payment or DAYS pass. Nothing stored changes, and every view that counts one
shows its line.

An entry is a posted outflow on a connected depository account that
  * is a card payment: Plaid's credit card payment category, or the app's own rule (manual.CARD_PAYMENT_SQL);
  * is at most DAYS days old;
  * isn't a transfer to another of your own bank accounts (a same-amount inflow on one within DAYS days);
  * names exactly one connected credit card: its bank (or the issuer's other names, manual.ISSUER_ALIASES) is a word in
    the transaction's name and, when that bank has several connected cards, the card's last 4 digits too. Otherwise
    there's no entry: the card is never guessed. Leaving a card out never moves its payment to another card at the bank
    (_for_a_left_out_card);
  * pairs with no payment on a connected card yet (manual.card_pair), and the named card has no inflow of the same amount
    (±$0.01) within DAYS days of it (one inflow answers one payment);
  * and the card still owes at least that much, so a card whose balance already took the payment gets no entry.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta
from typing import Any, Iterable

from . import manual, visibility
from .money import money
from .db import display_currency
from .insights import currency_is_sql

DAYS = 5            # an entry lasts this many days after the payment left (and a card's inflow this close answers it)
CENTS = 0.01        # a card's inflow within a cent of the payment answers it


def _word(text: str) -> re.Pattern:
    return re.compile(rf"(?<![a-z0-9]){re.escape(text)}(?![a-z0-9])")


def _hints(institution: str | None) -> list[re.Pattern]:
    """The bank's name and, for a card issuer, the other names its payments go by (manual.ISSUER_ALIASES)."""
    name = " ".join((institution or "").casefold().split())
    if not name:
        return []
    hints = {name}
    for key, aliases in manual.ISSUER_ALIASES.items():
        if key in name:
            hints |= {key, *aliases}
    return [_word(h) for h in sorted(hints)]


def _at_bank(text: str, cards: list[sqlite3.Row]) -> list[sqlite3.Row]:
    return [c for c in cards if any(h.search(text) for h in _hints(c["institution_name"]))]


def _numbered(text: str, card: sqlite3.Row) -> bool:
    return bool(card["mask"] and re.search(rf"(?<!\d){re.escape(card['mask'])}(?!\d)", text))


def _card(text: str, cards: list[sqlite3.Row]) -> sqlite3.Row | None:
    """The one connected card a payment's text names, else None."""
    named = _at_bank(text, cards)
    if len(named) > 1:
        named = [c for c in named if _numbered(text, c)]
    return named[0] if len(named) == 1 else None


def _same_card(a: sqlite3.Row, b: sqlite3.Row) -> bool:
    """Two rows of one card at one bank: the same last 4 digits, or two logins that show the same balance (a joint card can
    have a number per holder, and a row can have none). One login's cards with the same balance are two cards."""
    if a["mask"] and a["mask"] == b["mask"]:
        return True
    return a["item_id"] != b["item_id"] and all(a[k] == b[k] for k in ("own_currency", "current_balance"))


def _for_a_left_out_card(conn: sqlite3.Connection, t: sqlite3.Row, text: str, card: sqlite3.Row,
                         left_out: list[sqlite3.Row]) -> bool:
    """Whether the payment matched to `card` may be for another card at that bank, one that's left out: the text has that
    card's number, or it has neither's and that card took the payment already or still owes enough to."""
    if _numbered(text, card):
        return False
    others = [c for c in _at_bank(text, left_out) if not _same_card(c, card)]
    if any(_numbered(text, c) for c in others):
        return True
    return any((c["current_balance"] or 0.0) >= t["amount"] - CENTS or conn.execute(
        """SELECT 1 FROM transactions WHERE account_id = ? AND removed = 0 AND ABS(-amount - ?) <= ?
             AND ABS(julianday(date) - julianday(?)) <= ?""",
        (c["account_id"], t["amount"], CENTS + 1e-9, t["date"], DAYS)).fetchone() for c in others if c["own_currency"])


def _label(card: sqlite3.Row) -> str:
    bank = card["institution_name"] or card["name"] or "card"
    return f"{bank} ••{card['mask']}" if card["mask"] else f"{bank} {card['name'] or ''}".strip()


def _not_excluded(alias: str, excluded: set[str]) -> tuple[str, list[str]]:
    """A NOT IN clause for one alias's account_id, and its parameters (nothing when the policy is empty)."""
    if not excluded:
        return "", []
    marks = ", ".join("?" * len(excluded))
    return f" AND {alias}.account_id NOT IN ({marks})", list(excluded)


def entries(conn: sqlite3.Connection, today: date, excluded: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Today's payments in transit, oldest first: {transaction_id, date, amount, from_account, card_id, card, mask,
    institution, label, line}. `excluded` is the account policy's id set: an excluded source transaction, candidate
    card, own-account transfer or posted inflow never contributes to the adjustment."""
    skip = set(excluded)
    connected = conn.execute(
        f"""SELECT a.account_id, a.item_id, a.name, a.mask, a.current_balance, i.institution_name,
                   {currency_is_sql(display_currency(conn), "a.iso_currency")} AS own_currency
            FROM accounts a JOIN items i ON i.item_id = a.item_id WHERE i.removed_at IS NULL AND a.type = 'credit'
            ORDER BY i.created_at, a.account_id""").fetchall()
    cards = [c for c in connected if c["account_id"] not in skip]
    if not cards:
        return []
    # the left-out cards a payment may be for instead. The copy SimpleFIN and Plaid don't count is no card of its own
    copies = {x for x, state in visibility.state(conn).items() if state == "duplicate"}
    left_out = [c for c in connected if c["account_id"] in skip and c["account_id"] not in copies]
    since = (today - timedelta(days=DAYS)).isoformat()
    source_clause, source_args = _not_excluded("t", skip)
    rows = conn.execute(
        f"""SELECT t.transaction_id, t.account_id, t.date, t.name, t.merchant_name, t.amount, a.name AS account_name,
                   a.mask AS account_mask
            FROM transactions t JOIN accounts a ON a.account_id = t.account_id JOIN items i ON i.item_id = t.item_id
            WHERE t.removed = 0 AND t.pending = 0 AND t.amount > 0 AND a.type = 'depository' AND i.removed_at IS NULL
              AND t.date >= ? AND t.date <= ? AND {manual.CARD_PAYMENT_SQL}{source_clause}
            ORDER BY t.date, t.transaction_id""", (since, today.isoformat(), *source_args)).fetchall()
    owed = {c["account_id"]: c["current_balance"] or 0.0 for c in cards}
    answered: set[str] = set()
    out = []
    transfer_clause, transfer_args = _not_excluded("u", skip)
    inflow_clause, inflow_args = _not_excluded("transactions", skip)
    for t in rows:
        text = f"{t['name'] or ''} {t['merchant_name'] or ''}".casefold()
        card = _card(text, cards)
        if card is None or _for_a_left_out_card(conn, t, text, card, left_out):
            continue
        # a transfer to another of your own bank accounts, not a card payment
        if conn.execute(
                f"""SELECT 1 FROM transactions u JOIN accounts a ON a.account_id = u.account_id
                   JOIN items i ON i.item_id = u.item_id
                   WHERE u.removed = 0 AND i.removed_at IS NULL AND a.type = 'depository' AND u.account_id <> ?
                     AND ABS(-u.amount - ?) <= ? AND ABS(julianday(u.date) - julianday(?)) <= ?{transfer_clause}""",
                (t["account_id"], t["amount"], CENTS + 1e-9, t["date"], DAYS, *transfer_args)).fetchone():
            continue
        if manual.card_pair(conn, t["transaction_id"]):
            continue
        inflow = next((r[0] for r in conn.execute(
            f"""SELECT transaction_id FROM transactions WHERE account_id = ? AND removed = 0 AND amount < 0
                 AND ABS(-amount - ?) <= ? AND ABS(julianday(date) - julianday(?)) <= ?{inflow_clause}
               ORDER BY ABS(julianday(date) - julianday(?)), date, transaction_id""",
            (card["account_id"], t["amount"], CENTS + 1e-9, t["date"], DAYS, *inflow_args, t["date"]))
            if r[0] not in answered), None)
        if inflow is not None:          # the card posted it
            answered.add(inflow)
            continue
        if owed[card["account_id"]] < t["amount"] - CENTS:
            continue
        owed[card["account_id"]] -= t["amount"]
        label = _label(card)
        sent = date.fromisoformat(t["date"])
        out.append({"transaction_id": t["transaction_id"], "date": t["date"], "amount": round(t["amount"], 2),
                    "from_account": {"name": t["account_name"], "mask": t["account_mask"]},
                    "card_id": card["account_id"], "card": card["name"], "mask": card["mask"],
                    "institution": card["institution_name"], "label": label,
                    "line": f"Payment in transit: {money(t['amount'], currency=display_currency(conn))} to {label} "
                            f"(sent {sent:%b} {sent.day})"})
    return out
