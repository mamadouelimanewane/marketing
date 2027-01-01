from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.recurring import first_period_at_or_after, prepare_due_drafts
from marketing.sales_cycle_store import create_subscriptions, ensure_schema
from marketing.storage import Storage


class BillingTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "fiction.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="bill-test"),
                                                   base_url="http://localhost"))
        self.today = date.today().isoformat()
        self.start = (date.today() - timedelta(days=40)).isoformat()
        self.yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.post("/launches/cabinet")

    def post(self, path, **values):
        return self.client.post(path, data={"token": "bill-test", **values})

    def signed_contract(self):
        lines = [
            {"label": "Assistance ponctuelle", "cadence": "once", "quantity": 1, "unit_price": 50000},
            {"label": "Abonnement Cabinet 360", "cadence": "month", "quantity": 2, "unit_price": 20000},
        ]
        with self.store.connect() as db:
            ensure_schema(db)
            profile = db.execute("""
                SELECT p.id, c.id AS profile FROM products p JOIN client_profiles c ON p.id = c.product_id
                WHERE p.name = 'Cabinet 360' AND c.country = 'SN'
            """).fetchone()
            db.execute("""
                INSERT INTO prospects(id, country, name, name_key, sector, website, domain, registry_id, registry_key)
                VALUES (710, 'SN', 'Cabinet Fictif du Manguier', 'cabinet fictif du manguier', 'Expertise comptable', '', '', '', '')
            """)
            db.execute("INSERT INTO opportunities(id, product_id, prospect_id, profile_id) VALUES (710, ?, 710, ?)",
                       (profile["id"], profile["profile"]))
            db.execute("""
                INSERT INTO quote_versions(id, opportunity_id, number, draft_revision, organization, product_name,
                    currency, valid_until, terms, lines)
                VALUES (710, 710, 1, 0, 'Cabinet Fictif du Manguier', 'Cabinet 360', 'XOF', '', '', ?)
            """, (json.dumps(lines),))
            db.execute("""
                INSERT INTO customer_contracts(id, quote_version_id, opportunity_id, title, scope, starts_on, ends_on,
                    signature_on, signature_ref)
                VALUES (710, 710, 710, 'Contrat fictif', '', ?, '', ?, 'FICTIF / MANGUIER-1')
            """, (self.start, self.today))
            contract = db.execute("SELECT * FROM customer_contracts WHERE id = 710").fetchone()
            version = db.execute("SELECT * FROM quote_versions WHERE id = 710").fetchone()
            create_subscriptions(db, contract, version)
            subscription = db.execute("SELECT * FROM customer_subscriptions WHERE contract_id = 710").fetchone()
            return profile["id"], subscription["id"]

    def test_draft_uses_signed_contract_and_subscription_period_without_accepting_payment(self):
        product, sub_id = self.signed_contract()
        result = self.post("/contrats/710/facturation")
        self.assertEqual(result.status_code, 200)
        self.assertIn("50 000 F CFA", result.text)
        self.assertIn("À confirmer", result.text)
        self.assertNotIn("Abonnement Cabinet 360", result.text)
        self.assertEqual(self.post("/contrats/710/facturation").url, result.url)

        path = f"/abonnements/{sub_id}/facturation"
        self.assertIn(self.start, self.client.get(path).text)
        self.assertEqual(self.post(path, period_on=self.today).status_code, 409)
        recurring = self.post(path, period_on=self.start)
        self.assertEqual(recurring.status_code, 200)
        self.assertIn("40 000 F CFA", recurring.text)
        self.assertNotIn("Assistance ponctuelle", recurring.text)
        self.assertEqual(self.post(path, period_on=self.start).url, recurring.url)
        self.assertIn("Ouvrir le brouillon", self.client.get(path).text)
        self.assertIn("Cabinet Fictif du Manguier", self.client.get(f"/facturation?product={product}").text)
        self.assertNotIn("Cabinet Fictif du Manguier", self.client.get("/facturation?mode=simulation").text)

        bill = recurring.url.path
        search = self.client.get("/recherche", params={"q": "facture Manguier", "kind": "customers", "product": product})
        self.assertEqual(search.status_code, 200)
        self.assertIn(f'href="{bill}"', search.text)
        other_scope = self.client.get("/recherche", params={"q": "facture Manguier", "kind": "customers", "product": 1})
        self.assertNotIn(f'href="{bill}"', other_scope.text)
        self.assertEqual(self.post(bill + "/ouvrir-simulation", revision=1).status_code, 409)
        self.assertEqual(self.post(bill + "/reglements-simules", amount="100", channel="bank",
                                   reference="FICTIF-REAL", received_on=self.today, evidence="Référence fictive").status_code, 409)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_simulated_receipts").fetchone()[0], 0)

    def test_simulated_partial_balance_retry_full_payment_and_correction(self):
        opened = self.post("/facturation/simulation")
        self.assertEqual(opened.status_code, 200)
        self.assertIn("Cabinet fictif du Baobab", opened.text)
        self.assertEqual(self.post("/facturation/simulation").url, opened.url)
        self.assertNotIn("Cabinet fictif du Baobab", self.client.get("/facturation").text)
        search = self.client.get("/recherche", params={"q": "Baobab", "kind": "customers"})
        self.assertNotIn("Brouillon de facture · Cabinet 360", search.text)
        path = opened.url.path
        revisions = {"revision": 1, "planned_on": self.start, "due_on": self.yesterday, "tax_amount": "0"}
        self.assertEqual(self.post(path, **revisions).status_code, 400)
        self.assertEqual(self.post(path, **revisions, tax_basis="Hypothèse du scénario").status_code, 200)
        self.assertEqual(self.post(path + "/ouvrir-simulation", revision=1).status_code, 409)
        simulated = self.post(path + "/ouvrir-simulation", revision=2)
        self.assertEqual(simulated.status_code, 200)
        self.assertIn("En retard", simulated.text)
        self.assertIn("60 000 F CFA", simulated.text)

        receipt = {"channel": "bank", "reference": "BAOBAB-01", "received_on": self.today,
                   "evidence": "Justificatif fictif A", "amount": "25000"}
        action = path + "/reglements-simules"
        self.assertEqual(self.post(action, **receipt, token="invalid").status_code, 403)
        partial = self.post(action, **receipt)
        self.assertEqual(partial.status_code, 200)
        self.assertIn("Partiellement réglée", partial.text)
        self.assertIn("35 000 F CFA", partial.text)
        self.assertEqual(self.post(action, **{**receipt, "reference": " baobab-01 "}).status_code, 200)
        self.assertEqual(self.post(action, **{**receipt, "amount": "26000"}).status_code, 409)
        self.assertEqual(self.post(action, **{**receipt, "reference": "BAOBAB-02", "amount": "35001"}).status_code, 409)
        paid = self.post(action, **{**receipt, "reference": "BAOBAB-02", "amount": "35000", "evidence": "Justificatif fictif B"})
        self.assertEqual(paid.status_code, 200)
        self.assertIn("Soldée", paid.text)
        with self.store.connect() as db:
            rows = db.execute("SELECT id, amount FROM billing_simulated_receipts ORDER BY id").fetchall()
            self.assertEqual([row["amount"] for row in rows], [25000, 35000])
            second = rows[1]["id"]
        reversed_payment = self.post(f"{action}/{second}/annuler", reason="Correction fictive")
        self.assertEqual(reversed_payment.status_code, 200)
        self.assertIn("35 000 F CFA", reversed_payment.text)
        self.assertIn("Correction fictive", reversed_payment.text)
        self.assertIn("Partiellement réglée", reversed_payment.text)
        self.assertEqual(self.post(f"{action}/{second}/annuler", reason="Autre motif").status_code, 409)
        self.assertEqual(self.post(action, **{**receipt, "reference": "BAOBAB-02", "amount": "35000",
                                             "evidence": "Justificatif fictif B"}).status_code, 409)


    def test_active_recurrence_prepares_a_single_draft_and_skips_a_suspension(self):
        _, subscription_id = self.signed_contract()
        root = f"/abonnements/{subscription_id}/recurrence"
        settings = {"revision": 0, "enabled": "true", "payment_days": 14}
        self.assertEqual(self.post(root, **settings).status_code, 409)
        self.assertEqual(self.post(f"/abonnements/{subscription_id}", revision=1, action="activate").status_code, 200)
        self.assertEqual(self.post(root, **settings).status_code, 200)
        with self.store.connect() as db:
            first = date.fromisoformat(db.execute("SELECT next_on FROM billing_recurrences").fetchone()["next_on"])
        self.assertEqual(prepare_due_drafts(self.store, today=first), 1)
        self.assertEqual(prepare_due_drafts(self.store, today=first), 0)
        with self.store.connect() as db:
            invoice = db.execute("SELECT * FROM billing_drafts WHERE subscription_id = ?", (subscription_id,)).fetchone()
            second = date.fromisoformat(db.execute("SELECT next_on FROM billing_recurrences").fetchone()["next_on"])
            self.assertEqual(invoice["mode"], "draft")
            self.assertIsNone(invoice["tax_amount"])
            self.assertIsNone(invoice["simulated_on"])
            self.assertEqual(invoice["subtotal"], 40000)
            self.assertEqual(invoice["period_on"], first.isoformat())
            self.assertEqual(invoice["due_on"], (first + timedelta(days=14)).isoformat())
        calendar = self.client.get(f"/abonnements/{subscription_id}/facturation")
        self.assertIn(f'/facturation/{invoice["id"]}', calendar.text)
        self.assertEqual(self.post(f"/abonnements/{subscription_id}", revision=2, action="pause",
                                   note="Suspension fictive").status_code, 200)
        self.assertEqual(prepare_due_drafts(self.store, today=second), 0)
        self.assertEqual(self.post(f"/abonnements/{subscription_id}", revision=3, action="resume").status_code, 200)
        resumed = second + timedelta(days=2)
        with self.store.connect() as db:
            db.execute("UPDATE subscription_events SET created_at = ? WHERE action = 'resume'",
                       (resumed.isoformat(),))
        self.assertEqual(prepare_due_drafts(self.store, today=resumed), 0)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_drafts").fetchone()[0], 1)
            self.assertGreater(db.execute("SELECT next_on FROM billing_recurrences").fetchone()["next_on"],
                               resumed.isoformat())
        self.assertEqual(first_period_at_or_after({"starts_on": "2024-02-29", "cadence": "year", "ends_on": ""},
                                                  "2028-02-01"), (4, "2028-02-29"))
