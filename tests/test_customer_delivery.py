from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.sales_cycle_store import create_subscriptions, ensure_schema
from marketing.storage import Storage
from marketing.vault import KEY_VARIABLE, MAX_BYTES


PDF = b"%PDF-1.4\n% Cabinet des Lucioles - document fictif uniquement\n%%EOF\n"


class CustomerDeliveryTests(TestCase):
    def setUp(self):
        self.store = Storage(Path(self.enterContext(TemporaryDirectory())) / "test.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="delivery-test"),
                                                   base_url="http://localhost"))
        self.enterContext(patch.dict("os.environ", {KEY_VARIABLE: "63" * 32}))
        self.today = date.today().isoformat()
        self.tomorrow = (date.today() + timedelta(days=1)).isoformat()
        self.post("/launches/cabinet")
        with self.store.connect() as db:
            ensure_schema(db)
            product = db.execute("""
                SELECT p.id, f.id AS profile FROM products p JOIN client_profiles f ON p.id = f.product_id
                WHERE p.name = 'Cabinet 360' AND f.country = 'SN'
            """).fetchone()
            self.product_id = product["id"]
            for identifier, name in ((811, "Cabinet fictif des Lucioles"), (812, "Cabinet fictif des Étoiles")):
                db.execute("""
                    INSERT INTO prospects(id, name, name_key, country, sector, website, domain, registry_id, registry_key)
                    VALUES (?, ?, ?, 'SN', 'Expertise comptable', '', '', '', '')
                """, (identifier, name, name.lower()))
                db.execute("INSERT INTO opportunities(id, prospect_id, product_id, profile_id) VALUES (?, ?, ?, ?)",
                           (identifier, identifier, product["id"], product["profile"]))
                lines = json.dumps([
                    {"label": "Pilote mensuel", "cadence": "month", "quantity": 2, "unit_price": 25000},
                    {"label": "Option annuelle fictive", "cadence": "year", "quantity": 1, "unit_price": 10000},
                ])
                db.execute("""
                    INSERT INTO quote_versions(id, opportunity_id, number, draft_revision, organization, product_name,
                        currency, valid_until, terms, lines) VALUES (?, ?, 1, 0, ?, 'Cabinet 360', 'XOF', '', '', ?)
                """, (identifier, identifier, name, lines))
                db.execute("""
                    INSERT INTO customer_contracts(id, quote_version_id, opportunity_id, title, scope, starts_on, ends_on,
                        signature_on, signature_ref)
                    VALUES (?, ?, ?, 'Convention fictive du pilote', '', ?, '', ?, 'FICTIF/TEST')
                """, (identifier, identifier, identifier, self.today, self.today))
                if identifier == 811:
                    contract = db.execute("SELECT * FROM customer_contracts WHERE id = ?", (identifier,)).fetchone()
                    version = db.execute("SELECT * FROM quote_versions WHERE id = ?", (identifier,)).fetchone()
                    create_subscriptions(db, contract, version)
            monthly = db.execute("SELECT id FROM customer_subscriptions WHERE cadence = 'month'").fetchone()
            annually = db.execute("SELECT id FROM customer_subscriptions WHERE cadence = 'year'").fetchone()
            self.month = monthly["id"]
            self.year = annually["id"]
        self.onboarding = f"/abonnements/{self.month}/mise-en-service"
        self.contract_vault = "/contrats/811/justificatifs"
        self.subscription_vault = f"/abonnements/{self.month}/justificatifs"

    def post(self, path, **values):
        return self.client.post(path, data={"token": "delivery-test", **values})

    def upload(self, path, *, body=PDF, filename="preuve-fictive.pdf", title="Compte rendu fictif", category="setup",
               token="delivery-test"):
        return self.client.post(path, data={"token": token, "title": title, "category": category},
                                files={"file": (filename, body, "application/pdf")})

    def test_onboarding_tracks_blockage_owner_readiness_and_activation(self):
        initial = self.client.get(f"/mise-en-service?product={self.product_id}")
        self.assertIn("À préparer", initial.text)
        self.assertIn(self.onboarding, initial.text)
        self.assertIn("Mise en service", self.client.get(f"/abonnements/{self.month}").text)
        self.assertEqual(self.post(self.onboarding, token="invalid").status_code, 403)
        plan = self.post(self.onboarding)
        self.assertEqual(plan.status_code, 200)
        self.assertIn("Préparer un dossier d’exemple avec des données fictives", plan.text)
        self.assertIn("0 étape terminée sur 5", plan.text)
        self.assertEqual(self.post(self.onboarding).status_code, 200)
        scheduled = self.post(self.onboarding + "/plan", revision=1, target_on=self.tomorrow,
                              owner="Référent de test", note="Pilote fictif")
        self.assertEqual(scheduled.status_code, 200)
        self.assertIn("Référent de test", scheduled.text)
        self.assertEqual(self.post(self.onboarding + "/1", revision=1, state="done").status_code, 409)
        self.assertEqual(self.post(self.onboarding + "/1", revision=2, state="blocked").status_code, 400)
        blocked = self.post(self.onboarding + "/1", revision=2, state="blocked", note="Accès fictif en attente.")
        self.assertEqual(blocked.status_code, 200)
        self.assertIn("Accès fictif en attente.", blocked.text)
        self.assertIn(self.onboarding, self.client.get("/mise-en-service?state=blocked").text)

        for step in range(1, 6):
            done = self.post(f"{self.onboarding}/{step}", revision=step + 2, state="done")
            self.assertEqual(done.status_code, 200)
        self.assertIn("5 étapes terminées sur 5", done.text)
        self.assertIn(self.onboarding, self.client.get("/mise-en-service?state=ready").text)
        self.assertNotIn(self.onboarding, self.client.get("/mise-en-service?state=blocked").text)
        activated = self.post(f"/abonnements/{self.month}", revision=1, action="activate", note="Mise en service fictive")
        self.assertEqual(activated.status_code, 200)
        self.assertIn("Mise en service fictive", activated.text)

    def test_vault_encrypts_and_scopes_uploads_and_archives(self):
        self.assertIn("Le coffre est prêt", self.client.get("/justificatifs").text)
        portrait = self.client.get("/contrats/811")
        self.assertIn(self.contract_vault, portrait.text)
        self.assertEqual(self.upload(self.contract_vault, token="invalid").status_code, 403)
        self.assertEqual(self.upload(self.contract_vault, filename="preuve.html").status_code, 400)
        self.assertEqual(self.upload(self.contract_vault, body=b"<html>ceci reste fictif</html>").status_code, 400)
        self.assertEqual(self.upload(self.contract_vault, body=b"a" * (MAX_BYTES + 1)).status_code, 413)
        with patch.dict("os.environ", {KEY_VARIABLE: ""}):
            self.assertEqual(self.upload(self.contract_vault).status_code, 503)

        posted = self.upload(self.contract_vault, title="Signature fictive", category="proof")
        self.assertEqual(posted.status_code, 200)
        self.assertIn("Signature fictive", posted.text)
        self.assertEqual(self.upload(self.contract_vault, title="Copie", category="proof").status_code, 200)
        self.assertEqual(self.upload(self.subscription_vault).status_code, 200)
        with self.store.connect() as db:
            rows = db.execute("SELECT id, encrypted FROM customer_documents ORDER BY id").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(PDF not in row["encrypted"] for row in rows))
            self.assertNotEqual(rows[0]["encrypted"], rows[1]["encrypted"])
            parent, child = (row["id"] for row in rows)

        inherited = self.client.get(f"{self.subscription_vault}/{parent}")
        self.assertEqual(inherited.content, PDF)
        self.assertIn("attachment", inherited.headers["content-disposition"])
        self.assertEqual(inherited.headers["cache-control"], "private, no-store")
        self.assertEqual(self.client.get(f"{self.contract_vault}/{child}").content, PDF)
        self.assertEqual(self.client.get(f"/abonnements/{self.year}/justificatifs/{child}").status_code, 404)
        self.assertEqual(self.client.get(f"/contrats/812/justificatifs/{parent}").status_code, 404)
        self.assertEqual(self.post(f"{self.subscription_vault}/{parent}/etat", action="archive", reason="Test").status_code, 409)
        archived = self.post(f"{self.contract_vault}/{parent}/etat", action="archive", reason="Classement fictif")
        self.assertEqual(archived.status_code, 200)
        self.assertIn("Classement fictif", archived.text)
        self.assertNotIn("Signature fictive", self.client.get(self.contract_vault).text)
        self.assertEqual(self.post(f"{self.contract_vault}/{parent}/etat", action="restore").status_code, 200)
        with patch.dict("os.environ", {KEY_VARIABLE: "72" * 32}):
            self.assertEqual(self.client.get(f"{self.contract_vault}/{parent}").status_code, 503)
        self.assertEqual(self.client.get(f"{self.contract_vault}/{parent}").content, PDF)
