from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from marketing.app import create_app


class AgendaTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.client = self.enterContext(TestClient(create_app(root / "test.db", csrf_secret="agenda-test"),
                                                   base_url="http://localhost"))
        self.item = {
            "token": "agenda-test", "product_id": 1, "kind": "campaign", "status": "proposed",
            "title": "Pilote régional", "starts_on": "2027-03-29", "ends_on": "2027-04-16",
            "preparation": "Vérifier les références.", "next_action": "Relire le brouillon",
            "resource": "/campaigns?product=1",
        }

    def test_month_overlap_and_edit_conflict(self):
        created = self.client.post("/assistant/new", data=self.item)
        self.assertEqual(created.status_code, 200)
        self.assertIn("Relire le brouillon", created.text)
        april = self.client.get("/assistant?month=2027-04&product=1")
        self.assertIn('id="jalon-1"', april.text)
        self.assertNotIn('id="jalon-1"', self.client.get("/assistant?month=2027-05").text)
        revised = {**self.item, "title": "Pilote confirmé", "status": "confirmed", "revision": 0}
        self.assertEqual(self.client.post("/assistant/1/edit", data=revised).status_code, 200)
        self.assertEqual(self.client.post("/assistant/1/edit", data=revised).status_code, 409)
        self.assertIn("Pilote confirmé", self.client.get("/assistant/1/edit").text)

    def test_tentative_appointment_can_be_undated_and_requires_csrf(self):
        meeting = {**self.item, "title": "Démo à programmer", "kind": "meeting", "starts_on": "", "ends_on": ""}
        self.assertEqual(self.client.post("/assistant/new", data={**meeting, "token": "wrong"}).status_code, 403)
        self.assertEqual(self.client.post("/assistant/new", data={**meeting, "status": "confirmed"}).status_code, 400)
        self.assertEqual(self.client.post("/assistant/new", data={**meeting, "resource": "//example.org"}).status_code, 400)
        created = self.client.post("/assistant/new", data=meeting)
        self.assertIn("À programmer", created.text)
        self.assertIn("Démo à programmer", created.text)
        self.assertIn("Date à fixer", created.text)
