"""Périodes visées et règles de verrouillage des dates comptables."""
from calendar import monthrange
from datetime import date, timedelta
import re

from fastapi import HTTPException


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS accounting_closures (
        id INTEGER PRIMARY KEY,
        mode TEXT NOT NULL CHECK(mode IN ('real', 'bank')),
        month TEXT NOT NULL,
        digest TEXT NOT NULL,
        review TEXT NOT NULL,
        archive BLOB NOT NULL,
        closed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reopened_at TEXT,
        reopen_reason TEXT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS accounting_open_closure ON accounting_closures(mode, month)
        WHERE reopened_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS accounting_bank_balances (
        account_id INTEGER NOT NULL REFERENCES bank_accounts(id),
        month TEXT NOT NULL,
        opening INTEGER NOT NULL,
        closing INTEGER NOT NULL,
        statement_ref TEXT NOT NULL,
        PRIMARY KEY(account_id, month)
    )""",
    """CREATE TABLE IF NOT EXISTS accounting_closure_notes (
        mode TEXT NOT NULL CHECK(mode IN ('real', 'bank')),
        month TEXT NOT NULL,
        note TEXT NOT NULL,
        PRIMARY KEY(mode, month)
    )""",
)


def last_complete_month():
    return (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def month_bounds(month):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise HTTPException(400, "Indiquez le mois au format AAAA-MM.")
    try:
        first = date.fromisoformat(month + "-01")
    except ValueError as error:
        raise HTTPException(400, "Ce mois n’est pas valide.") from error
    if first > date.today().replace(day=1):
        raise HTTPException(400, "Choisissez un mois passé ou le mois en cours.")
    return first, first.replace(day=monthrange(first.year, first.month)[1])


def ensure_schema(db):
    for statement in SCHEMA:
        db.execute(statement)


def require_open_dates(db, mode, days):
    first = min((day[:7] for day in days), default=None)
    if first is None:
        return
    # Billing and imports also work on databases that have never opened the closing screen.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'accounting_closures'").fetchone():
        return
    row = db.execute("""
        SELECT month FROM accounting_closures WHERE mode = ? AND month >= ? AND reopened_at IS NULL
        ORDER BY month DESC LIMIT 1
    """, (mode, first)).fetchone()
    if row:
        raise HTTPException(409, f"Les données sont protégées par la clôture de {row['month']}. Rouvrez les mois concernés avec votre visa.")
