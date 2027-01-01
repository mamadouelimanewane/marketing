from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.storage import Storage


class QuoteTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = Storage(root / "test.db")
        self.client = self.enterContext(TestClient(create_app(store=store, csrf_secret="quote-test"),
                                                   base_url="http://localhost"))
        with store.connect() as db:
            db.execute("INSERT INTO prospects(id, name, country, name_key, sector, website, domain, registry_id, registry_key) VALUES (500, 'Cabinet fictif', 'SN', 'cabinet fictif', '', '', '', '', '')")
            db.execute("INSERT INTO opportunities(id, product_id, prospect_id, profile_id) VALUES (500, 1, 500, 1)")
        self.path = "/crm/500/offre"
        self.draft = {"token": "quote-test", "revision": "-1", "valid_until": "2027-12-31", "terms": "Pilote",
                      "label": ["Installation", "Abonnement", "Formation offerte", "", "", ""],
                      "cadence": ["once", "month", "once", "once", "once", "year"],
                      "quantity": ["1", "3", "1", "", "", ""], "unit_price": ["125000", "5000", "0", "", "", ""]}

    def test_offer_from_pipeline_calculates_each_cadence_and_rejects_stale_updates(self):
        opportunity = self.client.get("/crm/500")
        self.assertIn(self.path, opportunity.text)
        self.assertIn("Brouillon interne", self.client.get(self.path).text)
        self.assertNotIn("Cabinet fictif", self.client.get("/offres").text)
        self.assertEqual(self.client.post(self.path, data={**self.draft, "token": "wrong"}).status_code, 403)
        self.assertEqual(self.client.post(self.path, data={**self.draft, "valid_until": "2027-02-29"}).status_code, 400)
        self.assertEqual(self.client.post(self.path, data={**self.draft, "unit_price": ["1.5", "2"]}).status_code, 400)
        saved = self.client.post(self.path, data=self.draft)
        self.assertEqual(saved.status_code, 200)
        self.assertIn("Brouillon enregistré", saved.text)
        self.assertIn("125 000 F CFA", saved.text)
        self.assertIn("15 000 F CFA", saved.text)
        self.assertNotIn("140 000 F CFA", saved.text)
        self.assertEqual(self.client.post(self.path, data=self.draft).status_code, 409)
        index = self.client.get("/offres?product=1")
        self.assertIn(self.path, index.text)
        self.assertNotIn(self.path, self.client.get("/offres?product=2").text)
        self.assertEqual(self.client.post(self.path, data={**self.draft, "revision": 0}).status_code, 200)
        self.assertEqual(self.client.get("/crm/500").text.count("Brouillon d’offre enregistré"), 1)
        self.assertEqual(self.client.post(self.path, data={**self.draft, "revision": 0, "terms": "Pilote à Dakar"}).status_code, 200)
        self.assertIn("Pilote à Dakar", self.client.get(self.path).text)

    def test_lost_opportunity_keeps_its_offer_readable(self):
        self.assertEqual(self.client.post(self.path, data=self.draft).status_code, 200)
        self.client.post("/crm/500/stage", data={"token": "quote-test", "stage": "lost", "revision": 0, "reason": "Budget"})
        self.assertEqual(self.client.get(self.path).status_code, 200)
        self.assertEqual(self.client.post(self.path, data={**self.draft, "revision": 0}).status_code, 409)
        self.assertEqual(self.client.get("/crm/999/offre").status_code, 404)
