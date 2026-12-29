"""Shared company catalogue. A reported coordinate grants no contact permission."""

import csv
from hashlib import sha256
import io
import json
import re
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from .prospect_import import ImportProblem, clean, normalize, web_url
from .source_catalogue import COUNTRIES
from .source_files import INDEX_LIMIT, MAX_ENTRIES, PAGE_SIZE, register_index


FIELDS = {
    "email": "Courriel déclaré", "emails_autres": "Autres courriels déclarés",
    "fiabilite_email": "Fiabilité indiquée dans le fichier", "fixe": "Fixe déclaré",
    "mobile": "Mobile déclaré", "whatsapp": "WhatsApp indiqué dans le fichier",
    "site_web": "Site web indiqué", "source_contact": "Source de la coordonnée indiquée",
    "source_liste": "Source de la liste indiquée",
}
HEADERS = {"onglet", "pays", "nom", "categorie_secteur", *FIELDS}
ZONES = {**{normalize(name): code for code, name in COUNTRIES.items()}, "regional": ""}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS directory_companies (
        id INTEGER PRIMARY KEY, country TEXT NOT NULL, name_key TEXT NOT NULL,
        name TEXT NOT NULL, sector TEXT NOT NULL,
        prospect_id INTEGER REFERENCES prospects(id), UNIQUE (country, name_key)
    )""",
    """CREATE TABLE IF NOT EXISTS directory_company_rows (
        company_id INTEGER NOT NULL REFERENCES directory_companies(id),
        document_id INTEGER NOT NULL, section TEXT NOT NULL, line INTEGER NOT NULL,
        fields TEXT NOT NULL, PRIMARY KEY (document_id, section, line),
        FOREIGN KEY (document_id, section, line) REFERENCES source_file_entries(document_id, section, line)
    )""",
    "CREATE INDEX IF NOT EXISTS company_rows_lookup ON directory_company_rows (company_id)",
    "CREATE INDEX IF NOT EXISTS company_prospect_lookup ON directory_companies (prospect_id)",
)


def public_link(text, website=False):
    match = re.search(r"https?://[^\s<>\"\]]+", text)
    value = match[0].rstrip(").,;") if match else ""
    if not value and website and text and not re.search(r"[\s:/]", text):
        value = "https://" + text
    if not value:
        return ""
    try:
        link, _ = web_url(value, "Lien indiqué")
        if re.search(r"(?:^|&)(?:token|password|access_token|api_key|secret|signature)=", urlsplit(link).query, re.I):
            return ""
        return link
    except ImportProblem:
        return ""


def read_csv(file, filename):
    raw = file.read(INDEX_LIMIT + 1)
    if len(raw) > INDEX_LIMIT:
        raise ImportProblem("Le CSV dépasse 4 Mio.")
    filename = clean((filename or "").replace("\\", "/").rsplit("/", 1)[-1], 180, "Nom du fichier", True)
    entries, details = [], []
    try:
        rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=";", strict=True)
        if set(rows.fieldnames or ()) != HEADERS or len(rows.fieldnames) != len(HEADERS):
            raise ImportProblem("Utilisez le CSV UEMOA avec les colonnes d’origine, séparées par des points-virgules.")
        for line, row in enumerate(rows, 2):
            if len(entries) >= MAX_ENTRIES or None in row or any(value is None for value in row.values()):
                raise ImportProblem(f"Ligne {line} incomplète ou limite de lignes dépassée.")
            name = clean(row["nom"], 500, "Organisation", True)
            zone = normalize(row["pays"])
            if zone not in ZONES or not normalize(name):
                raise ImportProblem(f"Nom ou pays invalide à la ligne {line}.")
            section = clean(row["onglet"], 160, "Onglet")
            sector = clean(row["categorie_secteur"], 500, "Secteur")
            values = {key: row[key].strip() for key in FIELDS if row[key].strip()}
            entries.append((section, line, ZONES[zone], name, normalize(name), sector,
                            normalize(sector), public_link(values.get("source_liste", ""))))
            details.append((section, line, values))
    except (UnicodeDecodeError, csv.Error) as error:
        raise ImportProblem("Le CSV doit être lisible en UTF-8.") from error
    if not entries:
        raise ImportProblem("Le CSV ne contient aucune organisation.")
    return filename, sha256(raw).hexdigest(), entries, details


def import_companies(store, name, digest, entries, details):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        document_id = register_index(db, name, digest, entries)
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("""
            INSERT OR IGNORE INTO directory_companies(country, name_key, name, sector)
            SELECT country, name_key, name, sector FROM source_file_entries
            WHERE document_id = ? ORDER BY CASE WHEN sector = '' THEN 1 ELSE 0 END, line
        """, (document_id,))
        for start in range(0, len(details), 250):
            batch = json.dumps(details[start:start + 250], ensure_ascii=False, separators=(",", ":"))
            db.execute("""
                INSERT OR IGNORE INTO directory_company_rows(company_id, document_id, section, line, fields)
                SELECT c.id, e.document_id, e.section, e.line, part.value -> 2 FROM json_each(?) part
                CROSS JOIN source_file_entries e ON e.document_id = ?
                    AND e.section = (part.value ->> 0) AND e.line = (part.value ->> 1)
                CROSS JOIN directory_companies c ON c.country = e.country AND c.name_key = e.name_key
            """, (batch, document_id))
        count = db.execute("SELECT count(*) FROM directory_company_rows WHERE document_id = ?", (document_id,)).fetchone()[0]
        if count != len(entries):
            raise ImportProblem("Les lignes du CSV ne correspondent pas à l’index du registre.")
        return document_id


def has_directory(db):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'directory_companies'").fetchone()


def linked_companies(store, prospect_id):
    with store.connect() as db:
        if not has_directory(db):
            return []
        return db.execute("SELECT id, name FROM directory_companies WHERE prospect_id = ? ORDER BY name",
                          (prospect_id,)).fetchall()


def company_details(db, company_id):
    company = db.execute("""
        SELECT c.*, p.name AS prospect_name FROM directory_companies c
        LEFT JOIN prospects p ON p.id = c.prospect_id WHERE c.id = ?
    """, (company_id,)).fetchone() if has_directory(db) else None
    if company is None:
        raise HTTPException(404, "Organisation introuvable.")
    published = db.execute("""
        SELECT r.*, f.name AS filename, e.name, e.sector, e.url FROM directory_company_rows r
        JOIN source_files f ON f.id = r.document_id
        JOIN source_file_entries e USING (document_id, section, line)
        WHERE r.company_id = ? ORDER BY r.document_id DESC, r.line
    """, (company_id,)).fetchall()
    return company, [{**dict(row), "fields": json.loads(row["fields"])} for row in published]


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/entreprises")

    @router.get("")
    def catalogue(request: Request, q: str = "", country: str = "", sector: str = "", page: int = 1, imported: int = 0):
        if country not in {"", "regional", *COUNTRIES} or max(len(q), len(sector)) > 150 or not 1 <= page <= 10000:
            raise HTTPException(400, "Filtre invalide.")
        organizations, total, documents = [], 0, []
        with store.connect() as db:
            if has_directory(db):
                filters = (normalize(q), country, "" if country == "regional" else country, normalize(sector))
                conditions = """
                    WHERE instr(c.name_key, ?) > 0 AND (? = '' OR c.country = ?)
                    AND EXISTS (SELECT 1 FROM directory_company_rows r
                        JOIN source_file_entries e USING (document_id, section, line)
                        WHERE r.company_id = c.id AND instr(e.sector_key, ?) > 0)
                """
                total = db.execute("SELECT count(*) FROM directory_companies c " + conditions, filters).fetchone()[0]
                organizations = db.execute("SELECT c.* FROM directory_companies c " + conditions +
                                           " ORDER BY c.name_key, c.country LIMIT ? OFFSET ?",
                                           (*filters, PAGE_SIZE, (page - 1) * PAGE_SIZE)).fetchall()
                documents = db.execute("""
                    SELECT f.id, f.name, COUNT(*) AS entries FROM directory_company_rows r
                    JOIN source_files f ON f.id = r.document_id GROUP BY f.id, f.name ORDER BY f.id DESC
                """).fetchall()
        return render(request, "companies.html", {"organizations": organizations, "documents": documents,
                      "total": total, "countries": COUNTRIES, "q": q, "country": country, "sector": sector,
                      "page": page, "more": total > page * PAGE_SIZE, "imported": imported,
                      "filters": urlencode({"q": q, "country": country, "sector": sector})})

    @router.post("/import")
    def upload(token: str = Form(), file: UploadFile = File()):
        require_csrf(token)
        try:
            document_id = import_companies(store, *read_csv(file.file, file.filename))
        except ImportProblem as error:
            raise HTTPException(400, str(error)) from error
        return RedirectResponse(f"/entreprises?imported={document_id}#fichier-{document_id}", status_code=303)

    @router.get("/{company_id}")
    def detail(request: Request, company_id: int):
        with store.connect() as db:
            company, rows = company_details(db, company_id)
            prospects = db.execute("""
                SELECT id, name FROM prospects WHERE country = ? ORDER BY name COLLATE NOCASE, id
            """, (company["country"],)).fetchall() if company["country"] and not company["prospect_id"] else []
        return render(request, "company.html", {"company": company, "rows": rows, "fields": FIELDS,
                      "links": public_link, "countries": COUNTRIES, "prospects": prospects})

    @router.post("/{company_id}/prospect")
    def associate(company_id: int, token: str = Form(), prospect_id: int = Form(0), country: str = Form("")):
        require_csrf(token)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            company, _ = company_details(db, company_id)
            if company["prospect_id"]:
                return RedirectResponse(f'/prospects/{company["prospect_id"]}', status_code=303)
            market = company["country"] or country
            if market not in COUNTRIES:
                raise HTTPException(400, "Choisissez le pays du prospect.")
            if prospect_id:
                if not db.execute("SELECT id FROM prospects WHERE country = ? AND id = ?", (market, prospect_id)).fetchone():
                    raise HTTPException(400, "Le prospect doit correspondre au pays de la fiche.")
            else:
                exact = db.execute("SELECT id FROM prospects WHERE country = ? AND name_key = ? ORDER BY id",
                                   (market, company["name_key"])).fetchall()
                if len(exact) > 1:
                    raise HTTPException(409, "Plusieurs prospects portent ce nom. Choisissez la fiche correspondante.")
                if exact:
                    prospect_id = exact[0]["id"]
                else:
                    prospect_id = db.execute("""
                        INSERT INTO prospects(country, name, name_key, sector, website, domain, registry_id, registry_key)
                        VALUES (?, ?, ?, ?, '', '', '', '')
                    """, (market, company["name"], company["name_key"], company["sector"])).lastrowid
            db.execute("UPDATE directory_companies SET prospect_id = ? WHERE id = ?", (prospect_id, company_id))
        return RedirectResponse(f"/prospects/{prospect_id}", status_code=303)

    return router
