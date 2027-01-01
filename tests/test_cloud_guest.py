from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
from marketing.storage import Storage


class CloudGuestTests(unittest.TestCase):
    def test_public_guest_routes_remain_separate_from_admin(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = Storage(root / "demo.db")
        store.initialize()
        settings = {
            "MARKETING_VERCEL_ROLE": "guest",
            "MARKETING_CSRF_SECRET": "fake-secret" * 4,
            "TURSO_DATABASE_URL": "libsql://torodo-test.turso.io",
            "TURSO_AUTH_TOKEN": "test-token",
            "VERCEL_URL": "guest-build.test",
            "VERCEL_PROJECT_PRODUCTION_URL": "guest.test",
        }
        with patch.dict("os.environ", settings), patch.object(app, "TursoStorage", return_value=store):
            guest = app.vercel_app()
        with TestClient(guest, base_url="https://guest.test") as client:
            self.assertIn("Accéder à la démonstration", client.get("/open").text)
            for path in ("/pilotage", "/crm", "/crm/1/whatsapp", "/crm/1/devis", "/contrats", "/abonnements", "/facturation", "/facturation/1", "/recherche",
                         "/contacts", "/integrations", "/integrations/gmail/send", "/mise-en-service", "/justificatifs",
                         "/contrats/1/justificatifs/1", "/abonnements/1/recurrence", "/paiements/wave-test",
                         "/facturation/1/documents/recu?reglement=1", "/facturation/1/documents/relance",
                         "/facturation/encaissements", "/facturation/encaissements?mode=wave",
                         "/facturation/journal", "/facturation/rapprochement", "/facturation/rapprochement/mouvements/1",
                         "/facturation/livres", "/facturation/livres?vue=balance", "/facturation/cloture",
                         "/facturation/etats", "/facturation/etats?mode=bank",
                         "/facturation/fournisseurs", "/facturation/fournisseurs/nouveau", "/facturation/fournisseurs/1"):
                self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.post("/facturation/1/documents/relance/export").status_code, 404)
            self.assertEqual(client.post("/facturation/encaissements/export").status_code, 404)
            self.assertEqual(client.post("/facturation/journal/export").status_code, 404)
            self.assertEqual(client.post("/facturation/rapprochement/importer").status_code, 404)
            self.assertEqual(client.post("/facturation/livres/export").status_code, 404)
            self.assertEqual(client.post("/facturation/cloture/valider").status_code, 404)
            self.assertEqual(client.post("/facturation/etats/export").status_code, 404)
            self.assertEqual(client.post("/facturation/fournisseurs/1/comptabiliser").status_code, 404)
            response = client.post("/open", data={"token": "A" * 43})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(client.get("/open", headers={"Host": "other.test"}).status_code, 400)
