"""Shared company catalogue. A reported coordinate grants no contact permission."""

import csv
from datetime import date
from hashlib import sha256
import io
import json
import re
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from .crm_storage import CLOSED, CRMProblem, active_capacities, open_opportunity
from .outreach_storage import OutreachProblem, OutreachStorage
from .prospect_import import ImportProblem, clean, normalize, web_url
from .source_catalogue import COMPANY_FILE_SOURCE, COUNTRIES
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
UEMOA = ("BJ", "BF", "CI", "GW", "ML", "NE", "SN", "TG")
WORKS = ("btp", "travaux", "construction", "genie civil")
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
        SELECT c.*, p.name AS prospect_name, p.country AS prospect_country FROM directory_companies c
        LEFT JOIN prospects p ON p.id = c.prospect_id WHERE c.id = ?
    """, (company_id,)).fetchone() if has_directory(db) else None
    if company is None:
        raise HTTPException(404, "Organisation introuvable.")
    published = db.execute("""
        SELECT r.*, f.name AS filename, f.indexed_at, e.name, e.sector, e.url FROM directory_company_rows r
        JOIN source_files f ON f.id = r.document_id
        JOIN source_file_entries e USING (document_id, section, line)
        WHERE r.company_id = ? ORDER BY r.document_id DESC, r.line
    """, (company_id,)).fetchall()
    return company, [{**dict(row), "fields": json.loads(row["fields"])} for row in published]


def catalogue_state(q: str = "", country: str = "", sector: str = "", page: int = 1, product: int = 0,
                    segment: str = ""):
    if (country not in {"", "regional", "uemoa", *COUNTRIES} or max(len(q), len(sector)) > 150
            or not 1 <= page <= 10000 or product < 0 or segment not in {"", "travaux"}):
        raise HTTPException(400, "Filtre invalide.")
    return {"q": q.strip(), "country": country, "sector": sector.strip(), "page": page, "product": product,
            "segment": segment}


def associate_prospect(db, company, prospect_id, market):
    if company["prospect_id"]:
        return company["prospect_id"]
    if market not in COUNTRIES:
        raise CRMProblem("Choisissez le pays du prospect.")
    if prospect_id:
        if not db.execute("SELECT id FROM prospects WHERE country = ? AND id = ?",
                          (market, prospect_id)).fetchone():
            raise CRMProblem("Le prospect doit correspondre au pays de la fiche.")
    else:
        exact = db.execute("SELECT id FROM prospects WHERE country = ? AND name_key = ? ORDER BY id LIMIT 2",
                           (market, company["name_key"])).fetchall()
        if len(exact) > 1:
            raise CRMProblem("Plusieurs prospects portent ce nom. Choisissez la fiche correspondante.")
        prospect_id = exact[0]["id"] if exact else db.execute("""
            INSERT INTO prospects(country, name, name_key, sector, website, domain, registry_id, registry_key)
            VALUES (?, ?, ?, ?, '', '', '', '')
        """, (market, company["name"], company["name_key"], company["sector"])).lastrowid
    db.execute("UPDATE directory_companies SET prospect_id = ? WHERE id = ?", (prospect_id, company["id"]))
    return prospect_id


def directory_profile(db, product_id, market, profile_id):
    profile = db.execute("""
        SELECT id FROM client_profiles WHERE product_id = ? AND country = ? AND (? = 0 OR id = ?)
        ORDER BY id LIMIT 1
    """, (product_id, market, profile_id, profile_id)).fetchone()
    if profile:
        return profile["id"]
    if profile_id:
        raise CRMProblem("Choisissez un profil de ce produit pour le pays du prospect.")
    return db.execute("""
        INSERT INTO client_profiles(product_id, slug, country, name, priority, organizations,
            user_role, decision_role, signal, question, sources)
        VALUES (?, ?, ?, 'Prise de contact exploratoire', 'Exploratoire', 'Organisations à qualifier',
            'À identifier', 'À identifier', 'Besoin à vérifier en entretien',
            'Ce sujet fait-il partie de vos priorités actuellement ?', '[]')
    """, (product_id, "annuaire-exploratoire-" + market.lower(), market)).lastrowid


def directory_observation(db, company, row, prospect_id):
    if row is None:
        raise CRMProblem("Aucune ligne d’annuaire ne permet de documenter cette organisation.")
    db.execute("""
        INSERT INTO prospect_sources(slug, name, country, category, url, terms_url, mode, usage, checked_at)
        VALUES (?, 'Base entreprises Torodo', '', 'file', '/sources/fichiers', '', 'reference',
            'Fichiers importés par le CRM. Les informations déclarées restent à vérifier.', ?)
        ON CONFLICT(slug) DO NOTHING
    """, (COMPANY_FILE_SOURCE, date.today().isoformat()))
    source_id = db.execute("SELECT id FROM prospect_sources WHERE slug = ?", (COMPANY_FILE_SOURCE,)).fetchone()["id"]
    url = f'/entreprises/{company["id"]}#ligne-{row["document_id"]}-{row["line"]}'
    fact = "J’ai trouvé votre organisation dans un annuaire professionnel."
    if row["sector"]:
        fact = f'L’annuaire consulté répertorie votre organisation dans le secteur « {row["sector"]} ».'
    db.execute("""
        INSERT INTO prospect_observations(prospect_id, source_id, url, observed_at, last_seen, signal,
            fact, confidence, reference, publication_year, upstream, reported_name)
        VALUES (?, ?, ?, ?, ?, 'inscription', ?, 'faible', ?, '', ?, ?)
        ON CONFLICT(prospect_id, source_id, url, signal, fact, reference, publication_year) DO NOTHING
    """, (prospect_id, source_id, url, row["indexed_at"], row["indexed_at"], fact,
          f'{row["section"]} · Ligne {row["line"]}' if row["section"] else f'Ligne {row["line"]}',
          row["filename"], row["name"]))
    return db.execute("""
        SELECT id FROM prospect_observations
        WHERE prospect_id = ? AND source_id = ? AND url = ? AND signal = 'inscription' AND fact = ?
    """, (prospect_id, source_id, url, fact)).fetchone()["id"]


def proof_row(rows, sector, segment=""):
    sector_key = normalize(sector)
    for row in rows:
        key = normalize(row["sector"])
        if ((sector_key or segment) and sector_key in key
                and (not segment or any(term in key for term in WORKS))):
            return row
    return next((row for row in rows if row["sector"]), rows[0] if rows else None)


def unsent_intro(db, opportunity_id):
    return db.execute("""
        SELECT d.id FROM outreach_drafts d WHERE d.opportunity_id = ? AND d.kind = 'intro'
        AND NOT EXISTS (SELECT 1 FROM outreach_sends s WHERE s.draft_id = d.id)
        ORDER BY d.id DESC LIMIT 1
    """, (opportunity_id,)).fetchone()


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/entreprises")

    @router.get("")
    def catalogue(request: Request, state=Depends(catalogue_state), imported: int = 0):
        q, country, sector, page = (state[key] for key in ("q", "country", "sector", "page"))
        products = store.catalogue()
        if state["product"] and not any(item["id"] == state["product"] for item in products):
            raise HTTPException(400, "Choisissez un produit du portefeuille.")
        organizations, total, documents = [], 0, []
        with store.connect() as db:
            if has_directory(db):
                sector_key = normalize(sector)
                if country == "uemoa":
                    markets = UEMOA
                else:
                    markets = (("" if country == "regional" else country),) if country else ()
                market_condition = f"c.country IN ({', '.join('?' for _ in markets)})" if markets else "1"
                terms = WORKS if state["segment"] else ()
                segment_condition = " OR ".join("instr(e.sector_key, ?) > 0" for _ in terms) or "1"
                sector_match = f"instr(e.sector_key, ?) > 0 AND ({segment_condition})"
                sector_filter = (sector_key, *terms)
                filter_sector = int(bool(sector_key or terms))
                filters = (normalize(q), *markets, filter_sector, *sector_filter)
                conditions = f"""
                    WHERE instr(c.name_key, ?) > 0 AND {market_condition}
                    AND (? = 0 OR EXISTS (SELECT 1 FROM directory_company_rows r
                        JOIN source_file_entries e USING (document_id, section, line)
                        WHERE r.company_id = c.id AND {sector_match}))
                """
                total = db.execute("SELECT count(*) FROM directory_companies c " + conditions, filters).fetchone()[0]
                organizations = db.execute(f"""
                    SELECT c.*, COALESCE((
                        SELECT e.sector FROM directory_company_rows r
                        JOIN source_file_entries e USING (document_id, section, line)
                        WHERE r.company_id = c.id AND ? = 1 AND {sector_match}
                        ORDER BY r.document_id DESC, r.line LIMIT 1
                    ), c.sector) AS displayed_sector FROM directory_companies c
                """ + conditions + " ORDER BY c.name_key, c.country LIMIT ? OFFSET ?",
                    (filter_sector, *sector_filter, *filters, PAGE_SIZE, (page - 1) * PAGE_SIZE)).fetchall()
                documents = db.execute("""
                    SELECT f.id, f.name, COUNT(*) AS entries FROM directory_company_rows r
                    JOIN source_files f ON f.id = r.document_id GROUP BY f.id, f.name ORDER BY f.id DESC
                """).fetchall()
        return render(request, "companies.html", {"organizations": organizations, "documents": documents,
                      "total": total, "countries": COUNTRIES, "products": products, **state,
                      "more": total > page * PAGE_SIZE, "imported": imported,
                      "selection": urlencode(state),
                      "filters": urlencode({key: value for key, value in state.items() if key != "page"})})

    @router.post("/import")
    def upload(token: str = Form(), file: UploadFile = File()):
        require_csrf(token)
        try:
            document_id = import_companies(store, *read_csv(file.file, file.filename))
        except ImportProblem as error:
            raise HTTPException(400, str(error)) from error
        return RedirectResponse(f"/entreprises?imported={document_id}#fichier-{document_id}", status_code=303)

    def company_view(request, company_id, state, error=None, status=200, added=False, entered=None):
        products = store.catalogue()
        product = next((item for item in products if item["id"] == state["product"]), None)
        if state["product"] and product is None:
            raise HTTPException(400, "Choisissez un produit du portefeuille.")
        with store.connect() as db:
            company, rows = company_details(db, company_id)
            market = company["prospect_country"] or company["country"] or (entered or {}).get("country", "")
            prospects = db.execute("""
                SELECT id, name FROM prospects WHERE country = ? ORDER BY name COLLATE NOCASE, id
            """, (market,)).fetchall() if market and not company["prospect_id"] else []
            opportunity = db.execute("""
                SELECT o.id, o.stage, c.name AS profile_name FROM opportunities o
                JOIN client_profiles c ON c.id = o.profile_id WHERE o.prospect_id = ? AND o.product_id = ?
            """, (company["prospect_id"], product["id"])).fetchone() if product and company["prospect_id"] else None
            draft = unsent_intro(db, opportunity["id"]) if opportunity else None
            profiles = db.execute("""
                SELECT id, name FROM client_profiles WHERE product_id = ? AND country = ? ORDER BY id
            """, (product["id"], market)).fetchall() if product and market and opportunity is None else []
            capacities = active_capacities(db, product["id"]) if product else []
        return render(request, "company.html", {"company": company, "rows": rows, "fields": FIELDS,
                      "links": public_link, "countries": COUNTRIES, "prospects": prospects, "products": products,
                      "selected_product": product, "opportunity": opportunity, "profiles": profiles, "draft": draft,
                      "closed": opportunity and opportunity["stage"] in CLOSED, "capacities": capacities,
                      "selection": urlencode(state), "state": state, "error": error, "added": added,
                      "entered": entered or {}, "proof": proof_row(rows, state["sector"], state["segment"])}, status)

    @router.get("/{company_id}")
    def detail(request: Request, company_id: int, state=Depends(catalogue_state), added: bool = False):
        return company_view(request, company_id, state, added=added)

    @router.post("/{company_id}/prospect")
    def associate(request: Request, company_id: int, state=Depends(catalogue_state), token: str = Form(),
                  prospect_id: int = Form(0), country: str = Form(""), intent: str = Form("associate"),
                  profile_id: int = Form(0), capability_id: int = Form(0)):
        require_csrf(token)
        product_id = state["product"]
        if intent not in {"associate", "draft"} or any(value < 0 for value in (prospect_id, profile_id, capability_id)):
            raise HTTPException(400, "Action invalide.")
        try:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                company, rows = company_details(db, company_id)
                if product_id and not db.execute("SELECT 1 FROM products WHERE id = ?", (product_id,)).fetchone():
                    raise CRMProblem("Choisissez un produit du portefeuille.")
                market = company["prospect_country"] or company["country"] or country
                linked_id = associate_prospect(db, company, prospect_id, market)
                if intent == "associate":
                    if product_id:
                        return RedirectResponse(f"/entreprises/{company_id}?{urlencode(state)}&added=1#prospection",
                                                status_code=303)
                    return RedirectResponse(f"/prospects/{linked_id}", status_code=303)
                if not product_id:
                    raise CRMProblem("Choisissez le produit à présenter.")
                opportunity = db.execute("""
                    SELECT id, stage FROM opportunities WHERE prospect_id = ? AND product_id = ?
                """, (linked_id, product_id)).fetchone()
                if opportunity:
                    if opportunity["stage"] in CLOSED:
                        raise CRMProblem("L’opportunité de ce produit est clôturée.")
                    opportunity_id = opportunity["id"]
                else:
                    profile = directory_profile(db, product_id, market, profile_id)
                    opportunity_id, _ = open_opportunity(db, linked_id, profile)
                existing = unsent_intro(db, opportunity_id)
                if existing:
                    draft_id = existing["id"]
                else:
                    observation_id = directory_observation(
                        db, company, proof_row(rows, state["sector"], state["segment"]), linked_id)
                    draft_id = OutreachStorage.generate_in_transaction(db, opportunity_id, "intro", None,
                                                                       observation_id, capability_id or None)
            return RedirectResponse(f"/crm/{opportunity_id}/outreach/{draft_id}", status_code=303)
        except (CRMProblem, OutreachProblem) as exc:
            return company_view(request, company_id, state, str(exc), 400,
                                entered={"country": country, "prospect_id": prospect_id,
                                         "profile_id": profile_id, "capability_id": capability_id})

    return router
