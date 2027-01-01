from datetime import date, timedelta

from .crm_storage import CLOSED, REPLY_ACTIVITY
from .demo_storage import now_epoch
from .outreach_storage import LIST as DRAFT_LIST, PENDING_DRAFT
from .sales_cycle_store import due_state
from .source_catalogue import COUNTRIES


DIMENSIONS = {
    "product": "Produit", "profile": "Profil client", "country": "Pays",
    "source": "Source de la preuve", "channel": "Canal du premier contact",
}

# The first recorded introduction supplies its own observation and delivery channel.
# Before any introduction, attribution is limited to an explicitly qualified observation.
COHORT = """
    WITH cohort AS (
        SELECT o.stage, pr.country,
            p.id AS product_id, p.name AS product_name, cp.id AS profile_id,
            cp.name || ' · ' || p.name || ' · ' || cp.country AS profile_name,
            src.id AS source_id, COALESCE(src.name, 'Source non attribuée') AS source_name,
            first.draft_id IS NOT NULL AS contacted,
            CASE WHEN first.draft_id IS NULL THEN 'Aucun courriel consigné'
                 WHEN g.id IS NOT NULL THEN 'Gmail'
                 ELSE 'Courriel envoyé manuellement' END AS channel,
            EXISTS(SELECT 1 FROM crm_activity a WHERE a.opportunity_id = o.id AND a.action = :reply) AS replied,
            EXISTS(SELECT 1 FROM demo_spaces d WHERE d.opportunity_id = o.id AND d.opened_at IS NOT NULL) AS opened,
            EXISTS(SELECT 1 FROM demo_spaces d WHERE d.opportunity_id = o.id AND d.activated_at IS NOT NULL) AS activated,
            EXISTS(SELECT 1 FROM demo_spaces d JOIN demo_steps step ON step.demo_id = d.id
                   WHERE d.opportunity_id = o.id GROUP BY d.id HAVING COUNT(*) = 3) AS completed
        FROM opportunities o JOIN products p ON p.id = o.product_id
        JOIN client_profiles cp ON cp.id = o.profile_id JOIN prospects pr ON pr.id = o.prospect_id
        LEFT JOIN qualifications q ON q.opportunity_id = o.id
        LEFT JOIN outreach_sends first ON first.draft_id = (
            SELECT s.draft_id FROM outreach_sends s JOIN outreach_drafts d ON d.id = s.draft_id
            WHERE d.opportunity_id = o.id AND d.kind = 'intro' ORDER BY s.sent_at, s.draft_id LIMIT 1
        )
        LEFT JOIN outreach_reviews r ON r.id = first.review_id
        LEFT JOIN outreach_versions v ON v.id = r.version_id
        LEFT JOIN gmail_attempts g ON g.draft_id = first.draft_id AND g.review_id = first.review_id AND g.state = 'sent'
        LEFT JOIN prospect_observations po ON po.id = COALESCE(v.observation_id, q.signal_observation, q.fit_observation)
        LEFT JOIN prospect_sources src ON src.id = po.source_id
        WHERE (:product = 0 OR o.product_id = :product)
    )
"""

GROUP_COLUMNS = {
    "product": ("product_id", "product_name"), "profile": ("profile_id", "profile_name"),
    "country": ("country", "country"), "source": ("source_id", "source_name"), "channel": ("channel", "channel"),
}

METRICS = {
    "opportunities": "Opportunités", "contacted": "Premier courriel", "replied": "Réponse consignée",
    "opened": "Démo ouverte", "activated": "Démo activée", "completed": "Démo terminée",
    "won": "Gagnées", "lost": "Perdues",
}


