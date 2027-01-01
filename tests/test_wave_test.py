import csv
from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException
from fastapi.testclient import TestClient
from webauthn.helpers import bytes_to_base64url

from marketing import owner_visa
from marketing.app import create_app
from marketing.billing import WAVE_OVERDUE_KEY
from marketing.billing_reports import BASE as REPORT
from marketing.storage import Storage
from marketing.wave_test import BASE, dispatch, read_signed_event, signature_for, simulated_event


class WaveTestTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "test.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="wave-test"),
                                                   base_url="http://localhost"))
        self.post("/launches/cabinet")

    def post(self, path, **values):
        return self.client.post(path, data={"token": "wave-test", **values})

    def open_session(self, amount):
        opened = self.post(BASE + "/sessions", amount=amount)
        self.assertEqual(opened.status_code, 200)
        with self.store.connect() as db:
            return db.execute("SELECT * FROM wave_test_sessions WHERE state = 'open'").fetchone()

    def test_checkout_fixture_reconciles_two_partial_payments_and_keeps_one_receipt_per_transaction(self):
        self.assertEqual(self.post(BASE, token="invalid").status_code, 403)
        self.assertEqual(self.post(BASE).status_code, 200)
        self.assertEqual(self.post(BASE).status_code, 200)
        first = self.open_session(25000)
        self.assertEqual(first["id"], self.open_session(25000)["id"])
        notify = BASE + f"/sessions/{first['id']}/notification"
        for event, message in (("failed", "Refus consigné"), ("amount_mismatch", "Montant différent"),
                               ("currency_mismatch", "Devise différente"), ("reference_mismatch", "Référence du dossier différente")):
            result = self.post(notify, outcome=event)
            self.assertEqual(result.status_code, 200)
            self.assertIn(message, result.text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_simulated_receipts").fetchone()[0], 0)

        result = self.post(notify, outcome="success")
        self.assertEqual(result.status_code, 200)
        self.assertIn("Règlement rapproché", result.text)
        self.assertIn("35 000 F CFA", result.text)
        with self.store.connect() as db:
            valid = db.execute("SELECT id FROM wave_test_events WHERE outcome = 'Règlement rapproché'").fetchone()
            total = db.execute("SELECT COUNT(*) FROM billing_drafts WHERE mode = 'simulation'").fetchone()[0]
            self.assertEqual(total, 1)
        replay = self.post(BASE + f"/evenements/{valid['id']}/rejouer")
        self.assertIn("1 répétition ignorée", replay.text)
        self.assertIn("35 000 F CFA", replay.text)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            paid = db.execute("SELECT * FROM wave_test_sessions WHERE id = ?", (first["id"],)).fetchone()
            self.assertEqual(dispatch(db, simulated_event(paid, "success")), "Transaction déjà rapprochée")
        self.assertEqual(self.post(BASE + "/sessions", amount=35001).status_code, 409)

        second = self.open_session(35000)
        settled = self.post(BASE + f"/sessions/{second['id']}/notification", outcome="success")
        self.assertEqual(settled.status_code, 200)
        self.assertIn("<strong>0 F CFA</strong>", settled.text)
        with self.store.connect() as db:
            rows = db.execute("SELECT amount FROM billing_simulated_receipts ORDER BY id").fetchall()
            self.assertEqual([row["amount"] for row in rows], [25000, 35000])
        manual = self.post(f"/facturation/{first['bill_id']}/reglements-simules", reference="WAVE-MANUEL",
                           channel="mobile", amount=1, received_on="2027-01-01", evidence="Fictif")
        self.assertEqual(manual.status_code, 409)

    def test_authenticator_checks_raw_bytes_and_rejects_expired_signatures(self):
        now = int(time.time())
        secret = b"fixture.wave.local"
        body = b'{"id":"EV_TEST_sample","type":"checkout.session.completed","data":{"id":"cos-test-sample"}}'
        header = f"t={now},v1={signature_for(body, secret, now)}"
        self.assertEqual(read_signed_event(body, header, secret, now)["id"], "EV_TEST_sample")
        with self.assertRaises(HTTPException) as modified:
            read_signed_event(body + b" ", header, secret, now)
        self.assertEqual(modified.exception.status_code, 403)
        with self.assertRaises(HTTPException) as expired:
            read_signed_event(body, header, secret, now + 301)
        self.assertEqual(expired.exception.status_code, 403)

    def test_overdue_recurring_scenario_receipts_and_reminder_follow_the_wave_balance(self):
        query = "?scenario=retard"
        self.assertEqual(self.post(BASE + query).status_code, 200)
        with self.store.connect() as db:
            sample = db.execute("SELECT * FROM billing_drafts WHERE source_key = ?", (WAVE_OVERDUE_KEY,)).fetchone()
        path = f"/facturation/{sample['id']}"
        receipt = path + "/documents/recu"
        reminder = path + "/documents/relance"
        list_path = "/facturation?mode=simulation&status=overdue"
        self.assertIn("Solde restant : 60 000 F CFA", self.client.get(reminder).text)
        self.assertIn(path, self.client.get(list_path).text)
        self.assertNotIn(path, self.client.get("/facturation?status=overdue").text)

        for amount in (25000, 35000):
            self.assertEqual(self.post(BASE + "/sessions" + query, amount=amount).status_code, 200)
            with self.store.connect() as db:
                session = db.execute("SELECT id FROM wave_test_sessions WHERE state = 'open'").fetchone()["id"]
            status = BASE + f"/sessions/{session}/notification"
            self.assertEqual(self.post(status, outcome="success").status_code, 409)
            self.assertEqual(self.post(status + query, outcome="success").status_code, 200)
            with self.store.connect() as db:
                row = db.execute("SELECT id, reference FROM billing_simulated_receipts WHERE amount = ?", (amount,)).fetchone()
            preview = self.client.get(receipt, params={"reglement": row["id"]})
            self.assertIn("DOCUMENT FICTIF", preview.text)
            self.assertIn(row["reference"], preview.text)
            self.assertIn(f"Montant reçu : {amount:,}".replace(",", " ") + " F CFA", preview.text)
            self.assertEqual(self.post(receipt + f"/export?reglement={row['id']}", version_id=2).status_code, 409)
            if amount == 25000:
                self.assertIn("Solde restant : 35 000 F CFA", self.client.get(reminder).text)
                with self.store.connect() as db:
                    event = db.execute("SELECT id FROM wave_test_events").fetchone()["id"]
                self.assertEqual(self.post(BASE + f"/evenements/{event}/rejouer" + query).status_code, 200)
        self.assertEqual(self.client.get(reminder).status_code, 409)
        self.assertNotIn(path, self.client.get(list_path).text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_simulated_receipts").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_payments").fetchone()[0], 0)

    def test_accounting_export_for_wave_is_private_bound_to_the_preview_and_reconciled(self):
        self.assertEqual(self.post(BASE).status_code, 200)
        with self.store.connect() as db:
            owner_visa.ensure_schema(db)
            db.execute("""
                INSERT INTO owner_visa_credential(id, origin, credential_id, public_key, sign_count, created_at)
                VALUES (1, 'http://localhost', ?, ?, 0, 0)
            """, (bytes_to_base64url(b"test-owner"), bytes_to_base64url(b"test-key")))
            bill = db.execute("SELECT * FROM billing_drafts").fetchone()
        selection = {"mode": "wave", "product": bill["product_id"],
                     "start": bill["planned_on"], "end": bill["planned_on"]}

        def snapshot(page):
            self.assertEqual(page.status_code, 200)
            return re.search(r'name="snapshot" value="([0-9a-f]{64})"', page.text)[1]

        empty = snapshot(self.client.get(REPORT, params=selection))
        first = self.open_session(25000)
        self.assertEqual(self.post(BASE + f"/sessions/{first['id']}/notification", outcome="success").status_code, 200)
        second = self.open_session(35000)
        self.assertEqual(self.post(BASE + f"/sessions/{second['id']}/notification", outcome="success").status_code, 200)
        with self.store.connect() as db:
            event = db.execute("SELECT id FROM wave_test_events ORDER BY rowid LIMIT 1").fetchone()[0]
        self.assertEqual(self.post(BASE + f"/evenements/{event}/rejouer").status_code, 200)

        page = self.client.get(REPORT, params=selection)
        self.assertIn("25 000 F CFA", page.text)
        self.assertIn("35 000 F CFA", page.text)
        real = self.client.get(REPORT, params={**selection, "mode": "real"})
        self.assertNotIn("Cabinet fictif du Baobab", real.text)
        self.assertNotIn("60 000 F CFA", real.text)
        path = REPORT + "/export"
        self.assertEqual(self.client.get(path).status_code, 405)
        self.assertEqual(self.post(path, snapshot=empty, **selection).status_code, 409)
        current = snapshot(page)
        self.assertEqual(self.post(path, snapshot=current, **selection).status_code, 403)
        self.assertEqual(self.post(path, snapshot=current, **{**selection, "product": 0}).status_code, 409)
        visa = self.post("/visa/challenge", action=owner_visa.BILLING_EXPORT, snapshot=current).json()
        approved = {"visa_ticket": visa["ticket"], "visa_assertion": '{"test":true}'}
        other_scope = {**selection, "mode": "real"}
        with patch.object(owner_visa, "verify_authentication_response",
                          return_value=SimpleNamespace(credential_id=b"test-owner", new_sign_count=1)) as verify:
            self.assertEqual(self.post(path, **other_scope, snapshot=snapshot(real), **approved).status_code, 403)
            download = self.post(path, **selection, snapshot=current, **approved)
            self.assertEqual(download.status_code, 200)
            self.assertIn("torodo-simulation-wave", download.headers["Content-Disposition"])
            self.assertEqual(download.headers["Cache-Control"], "no-store")
            self.assertEqual(self.post(path, **selection, snapshot=current, **approved).status_code, 403)
            verify.assert_called_once()

        with ZipFile(BytesIO(download.content)) as bundle:
            self.assertEqual(set(bundle.namelist()), {"factures.csv", "reglements.csv", "impayes.csv"})
            invoices, payments, overdue = (list(csv.DictReader(bundle.read(name).decode("utf-8-sig").splitlines(), delimiter=";"))
                                          for name in ("factures.csv", "reglements.csv", "impayes.csv"))
        self.assertEqual(len(invoices), 1)
        self.assertEqual(invoices[0]["reste_du_a_date"], "0")
        self.assertEqual(invoices[0]["environnement"], "SIMULATION_WAVE")
        self.assertEqual(invoices[0]["total_ttc"], "60000")
        self.assertEqual([row["montant_signe"] for row in payments], ["25000", "35000"])
        self.assertTrue(all(row["id_facture"] == invoices[0]["id_facture"] for row in payments))
        self.assertEqual(overdue, [])
