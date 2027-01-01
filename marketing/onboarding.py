"""Checklists de mise en service rattachées aux abonnements."""
from datetime import date

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import sales_cycle_store as cycle
from .crm_storage import activity
from .sales_cycle import PAGE_SIZE, checked_date, checked_text, page_args, subscription_for


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS customer_onboarding (
        subscription_id INTEGER PRIMARY KEY REFERENCES customer_subscriptions(id),
        owner TEXT NOT NULL DEFAULT '',
        target_on TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS customer_onboarding_steps (
        subscription_id INTEGER NOT NULL REFERENCES customer_onboarding(subscription_id),
        position INTEGER NOT NULL,
        title TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'todo' CHECK(state IN ('todo','blocked','done')),
        note TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(subscription_id, position)
    )""",
)
STEP_STATES = {"todo": "À faire", "blocked": "Bloquée", "done": "Terminée"}
FILTERS = {"": "Tous les dossiers", "open": "À traiter", "blocked": "Avec blocage",
           "ready": "Checklist terminée"}
CABINET_STEPS = (
    "Valider le périmètre du pilote et son interlocuteur",
    "Préparer l’espace du cabinet et définir les droits d’accès",
    "Préparer un dossier d’exemple avec des données fictives",
    "Former le référent et contrôler le premier parcours",
    "Consigner la recette et la date de mise en service",
)
DEFAULT_STEPS = (
    "Valider le périmètre et le référent",
    "Préparer l’espace et les droits d’accès",
    "Vérifier un premier parcours avec des données fictives",
    "Consigner la recette et la date de mise en service",
)
BOARD = """
    WITH progress AS (
        SELECT subscription_id, COUNT(*) AS steps,
               SUM(state = 'done') AS completed, SUM(state = 'blocked') AS blocked
        FROM customer_onboarding_steps GROUP BY subscription_id
    )
    SELECT s.id, s.status, c.ends_on, v.organization, v.product_name, o.product_id,
           COALESCE(k.target_on, s.starts_on) AS target_on, k.owner,
           COALESCE(progress.steps, 0) AS steps, COALESCE(progress.completed, 0) AS completed,
           COALESCE(progress.blocked, 0) AS blocked
    FROM customer_subscriptions s JOIN customer_contracts c ON c.id = s.contract_id
    JOIN quote_versions v ON v.id = c.quote_version_id JOIN opportunities o ON o.id = c.opportunity_id
    LEFT JOIN customer_onboarding k ON k.subscription_id = s.id
    LEFT JOIN progress ON progress.subscription_id = s.id
    WHERE (k.subscription_id IS NOT NULL OR s.status = 'planned')
          AND (:product = 0 OR o.product_id = :product)
          AND CASE :state WHEN 'blocked' THEN progress.blocked > 0
                  WHEN 'ready' THEN progress.completed = progress.steps
                  WHEN 'open' THEN s.status <> 'cancelled' AND (k.subscription_id IS NULL OR progress.completed < progress.steps)
                  ELSE 1 END
    ORDER BY CASE WHEN s.status = 'cancelled' THEN 2 WHEN progress.completed = progress.steps THEN 1 ELSE 0 END,
             target_on, s.id LIMIT :limit OFFSET :offset
"""


def ensure_schema(db):
    cycle.ensure_schema(db)
    for statement in SCHEMA:
        db.execute(statement)


def progress_label(steps, completed, blocked):
    if not steps:
        return "À préparer"
    if completed == steps:
        return "Checklist terminée"
    return "Bloquée" if blocked else "En cours"


def board_row(row, today):
    return {**dict(row), "progress": progress_label(row["steps"], row["completed"], row["blocked"]),
            "late": row["status"] != "cancelled" and (not row["steps"] or row["completed"] < row["steps"])
            and row["target_on"] < today}


def checked_plan(db, current, revision):
    plan = db.execute("SELECT * FROM customer_onboarding WHERE subscription_id = ?", (current["id"],)).fetchone()
    if current["status"] == "cancelled" or not plan or revision != plan["revision"]:
        raise HTTPException(409, "La checklist a changé ou le dossier est clos. Rechargez le suivi.")
    return plan


def routes(store, render, require_csrf):
    router = APIRouter()

    @router.get("/mise-en-service")
    def index(request: Request, product: int = 0, state: str = "", page: int = 1):
        limit, offset = page_args(product, page)
        if state not in FILTERS:
            raise HTTPException(400, "Choisissez un état de mise en service.")
        today = date.today().isoformat()
        with store.connect() as db:
            ensure_schema(db)
            rows = db.execute(BOARD, {"product": product, "state": state, "limit": limit, "offset": offset}).fetchall()
        return render(request, "onboarding_list.html", {
            "rows": [board_row(row, today) for row in rows[:PAGE_SIZE]], "products": store.catalogue(),
            "product": product, "state": state, "page": page, "more": len(rows) > PAGE_SIZE,
            "filters": FILTERS, "subscription_states": cycle.SUBSCRIPTION_STATUSES,
        })

    @router.get("/abonnements/{subscription_id}/mise-en-service")
    def detail(request: Request, subscription_id: int):
        with store.connect() as db:
            ensure_schema(db)
            current = subscription_for(db, subscription_id)
            plan = db.execute("SELECT * FROM customer_onboarding WHERE subscription_id = ?", (subscription_id,)).fetchone()
            steps = db.execute("""
                SELECT * FROM customer_onboarding_steps WHERE subscription_id = ? ORDER BY position
            """, (subscription_id,)).fetchall()
        completed = sum(step["state"] == "done" for step in steps)
        blocked = sum(step["state"] == "blocked" for step in steps)
        return render(request, "onboarding.html", {
            "current": current, "plan": plan, "steps": steps, "completed": completed, "blocked": blocked,
            "label": progress_label(len(steps), completed, blocked), "states": STEP_STATES,
            "subscription_states": cycle.SUBSCRIPTION_STATUSES, "today": date.today().isoformat(),
        })

    @router.post("/abonnements/{subscription_id}/mise-en-service")
    def start(subscription_id: int, token: str = Form()):
        require_csrf(token)
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = subscription_for(db, subscription_id)
            if current["status"] == "cancelled":
                raise HTTPException(409, "L’abonnement est résilié.")
            exists = db.execute("SELECT 1 FROM customer_onboarding WHERE subscription_id = ?", (subscription_id,)).fetchone()
            if not exists:
                db.execute("INSERT INTO customer_onboarding(subscription_id, target_on) VALUES (?, ?)",
                           (subscription_id, current["starts_on"]))
                checklist = CABINET_STEPS if current["product_name"] == "Cabinet 360" else DEFAULT_STEPS
                for position, title in enumerate(checklist, 1):
                    db.execute("""
                        INSERT INTO customer_onboarding_steps(subscription_id, position, title) VALUES (?, ?, ?)
                    """, (subscription_id, position, title))
                activity(db, current["opportunity_id"], "Mise en service préparée", current["product_name"])
        return RedirectResponse(f"/abonnements/{subscription_id}/mise-en-service", status_code=303)

    @router.post("/abonnements/{subscription_id}/mise-en-service/plan")
    def save_plan(subscription_id: int, token: str = Form(), revision: int = Form(ge=1), target_on: str = Form(),
                  owner: str = Form(""), note: str = Form("")):
        require_csrf(token)
        target_on = checked_date(target_on)
        owner = checked_text(owner, 120, "Limitez le nom du référent à 120 caractères.")
        note = checked_text(note, 1500, "Limitez la note à 1 500 caractères.")
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = subscription_for(db, subscription_id)
            plan = checked_plan(db, current, revision)
            if current["ends_on"] and target_on > current["ends_on"]:
                raise HTTPException(400, "La date cible doit se situer avant la fin du contrat ou le jour même.")
            if (target_on, owner, note) != (plan["target_on"], plan["owner"], plan["note"]):
                db.execute("""
                    UPDATE customer_onboarding SET target_on = ?, owner = ?, note = ?, revision = revision + 1
                    WHERE subscription_id = ?
                """, (target_on, owner, note, subscription_id))
                activity(db, current["opportunity_id"], "Plan de mise en service mis à jour", target_on)
        return RedirectResponse(f"/abonnements/{subscription_id}/mise-en-service", status_code=303)

    @router.post("/abonnements/{subscription_id}/mise-en-service/{position}")
    def update_step(subscription_id: int, position: int, token: str = Form(), revision: int = Form(ge=1),
                    state: str = Form(), note: str = Form("")):
        require_csrf(token)
        if state not in STEP_STATES:
            raise HTTPException(400, "Choisissez l’état de l’étape.")
        note = checked_text(note, 800, "Documentez le blocage ou la remarque en 800 caractères au maximum.",
                            required=state == "blocked")
        with store.connect() as db:
            ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = subscription_for(db, subscription_id)
            checked_plan(db, current, revision)
            step = db.execute("SELECT * FROM customer_onboarding_steps WHERE subscription_id = ? AND position = ?",
                              (subscription_id, position)).fetchone()
            if not step:
                raise HTTPException(404, "Étape introuvable.")
            if (state, note) != (step["state"], step["note"]):
                db.execute("""
                    UPDATE customer_onboarding_steps SET state = ?, note = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE subscription_id = ? AND position = ?
                """, (state, note, subscription_id, position))
                db.execute("UPDATE customer_onboarding SET revision = revision + 1 WHERE subscription_id = ?", (subscription_id,))
                activity(db, current["opportunity_id"], "Étape de mise en service mise à jour",
                         f"{step['title']} · {STEP_STATES[state]}")
        return RedirectResponse(f"/abonnements/{subscription_id}/mise-en-service#etape-{position}", status_code=303)

    return router
