from hashlib import sha256
import json
import re
import secrets
import time

from .crm_storage import CLOSED, activity
from .demo_scenarios import SCENARIOS


SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_spaces (
    id INTEGER PRIMARY KEY,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
    public_id TEXT NOT NULL UNIQUE,
    invite_hash TEXT NOT NULL UNIQUE,
    scenario TEXT NOT NULL,
    title TEXT NOT NULL,
    objective TEXT NOT NULL,
    step_one TEXT NOT NULL,
    step_two TEXT NOT NULL,
    step_three TEXT NOT NULL,
    fixture TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER,
    opened_at INTEGER,
    activated_at INTEGER
);
CREATE INDEX IF NOT EXISTS demo_opportunity ON demo_spaces(opportunity_id);
CREATE TABLE IF NOT EXISTS demo_sessions (
    session_hash TEXT PRIMARY KEY,
    demo_id INTEGER NOT NULL REFERENCES demo_spaces(id),
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS demo_sessions_by_space ON demo_sessions(demo_id);
CREATE TABLE IF NOT EXISTS demo_steps (
    demo_id INTEGER NOT NULL REFERENCES demo_spaces(id),
    number INTEGER NOT NULL CHECK(number BETWEEN 1 AND 3),
    completed_at INTEGER NOT NULL,
    PRIMARY KEY(demo_id, number)
);
"""

BASE = """
    SELECT d.*, o.product_id, o.stage, p.name AS product_name, a.name AS prospect_name,
        (SELECT COUNT(*) FROM demo_steps WHERE demo_id = d.id) AS progress
    FROM demo_spaces d JOIN opportunities o ON o.id = d.opportunity_id
    JOIN products p ON p.id = o.product_id JOIN prospects a ON a.id = o.prospect_id
"""

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SPACE = re.compile(r"[A-Za-z0-9_-]{22}")


class DemoProblem(ValueError):
    pass


def digest(value):
    return sha256(value.encode("ascii")).hexdigest()


def now_epoch():
    return int(time.time())


def active(space, now):
    return bool(space and space["revoked_at"] is None and space["expires_at"] > now)


class DemoStorage:
    def __init__(self, store):
        self.store = store

    def list(self, product_id=0):
        with self.store.connect() as db:
            return db.execute(BASE + " WHERE (? = 0 OR o.product_id = ?) ORDER BY d.id DESC",
                              (product_id, product_id)).fetchall()

    def get(self, demo_id):
        with self.store.connect() as db:
            return db.execute(BASE + " WHERE d.id = ?", (demo_id,)).fetchone()

    def for_opportunity(self, opportunity_id):
        with self.store.connect() as db:
            return db.execute(BASE + " WHERE o.id = ? ORDER BY d.id DESC", (opportunity_id,)).fetchall()

    def create(self, opportunity_id, key, title, objective, steps, days):
        invite = secrets.token_urlsafe(32)
        public_id = secrets.token_urlsafe(16)
        now = now_epoch()
        scenario = SCENARIOS[key]
        names = steps or scenario.steps
        fixture = json.dumps({
            "example": scenario.example,
            "records": (*scenario.records, ("Session fictive", f"DEMO-{digest(public_id)[:8].upper()}", "Exemple isolé")),
        }, ensure_ascii=False)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            opportunity = db.execute("SELECT * FROM opportunities WHERE id = ?", (opportunity_id,)).fetchone()
            if not opportunity or opportunity["stage"] in CLOSED:
                raise DemoProblem("Choisissez une opportunité ouverte.")
            existing = db.execute("""
                SELECT id FROM demo_spaces WHERE opportunity_id = ? AND scenario = ? AND title = ?
                    AND objective = ? AND step_one = ? AND step_two = ? AND step_three = ?
                    AND revoked_at IS NULL AND expires_at > ?
                ORDER BY id DESC LIMIT 1
            """, (opportunity_id, key, title or scenario.title, objective, *names, now)).fetchone()
            if existing:
                return existing["id"], None
            demo_id = db.execute("""
                INSERT INTO demo_spaces(opportunity_id, public_id, invite_hash, scenario, title, objective,
                    step_one, step_two, step_three, fixture, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (opportunity_id, public_id, digest(invite), key, title or scenario.title,
                  objective, *names, fixture, now, now + days * 86400)).lastrowid
            activity(db, opportunity_id, "Démo préparée", title or scenario.title)
        return demo_id, invite

    def revoke(self, demo_id):
        now = now_epoch()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            demo = db.execute("SELECT * FROM demo_spaces WHERE id = ?", (demo_id,)).fetchone()
            if demo is None:
                raise DemoProblem("Démo introuvable.")
            if demo["revoked_at"] is None:
                db.execute("UPDATE demo_spaces SET revoked_at = ? WHERE id = ?", (now, demo_id))
                db.execute("DELETE FROM demo_sessions WHERE demo_id = ?", (demo_id,))
                activity(db, demo["opportunity_id"], "Accès démo révoqué", demo["title"])

    def rotate(self, demo_id, days):
        invite = secrets.token_urlsafe(32)
        now = now_epoch()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            demo = db.execute(BASE + " WHERE d.id = ?", (demo_id,)).fetchone()
            if demo is None or demo["stage"] in CLOSED or demo["revoked_at"] is not None:
                raise DemoProblem("Préparez une nouvelle démo depuis une opportunité ouverte.")
            db.execute("UPDATE demo_spaces SET invite_hash = ?, expires_at = ? WHERE id = ?",
                       (digest(invite), now + days * 86400, demo_id))
            db.execute("DELETE FROM demo_sessions WHERE demo_id = ?", (demo_id,))
            activity(db, demo["opportunity_id"], "Lien démo renouvelé", demo["title"])
        return invite

    def redeem(self, token):
        if not TOKEN.fullmatch(token):
            return None
        now = now_epoch()
        session = secrets.token_urlsafe(32)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            demo = db.execute("SELECT * FROM demo_spaces WHERE invite_hash = ?", (digest(token),)).fetchone()
            if not active(demo, now):
                return None
            db.execute("INSERT INTO demo_sessions(session_hash, demo_id, created_at) VALUES (?, ?, ?)",
                       (digest(session), demo["id"], now))
            result = db.execute("UPDATE demo_spaces SET opened_at = ? WHERE id = ? AND opened_at IS NULL",
                                (now, demo["id"]))
            if result.rowcount:
                activity(db, demo["opportunity_id"], "Démo ouverte", demo["title"])
            return demo["public_id"], session, demo["expires_at"] - now

    @staticmethod
    def guest_space(db, public_id, session):
        if not SPACE.fullmatch(public_id) or not TOKEN.fullmatch(session):
            return None
        return db.execute("""
            SELECT d.id, d.opportunity_id, d.scenario, d.title, d.objective, d.step_one, d.step_two,
                d.step_three, d.fixture, d.expires_at, d.revoked_at,
                (SELECT COUNT(*) FROM demo_steps WHERE demo_id = d.id) AS progress
            FROM demo_spaces d JOIN demo_sessions s ON s.demo_id = d.id
            WHERE d.public_id = ? AND s.session_hash = ?
        """, (public_id, digest(session))).fetchone()

    def visit(self, public_id, session):
        with self.store.connect() as db:
            space = self.guest_space(db, public_id, session)
            return space if active(space, now_epoch()) else None

    def finish_step(self, public_id, session, step):
        now = now_epoch()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            space = self.guest_space(db, public_id, session)
            if not active(space, now):
                return False
            if step <= space["progress"]:
                return True
            if step != space["progress"] + 1 or step not in {1, 2, 3}:
                raise DemoProblem("Terminez d’abord l’étape précédente.")
            db.execute("INSERT INTO demo_steps(demo_id, number, completed_at) VALUES (?, ?, ?)",
                       (space["id"], step, now))
            if step == 1:
                db.execute("UPDATE demo_spaces SET activated_at = ? WHERE id = ?", (now, space["id"]))
                activity(db, space["opportunity_id"], "Démo activée", space["title"])
            elif step == 3:
                activity(db, space["opportunity_id"], "Parcours démo terminé", space["title"])
            return True