def results(store, product, group):
    key, label = GROUP_COLUMNS[group]
    # Both column names come from GROUP_COLUMNS, never from request data.
    with store.connect() as db:
        report = db.execute(COHORT + f"""
            SELECT {label} AS label, COUNT(*) AS opportunities, SUM(contacted) AS contacted,
                SUM(replied) AS replied, SUM(opened) AS opened, SUM(activated) AS activated,
                SUM(completed) AS completed, SUM(stage = 'won') AS won, SUM(stage = 'lost') AS lost
            FROM cohort GROUP BY {key}, {label} ORDER BY opportunities DESC, label COLLATE NOCASE
        """, {"product": product, "reply": REPLY_ACTIVITY}).fetchall()
        losses = db.execute("""
            SELECT o.id, o.closure_note, p.name AS product_name, a.name AS prospect_name, o.closed_at
            FROM opportunities o JOIN products p ON p.id = o.product_id JOIN prospects a ON a.id = o.prospect_id
            WHERE o.stage = 'lost' AND (:product = 0 OR o.product_id = :product)
            ORDER BY o.closed_at DESC, o.id DESC LIMIT 5
        """, {"product": product}).fetchall()
    rows = [dict(row) for row in report]
    if group == "country":
        for row in rows:
            row["label"] = COUNTRIES.get(row["label"], row["label"])
    totals = {name: sum(row[name] for row in rows) for name in METRICS}
    return {"report": rows, "metrics": METRICS, "totals": totals, "losses": losses}


def subscription_alerts(store, product):
    today = date.today()
    soon = (today + timedelta(days=30)).isoformat()
    with store.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'customer_subscriptions'").fetchone():
            return []
        rows = db.execute("""
            SELECT s.id, s.status, s.starts_on, s.next_renewal, c.ends_on, v.organization, v.product_name,
                CASE WHEN c.ends_on <> '' AND c.ends_on < :today THEN c.ends_on
                     WHEN s.status = 'planned' AND s.starts_on <= :today THEN s.starts_on
                     WHEN s.status = 'active' AND s.next_renewal <= :soon THEN s.next_renewal
                     ELSE c.ends_on END AS attention_on
            FROM customer_subscriptions s JOIN customer_contracts c ON c.id = s.contract_id
            JOIN quote_versions v ON v.id = c.quote_version_id
            JOIN opportunities o ON o.id = c.opportunity_id
            WHERE s.status <> 'cancelled' AND (:product = 0 OR o.product_id = :product)
                AND ((s.status = 'planned' AND s.starts_on <= :today)
                    OR (s.status = 'active' AND s.next_renewal <= :soon)
                    OR (c.ends_on <> '' AND c.ends_on <= :soon))
            ORDER BY attention_on, s.id LIMIT 5
        """, {"product": product, "today": today.isoformat(), "soon": soon}).fetchall()
    return [{**dict(row), "alert": due_state(row, today.isoformat(), soon)} for row in rows]


def daily_work(store, crm, product, country=""):
    today = date.today().isoformat()
    records, due = crm.board(product, "", country)
    open_records = [row for row in records if row["stage"] not in CLOSED]
    promising = sorted(
        (row for row in open_records if row["score"] > 0),
        key=lambda row: (-row["score"], row["next_due"] or "9999-12-31", row["id"]),
    )
    with store.connect() as db:
        drafts = db.execute("SELECT queue.*, COUNT(*) OVER () AS queue_total FROM (" + DRAFT_LIST + f"""
            WHERE (:product = 0 OR o.product_id = :product) AND ({PENDING_DRAFT})
                AND (:country = '' OR a.country = :country)
            ) AS queue ORDER BY queue.written_at, queue.id LIMIT 5
        """, {"product": product, "country": country}).fetchall()
        demos = db.execute("""
            SELECT d.id, d.title, d.opened_at, d.activated_at, p.name AS product_name, a.name AS prospect_name,
                strftime('%Y-%m-%d %H:%M', d.expires_at, 'unixepoch') AS expires_on, COUNT(*) OVER () AS queue_total
            FROM demo_spaces d JOIN opportunities o ON o.id = d.opportunity_id
            JOIN products p ON p.id = o.product_id JOIN prospects a ON a.id = o.prospect_id
            WHERE d.revoked_at IS NULL AND d.expires_at > :now AND (:product = 0 OR o.product_id = :product)
                AND (:country = '' OR a.country = :country)
            ORDER BY d.expires_at, d.id LIMIT 5
        """, {"product": product, "country": country, "now": now_epoch()}).fetchall()
    return {"promising": promising[:5], "due": due[:5], "drafts": drafts, "demos": demos, "today": today,
            "daily_counts": {"open": len(open_records), "due": len(due),
                             "drafts": drafts[0]["queue_total"] if drafts else 0,
                             "demos": demos[0]["queue_total"] if demos else 0}}
