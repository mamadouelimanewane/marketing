import csv
from datetime import date, timedelta
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from webauthn.helpers import bytes_to_base64url

from marketing import owner_visa
from marketing.accounting_journal import BASE as JOURNAL
from marketing.app import create_app
from marketing.bank_reconciliation import BASE
from marketing.storage import Storage


class BankReconciliationTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "bank.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="bank-test"),
                                                   base_url="http://localhost"))
        self.post("/launches/cabinet")
        with self.store.connect() as db:
            owner_visa.ensure_schema(db)
            db.execute("""
                INSERT INTO owner_visa_credential(id, origin, credential_id, public_key, sign_count, created_at)
                VALUES (1, 'http://localhost', ?, ?, 0, 0)
            """, (bytes_to_base64url(b"test-owner"), bytes_to_base64url(b"test-key")))

    def post(self, path, **values):
        return self.client.post(path, data={"token": "bank-test", **values})

    def upload(self, data, *, account="Compte fictif Cabinet 360", mode="bank"):
        return self.client.post(BASE + "/importer", data={"account": account, "mode": mode, "token": "bank-test"},
                                files={"file": ("releve.csv", data.encode("utf-8"), "text/csv")})

    def visa(self, action, **scope):
        result = self.post("/visa/challenge", action=action, **scope)
        self.assertEqual(result.status_code, 200)
        return {"visa_ticket": result.json()["ticket"], "visa_assertion": '{"test":true}'}

    def verify_owner(self):
        return patch.object(owner_visa, "verify_authentication_response",
                            return_value=SimpleNamespace(credential_id=b"test-owner", new_sign_count=1))

    def test_import_idempotency_gaps_and_human_reconciliation(self):
        page = self.post(BASE + "/simulation")
        self.assertEqual(page.status_code, 200)
        self.assertIn("4 ajouté(s)", page.text)
        self.assertIn("Relevé déjà importé. Aucun nouveau mouvement.", self.post(BASE + "/simulation").text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM bank_imports").fetchone()[0], 1)
            rows = db.execute("SELECT * FROM bank_movements ORDER BY id").fetchall()
            payments = db.execute("SELECT id FROM billing_simulated_receipts ORDER BY id").fetchall()
        first, mismatch, debit, unknown = rows
        first_path = BASE + f"/mouvements/{first['id']}"
        self.assertIn("Référence concordante.", self.client.get(first_path).text)
        self.assertIn("Écart de montant de 1 000 F CFA", self.client.get(BASE + f"/mouvements/{mismatch['id']}").text)
        self.assertIn("Ce débit reste à examiner.", self.client.get(BASE + f"/mouvements/{debit['id']}").text)
        self.assertIn("Aucun règlement consigné", self.client.get(BASE + f"/mouvements/{unknown['id']}").text)
        real = self.client.get(BASE)
        self.assertNotIn(f'href="{first_path}"', real.text)

        duplicated = (f"Identifiant,Date,Libellé,Montant,Devise,Référence\n"
                      f"{first['external_id']},{first['booked_on']},{first['label']},25000,XOF,{first['reference']}\n"
                      f"FICTIF-DUP,{first['booked_on']},Copie de virement,25000,XOF,{first['reference']}\n")
        self.assertIn("1 ajouté(s), 1 doublon(s)", self.upload(duplicated).text)
        bad = (f"identifiant;date;libelle;montant;devise;reference\n"
               f"FICTIF-COINCE;{first['booked_on']};Nouveau;25000;XOF;\n"
               f"{first['external_id']};{first['booked_on']};{first['label']};24500;XOF;{first['reference']}\n")
        self.assertEqual(self.upload(bad).status_code, 409)
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT id FROM bank_movements WHERE external_id = 'FICTIF-COINCE'").fetchone())
            other = db.execute("SELECT id FROM bank_movements WHERE external_id = 'FICTIF-DUP'").fetchone()["id"]
        self.assertEqual(self.post(first_path + "/rapprocher", payment=payments[0]["id"]).status_code, 403)
        with self.verify_owner():
            permit = self.visa(owner_visa.BANK_MATCH, opportunity=first["id"], draft=payments[0]["id"], version=1)
            linked = self.post(first_path + "/rapprocher", payment=payments[0]["id"], **permit)
            self.assertEqual(linked.status_code, 200)
            self.assertIn("Mouvement rapproché", linked.text)
            self.assertEqual(self.post(first_path + "/rapprocher", payment=payments[0]["id"], **permit).status_code, 403)
            retry = self.visa(owner_visa.BANK_MATCH, opportunity=other, draft=payments[0]["id"], version=1)
            self.assertEqual(self.post(BASE + f"/mouvements/{other}/rapprocher",
                                       payment=payments[0]["id"], **retry).status_code, 409)
            gap = self.visa(owner_visa.BANK_MATCH, opportunity=mismatch["id"], draft=payments[1]["id"], version=1)
            self.assertEqual(self.post(BASE + f"/mouvements/{mismatch['id']}/rapprocher",
                                       payment=payments[1]["id"], **gap).status_code, 409)
            with self.store.connect() as db:
                link_id = db.execute("SELECT id FROM bank_matches").fetchone()["id"]
                self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_simulated_receipts").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_payments").fetchone()[0], 0)
            correction = {"match_id": link_id, "reason": "Lien saisi par erreur dans le test"}
            self.assertEqual(self.post(first_path + "/delier", **correction).status_code, 403)
            undo = self.visa(owner_visa.BANK_UNMATCH, opportunity=first["id"], draft=link_id, version=1)
            revised = self.post(first_path + "/delier", **correction, **undo)
            self.assertIn(correction["reason"], revised.text)
            self.assertIn("Référence concordante.", revised.text)

    def test_parses_debit_credit_and_keeps_accounts_and_currencies_separate(self):
        today = date.today().strftime("%d/%m/%Y")
        statement = ('"Identifiant","Date","Libellé","Débit","Crédit","Devise"\n'
                     f'"X-1","{today}","Commission","1 500,00","","XOF"\n'
                     f'"X-2","{today}","Virement","","12 500,00","XOF"\n')
        self.assertEqual(self.upload(statement).status_code, 200)
        self.assertEqual(self.upload(statement, mode="real").status_code, 200)
        self.assertEqual(self.upload(statement.replace("XOF", "EUR")).status_code, 400)
        with self.store.connect() as db:
            self.assertEqual([row["amount"] for row in db.execute("SELECT amount FROM bank_movements ORDER BY id").fetchall()],
                             [-1500, 12500, -1500, 12500])

    def test_journal_balances_fixture_entries_and_protects_csv(self):
        self.assertEqual(self.post(BASE + "/simulation").status_code, 200)
        today = date.today()
        selection = {"mode": "bank", "product": 0, "start": (today - timedelta(days=29)).isoformat(), "end": today.isoformat()}
        page = self.client.get(JOURNAL, params=selection)
        self.assertEqual(page.status_code, 200)
        self.assertIn("120 000 F CFA", page.text)
        self.assertIn("Règlement · VIR-FICTIF-01", page.text)
        self.assertNotIn("VIR-FICTIF-01", self.client.get(JOURNAL).text)
        snapshot = re.search(r'name="snapshot" value="([0-9a-f]{64})"', page.text)[1]
        download = JOURNAL + "/export"
        self.assertEqual(self.post(download, snapshot=snapshot, **selection).status_code, 403)
        permit = self.visa(owner_visa.JOURNAL_EXPORT, snapshot=snapshot)
        with self.verify_owner():
            result = self.post(download, snapshot=snapshot, **selection, **permit)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(self.post(download, snapshot=snapshot, **selection, **permit).status_code, 403)
        rows = list(csv.DictReader(result.content.decode("utf-8-sig").splitlines(), delimiter=";"))
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row["environnement"] == "SIMULATION_BANQUE" for row in rows))
        for piece in {row["piece"] for row in rows}:
            lines = [row for row in rows if row["piece"] == piece]
            self.assertEqual(sum(int(row["debit"]) for row in lines), sum(int(row["credit"]) for row in lines))
