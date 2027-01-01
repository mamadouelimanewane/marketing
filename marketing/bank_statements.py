"""Lecture et conservation des relevés bancaires CSV en XOF."""
import csv
from datetime import date, datetime, timedelta
import hashlib
from io import StringIO
import json
import re

from fastapi import HTTPException

from . import billing, supplier_store as suppliers
from .accounting_periods import require_open_dates
from .prospect_import import normalize
from .sales_cycle import checked_text


CSV_LIMIT = 512 * 1024
MAX_ROWS = 500
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS bank_accounts (
        id INTEGER PRIMARY KEY,
        mode TEXT NOT NULL CHECK(mode IN ('real', 'bank')),
        label TEXT NOT NULL,
        label_key TEXT NOT NULL,
        UNIQUE(mode, label_key)
    )""",
    """CREATE TABLE IF NOT EXISTS bank_imports (
        id INTEGER PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES bank_accounts(id),
        file_digest TEXT NOT NULL,
        filename TEXT NOT NULL,
        row_count INTEGER NOT NULL,
        added INTEGER NOT NULL DEFAULT 0,
        imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(account_id, file_digest),
        UNIQUE(id, account_id)
    )""",
    """CREATE TABLE IF NOT EXISTS bank_movements (
        id INTEGER PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES bank_accounts(id),
        import_id INTEGER NOT NULL,
        external_id TEXT NOT NULL,
        external_key TEXT NOT NULL,
        booked_on TEXT NOT NULL,
        label TEXT NOT NULL,
        amount INTEGER NOT NULL CHECK(amount <> 0),
        reference TEXT NOT NULL,
        reference_key TEXT NOT NULL,
        UNIQUE(account_id, external_key),
        FOREIGN KEY(import_id, account_id) REFERENCES bank_imports(id, account_id)
    )""",
    """CREATE INDEX IF NOT EXISTS bank_movements_order ON bank_movements(account_id, booked_on DESC, id DESC)""",
    """CREATE TABLE IF NOT EXISTS bank_matches (
        id INTEGER PRIMARY KEY,
        movement_id INTEGER NOT NULL REFERENCES bank_movements(id),
        payment_id INTEGER REFERENCES billing_payments(id),
        simulated_payment_id INTEGER REFERENCES billing_simulated_receipts(id),
        matched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        revoked_at TEXT,
        reason TEXT,
        CHECK ((payment_id IS NULL) <> (simulated_payment_id IS NULL))
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS bank_match_movement ON bank_matches(movement_id) WHERE revoked_at IS NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS bank_match_payment ON bank_matches(payment_id) WHERE revoked_at IS NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS bank_match_simulated ON bank_matches(simulated_payment_id) WHERE revoked_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS bank_supplier_matches (
        id INTEGER PRIMARY KEY,
        movement_id INTEGER NOT NULL REFERENCES bank_movements(id),
        payment_id INTEGER NOT NULL REFERENCES supplier_payments(id),
        matched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        revoked_at TEXT,
        reason TEXT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS bank_supplier_movement ON bank_supplier_matches(movement_id) WHERE revoked_at IS NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS bank_supplier_payment ON bank_supplier_matches(payment_id) WHERE revoked_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS billing_bank_candidates ON billing_payments(channel, amount, received_on)
        WHERE reversed_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS billing_sim_bank_candidates ON billing_simulated_receipts(channel, amount, received_on)
        WHERE reversed_at IS NULL""",
)
COLUMNS = {"identifiant", "date", "libelle", "devise", "reference", "montant", "debit", "credit"}
REQUIRED = {"identifiant", "date", "libelle", "devise"}


def ensure_schema(db):
    billing.ensure_schema(db)
    suppliers.ensure_schema(db)
    for statement in SCHEMA:
        db.execute(statement)


def booked_date(value):
    try:
        if re.fullmatch(r"\d{2}/\d{2}/\d{4}", value):
            day = datetime.strptime(value, "%d/%m/%Y").date()
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            day = date.fromisoformat(value)
        else:
            raise ValueError
        if day > date.today():
            raise ValueError
    except ValueError as error:
        raise ValueError("Date comptable invalide ou future.") from error
    return day.isoformat()


def amount_cfa(value):
    value = value.replace("\u00a0", " ").replace("\u202f", " ")
    if not re.fullmatch(r"[+-]?(?:[0-9]{1,14}|[0-9]{1,3}(?: [0-9]{3}){1,4})(?:[.,]0{1,2})?", value):
        raise ValueError("Montant entier en F CFA attendu.")
    amount = int(re.split(r"[.,]", value, maxsplit=1)[0].replace(" ", ""))
    if abs(amount) > billing.MAX_MONEY:
        raise ValueError("Montant hors plage.")
    return amount


def parse_row(record):
    external_id, label = record["identifiant"], record["libelle"]
    reference = record.get("reference", "")
    if (not external_id or len(external_id) > 120 or not external_id.isprintable() or not label or len(label) > 300
            or not label.isprintable() or len(reference) > 150 or reference and not reference.isprintable()):
        raise ValueError("Identifiant ou libellé manquant, ou champ trop long.")
    if record["devise"].upper() != "XOF":
        raise ValueError("Devise XOF attendue.")
    if "montant" in record:
        amount = amount_cfa(record["montant"])
    else:
        debit = amount_cfa(record["debit"] or "0")
        credit = amount_cfa(record["credit"] or "0")
        if min(debit, credit) < 0 or debit and credit:
            raise ValueError("Renseignez un seul débit ou crédit positif.")
        amount = credit - debit
    if amount == 0:
        raise ValueError("Un mouvement doit avoir un montant non nul.")
    return external_id, booked_date(record["date"]), label, amount, reference


def parse_statement(content):
    if not 0 < len(content) <= CSV_LIMIT:
        raise HTTPException(400, "Choisissez un CSV bancaire de 512 Kio maximum.")
    try:
        text = content.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError
    except ValueError as error:
        raise HTTPException(400, "Le relevé doit être un CSV au format UTF-8.") from error
    try:
        for delimiter in (";", ",", "\t"):
            reader = csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)
            try:
                header = [normalize(field.strip()) for field in next(reader, ())]
            except csv.Error:
                header = []
                continue
            if REQUIRED <= set(header):
                break
        columns = set(header)
        amounts = columns & {"montant", "debit", "credit"}
        if (not REQUIRED <= columns or not columns <= COLUMNS or len(columns) != len(header)
                or amounts not in ({"montant"}, {"debit", "credit"})):
            raise HTTPException(400, "Vérifiez les colonnes du relevé. Utilisez soit montant, soit débit et crédit.")
        rows = []
        for values in reader:
            if not any(value.strip() for value in values):
                continue
            if len(rows) == MAX_ROWS:
                raise HTTPException(400, "Le relevé dépasse 500 mouvements. Importez-le par lots.")
            if len(values) != len(header):
                raise HTTPException(400, f"Ligne {reader.line_num} : nombre de champs incorrect.")
            try:
                rows.append(parse_row(dict(zip(header, (value.strip() for value in values)))))
            except ValueError as error:
                raise HTTPException(400, f"Ligne {reader.line_num} : {error}") from error
    except csv.Error as error:
        raise HTTPException(400, "Le CSV contient une ligne mal formée.") from error
    if not rows:
        raise HTTPException(400, "Le relevé ne contient aucun mouvement.")
    return rows


def import_statement(db, mode, label, filename, content, rows):
    label = checked_text(label, 100, "Indiquez un libellé de compte de 100 caractères maximum.", required=True)
    label_key = billing.reference_key(label)
    db.execute("INSERT OR IGNORE INTO bank_accounts(mode, label, label_key) VALUES (?, ?, ?)", (mode, label, label_key))
    account = db.execute("SELECT id FROM bank_accounts WHERE mode = ? AND label_key = ?", (mode, label_key)).fetchone()["id"]
    digest = hashlib.sha256(content).hexdigest()
    previous = db.execute("SELECT id FROM bank_imports WHERE account_id = ? AND file_digest = ?", (account, digest)).fetchone()
    if previous:
        return account, previous["id"], True
    keys = list(dict.fromkeys(billing.reference_key(row[0]) for row in rows))
    marks = ", ".join("?" for _ in keys)
    existing = db.execute(f"""
        SELECT external_key, booked_on, label, amount, reference_key FROM bank_movements
        WHERE account_id = ? AND external_key IN ({marks})
    """, (account, *keys)).fetchall()
    seen = {row["external_key"]: (row["booked_on"], row["label"], row["amount"], row["reference_key"]) for row in existing}
    additions = []
    for external_id, booked_on, text, amount, reference in rows:
        key = billing.reference_key(external_id)
        values = (booked_on, text, amount, billing.reference_key(reference))
        if key in seen:
            if seen[key] != values:
                raise HTTPException(409, f"Le mouvement {external_id} existe avec un contenu différent. Aucun mouvement importé.")
        else:
            seen[key] = values
            additions.append((external_id, key, booked_on, text, amount, reference, values[-1]))
    require_open_dates(db, mode, (row[2] for row in additions))
    batch = db.execute("""
        INSERT INTO bank_imports(account_id, file_digest, filename, row_count, added) VALUES (?, ?, ?, ?, ?)
    """, (account, digest, filename, len(rows), len(additions))).lastrowid
    for offset in range(0, len(additions), 50):
        chunk = additions[offset:offset + 50]
        placeholders = ", ".join("(?, ?, ?, ?, ?, ?, ?, ?, ?)" for _ in chunk)
        params = [value for row in chunk for value in (account, batch, *row)]
        db.execute(f"""
            INSERT INTO bank_movements(account_id, import_id, external_id, external_key, booked_on, label,
                amount, reference, reference_key) VALUES {placeholders}
        """, params)
    return account, batch, False


def bank_fixture(db):
    today = date.today()
    bill = db.execute("SELECT id, planned_on FROM billing_drafts WHERE source_key = ?", (billing.BANK_SAMPLE_KEY,)).fetchone()
    if not bill:
        product = db.execute("SELECT id, name FROM products WHERE name = 'Cabinet 360'").fetchone()
        if not product:
            raise HTTPException(404, "Cabinet 360 n’est pas dans le portefeuille.")
        start = today - timedelta(days=8)
        require_open_dates(db, "bank", ((start + timedelta(days=offset)).isoformat() for offset in (0, 4, 6)))
        lines = [{"label": "Abonnement Cabinet 360 · essai bancaire", "cadence": "month",
                  "quantity": 1, "unit_price": 60000}]
        bill_id = db.execute("""
            INSERT INTO billing_drafts(product_id, mode, source_key, organization, product_name, currency, cadence,
                period_on, lines, subtotal, planned_on, due_on, tax_amount, tax_basis, note, simulated_on)
            VALUES (?, 'simulation', ?, 'Cabinet fictif du Manguier · Banque', ?, 'XOF', 'month',
                ?, ?, 60000, ?, ?, 0, 'Hypothèse du scénario', 'Simulation bancaire', CURRENT_TIMESTAMP)
        """, (product["id"], billing.BANK_SAMPLE_KEY, product["name"], start.isoformat(), json.dumps(lines, ensure_ascii=False),
              start.isoformat(), (start + timedelta(days=5)).isoformat())).lastrowid
        db.execute("""
            INSERT INTO billing_simulated_receipts(bill_id, channel, reference, reference_key, amount, received_on, evidence)
            VALUES (?, 'bank', 'VIR-FICTIF-01', 'vir-fictif-01', 25000, ?, 'Avis de crédit fictif'),
                   (?, 'bank', 'VIR-FICTIF-02', 'vir-fictif-02', 35000, ?, 'Avis de crédit fictif')
        """, (bill_id, (start + timedelta(days=4)).isoformat(), bill_id, (start + timedelta(days=6)).isoformat()))
    else:
        start = date.fromisoformat(bill["planned_on"])
    first, second = start + timedelta(days=4), start + timedelta(days=6)
    return (
        "identifiant;date;libelle;montant;devise;reference\n"
        f"FICTIF-001;{first};Virement fictif Cabinet;25000;XOF;VIR-FICTIF-01\n"
        f"FICTIF-002;{second};Virement fictif avec écart;34000;XOF;VIR-FICTIF-02\n"
        f"FICTIF-003;{second};Frais bancaires fictifs;-1500;XOF;\n"
        f"FICTIF-004;{second};Virement fictif à identifier;9500;XOF;\n"
    ).encode("utf-8")
