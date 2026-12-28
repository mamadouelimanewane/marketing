from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import date
import json
import re
import unittest

from fastapi.testclient import TestClient

from marketing.app import create_app
from marketing.prospect_import import CSV_COLUMNS


class ProspectsTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.client = self.enterContext(TestClient(
            create_app(Path(temporary) / "marketing.db"), base_url="http://localhost",
        ))
        page = self.client.get("/prospects/import")
        self.token = re.search(r'name="token" value="([^"]+)"', page.text).group(1)
        self.source = re.search(r'<option value="(\d+)"[^>]*>Marché Public', page.text).group(1)

    def csv_import(self, rows, source=None, follow=True):
        contents = "\ufeff" + ";".join(CSV_COLUMNS) + "\n"
        for row in rows:
            raw = {"organisation": "Études Exemple SARL", "pays": "SN", "url_source": "https://arcop.sn/notice",
                   "date_observation": date.today().isoformat(), "signal": "attribution",
                   "fait": "L’entreprise est citée comme attributaire.", **row}
            contents += ";".join(raw.get(column, "") for column in CSV_COLUMNS) + "\n"
        return self.client.post("/prospects/import",
                                data={"source_id": source or self.source, "token": self.token},
                                files={"file": ("prospects.csv", contents.encode("utf-8"), "text/csv")},
                                follow_redirects=follow)

    def confirm(self, preview):
        return self.client.post(preview.url.path, data={"action": "confirm", "token": self.token})

    def test_sources_and_profiles_visible_and_references_cannot_be_imported(self):
        profiles = self.client.get("/profiles")
        self.assertIn("PME du BTP", profiles.text)
        self.assertIn("Organisations de santé", profiles.text)
        sources = self.client.get("/sources")
        self.assertIn("Ordre national des médecins", sources.text)
        self.assertIn("ARMP Sénégal", sources.text)
        self.assertIn("Journal national des marchés publics", sources.text)
        self.assertIn("Facebook", sources.text)
        self.assertNotIn("Facebook", self.client.get("/sources?country=SN&category=order").text)
        self.assertIn("organisation;pays;url_source", self.client.get("/prospects/template.csv").text)
        preview = self.csv_import([{"url_source": "https://ordrearchitectes.sn/annuaire"}])
        self.assertIn("réserve cette source à la consultation", preview.text)
        self.assertNotIn("Confirmer l’import", preview.text)
        attempted_source = self.client.post("/sources", data={
            "name": "Copie annuaire", "country": "SN", "url": "https://ordrearchitectes.sn/annuaire?copie=1",
            "usage": "Annuaire public", "token": self.token,
        })
        self.assertEqual(attempted_source.status_code, 400)

    def test_csv_preview_deduplication_provenance_conflicts_and_retries(self):
        first = self.csv_import([
            {"site_web": "https://exemple.sn", "identifiant": "SN-104", "reference": "M-01"},
            {"organisation": "ETUDES EXEMPLE SARL", "signal": "soumission",
             "url_source": "https://arcop.sn/seconde", "fait": "Une soumission déposée est mentionnée."},
            {"organisation": "Autre société", "site_web": "https://www.exemple.sn"},
            {"organisation": "Études Exemple SARL", "pays": "CI"},
            {"organisation": "Ligne invalide", "url_source": ""},
        ])
        self.assertIn("Aperçu de l’import", first.text)
        self.assertIn("Domaine partagé", first.text)
        self.assertIn("0 organisation", self.client.get("/prospects").text)
        committed = self.confirm(first)
        self.assertIn("Import terminé", committed.text)
        self.assertIn("Domaine partagé", committed.text)
        self.confirm(first)
        self.assertIn("2 organisations", self.client.get("/prospects").text)
        filtered = self.client.get(f"/prospects?country=SN&source={self.source}&q=ETUDES")
        self.assertIn("1 organisation", filtered.text)
        detail = self.client.get("/prospects/1")
        self.assertIn("Attribution publiée", detail.text)
        self.assertIn("Soumission documentée", detail.text)
        self.assertIn("https://arcop.sn/seconde", detail.text)
        self.assertIn("M-01", detail.text)
        repeated = self.csv_import([{"site_web": "https://exemple.sn", "identifiant": "SN-104", "reference": "M-01"}])
        self.assertIn("Preuve déjà enregistrée", repeated.text)
        self.confirm(repeated)
        self.assertEqual(self.client.get("/prospects/1").text.count("Ouvrir la preuve publiée"), 2)

    def test_public_appeldoffres_export_keeps_original_link_and_separates_attribution(self):
        data = {"lignes": [
            {"attributaire": "Société de test", "reference": "A-10", "url": "https://arcop.sn/resultat",
             "annee": 2023, "source": "Audit ARCOP", "objet": "Travaux d’un ouvrage", "statut": "provisoire"},
            {"attributaire": "Autre société", "reference": "A-11", "url": None},
            {"attributaire": None, "nombreOffres": 8, "url": "https://arcop.sn/resultat2"},
        ]}
        preview = self.client.post("/prospects/import",
                                   data={"source_id": self.source, "token": self.token, "country": "SN"},
                                   files={"file": ("attributions.json", json.dumps(data), "application/json")})
        self.assertIn("Lien de preuve manquant : 1", preview.text)
        self.assertIn("Attributaire non identifié : 1", preview.text)
        self.confirm(preview)
        prospect = self.client.get("/prospects/1")
        self.assertIn("https://arcop.sn/resultat", prospect.text)
        self.assertIn("publication provisoire", prospect.text)
        self.assertIn("Audit ARCOP", prospect.text)
        self.assertIn("2023", prospect.text)
        self.assertNotIn("Soumission documentée", prospect.text)
