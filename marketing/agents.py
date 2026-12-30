"""Torodo's prospecting missions and commercial work queue."""

from datetime import date
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import agent_web
from .analytics import daily_work
from .companies import directory_profile, has_directory, unsent_intro
from .crm_storage import CLOSED, CRMProblem, CRMStorage, open_opportunity
from .outreach_storage import OutreachProblem, OutreachStorage
from .prospect_import import ImportProblem, clean, normalize, prepare_row
from .prospect_storage import apply_rows, list_sources
from .source_catalogue import COUNTRIES


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS agent_missions (
        id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id), country TEXT NOT NULL,
        sector TEXT NOT NULL, target TEXT NOT NULL, signal TEXT NOT NULL, result_limit INTEGER NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('directory', 'web')),
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'ready', 'failed')),
        started_at INTEGER, error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS agent_results (
        id INTEGER PRIMARY KEY, mission_id INTEGER NOT NULL REFERENCES agent_missions(id),
        name_key TEXT NOT NULL, name TEXT NOT NULL, sector TEXT NOT NULL, url TEXT NOT NULL,
        fact TEXT NOT NULL, fit TEXT NOT NULL, observed_on TEXT NOT NULL,
        company_id INTEGER, prospect_id INTEGER REFERENCES prospects(id),
        UNIQUE(mission_id, name_key)
    )""",
)
STATUSES = {"queued": "Planifiée", "running": "En cours", "ready": "À examiner", "failed": "À relancer"}
LEASE_SECONDS = 180
MISSION_SELECT = """
    SELECT m.*, p.name AS product_name FROM agent_missions m JOIN products p ON p.id = m.product_id
"""


def ensure_schema(db):
    for statement in SCHEMA:
        db.execute(statement)


def directory_results(db, country, sector, limit):
    if not has_directory(db):
        return []
    return db.execute("""
        SELECT c.id, c.name, c.name_key, e.sector, e.line, e.document_id, f.name AS filename
        FROM directory_companies c JOIN directory_company_rows r ON r.company_id = c.id
        JOIN source_file_entries e USING (document_id, section, line)
        JOIN source_files f ON f.id = e.document_id
        WHERE c.country = ? AND instr(e.sector_key, ?) > 0
        AND NOT EXISTS (
            SELECT 1 FROM directory_company_rows newer
            JOIN source_file_entries entry USING (document_id, section, line)
            WHERE newer.company_id = c.id AND instr(entry.sector_key, ?) > 0
            AND (newer.document_id > r.document_id OR (newer.document_id = r.document_id AND newer.line < r.line))
        )
        ORDER BY c.name_key, c.id LIMIT ?
    """, (country, normalize(sector), normalize(sector), limit)).fetchall()


def create_mission(store, product_id, country, sector, target, signal, limit, mode):
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone():
            raise ImportProblem("Choisissez un produit du portefeuille.")
        if mode == "web":
            if not agent_web.configured():
                raise ImportProblem("La recherche web attend la connexion OpenAI de Torodo.")
            existing = db.execute("""
                SELECT id FROM agent_missions WHERE mode = 'web' AND status IN ('queued', 'running')
                AND product_id = ? AND country = ? AND sector = ? AND target = ? AND signal = ? AND result_limit = ?
                ORDER BY id DESC LIMIT 1
            """, (product_id, country, sector, target, signal, limit)).fetchone()
            if existing:
                return existing["id"]
        mission_id = db.execute("""
            INSERT INTO agent_missions(product_id, country, sector, target, signal, result_limit, mode, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (product_id, country, sector, target, signal, limit, mode,
              "queued" if mode == "web" else "ready")).lastrowid
        if mode == "directory":
            for row in directory_results(db, country, sector, limit):
                db.execute("""
                    INSERT OR IGNORE INTO agent_results(mission_id, name_key, name, sector, url, fact, fit, observed_on, company_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (mission_id, row["name_key"], row["name"], row["sector"],
                      f'/entreprises/{row["id"]}#ligne-{row["document_id"]}-{row["line"]}',
                      f'{row["filename"]} · Ligne {row["line"]}',
                      "Pays et secteur déclarés dans l’annuaire. Le profil et le signal restent à vérifier.",
                      date.today().isoformat(), row["id"]))
        return mission_id


def fail_stale_missions(db, now):
    db.execute("""
        UPDATE agent_missions SET status = 'failed', error = 'La recherche a été interrompue. Relancez la mission.'
        WHERE status = 'running' AND started_at <= ?
    """, (now - LEASE_SECONDS,))


def run_next(store, mission_id=None):
    if not agent_web.configured():
        return
    now = int(time.time())
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        fail_stale_missions(db, now)
        mission = db.execute(MISSION_SELECT + """
            WHERE m.status = 'queued' AND m.mode = 'web' AND (? IS NULL OR m.id = ?)
            ORDER BY m.id LIMIT 1
        """, (mission_id, mission_id)).fetchone()
        if mission is None:
            return
        db.execute("UPDATE agent_missions SET status = 'running', started_at = ?, error = '' WHERE id = ?",
                   (now, mission["id"]))
        sources = list_sources(db)
    candidates, error = [], ""
    try:
        candidates = agent_web.search(mission, sources)
    except agent_web.ResearchError as exc:
        error = str(exc)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute("""
            UPDATE agent_missions SET status = ?, error = ?
            WHERE id = ? AND status = 'running' AND started_at = ?
        """, ("failed" if error else "ready", error, mission["id"], now))
        if updated.rowcount:
            for fields in candidates:
                db.execute("""
                    INSERT OR IGNORE INTO agent_results(mission_id, name_key, name, sector, url, fact, fit, observed_on)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (mission["id"], *fields, date.today().isoformat()))


