"""Torodo's prospecting missions and commercial work queue."""

from datetime import date
import json
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import agent_market, agent_web
from .analytics import daily_work
from .companies import (associate_prospect, company_details, directory_observation, directory_profile,
                        has_directory, unsent_intro)
from .crm_storage import CLOSED, CRMProblem, CRMStorage, active_capacities, open_opportunity
from .outreach_storage import OutreachProblem, OutreachStorage
from .prospect_import import ImportProblem, clean, normalize, prepare_row
from .prospect_storage import apply_rows, list_sources
from .source_catalogue import APP_SOURCE, COUNTRIES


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
    """CREATE TABLE IF NOT EXISTS agent_mission_context (
        mission_id INTEGER PRIMARY KEY REFERENCES agent_missions(id),
        provider TEXT NOT NULL CHECK (provider IN ('directory', 'web', 'market')),
        profile_id INTEGER REFERENCES client_profiles(id), scanned INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS agent_market_evidence (
        result_id INTEGER PRIMARY KEY REFERENCES agent_results(id),
        publication_year TEXT NOT NULL, reference TEXT NOT NULL, publisher TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS agent_review (
        result_id INTEGER PRIMARY KEY REFERENCES agent_results(id),
        draft_id INTEGER REFERENCES outreach_drafts(id)
    )""",
)
STATUSES = {"queued": "Planifiée", "running": "En cours", "ready": "À examiner", "failed": "À relancer"}
PROVIDERS = {"directory": "Base entreprises", "web": "Web public", "market": "Attributions publiques · Sénégal"}
LEASE_SECONDS = 180
MISSION_SELECT = """
    SELECT m.*, p.name AS product_name, COALESCE(c.provider, m.mode) AS provider,
        c.profile_id, cp.name AS profile_name, cp.sources AS profile_sources, c.scanned
    FROM agent_missions m JOIN products p ON p.id = m.product_id
    LEFT JOIN agent_mission_context c ON c.mission_id = m.id
    LEFT JOIN client_profiles cp ON cp.id = c.profile_id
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


def create_mission(store, product_id, country, sector, target, signal, limit, provider, profile_id=0):
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone():
            raise ImportProblem("Choisissez un produit du portefeuille.")
        if profile_id:
            profile = db.execute("""
                SELECT organizations, decision_role, signal FROM client_profiles
                WHERE id = ? AND product_id = ? AND country = ?
            """, (profile_id, product_id, country)).fetchone()
            if profile is None:
                raise ImportProblem("Choisissez un profil client correspondant au produit et au pays.")
            target = target or f'{profile["organizations"]} · Décideur : {profile["decision_role"]}'[:500].strip()
            signal = signal or profile["signal"][:300].strip()
        mode = "directory" if provider == "directory" else "web"
        if provider == "web":
            if not agent_web.configured():
                raise ImportProblem("La recherche web attend la connexion OpenAI de Torodo.")
        if provider == "market" and country != "SN":
            raise ImportProblem("Le référentiel d’attributions de ce lot couvre le Sénégal.")
        if mode == "web":
            existing = db.execute("""
                SELECT m.id FROM agent_missions m LEFT JOIN agent_mission_context c ON c.mission_id = m.id
                WHERE m.mode = 'web' AND m.status IN ('queued', 'running')
                AND m.product_id = ? AND m.country = ? AND m.sector = ? AND m.target = ?
                AND m.signal = ? AND m.result_limit = ? AND COALESCE(c.provider, m.mode) = ?
                AND COALESCE(c.profile_id, 0) = ?
                ORDER BY m.id DESC LIMIT 1
            """, (product_id, country, sector, target, signal, limit, provider, profile_id)).fetchone()
            if existing:
                return existing["id"]
        mission_id = db.execute("""
            INSERT INTO agent_missions(product_id, country, sector, target, signal, result_limit, mode, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (product_id, country, sector, target, signal, limit, mode,
              "queued" if mode == "web" else "ready")).lastrowid
        db.execute("INSERT INTO agent_mission_context(mission_id, provider, profile_id) VALUES (?, ?, ?)",
                   (mission_id, provider, profile_id or None))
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
    web_available = int(agent_web.configured())
    now = int(time.time())
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        fail_stale_missions(db, now)
        mission = db.execute(MISSION_SELECT + """
            WHERE m.status = 'queued' AND m.mode = 'web' AND (? IS NULL OR m.id = ?)
            AND (c.provider = 'market' OR ? = 1)
            ORDER BY m.id LIMIT 1
        """, (mission_id, mission_id, web_available)).fetchone()
        if mission is None:
            return
        db.execute("UPDATE agent_missions SET status = 'running', started_at = ?, error = '' WHERE id = ?",
                   (now, mission["id"]))
        sources = list_sources(db)
    candidates, error, scanned = [], "", None
    try:
        if mission["provider"] == "market":
            candidates, scanned = agent_market.shortlist(mission, sources)
        else:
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
            if scanned is not None:
                db.execute("UPDATE agent_mission_context SET scanned = ? WHERE mission_id = ?",
                           (scanned, mission["id"]))
            for fields in candidates:
                inserted = db.execute("""
                    INSERT OR IGNORE INTO agent_results(mission_id, name_key, name, sector, url, fact, fit, observed_on)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (mission["id"], *fields[:6], date.today().isoformat()))
                if mission["provider"] == "market" and inserted.rowcount:
                    db.execute("""
                        INSERT INTO agent_market_evidence(result_id, publication_year, reference, publisher)
                        VALUES (?, ?, ?, ?)
                    """, (inserted.lastrowid, *fields[6:]))


def import_result(db, mission, result):
    if result["company_id"]:
        company, rows = company_details(db, result["company_id"])
        evidence = next((row for row in rows if urlsplit(result["url"]).fragment ==
                         f'ligne-{row["document_id"]}-{row["line"]}'), None)
        prospect_id = associate_prospect(db, company, 0, mission["country"])
        return prospect_id, directory_observation(db, company, evidence, prospect_id)

    sources = list_sources(db)
    url, host = agent_web.public_source(result["url"], sources)
    market = db.execute("SELECT * FROM agent_market_evidence WHERE result_id = ?", (result["id"],)).fetchone()
    if market:
        source = db.execute("SELECT * FROM prospect_sources WHERE slug = ?", (APP_SOURCE,)).fetchone()
    else:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc.lower()}/"
        db.execute("""
            INSERT INTO prospect_sources(slug, name, country, category, url, terms_url, mode, usage, checked_at)
            VALUES (?, ?, '', 'other', ?, '', 'import', ?, ?) ON CONFLICT(url) DO NOTHING
        """, ("custom:" + origin, host, origin, "Justificatif public contrôlé dans une mission Torodo.",
              date.today().isoformat()))
        source = db.execute("SELECT * FROM prospect_sources WHERE url = ?", (origin,)).fetchone()
    if source is None or source["mode"] != "import":
        raise ImportProblem("La source ne permet pas d’ajouter ce résultat au CRM.")
    row = prepare_row({
        "organisation": result["name"], "pays": mission["country"], "url_source": url,
        "date_observation": result["observed_on"], "fait": result["fact"], "secteur": result["sector"],
        "confiance": "moyenne" if market else "faible", "signal": "attribution" if market else "organisation",
        "reference": market["reference"] if market else "", "annee_publication": market["publication_year"] if market else "",
        "editeur_original": market["publisher"] if market else "",
    }, source, sources)
    stats, _, conflicts = apply_rows(db, source["id"], [{**row, "number": 1}])
    if stats["ambiguous"]:
        raise ImportProblem(conflicts[0]["message"])
    prospect = db.execute("SELECT id FROM prospects WHERE country = ? AND name_key = ?",
                          (row["country"], row["name_key"])).fetchone()
    evidence = db.execute("""
        SELECT id FROM prospect_observations WHERE prospect_id = ? AND source_id = ?
        AND url = ? AND fact = ? AND signal = ? AND reference = ? AND publication_year = ?
    """, (prospect["id"], source["id"], row["url"], row["fact"], row["signal"],
          row["reference"], row["publication_year"])).fetchone()
    return prospect["id"], evidence["id"]


def make_draft(db, mission, prospect_id, evidence_id, capacity_id):
    opportunity = db.execute("SELECT id, stage FROM opportunities WHERE prospect_id = ? AND product_id = ?",
                             (prospect_id, mission["product_id"])).fetchone()
    if opportunity:
        if opportunity["stage"] in CLOSED:
            raise CRMProblem("L’opportunité de ce produit est clôturée.")
        opportunity_id = opportunity["id"]
    else:
        profile_id = directory_profile(db, mission["product_id"], mission["country"], mission["profile_id"] or 0)
        opportunity_id, _ = open_opportunity(db, prospect_id, profile_id)
    existing = unsent_intro(db, opportunity_id)
    if existing:
        return opportunity_id, existing["id"]
    if db.execute("""
        SELECT 1 FROM outreach_drafts d JOIN outreach_sends s ON s.draft_id = d.id
        WHERE d.opportunity_id = ? AND d.kind = 'intro' LIMIT 1
    """, (opportunity_id,)).fetchone():
        raise CRMProblem("Un premier contact est déjà consigné. Poursuivez depuis le pipeline.")
    draft = OutreachStorage.generate_in_transaction(db, opportunity_id, "intro", None, evidence_id, capacity_id or None)
    return opportunity_id, draft


def retain_results(store, mission_id, result_ids, prepare_drafts, capacity_id=0):
    with store.connect() as db:
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        mission = db.execute(MISSION_SELECT + " WHERE m.id = ? AND m.status = 'ready'", (mission_id,)).fetchone()
        if mission is None:
            raise HTTPException(404, "Mission introuvable ou inachevée.")
        destinations = []
        for result_id in result_ids:
            result = db.execute("SELECT * FROM agent_results WHERE mission_id = ? AND id = ?",
                                (mission_id, result_id)).fetchone()
            if result is None:
                raise HTTPException(404, "Résultat introuvable dans cette mission.")
            previous = db.execute("""
                SELECT d.id, d.opportunity_id FROM agent_review r LEFT JOIN outreach_drafts d ON d.id = r.draft_id
                WHERE r.result_id = ?
            """, (result_id,)).fetchone() if prepare_drafts else None
            if previous and previous["id"] is None:
                raise ImportProblem(f'{result["name"]} a été écartée. Réexaminez-la avant de préparer un brouillon.')
            if previous:
                destinations.append(f'/crm/{previous["opportunity_id"]}/outreach/{previous["id"]}')
                continue
            try:
                prospect_id, evidence = import_result(db, mission, result)
                db.execute("UPDATE agent_results SET prospect_id = ? WHERE id = ?", (prospect_id, result_id))
                if prepare_drafts:
                    opportunity_id, draft_id = make_draft(db, mission, prospect_id, evidence, capacity_id)
                    db.execute("INSERT INTO agent_review(result_id, draft_id) VALUES (?, ?)", (result_id, draft_id))
                    destinations.append(f"/crm/{opportunity_id}/outreach/{draft_id}")
                else:
                    destinations.append(f"/prospects/{prospect_id}")
            except (ImportProblem, CRMProblem, OutreachProblem) as exc:
                raise ImportProblem(f'{result["name"]} · {exc}') from exc
        return destinations


def routes(store, render, require_csrf):
    router = APIRouter(prefix="/agents")
    crm = CRMStorage(store)

    def page(request, product_id=0, country="", error=None, values=None):
        products = store.catalogue()
        scope_product = next((product for product in products if product["id"] == product_id), None)
        if product_id and scope_product is None:
            raise HTTPException(400, "Produit introuvable.")
        if country and country not in COUNTRIES:
            raise HTTPException(400, "Pays introuvable.")
        with store.connect() as db:
            ensure_schema(db)
            missions = db.execute(MISSION_SELECT + """
                WHERE (? = 0 OR m.product_id = ?) AND (? = '' OR m.country = ?) ORDER BY m.id DESC LIMIT 12
            """, (product_id, product_id, country, country)).fetchall()
            review_mission = db.execute("""
                SELECT m.id, m.sector, p.name AS product_name, COUNT(*) AS remaining
                FROM agent_missions m JOIN products p ON p.id = m.product_id
                JOIN agent_results r ON r.mission_id = m.id LEFT JOIN agent_review v ON v.result_id = r.id
                WHERE m.status = 'ready' AND v.result_id IS NULL AND (? = 0 OR m.product_id = ?)
                AND (? = '' OR m.country = ?) GROUP BY m.id, m.sector, p.name
                ORDER BY m.id DESC LIMIT 1
            """, (product_id, product_id, country, country)).fetchone()
            profiles = db.execute("""
                SELECT c.id, c.name, c.country, c.organizations, c.decision_role, c.signal, c.question, c.sources
                FROM client_profiles c
                WHERE c.product_id = ? AND (? = '' OR c.country = ?)
                ORDER BY c.country, c.id
            """, (product_id, country, country)).fetchall() if scope_product else []
            if profiles:
                sources = {source["slug"]: source for source in list_sources(db)}
                profiles = [{**dict(profile), "recommended_sources": [
                    sources[slug] for slug in json.loads(profile["sources"]) if slug in sources
                ]} for profile in profiles]
            capabilities = active_capacities(db, product_id)[:5] if scope_product else []
        work = daily_work(store, crm, product_id, country)
        return render(request, "agents.html", {
            **work, "products": products, "product_id": product_id, "countries": COUNTRIES,
            "scope_product": scope_product, "country": country, "profiles": profiles,
            "capabilities": capabilities, "review_mission": review_mission,
            "missions": missions, "statuses": STATUSES, "providers": PROVIDERS,
            "web_available": agent_web.configured(), "error": error, "values": values or {},
        }, 400 if error else 200)

    def mission_page(request, mission_id, error=None):
        with store.connect() as db:
            ensure_schema(db)
            mission = db.execute(MISSION_SELECT + " WHERE m.id = ?", (mission_id,)).fetchone()
            if mission is None:
                raise HTTPException(404, "Mission introuvable.")
            candidates = db.execute("""
                SELECT r.*, e.publication_year, e.reference, e.publisher, v.draft_id, d.opportunity_id,
                    (v.result_id IS NOT NULL AND v.draft_id IS NULL) AS dismissed
                FROM agent_results r LEFT JOIN agent_market_evidence e ON e.result_id = r.id
                LEFT JOIN agent_review v ON v.result_id = r.id LEFT JOIN outreach_drafts d ON d.id = v.draft_id
                WHERE r.mission_id = ? ORDER BY r.id
            """, (mission_id,)).fetchall()
            capacities = active_capacities(db, mission["product_id"])
        return render(request, "agent_mission.html", {
            "mission": mission, "candidates": candidates, "countries": COUNTRIES, "statuses": STATUSES,
            "providers": PROVIDERS, "capacities": capacities, "batch_size": agent_market.MAX_BATCH,
            "web_available": agent_web.configured(), "error": error,
        }, 400 if error else 200)

    @router.get("")
    def home(request: Request, product: int = 0, country: str = ""):
        return page(request, product, country)

    @router.post("/missions")
    def launch(request: Request, token: str = Form(), product_id: int = Form(), country: str = Form(),
               sector: str = Form(), target: str = Form(""), signal: str = Form(""),
               limit: int = Form(10), mode: str = Form("directory"), profile_id: int = Form(0)):
        require_csrf(token)
        try:
            if country not in COUNTRIES or not 1 <= limit <= 20 or mode not in PROVIDERS or profile_id < 0:
                raise ImportProblem("Vérifiez le pays, la source et le maximum compris entre 1 et 20 entreprises.")
            sector = clean(sector, 100, "Secteur", required=True)
            target = clean(target, 500, "Profil d’entreprise")
            signal = clean(signal, 300, "Signal d’achat")
            mission_id = create_mission(store, product_id, country, sector, target, signal, limit, mode, profile_id)
        except ImportProblem as exc:
            valid_country = country if country in COUNTRIES else ""
            return page(request, product_id, valid_country, error=str(exc), values={"product_id": product_id, "country": country,
                        "sector": sector[:100], "target": target[:500], "signal": signal[:300],
                        "limit": limit, "mode": mode, "profile_id": profile_id})
        return RedirectResponse(f"/agents/missions/{mission_id}", status_code=303)

    @router.get("/missions/{mission_id}")
    def details(request: Request, mission_id: int):
        return mission_page(request, mission_id)

    @router.post("/missions/{mission_id}/run")
    def run(request: Request, mission_id: int, token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            mission = db.execute(MISSION_SELECT + " WHERE m.id = ?", (mission_id,)).fetchone()
        if mission is None or mission["provider"] == "directory":
            raise HTTPException(404, "Mission à lancer introuvable.")
        if mission["provider"] == "web" and not agent_web.configured():
            return mission_page(request, mission_id, "La recherche web attend la connexion OpenAI de Torodo.")
        with store.connect() as db:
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
            destination, = retain_results(store, mission_id, (result_id,), prepare_drafts=action == "draft")
        except ImportProblem as exc:
            return mission_page(request, mission_id, str(exc))
        return RedirectResponse(destination, status_code=303)

    @router.post("/missions/{mission_id}/batch")
    def batch(request: Request, mission_id: int, token: str = Form(),
              result_ids: list[int] = Form(default=[]), capacity_id: int = Form(0)):
        require_csrf(token)
        selection = tuple(dict.fromkeys(result_ids))
        if not 1 <= len(selection) <= agent_market.MAX_BATCH or min(selection) < 1 or capacity_id < 0:
            return mission_page(request, mission_id,
                                f"Sélectionnez entre 1 et {agent_market.MAX_BATCH} entreprises de cette mission.")
        try:
            retain_results(store, mission_id, selection, prepare_drafts=True, capacity_id=capacity_id)
        except ImportProblem as exc:
            return mission_page(request, mission_id, str(exc))
        return RedirectResponse(f"/agents/missions/{mission_id}#brouillons-mission", status_code=303)

    @router.post("/missions/{mission_id}/results/{result_id}/decision")
    def decision(mission_id: int, result_id: int, token: str = Form(), action: str = Form()):
        require_csrf(token)
        if action not in {"dismiss", "restore"}:
            raise HTTPException(400, "Action inconnue.")
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""
                SELECT 1 FROM agent_results r JOIN agent_missions m ON m.id = r.mission_id
                WHERE m.id = ? AND r.id = ? AND m.status = 'ready'
            """, (mission_id, result_id)).fetchone():
                raise HTTPException(404, "Résultat introuvable.")
            if action == "dismiss":
                db.execute("INSERT OR IGNORE INTO agent_review(result_id, draft_id) VALUES (?, NULL)", (result_id,))
            else:
                db.execute("DELETE FROM agent_review WHERE result_id = ? AND draft_id IS NULL", (result_id,))
        return RedirectResponse(f"/agents/missions/{mission_id}#resultat-{result_id}", status_code=303)

    return router
