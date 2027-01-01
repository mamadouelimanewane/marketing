"""Prépare les tâches commerciales sans effectuer d’envoi."""

import argparse
from datetime import date
import os
from pathlib import Path
import sqlite3
import time

from .demo_storage import now_epoch
from .outreach_storage import OutreachProblem, OutreachStorage


SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    checked_at INTEGER NOT NULL,
    due_count INTEGER NOT NULL,
    expiring_count INTEGER NOT NULL,
    prepared_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_followups (
    task_id INTEGER PRIMARY KEY REFERENCES crm_tasks(id),
    draft_id INTEGER NOT NULL REFERENCES outreach_drafts(id)
);
"""


def tick(store):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        today, now = date.today().isoformat(), now_epoch()
        candidates = db.execute("""
            SELECT t.id, t.opportunity_id, prepared.id AS contact_id,
                COALESCE(q.signal_observation, q.fit_observation,
                    (SELECT id FROM prospect_observations po WHERE po.prospect_id = o.prospect_id
                     ORDER BY last_seen DESC, id DESC LIMIT 1)) AS observation_id
            FROM crm_tasks t JOIN opportunities o ON o.id = t.opportunity_id
            JOIN outreach_contacts prepared ON prepared.id = (
                SELECT v.contact_id FROM outreach_sends s JOIN outreach_drafts d ON d.id = s.draft_id
                JOIN outreach_reviews r ON r.id = s.review_id JOIN outreach_versions v ON v.id = r.version_id
                JOIN outreach_contacts c ON c.id = v.contact_id
                JOIN outreach_permissions perm ON perm.contact_id = c.id AND perm.product_id = o.product_id
                WHERE d.opportunity_id = o.id AND d.kind = 'intro' AND c.opposed_at IS NULL
                    AND (perm.expires_on IS NULL OR perm.expires_on >= ?)
                ORDER BY s.sent_at DESC, s.draft_id DESC LIMIT 1
            )
            LEFT JOIN qualifications q ON q.opportunity_id = o.id
            WHERE t.kind = 'followup' AND t.completed_at IS NULL AND t.due_on <= ?
                AND o.stage NOT IN ('won','lost') AND NOT EXISTS (SELECT 1 FROM worker_followups w WHERE w.task_id = t.id)
            ORDER BY t.due_on, t.id LIMIT 25
        """, (today, today)).fetchall()
        for row in candidates:
            if not row["observation_id"]:
                continue
            try:
                draft = OutreachStorage.generate_in_transaction(
                    db, row["opportunity_id"], "followup", row["contact_id"], row["observation_id"], None,
                )
            except OutreachProblem:
                continue
            db.execute("INSERT INTO worker_followups(task_id, draft_id) VALUES (?, ?)", (row["id"], draft))

        due = db.execute("""
            SELECT COUNT(*) FROM crm_tasks t JOIN opportunities o ON o.id = t.opportunity_id
            WHERE t.completed_at IS NULL AND t.due_on <= ? AND o.stage NOT IN ('won','lost')
        """, (today,)).fetchone()[0]
        expiring = db.execute("""
            SELECT COUNT(*) FROM demo_spaces WHERE revoked_at IS NULL AND expires_at > ? AND expires_at <= ?
        """, (now, now + 86400)).fetchone()[0]
        prepared = db.execute("SELECT COUNT(DISTINCT draft_id) FROM worker_followups").fetchone()[0]
        db.execute("""
            INSERT OR REPLACE INTO worker_status(id, checked_at, due_count, expiring_count, prepared_count)
            VALUES (1, ?, ?, ?, ?)
        """, (now, due, expiring, prepared))


def main():
    from .agents import run_next
    from .recurring import prepare_due_drafts
    from .storage import Storage

    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=60)
    options = parser.parse_args()
    default = Path(__file__).resolve().parent.parent / "data" / "marketing.db"
    store = Storage(Path(os.environ.get("MARKETING_DB", default)))
    store.initialize()
    while True:
        try:
            tick(store)
            prepare_due_drafts(store)
            run_next(store)
        except sqlite3.OperationalError:
            if options.once:
                raise
            print("Base temporairement indisponible. Nouvel essai au prochain passage.", flush=True)
        if options.once:
            return
        time.sleep(max(15, options.interval))


if __name__ == "__main__":
    main()