def add_web_result(store, mission_id, result_id, prepare_draft):
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        result = db.execute("""
            SELECT r.*, m.product_id, m.country FROM agent_results r JOIN agent_missions m ON m.id = r.mission_id
            WHERE m.id = ? AND r.id = ? AND m.status = 'ready' AND m.mode = 'web'
        """, (mission_id, result_id)).fetchone()
        if result is None:
            raise HTTPException(404, "Résultat introuvable.")
        sources = list_sources(db)
        url, host = agent_web.public_source(result["url"], sources)
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc.lower()}/"
        db.execute("""
            INSERT INTO prospect_sources(slug, name, country, category, url, terms_url, mode, usage, checked_at)
            VALUES (?, ?, '', 'other', ?, '', 'import', ?, ?) ON CONFLICT(url) DO NOTHING
        """, ("custom:" + origin, host, origin, "Justificatif public contrôlé dans une mission Torodo.",
              date.today().isoformat()))
        source = db.execute("SELECT * FROM prospect_sources WHERE url = ?", (origin,)).fetchone()
        row = prepare_row({
            "organisation": result["name"], "pays": result["country"], "url_source": url,
            "date_observation": result["observed_on"], "fait": result["fact"],
            "confiance": "faible", "signal": "organisation", "secteur": result["sector"],
        }, source, sources)
        stats, _, conflicts = apply_rows(db, source["id"], [{**row, "number": 1}])
        if stats["ambiguous"]:
            raise ImportProblem(conflicts[0]["message"])
        prospect_id = db.execute("SELECT id FROM prospects WHERE country = ? AND name_key = ?",
                                 (row["country"], row["name_key"])).fetchone()["id"]
        db.execute("UPDATE agent_results SET prospect_id = ? WHERE id = ?", (prospect_id, result_id))
        if not prepare_draft:
            return f"/prospects/{prospect_id}"
        opportunity = db.execute("SELECT id, stage FROM opportunities WHERE prospect_id = ? AND product_id = ?",
                                 (prospect_id, result["product_id"])).fetchone()
        if opportunity:
            if opportunity["stage"] in CLOSED:
                raise CRMProblem("L’opportunité de ce produit est clôturée.")
            opportunity_id = opportunity["id"]
        else:
            profile_id = directory_profile(db, result["product_id"], result["country"], 0)
            opportunity_id, _ = open_opportunity(db, prospect_id, profile_id)
        existing = unsent_intro(db, opportunity_id)
        if existing:
            return f'/crm/{opportunity_id}/outreach/{existing["id"]}'
        evidence = db.execute("""
            SELECT id FROM prospect_observations WHERE prospect_id = ? AND source_id = ? AND url = ? AND fact = ?
            AND signal = 'organisation' AND reference = '' AND publication_year = ''
        """, (prospect_id, source["id"], row["url"], row["fact"])).fetchone()
        draft_id = OutreachStorage.generate_in_transaction(db, opportunity_id, "intro", None, evidence["id"], None)
    return f"/crm/{opportunity_id}/outreach/{draft_id}"


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/agents")
    crm = CRMStorage(store)

    def page(request, product_id=0, error=None, values=None):
        products = store.catalogue()
        if product_id and not any(product["id"] == product_id for product in products):
            raise HTTPException(400, "Produit introuvable.")
        with store.connect() as db:
            ensure_schema(db)
            missions = db.execute(MISSION_SELECT + """
                WHERE (? = 0 OR m.product_id = ?) ORDER BY m.id DESC LIMIT 12
            """, (product_id, product_id)).fetchall()
        work = daily_work(store, crm, product_id)
        return render(request, "agents.html", {
            **work, "products": products, "product_id": product_id, "countries": COUNTRIES,
            "missions": missions, "statuses": STATUSES, "web_available": agent_web.configured(),
            "error": error, "values": values or {},
        }, 400 if error else 200)

    def mission_page(request, mission_id, error=None):
        with store.connect() as db:
            ensure_schema(db)
            mission = db.execute(MISSION_SELECT + " WHERE m.id = ?", (mission_id,)).fetchone()
            if mission is None:
                raise HTTPException(404, "Mission introuvable.")
            candidates = db.execute("SELECT * FROM agent_results WHERE mission_id = ? ORDER BY id",
                                    (mission_id,)).fetchall()
        return render(request, "agent_mission.html", {
            "mission": mission, "candidates": candidates, "countries": COUNTRIES, "statuses": STATUSES,
            "web_available": agent_web.configured(), "error": error,
        }, 400 if error else 200)

    @router.get("")
    def home(request: Request, product: int = 0):
        return page(request, product)

    @router.post("/missions")
    def launch(request: Request, token: str = Form(), product_id: int = Form(), country: str = Form(),
               sector: str = Form(), target: str = Form(""), signal: str = Form(""),
               limit: int = Form(10), mode: str = Form("directory")):
        require_csrf(token)
        try:
            if country not in COUNTRIES or not 1 <= limit <= 20 or mode not in {"directory", "web"}:
                raise ImportProblem("Choisissez un pays et un maximum compris entre 1 et 20 entreprises.")
            sector = clean(sector, 100, "Secteur", required=True)
            target = clean(target, 500, "Profil d’entreprise")
            signal = clean(signal, 300, "Signal d’achat")
            mission_id = create_mission(store, product_id, country, sector, target, signal, limit, mode)
        except ImportProblem as exc:
            return page(request, error=str(exc), values={"product_id": product_id, "country": country,
                        "sector": sector[:100], "target": target[:500], "signal": signal[:300],
                        "limit": limit, "mode": mode})
        return RedirectResponse(f"/agents/missions/{mission_id}", status_code=303)

    @router.get("/missions/{mission_id}")
    def details(request: Request, mission_id: int):
        return mission_page(request, mission_id)

    @router.post("/missions/{mission_id}/run")
    def run(request: Request, mission_id: int, token: str = Form()):
        require_csrf(token)
        if not agent_web.configured():
            return mission_page(request, mission_id, "La recherche web attend la connexion OpenAI de Torodo.")
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            fail_stale_missions(db, int(time.time()))
            db.execute("""
                UPDATE agent_missions SET status = 'queued', error = ''
                WHERE id = ? AND mode = 'web' AND status = 'failed'
            """, (mission_id,))
        run_next(store, mission_id)
        return RedirectResponse(f"/agents/missions/{mission_id}", status_code=303)

    @router.post("/missions/{mission_id}/results/{result_id}")
    def accept(request: Request, mission_id: int, result_id: int, token: str = Form(), action: str = Form()):
        require_csrf(token)
        if action not in {"prospect", "draft"}:
            raise HTTPException(400, "Action inconnue.")
        try:
            destination = add_web_result(store, mission_id, result_id, prepare_draft=action == "draft")
        except (ImportProblem, CRMProblem, OutreachProblem) as exc:
            return mission_page(request, mission_id, str(exc))
        return RedirectResponse(destination, status_code=303)

    return router
