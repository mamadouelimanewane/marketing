import csv
from html import unescape
from io import StringIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.companies import HEADERS
from marketing.storage import Storage


class CompanyProspectingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "companies.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store), base_url="http://localhost"))
        self.token = re.search(r'name="token" value="([^"]+)"', self.client.get("/").text).group(1)
        self.agri_product = self.store.add_product("Sunu Récolte")
        directory = StringIO()
        rows = csv.DictWriter(directory, fieldnames=sorted(HEADERS), delimiter=";")
        rows.writeheader()
        rows.writerows([
            {"onglet": "Chambre", "nom": "Grenier du Saloum", "pays": "Sénégal",
             "categorie_secteur": "Agroalimentaire", "email": "annuaire@example.test"},
            {"onglet": "Chambre", "nom": "Coopérative Ébène", "pays": "Côte d’Ivoire",
             "categorie_secteur": "Agroalimentaire"},
            {"onglet": "Chambre", "nom": "Cabinet Horizon", "pays": "Sénégal",
             "categorie_secteur": "Comptabilité"},
            {"onglet": "Chambre", "nom": "Kora Habitat", "pays": "Bénin",
             "categorie_secteur": "BTP / Construction et génie civil"},
            {"onglet": "Chambre", "nom": "Voirie Conakry", "pays": "Guinée",
             "categorie_secteur": "Travaux publics"},
        ])
        imported = self.client.post("/entreprises/import", data={"token": self.token},
                                    files={"file": ("entreprises.csv", directory.getvalue().encode(), "text/csv")})
        self.assertEqual(imported.status_code, 200)

    def test_works_segment_filters_uemoa_and_keeps_the_company_context(self):
        result = self.client.get("/entreprises", params={"country": "uemoa", "segment": "travaux", "product": 1})
        self.assertIn("1 organisation", result.text)
        self.assertNotIn("Voirie Conakry", result.text)
        self.assertNotIn("Cabinet Horizon", result.text)
        link = unescape(re.search(r'href="([^"]+)">Kora Habitat</a>', result.text).group(1))
        self.assertEqual(parse_qs(urlsplit(link).query)["segment"], ["travaux"])
        self.assertIn("Construction et génie civil", self.client.get(link).text)

    def test_catalogue_filters_create_prospect_and_reusable_draft_without_sending(self):
        results = self.client.get("/entreprises", params={"product": self.agri_product,
                                                          "country": "SN", "sector": "agroalimentaire"})
        self.assertEqual(results.status_code, 200)
        self.assertNotIn("Coopérative Ébène", results.text)
        self.assertNotIn("Cabinet Horizon", results.text)
        link = unescape(re.search(r'href="([^"]+)">Grenier du Saloum</a>', results.text).group(1))
        self.assertEqual(parse_qs(urlsplit(link).query)["product"], [str(self.agri_product)])
        self.assertEqual(parse_qs(urlsplit(link).query)["country"], ["SN"])
        self.assertIn("profil exploratoire", self.client.get(link).text)

        fiche = urlsplit(link)
        action = f"{fiche.path}/prospect?{fiche.query}"
        rejected = self.client.post(action, data={"token": self.token, "intent": "draft", "capability_id": 9999})
        self.assertEqual(rejected.status_code, 400)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM prospects").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0], 0)

        response = self.client.post(action, data={"token": self.token, "intent": "draft"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Sunu Récolte", response.text)
        self.assertIn("Grenier du Saloum", response.text)
        self.assertIn("Agroalimentaire", response.text)
        self.assertIn("Validation en attente", response.text)
        self.assertIn("Sélectionnez un destinataire enregistré", response.text)
        self.assertNotIn("annuaire@example.test", response.text)
        self.assertNotIn("/integrations/gmail/send", response.text)
        proof = f"{fiche.path}#ligne-1-2"
        self.assertIn(f'href="{proof}"', response.text)
        body = re.search(r'<pre class="draft-body">(.*?)</pre>', response.text, re.S).group(1)
        self.assertNotIn(proof, body)
        self.assertEqual(self.client.post(action, data={"token": self.token, "intent": "draft"}).url, response.url)
        self.assertIn("Ouvrir le brouillon", self.client.get(link).text)

        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM prospects").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_drafts").fetchone()[0], 1)
            for table in ("outreach_contacts", "outreach_permissions", "outreach_reviews", "outreach_sends"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            opportunity = db.execute("SELECT product_id, stage FROM opportunities").fetchone()
            self.assertEqual(tuple(opportunity), (self.agri_product, "review"))
        # Registering private proof must not interfere with the public source filters.
        self.assertIn("Base entreprises Torodo", self.client.get("/sources?category=file").text)
        public = self.client.post("/sources", data={"token": self.token, "name": "Source de test", "country": "SN",
                                                   "url": "https://exemple.test/", "usage": "Vérifier le registre."})
        self.assertEqual(public.status_code, 200)
        self.assertIn("Source de test", public.text)

    def test_existing_prospect_is_reused_across_products(self):
        page = self.client.get("/entreprises", params={"product": 1, "q": "Grenier du Saloum"})
        link = unescape(re.search(r'href="([^"]+)">Grenier du Saloum</a>', page.text).group(1))
        fiche = urlsplit(link)
        action = f"{fiche.path}/prospect?{fiche.query}"
        added = self.client.post(action, data={"token": self.token, "intent": "associate"})
        self.assertIn("Prospect associé au CRM", added.text)
        self.assertIn("Préparer un brouillon", added.text)
        first = self.client.post(action, data={"token": self.token, "intent": "draft", "profile_id": 1})
        self.assertEqual(first.status_code, 200)
        self.assertIn("Appeldoffres", first.text)
        second = self.client.post(f"{fiche.path}/prospect?product={self.agri_product}",
                                  data={"token": self.token, "intent": "draft"})
        self.assertEqual(second.status_code, 200)
        self.assertNotEqual(first.url.path, second.url.path)
        with self.store.connect() as db:
            rows = db.execute("SELECT prospect_id, product_id FROM opportunities ORDER BY product_id").fetchall()
            self.assertEqual([tuple(item) for item in rows], [(1, 1), (1, self.agri_product)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM prospect_observations").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
