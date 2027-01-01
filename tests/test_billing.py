import csv
from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from webauthn.helpers import bytes_to_base64url

from marketing import owner_visa
from marketing.app import create_app
from marketing.billing_reports import BASE as REPORT, Scope, archive, read_report
from marketing.recurring import first_period_at_or_after, prepare_due_drafts
from marketing.sales_cycle_store import create_subscriptions, ensure_schema
from marketing.storage import Storage


class BillingTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "fiction.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="bill-test"),
                                                   base_url="http://localhost"))
        self.today = date.today().isoformat()
        self.start = (date.today() - timedelta(days=40)).isoformat()
        self.yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.post("/launches/cabinet")

    def post(self, path, **values):
        return self.client.post(path, data={"token": "bill-test", **values})

    def signed_contract(self):
        lines = [
            {"label": "Assistance ponctuelle", "cadence": "once", "quantity": 1, "unit_price": 50000},
            {"label": "Abonnement Cabinet 360", "cadence": "month", "quantity": 2, "unit_price": 20000},
        ]
        with self.store.connect() as db:
            ensure_schema(db)
            profile = db.execute("""
                SELECT p.id, c.id AS profile FROM products p JOIN client_profiles c ON p.id = c.product_id
                WHERE p.name = 'Cabinet 360' AND c.country = 'SN'
            """).fetchone()
            db.execute("""
                INSERT INTO prospects(id, country, name, name_key, sector, website, domain, registry_id, registry_key)
                VALUES (710, 'SN', 'Cabinet Fictif du Manguier', 'cabinet fictif du manguier', 'Expertise comptable', '', '', '', '')
            """)
            db.execute("INSERT INTO opportunities(id, product_id, prospect_id, profile_id) VALUES (710, ?, 710, ?)",
                       (profile["id"], profile["profile"]))
            db.execute("""
                INSERT INTO quote_versions(id, opportunity_id, number, draft_revision, organization, product_name,
                    currency, valid_until, terms, lines)
                VALUES (710, 710, 1, 0, 'Cabinet Fictif du Manguier', 'Cabinet 360', 'XOF', '', '', ?)
            """, (json.dumps(lines),))
            db.execute("""
                INSERT INTO customer_contracts(id, quote_version_id, opportunity_id, title, scope, starts_on, ends_on,
                    signature_on, signature_ref)
                VALUES (710, 710, 710, 'Contrat fictif', '', ?, '', ?, 'FICTIF / MANGUIER-1')
            """, (self.start, self.today))
            contract = db.execute("SELECT * FROM customer_contracts WHERE id = 710").fetchone()
            version = db.execute("SELECT * FROM quote_versions WHERE id = 710").fetchone()
            create_subscriptions(db, contract, version)
            subscription = db.execute("SELECT * FROM customer_subscriptions WHERE contract_id = 710").fetchone()
            return profile["id"], subscription["id"]

    def test_draft_uses_signed_contract_and_subscription_period_without_accepting_payment(self):
        product, sub_id = self.signed_contract()
        result = self.post("/contrats/710/facturation")
        self.assertEqual(result.status_code, 200)
        self.assertIn("50 000 F CFA", result.text)
        self.assertIn("À confirmer", result.text)
        self.assertNotIn("Abonnement Cabinet 360", result.text)
        self.assertEqual(self.post("/contrats/710/facturation").url, result.url)

        path = f"/abonnements/{sub_id}/facturation"
        self.assertIn(self.start, self.client.get(path).text)
        self.assertEqual(self.post(path, period_on=self.today).status_code, 409)
        recurring = self.post(path, period_on=self.start)
        self.assertEqual(recurring.status_code, 200)
        self.assertIn("40 000 F CFA", recurring.text)
        self.assertNotIn("Assistance ponctuelle", recurring.text)
        self.assertEqual(self.post(path, period_on=self.start).url, recurring.url)
        self.assertIn("Ouvrir le brouillon", self.client.get(path).text)
        self.assertIn("Cabinet Fictif du Manguier", self.client.get(f"/facturation?product={product}").text)
        self.assertNotIn("Cabinet Fictif du Manguier", self.client.get("/facturation?mode=simulation").text)

        bill = recurring.url.path
        search = self.client.get("/recherche", params={"q": "facture Manguier", "kind": "customers", "product": product})
        self.assertEqual(search.status_code, 200)
        self.assertIn(f'href="{bill}"', search.text)
        other_scope = self.client.get("/recherche", params={"q": "facture Manguier", "kind": "customers", "product": 1})
        self.assertNotIn(f'href="{bill}"', other_scope.text)
        self.assertEqual(self.post(bill + "/ouvrir-simulation", revision=1).status_code, 409)
        self.assertEqual(self.post(bill + "/reglements-simules", amount="100", channel="bank",
                                   reference="FICTIF-REAL", received_on=self.today, evidence="Référence fictive").status_code, 409)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_simulated_receipts").fetchone()[0], 0)

    def test_simulated_partial_balance_retry_full_payment_and_correction(self):
        opened = self.post("/facturation/simulation")
        self.assertEqual(opened.status_code, 200)
        self.assertIn("Cabinet fictif du Baobab", opened.text)
        self.assertEqual(self.post("/facturation/simulation").url, opened.url)
        self.assertNotIn("Cabinet fictif du Baobab", self.client.get("/facturation").text)
        search = self.client.get("/recherche", params={"q": "Baobab", "kind": "customers"})
        self.assertNotIn("Brouillon de facture · Cabinet 360", search.text)
        path = opened.url.path
        revisions = {"revision": 1, "planned_on": self.start, "due_on": self.yesterday, "tax_amount": "0"}
        self.assertEqual(self.post(path, **revisions).status_code, 400)
        self.assertEqual(self.post(path, **revisions, tax_basis="Hypothèse du scénario").status_code, 200)
        self.assertEqual(self.post(path + "/ouvrir-simulation", revision=1).status_code, 409)
        simulated = self.post(path + "/ouvrir-simulation", revision=2)
        self.assertEqual(simulated.status_code, 200)
        self.assertIn("En retard", simulated.text)
        self.assertIn("60 000 F CFA", simulated.text)

        receipt = {"channel": "bank", "reference": "BAOBAB-01", "received_on": self.today,
                   "evidence": "Justificatif fictif A", "amount": "25000"}
        action = path + "/reglements-simules"
        self.assertEqual(self.post(action, **receipt, token="invalid").status_code, 403)
        partial = self.post(action, **receipt)
        self.assertEqual(partial.status_code, 200)
        self.assertIn("Partiellement réglée", partial.text)
        self.assertIn("35 000 F CFA", partial.text)
        self.assertEqual(self.post(action, **{**receipt, "reference": " baobab-01 "}).status_code, 200)
        self.assertEqual(self.post(action, **{**receipt, "amount": "26000"}).status_code, 409)
        self.assertEqual(self.post(action, **{**receipt, "reference": "BAOBAB-02", "amount": "35001"}).status_code, 409)
        paid = self.post(action, **{**receipt, "reference": "BAOBAB-02", "amount": "35000", "evidence": "Justificatif fictif B"})
        self.assertEqual(paid.status_code, 200)
        self.assertIn("Soldée", paid.text)
        with self.store.connect() as db:
            rows = db.execute("SELECT id, amount FROM billing_simulated_receipts ORDER BY id").fetchall()
            self.assertEqual([row["amount"] for row in rows], [25000, 35000])
            second = rows[1]["id"]
        reversed_payment = self.post(f"{action}/{second}/annuler", reason="Correction fictive")
        self.assertEqual(reversed_payment.status_code, 200)
        self.assertIn("35 000 F CFA", reversed_payment.text)
        self.assertIn("Correction fictive", reversed_payment.text)
        self.assertIn("Partiellement réglée", reversed_payment.text)
        self.assertEqual(self.post(f"{action}/{second}/annuler", reason="Autre motif").status_code, 409)
        self.assertEqual(self.post(action, **{**receipt, "reference": "BAOBAB-02", "amount": "35000",
                                             "evidence": "Justificatif fictif B"}).status_code, 409)

    def test_receipts_and_overdue_balance_for_an_issued_recurring_invoice_require_visa_for_export(self):
        product, sub_id = self.signed_contract()
        draft = self.post(f"/abonnements/{sub_id}/facturation", period_on=self.start).url.path
        queue = f"/facturation?product={product}&status=overdue"
        reminder = draft + "/documents/relance"
        invoice = {"reference": "FICTIF-2027-001", "issued_on": self.start, "revision": 2}

        self.assertNotIn(draft, self.client.get(queue).text)
        self.assertEqual(self.client.get(reminder).status_code, 409)
        self.assertEqual(self.post(draft + "/facture-emise", **{**invoice, "revision": 1}).status_code, 409)
        update = {"revision": 1, "planned_on": self.start, "due_on": self.yesterday, "tax_amount": "0",
                  "tax_basis": "Hypothèse fictive"}
        self.assertEqual(self.post(draft, **update).status_code, 200)
        self.assertEqual(self.post(draft + "/facture-emise", **invoice).status_code, 200)
        self.assertEqual(self.post(draft, **{**update, "revision": 3}).status_code, 409)
        self.assertIn(draft, self.client.get(queue).text)
        self.assertIn("Solde restant : 40 000 F CFA", self.client.get(reminder).text)

        with self.store.connect() as db:
            owner_visa.ensure_schema(db)
            db.execute("""
                INSERT INTO owner_visa_credential(id, origin, credential_id, public_key, sign_count, created_at)
                VALUES (1, 'http://localhost', ?, ?, 0, 0)
            """, (bytes_to_base64url(b"test-owner"), bytes_to_base64url(b"test-key")))
        bill_id = int(draft.rsplit("/", 1)[1])
        old_visa = self.post("/visa/challenge", action=owner_visa.REMINDER_EXPORT, opportunity=bill_id,
                             draft=bill_id, version=3).json()["ticket"]

        ledger = draft + "/reglements-constates"
        payment = {"revision": 3, "amount": 15000, "channel": "wave", "reference": "TX-FICTIF-1",
                   "received_on": self.today, "evidence": "Relevé fictif"}
        self.assertEqual(self.post(ledger, **{**payment, "amount": 40001}).status_code, 409)
        self.assertEqual(self.post(ledger, **payment).status_code, 200)
        self.assertEqual(self.post(ledger, **{**payment, "revision": 4}).status_code, 409)
        self.assertIn("Solde restant : 25 000 F CFA", self.client.get(reminder).text)
        self.assertEqual(self.post(reminder + "/export", version_id=3, visa_ticket=old_visa,
                                   visa_assertion='{"test":true}').status_code, 409)
        with self.store.connect() as db:
            payment_id = db.execute("SELECT id FROM billing_payments").fetchone()["id"]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_simulated_receipts").fetchone()[0], 0)
        receipt = draft + "/documents/recu"
        self.assertIn("Montant reçu : 15 000 F CFA", self.client.get(receipt, params={"reglement": payment_id}).text)
        receipt_export = receipt + f"/export?reglement={payment_id}"
        self.assertEqual(self.post(receipt_export, version_id=4).status_code, 403)
        self.assertEqual(self.post(reminder + "/export", version_id=4).status_code, 403)
        new_visa = self.post("/visa/challenge", action=owner_visa.RECEIPT_EXPORT, opportunity=bill_id,
                             draft=payment_id, version=4).json()["ticket"]
        confirmation = {"version_id": 4, "visa_ticket": new_visa, "visa_assertion": '{"test":true}'}
        with patch.object(owner_visa, "verify_authentication_response",
                          return_value=SimpleNamespace(credential_id=b"test-owner", new_sign_count=1)) as verify:
            self.assertEqual(self.post(reminder + "/export", **confirmation).status_code, 403)
            downloaded = self.post(receipt_export, **confirmation)
            self.assertEqual(downloaded.status_code, 200)
            self.assertIn("attachment;", downloaded.headers["Content-Disposition"])
            self.assertIn("TX-FICTIF-1", downloaded.text)
            self.assertEqual(self.post(receipt_export, **confirmation).status_code, 403)
            verify.assert_called_once()
        self.assertEqual(self.post(ledger + f"/{payment_id}/annuler", revision=4, reason="Erreur de saisie").status_code, 200)
        self.assertEqual(self.client.get(receipt, params={"reglement": payment_id}).status_code, 409)
        self.assertIn("Solde restant : 40 000 F CFA", self.client.get(reminder).text)
        self.assertEqual(self.post(ledger, **{**payment, "revision": 5, "amount": 40000}).status_code, 200)
        self.assertNotIn(draft, self.client.get(queue).text)
        self.assertEqual(self.client.get(reminder).status_code, 409)


    def test_report_carries_older_invoices_forward_and_dates_corrections(self):
        product, sub_id = self.signed_contract()
        draft = self.post(f"/abonnements/{sub_id}/facturation", period_on=self.start).url.path
        due = (date.today() - timedelta(days=20)).isoformat()
        self.assertEqual(self.post(draft, revision=1, planned_on=self.start, due_on=due,
                                   tax_amount=0, tax_basis="Hypothèse").status_code, 200)
        issue = self.post(draft + "/facture-emise", revision=2, reference="TEST-FACT-012", issued_on=self.start)
        self.assertEqual(issue.status_code, 200)
        ledger = draft + "/reglements-constates"
        received = (date.today() - timedelta(days=9)).isoformat()
        payment = {"channel": "bank", "amount": 15000, "reference": "T-01", "received_on": received,
                   "evidence": "  =FORMULE()"}
        self.assertEqual(self.post(ledger, revision=3, **payment).status_code, 200)
        with self.store.connect() as db:
            payment_id = db.execute("SELECT id FROM billing_payments").fetchone()[0]
        reverse = self.post(ledger + f"/{payment_id}/annuler", revision=4, reason="Saisie en double")
        self.assertEqual(reverse.status_code, 200)
        self.assertEqual(self.post(ledger, revision=5, **{**payment, "amount": 10000, "received_on": self.today}).status_code, 200)

        start = date.today() - timedelta(days=10)
        closing = Scope("real", product, start, date.fromisoformat(self.yesterday))
        current = Scope("real", product, start, date.fromisoformat(self.today))
        with self.store.connect() as db:
            history = read_report(db, closing)
            report = read_report(db, current)
        self.assertEqual(history["billed"], 0)
        self.assertEqual(history["collected"], 15000)
        self.assertEqual(history["overdue_total"], 25000)
        self.assertEqual(report["billed"], 0)
        self.assertEqual(report["collected"], 10000)
        self.assertEqual(report["open_total"], 30000)
        self.assertEqual(report["overdue_total"], 30000)
        with ZipFile(BytesIO(archive(current, report))) as bundle:
            invoices, movements, overdue = (list(csv.DictReader(bundle.read(name).decode("utf-8-sig").splitlines(), delimiter=";"))
                                            for name in ("factures.csv", "reglements.csv", "impayes.csv"))
        self.assertEqual(invoices, [])
        self.assertEqual([row["montant_signe"] for row in movements], ["15000", "-15000", "10000"])
        self.assertEqual(movements[0]["justificatif"], "'=FORMULE()")
        self.assertEqual(movements[1]["date_mouvement"], self.today)
        self.assertEqual(movements[1]["date_reglement"], received)
        self.assertEqual(movements[1]["motif_correction"], "Saisie en double")
        self.assertEqual(overdue[0]["reste_du_a_date"], "30000")
        self.assertEqual(overdue[0]["numero_facture"], "TEST-FACT-012")
        self.assertEqual(overdue[0]["jours_de_retard"], "20")
        self.assertEqual(overdue[0]["environnement"], "REEL")
        one_day = self.client.get(REPORT, params={"product": product, "start": self.today, "end": self.today})
        self.assertIn("-5 000 F CFA", one_day.text)
        self.assertIn("30 000 F CFA", one_day.text)
        self.assertEqual(self.client.get(REPORT, params={"start": self.today, "end": self.yesterday}).status_code, 400)
        bank_path = "/facturation/rapprochement"
        imported = self.client.post(bank_path + "/importer", data={
            "token": "bill-test", "mode": "real", "account": "Compte fictif · test isolé",
        }, files={"file": ("test.csv", f"identifiant;date;libelle;montant;devise;reference\n"
                                       f"BANQUE-1;{self.today};Virement de test;10000;XOF;T-01\n", "text/csv")})
        self.assertEqual(imported.status_code, 200)
        with self.store.connect() as db:
            movement_id = db.execute("SELECT id FROM bank_movements").fetchone()[0]
        proposal = self.client.get(bank_path + f"/mouvements/{movement_id}")
        self.assertIn("Référence concordante.", proposal.text)
        self.assertIn("TEST-FACT-012", proposal.text)

    def test_active_recurrence_prepares_a_single_draft_and_skips_a_suspension(self):
        _, subscription_id = self.signed_contract()
        root = f"/abonnements/{subscription_id}/recurrence"
        settings = {"revision": 0, "enabled": "true", "payment_days": 14}
        self.assertEqual(self.post(root, **settings).status_code, 409)
        self.assertEqual(self.post(f"/abonnements/{subscription_id}", revision=1, action="activate").status_code, 200)
        self.assertEqual(self.post(root, **settings).status_code, 200)
        with self.store.connect() as db:
            first = date.fromisoformat(db.execute("SELECT next_on FROM billing_recurrences").fetchone()["next_on"])
        self.assertEqual(prepare_due_drafts(self.store, today=first), 1)
        self.assertEqual(prepare_due_drafts(self.store, today=first), 0)
        with self.store.connect() as db:
            invoice = db.execute("SELECT * FROM billing_drafts WHERE subscription_id = ?", (subscription_id,)).fetchone()
            second = date.fromisoformat(db.execute("SELECT next_on FROM billing_recurrences").fetchone()["next_on"])
            self.assertEqual(invoice["mode"], "draft")
            self.assertIsNone(invoice["tax_amount"])
            self.assertIsNone(invoice["simulated_on"])
            self.assertEqual(invoice["subtotal"], 40000)
            self.assertEqual(invoice["period_on"], first.isoformat())
            self.assertEqual(invoice["due_on"], (first + timedelta(days=14)).isoformat())
        calendar = self.client.get(f"/abonnements/{subscription_id}/facturation")
        self.assertIn(f'/facturation/{invoice["id"]}', calendar.text)
        self.assertEqual(self.post(f"/abonnements/{subscription_id}", revision=2, action="pause",
                                   note="Suspension fictive").status_code, 200)
        self.assertEqual(prepare_due_drafts(self.store, today=second), 0)
        self.assertEqual(self.post(f"/abonnements/{subscription_id}", revision=3, action="resume").status_code, 200)
        resumed = second + timedelta(days=2)
        with self.store.connect() as db:
            db.execute("UPDATE subscription_events SET created_at = ? WHERE action = 'resume'",
                       (resumed.isoformat(),))
        self.assertEqual(prepare_due_drafts(self.store, today=resumed), 0)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM billing_drafts").fetchone()[0], 1)
            self.assertGreater(db.execute("SELECT next_on FROM billing_recurrences").fetchone()["next_on"],
                               resumed.isoformat())
        self.assertEqual(first_period_at_or_after({"starts_on": "2024-02-29", "cadence": "year", "ends_on": ""},
                                                  "2028-02-01"), (4, "2028-02-29"))
