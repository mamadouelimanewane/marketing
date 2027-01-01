from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.companies import SCHEMA as COMPANY_SCHEMA
from marketing.storage import Storage


class WorkspaceSearchTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "search.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="search-test"),
                                                   base_url="http://localhost"))
        cabinet = self.client.post("/launches/cabinet", data={"token": "search-test"})
        self.assertEqual(cabinet.status_code, 200)
        with self.store.connect() as db:
            product = db.execute("SELECT id FROM products WHERE name = 'Cabinet 360'").fetchone()
            self.cabinet_id = product["id"]
            for statement in COMPANY_SCHEMA:
                db.execute(statement)
            db.execute("""
                INSERT INTO prospects(id, country, name, name_key, sector, website, domain, registry_id, registry_key)
                VALUES (601, 'SN', 'Équipe Avenir', 'equipe avenir', '', '', '', '', '')
            """)
            db.execute("""
                INSERT INTO directory_companies(id, country, name_key, name, sector, prospect_id)
                VALUES (601, 'SN', 'equipe avenir', 'Équipe Avenir', '', 601),
                       (602, 'SN', 'equipe atelier', 'Équipe Atelier', '', NULL)
            """)
            for key, product_id in ((601, self.cabinet_id), (602, 1)):
                profile = db.execute("SELECT id FROM client_profiles WHERE product_id = ? AND country = 'SN' LIMIT 1",
                                     (product_id,)).fetchone()
                db.execute("INSERT INTO opportunities(id, product_id, prospect_id, profile_id) VALUES (?, ?, 601, ?)",
                           (key, product_id, profile["id"]))
            db.execute("""
                INSERT INTO crm_tasks(opportunity_id, kind, title, due_on)
                VALUES (601, 'followup', 'Vérifier l’échéance Avenir', ?)
            """, (date.today().isoformat(),))

    def test_function_directory_and_product_scope(self):
        empty = self.client.get("/recherche")
        self.assertEqual(empty.status_code, 200)
        self.assertIn("Fonctions disponibles", empty.text)
        self.assertIn("Vérifier le visa d’envoi", empty.text)
        self.assertIn('href="/facturation/encaissements"', empty.text)
        report = self.client.get("/recherche", params={"q": "encaissements", "kind": "features",
                                                       "product": self.cabinet_id})
        self.assertIn(f'href="/facturation/encaissements?product={self.cabinet_id}"', report.text)
        found = self.client.get("/recherche", params={"q": "Préparer un devis", "kind": "features",
                                                      "product": self.cabinet_id})
        self.assertEqual(found.status_code, 200)
        self.assertIn(f'href="/offres?product={self.cabinet_id}"', found.text)
        self.assertIn("Préparer un devis", found.text)
        self.assertNotIn('<h2 id="search-customers">', found.text)

    def test_deduplication_accent_matching_and_scoped_opportunities(self):
        companies = self.client.get("/recherche", params={"q": "equipe", "kind": "companies",
                                                            "product": self.cabinet_id})
        self.assertEqual(companies.status_code, 200)
        self.assertIn('href="/prospects/601"', companies.text)
        self.assertNotIn('href="/entreprises/601', companies.text)
        self.assertIn(f'href="/entreprises/602?product={self.cabinet_id}"', companies.text)
        opportunities = self.client.get("/recherche", params={"q": "equipe avenir", "kind": "pipeline",
                                                               "product": self.cabinet_id})
        self.assertIn('href="/crm/601"', opportunities.text)
        self.assertNotIn('href="/crm/602"', opportunities.text)
        tasks = self.client.get("/recherche", params={"q": "verifier echeance avenir"})
        self.assertEqual(tasks.status_code, 200)
        self.assertIn('href="/crm/601#actions"', tasks.text)
        self.assertEqual(self.client.get("/recherche?kind=inconnu").status_code, 400)
