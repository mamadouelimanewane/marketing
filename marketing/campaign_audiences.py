"""Private, reusable campaign selections from Torodo’s company directory."""

import json

from .companies import has_directory
from .prospect_import import normalize
from .source_catalogue import COUNTRIES


DIRECTORIES = {"Cabinet 360": "Cabinet-360-Annuaire-UEMOA-Torodo.csv"}
OFFICIAL_SOURCE = {
    "BJ": ("OECCA-Bénin · Personnes morales", "oeccabenin.bj"),
    "BF": ("ONECCA-BF · Tableau de l’Ordre", "www.oneccabf.org"),
    "CI": ("OECI · Tableau 2026, section B", "www.oec.ci"),
    "ML": ("ONECCA Mali · Annuaire publié", "onecca.odoo.com"),
    "NE": ("ONECCA Niger · Fiche de société", "www.oneccaniger.org"),
    "SN": ("ONECCA Sénégal · Fiche annuaire", "www.onecca.org"),
    "TG": ("ONECCA-Togo · Annuaire public", "v3.oneccatogo.tg"),
}
WAVE_SIZE = 20
SCHEMA = """
CREATE TABLE IF NOT EXISTS campaign_audiences (
    product_id INTEGER PRIMARY KEY REFERENCES products(id),
    company_ids TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0
)
"""


def directory_rows(db, product_name):
    filename = DIRECTORIES.get(product_name)
    if not filename or not has_directory(db):
        return []
    rows = db.execute("""
        SELECT c.id, c.prospect_id, e.name, e.country, e.sector, e.url, r.fields
        FROM directory_company_rows r JOIN directory_companies c ON c.id = r.company_id
        JOIN source_file_entries e USING (document_id, section, line)
        WHERE r.document_id = (SELECT id FROM source_files WHERE name = ? ORDER BY id DESC LIMIT 1)
        ORDER BY r.line
    """, (filename,)).fetchall()
    records_by_company = {}
    for row in rows:
        fields = json.loads(row["fields"])
        source = fields.get("source_contact", "").partition(" | ")[0]
        source_label, host = OFFICIAL_SOURCE.get(row["country"], ("", ""))
        verified = bool(host and row["url"].startswith(f"https://{host}/") and source.startswith(source_label))
        records_by_company.setdefault(row["id"], []).append({
            **dict(row), "country_name": COUNTRIES[row["country"]], "source": source_label if verified else source,
            "verified": verified, "eligible": verified and "expertise comptable" in normalize(row["sector"]),
            "with_contact": bool(fields.get("email") and (fields.get("fixe") or fields.get("mobile"))),
        })
    return [max(records, key=lambda row: (row["eligible"], row["verified"], row["with_contact"]))
            for records in records_by_company.values()]


def selection(db, product):
    db.execute(SCHEMA)
    row = db.execute("SELECT company_ids, revision FROM campaign_audiences WHERE product_id = ?", (product,)).fetchone()
    return (json.loads(row["company_ids"]), row["revision"]) if row else ([], -1)


def recommend(rows):
    eligible = [row for row in rows if row["country"] == "SN" and row["eligible"]]
    eligible.sort(key=lambda row: (not row["prospect_id"], not row["with_contact"], normalize(row["name"]), row["id"]))
    return unique_selection(eligible, (row["id"] for row in eligible))[:WAVE_SIZE]


def preview_records(rows, company_ids):
    by_id = {row["id"]: row for row in rows}
    records = []
    for company_id in company_ids:
        row = by_id.get(company_id)
        if row is None:
            continue
        proof = f"J’ai repéré votre cabinet dans l’annuaire officiel ({row['source']}).\nSource : {row['url']}" if row["verified"] else ""
        records.append({"entreprise": row["name"], "pays": row["country_name"], "preuve": proof})
    return records


def unique_selection(rows, chosen):
    """Keep a single entry for a CRM prospect even when it has several catalogue aliases."""
    by_id = {row["id"]: row for row in rows}
    seen = set()
    ids = []
    for company_id in chosen:
        row = by_id[company_id]
        identity = ("prospect", row["prospect_id"]) if row["prospect_id"] else ("company", company_id)
        if identity not in seen:
            seen.add(identity)
            ids.append(company_id)
    return ids
