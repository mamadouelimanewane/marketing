import csv
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.companies import HEADERS
from marketing.storage import Storage


class CampaignModelTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "test.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="test"),
                                                   base_url="http://localhost"))

    def test_preview_accepts_minimal_list_without_creating_messages(self):
        imported = self.client.post("/campaigns/modeles/1/clientele", data={"token": "test"},
                                    files={"file": ("liste.csv", "entreprise\nKora\nKÔRA\nXaalis\n".encode())})
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(imported.json(), {"records": [
            {"entreprise": "Kora", "pays": "", "preuve": ""},
            {"entreprise": "Xaalis", "pays": "", "preuve": ""},
        ], "duplicates": 1, "incomplete": 0})
        with self.store.connect() as db:
            for table in ("prospects", "outreach_drafts", "outreach_sends"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_model_revision_and_optional_proof(self):
        self.assertIn("les marchés publics pour", self.client.get("/campaigns/modeles/1").text)
        saved = {"token": "test", "revision": -1, "subject": "À {{entreprise}}", "body": "{{preuve}}"}
        self.assertIn("Modèle enregistré", self.client.post("/campaigns/modeles/1", data=saved).text)
        self.assertEqual(self.client.post("/campaigns/modeles/1", data=saved).status_code, 409)
        text = "nom;pays;fait_source;url_source\nAtelier A;Mali;Un avis public;https://example.test/avis\nAtelier B;Togo;À confirmer;\n"
        imported = self.client.post("/campaigns/modeles/1/clientele", data={"token": "test"},
                                    files={"file": ("liste.csv", text.encode())}).json()
        self.assertEqual(imported["incomplete"], 1)
        self.assertIn("https://example.test/avis", imported["records"][0]["preuve"])
        self.assertEqual(imported["records"][1]["preuve"], "")

    def test_cabinet_directory_selection_applies_existing_model_without_preparing_envois(self):
        with self.store.connect() as db:
            product = db.execute("INSERT INTO products(name) VALUES ('Cabinet 360')").lastrowid
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=sorted(HEADERS), delimiter=";")
        writer.writeheader()
        writer.writerows([
            {"onglet": "Cabinet 360 · Sénégal", "pays": "Sénégal", "nom": "Cabinet Delta",
             "categorie_secteur": "Expertise comptable", "source_contact": "ONECCA Sénégal · Fiche annuaire",
             "source_liste": "https://www.onecca.org/fr/annuaire/cabinet-delta/"},
            {"onglet": "Cabinet 360 · Sénégal", "pays": "Sénégal", "nom": "Cabinet Echo",
             "categorie_secteur": "Conseil fiscal déclaré", "source_contact": "Annuaire communiqué",
             "source_liste": "https://example.test/echo"},
        ])
        uploaded = self.client.post("/entreprises/import", data={"token": "test"},
                                    files={"file": ("Cabinet-360-Annuaire-UEMOA-Torodo.csv", out.getvalue().encode())},
                                    follow_redirects=False)
        self.assertEqual(uploaded.status_code, 303)
        path = f"/campaigns/modeles/{product}/selection"
        page = self.client.get(path)
        self.assertIn("Cabinet Delta", page.text)
        self.assertIn("Cabinet Echo", page.text)
        self.assertIn('id="campaign-recommendation" type="application/json">[1]', page.text)
        post = {"token": "test", "revision": -1, "selected_company": [1, 2]}
        self.assertEqual(self.client.post(path, data={**post, "token": "incorrect"}).status_code, 403)
        self.assertEqual(self.client.post(path, data={**post, "selected_company": [999]}).status_code, 400)
        saved = self.client.post(path, data=post)
        self.assertIn('id="saved-campaign-audience"', saved.text)
        self.assertIn("https://www.onecca.org/fr/annuaire/cabinet-delta/", saved.text)
        self.assertNotIn("https://example.test/echo", saved.text)
        self.assertEqual(self.client.post(path, data=post).status_code, 409)
        with self.store.connect() as db:
            for table in ("prospects", "outreach_drafts", "outreach_sends"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_consent_model_is_separate_from_the_product_presentation(self):
        with self.store.connect() as db:
            product = db.execute("INSERT INTO products(name) VALUES ('Cabinet 360')").lastrowid
        path = f"/campaigns/modeles/{product}"
        consent = path + "?modele=accord&vague=1"
        self.assertIn("Acceptez-vous que je vous adresse", self.client.get(consent).text)
        self.assertEqual(self.client.get("/campaigns/modeles/1?modele=accord").status_code, 404)
        text = {"token": "test", "revision": -1, "subject": "Accord · {{entreprise}}", "body": "Acceptez-vous ?"}
        self.assertEqual(self.client.post(consent, data={**text, "token": "wrong"}).status_code, 403)
        self.assertIn("Modèle enregistré", self.client.post(consent, data=text).text)
        self.assertIn("Accord · {{entreprise}}", self.client.get(consent).text)
        self.assertNotIn("Accord · {{entreprise}}", self.client.get(path).text)
        self.assertEqual(self.client.post(consent, data=text).status_code, 409)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_sends").fetchone()[0], 0)

    def test_first_cabinet_wave_keeps_twenty_distinct_senegalese_cabinets(self):
        with self.store.connect() as db:
            product = db.execute("INSERT INTO products(name) VALUES ('Cabinet 360')").lastrowid

        def cabinet(name, number, **changes):
            return {"onglet": "Recette Cabinet 360", "pays": "Sénégal", "nom": name,
                    "categorie_secteur": "Expertise comptable",
                    "source_contact": "ONECCA Sénégal · Fiche annuaire",
                    "source_liste": f"https://www.onecca.org/fr/annuaire/recette-fictive-{number}/",
                    "email": f"cabinet-{number}@example.test", "fixe": "+221330000000", **changes}

        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=sorted(HEADERS), delimiter=";")
        writer.writeheader()
        writer.writerow(cabinet("Cabinet fictif 01", "doublon", source_contact="Annuaire communiqué",
                                source_liste="https://example.test/doublon"))
        writer.writerows(cabinet(f"Cabinet fictif {number:02}", number) for number in range(1, 24))
        writer.writerow(cabinet("CABINET FICTIF 01", 1))
        writer.writerow(cabinet("Cabinet fictif 01 Alias", "alias"))
        writer.writerow(cabinet("Cabinet hors Sénégal", "autre-pays", pays="Côte d’Ivoire",
                                source_contact="OECI · Tableau 2026, section B",
                                source_liste="https://www.oec.ci/recette-fictive/"))
        writer.writerow(cabinet("Cabinet non vérifié", "sans-preuve", source_contact="Annuaire communiqué"))
        upload = self.client.post("/entreprises/import", data={"token": "test"},
                                  files={"file": ("Cabinet-360-Annuaire-UEMOA-Torodo.csv",
                                                  output.getvalue().encode())}, follow_redirects=False)
        self.assertEqual(upload.status_code, 303)

        with self.store.connect() as db:
            company, alias = [row[0] for row in db.execute("""
                SELECT id FROM directory_companies WHERE name LIKE 'Cabinet fictif 01%' ORDER BY id
            """)]
        prospect = self.client.post(f"/entreprises/{company}/prospect", data={"token": "test"})
        self.assertTrue(prospect.url.path.startswith("/prospects/"))
        linked = self.client.post(f"/entreprises/{alias}/prospect", data={
            "token": "test", "prospect_id": prospect.url.path.rsplit("/", 1)[-1],
        })
        self.assertEqual(linked.url.path, prospect.url.path)

        model = f"/campaigns/modeles/{product}"
        selection = model + "/selection"
        page = self.client.get(selection)
        self.assertEqual(page.text.count(f'name="selected_company" value="{company}"'), 1)
        match = re.search(r'id="campaign-recommendation" type="application/json">(.*?)</script>', page.text)
        recommended = json.loads(match.group(1))
        self.assertEqual(len(set(recommended)), 20)
        self.assertIn(company, recommended)
        self.assertNotIn(alias, recommended)
        self.assertEqual(self.client.post(selection, data={
            "token": "test", "revision": -1, "selected_company": recommended,
        }, follow_redirects=False).status_code, 303)
        preview = self.client.get(model + "?modele=accord&vague=1")
        self.assertIn("Acceptez-vous que je vous adresse", preview.text)
        match = re.search(r'id="saved-campaign-audience" type="application/json">(.*?)</script>', preview.text)
        audience = json.loads(match.group(1))
        self.assertEqual(len(audience), 20)
        self.assertEqual({record["pays"] for record in audience}, {"Sénégal"})
        self.assertEqual({record["preuve"].splitlines()[-1].split("/")[2] for record in audience},
                         {"www.onecca.org"})
        self.assertIn("/recette-fictive-1/", audience[0]["preuve"])
        self.assertNotIn("@example.test", match.group(1))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_permissions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_reviews").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outreach_sends").fetchone()[0], 0)
