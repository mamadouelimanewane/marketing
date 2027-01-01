from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from marketing import owner_visa
from marketing.app import create_app
from marketing.sales_cycle_store import renewal_on
from marketing.storage import Storage


class SalesCycleTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "fiction.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="cycle-test"),
                                                   base_url="http://localhost"))
        self.token = "cycle-test"
        self.today = date.today()
        self.start = (self.today - timedelta(days=40)).isoformat()
        self.post("/launches/cabinet")
        with self.store.connect() as db:
            row = db.execute("""
                SELECT p.id, f.id AS profile FROM products p JOIN client_profiles f ON f.product_id = p.id
                WHERE p.name = 'Cabinet 360' AND f.country = 'SN'
            """).fetchone()
            self.product_id = row["id"]
            db.execute("""
                INSERT INTO prospects(id, name, country, name_key, sector, website, domain, registry_id, registry_key)
                VALUES (501, 'Cabinet Fictif du Baobab', 'SN', 'cabinet fictif du baobab', 'Expertise comptable', '', '', '', '')
            """)
            db.execute("INSERT INTO opportunities(id, product_id, prospect_id, profile_id) VALUES (501, ?, 501, ?)",
                       (self.product_id, row["profile"]))
        self.quote = {
            "valid_until": (self.today + timedelta(days=20)).isoformat(), "terms": "Projet fictif au Sénégal.",
            "label": ["Installation", "Abonnement Cabinet 360"], "cadence": ["once", "month"],
            "quantity": ["1", "2"], "unit_price": ["50000", "25000"],
        }

    def post(self, path, **values):
        return self.client.post(path, data={"token": self.token, **values})

    def create_versions(self):
        self.assertEqual(self.post("/crm/501/offre", revision=-1, **self.quote).status_code, 200)
        self.assertIn("Figer cette version", self.client.get("/crm/501/devis").text)
        first = self.post("/crm/501/devis", revision=0)
        self.assertEqual(first.status_code, 200)
        self.assertIn("25 000 F CFA", first.text)
        self.assertEqual(self.post("/crm/501/devis", revision=0).url, first.url)
        self.assertEqual(self.post("/crm/501/offre", revision=0, **{**self.quote, "unit_price": ["50000", "30000"]}).status_code, 200)
        second = self.post("/crm/501/devis", revision=1)
        self.assertEqual(second.status_code, 200)
        self.assertIn("30 000 F CFA", second.text)
        self.assertNotEqual(first.url.path, second.url.path)
        self.assertIn("25 000 F CFA", self.client.get(first.url.path).text)
        self.assertEqual(self.post("/crm/501/devis", revision=2).status_code, 409)
        return first.url.path, second.url.path

    def enroll(self):
        setup = self.post("/visa/challenge", action="register").json()
        verified = SimpleNamespace(credential_id=b"cycle-test-key", credential_public_key=b"fiction", sign_count=0)
        with patch.object(owner_visa, "verify_registration_response", return_value=verified):
            self.assertTrue(self.post("/visa/register", visa_ticket=setup["ticket"], visa_assertion="{}").json()["activated"])

    def challenge(self, contract_id, action, version=2):
        response = self.post("/visa/challenge", opportunity=501, draft=contract_id, version=version, action=action)
        self.assertEqual(response.status_code, 200)
        return response.json()["ticket"]

    def test_fictional_cabinet_360_from_quote_versions_to_tracked_renewal(self):
        first, second = self.create_versions()
        self.assertEqual(self.post(second + "/contrat", token="wrong").status_code, 403)
        contract = self.post(second + "/contrat")
        self.assertEqual(contract.status_code, 200)
        self.assertEqual(self.post(second + "/contrat").url, contract.url)
        self.assertIn("60 000 F CFA", contract.text)
        self.assertIn("Devis v2", contract.text)
        old_contract = self.post(first + "/contrat")
        path = contract.url.path
        old_path = old_contract.url.path
        contract_id = int(path.rsplit("/", 1)[1])
        edit = {"revision": 1, "title": "Convention fictive du Baobab",
                "scope": "Accès de deux personnes au pilote.", "starts_on": self.start}
        self.assertEqual(self.post(path, **edit, ends_on="2001-01-01").status_code, 400)
        self.assertEqual(self.post(path, **edit).status_code, 200)
        self.assertEqual(self.post(path, **edit).status_code, 409)
        self.assertEqual(self.post(old_path, **edit).status_code, 200)

        signature = {"version_id": 2, "signed_on": self.today.isoformat(),
                     "proof": "FICTIF · référence BAOBAB-001", "attest": "true"}
        signature_path = path + "/signature"
        self.assertEqual(self.post(signature_path, **signature).status_code, 403)
        self.enroll()
        verified = SimpleNamespace(credential_id=b"cycle-test-key", new_sign_count=1)
        wrong_ticket = self.challenge(contract_id, "email:approve")
        valid_ticket = self.challenge(contract_id, owner_visa.CONTRACT_SIGNATURE)
        with patch.object(owner_visa, "verify_authentication_response", return_value=verified) as authenticate:
            self.assertEqual(self.post(signature_path, **signature, visa_ticket=wrong_ticket, visa_assertion="{}").status_code, 403)
            self.assertEqual(self.post(old_path + "/signature", **signature, visa_ticket=valid_ticket, visa_assertion="{}").status_code, 403)
            authenticate.assert_not_called()
            recorded = self.post(signature_path, **signature, visa_ticket=valid_ticket, visa_assertion="{}")
            self.assertEqual(recorded.status_code, 200)
            self.assertTrue(authenticate.call_args.kwargs["require_user_verification"])
        self.assertIn("Signature consignée", recorded.text)
        self.assertIn("BAOBAB-001", recorded.text)
        self.assertEqual(self.post(signature_path, **signature, visa_ticket=valid_ticket, visa_assertion="{}").status_code, 409)
        self.assertEqual(self.post(old_path + "/signature", **signature).status_code, 409)
        self.assertEqual(self.post(path, **{**edit, "revision": 3}).status_code, 409)
        self.assertIn("Convention fictive du Baobab", self.client.get(f"/contrats?product={self.product_id}").text)

        with self.store.connect() as db:
            items = db.execute("SELECT * FROM customer_subscriptions").fetchall()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["period_amount"], 60000)
            self.assertEqual(items[0]["status"], "planned")
            sub_id = items[0]["id"]
        self.assertIn("Mise en service à suivre", self.client.get(f"/abonnements?product={self.product_id}").text)
        self.assertIn("Mise en service à suivre", self.client.get(f"/pilotage?product={self.product_id}").text)
        self.assertNotIn("Mise en service à suivre", self.client.get("/pilotage?product=1").text)
        sub = f"/abonnements/{sub_id}"
        self.assertEqual(self.post(sub, revision=1, action="renew", note="Fictif").status_code, 409)
        self.assertEqual(self.post(sub, revision=1, action="activate").status_code, 200)
        self.assertEqual(self.post(sub, revision=1, action="activate").status_code, 409)
        self.assertEqual(self.post(sub, revision=2, action="renew").status_code, 400)
        renewed = self.post(sub, revision=2, action="renew", note="Reconduction fictive")
        self.assertEqual(renewed.status_code, 200)
        self.assertIn(renewal_on(self.start, "month", 2, ""), renewed.text)
        self.assertIn("Reconduction fictive", renewed.text)
        self.assertEqual(self.post(sub, revision=3, action="pause", note="Pause fictive").status_code, 200)
        self.assertEqual(self.post(sub, revision=4, action="resume").status_code, 200)
        self.assertEqual(self.post(sub, revision=5, action="cancel", note="Clôture du scénario fictif").status_code, 200)
        self.assertEqual(self.post(sub, revision=6, action="resume").status_code, 409)
        self.assertIn("Clôture du scénario fictif", self.client.get(sub).text)
        self.assertIn("Signature du contrat consignée", self.client.get("/crm/501").text)

    def test_renewal_respects_anchor_leap_year_and_contract_end(self):
        self.assertEqual(renewal_on("2027-01-31", "month", 1, ""), "2027-02-28")
        self.assertEqual(renewal_on("2027-01-31", "month", 2, ""), "2027-03-31")
        self.assertEqual(renewal_on("2024-02-29", "year", 1, ""), "2025-02-28")
        self.assertEqual(renewal_on("2024-02-29", "year", 4, ""), "2028-02-29")
        self.assertIsNone(renewal_on("2027-01-31", "month", 2, "2027-03-30"))
