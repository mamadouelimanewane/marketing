import csv
from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from webauthn.helpers import bytes_to_base64url

from marketing import accounting_closing, accounting_periods, bank_statements, owner_visa
from marketing.accounting_books import BASE as BOOKS
from marketing.accounting_statements import BASE as STATEMENTS, Balance, financial_statements
from marketing.app import create_app
from marketing.bank_reconciliation import BASE as BANK
from marketing.storage import Storage
from marketing.supplier_store import BASE as SUPPLIERS


CLOSE = accounting_closing.BASE


class AccountingClosingTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Storage(root / "closing.db")
        self.client = self.enterContext(TestClient(create_app(store=self.store, csrf_secret="closing-test"),
                                                   base_url="http://localhost"))
        self.post("/launches/cabinet")
        self.month = accounting_periods.last_complete_month()
        self.start, self.end = accounting_periods.month_bounds(self.month)
        self.selection = {"mode": "bank", "month": self.month}
        with patch.object(bank_statements, "date", wraps=date) as bank_calendar:
            bank_calendar.today.return_value = self.end + timedelta(days=1)
            self.assertEqual(self.post(BANK + "/simulation").status_code, 200)
        with self.store.connect() as db:
            owner_visa.ensure_schema(db)
            db.execute("""
                INSERT INTO owner_visa_credential(id, origin, credential_id, public_key, sign_count, created_at)
                VALUES (1, 'http://localhost', ?, ?, 0, 0)
            """, (bytes_to_base64url(b"test-owner"), bytes_to_base64url(b"test-key")))
            self.bank = db.execute("SELECT id, label FROM bank_accounts WHERE mode = 'bank'").fetchone()

    def post(self, path, **values):
        return self.client.post(path, data={"token": "closing-test", **values})

    def visa(self, action, **scope):
        result = self.post("/visa/challenge", action=action, **scope)
        self.assertEqual(result.status_code, 200)
        return {"visa_ticket": result.json()["ticket"], "visa_assertion": '{"test":true}'}

    def verify_owner(self):
        return patch.object(owner_visa, "verify_authentication_response",
                            return_value=SimpleNamespace(credential_id=b"test-owner", new_sign_count=1))

    def snapshot(self):
        with self.store.connect() as db:
            accounting_closing.ensure_schema(db)
            _, _, digest = accounting_closing.closing_review(db, "bank", self.month, self.start, self.end)
            return digest

    def statement(self, closing, month=None, opening=100000):
        return self.post(CLOSE + "/releve", mode="bank", month=month or self.month,
                         account=self.bank["id"], opening=opening, closing=closing, statement_ref="RELEVE-FICTIF")

    def upload(self, external_id, day, amount):
        content = f"identifiant;date;libelle;montant;devise\n{external_id};{day};Écart fictif;{amount};XOF\n"
        return self.client.post(BANK + "/importer", data={"token": "closing-test", "mode": "bank", "account": self.bank["label"]},
                                files={"file": ("test.csv", content, "text/csv")})

    def test_grand_livre_and_balance_apply_opening_and_ending_balances(self):
        with self.store.connect() as db:
            product = db.execute("SELECT id FROM products WHERE name = 'Cabinet 360'").fetchone()["id"]
        interval_start = (self.end - timedelta(days=2)).isoformat()
        selection = {"mode": "bank", "product": product, "start": interval_start, "end": self.end.isoformat()}
        ledger = self.client.get(BOOKS, params={**selection, "compte": "bank"})
        self.assertEqual(ledger.status_code, 200)
        self.assertIn("60 000 F CFA D", ledger.text)
        self.assertIn("25 000 F CFA", ledger.text)
        self.assertNotIn("VIR-FICTIF-01", ledger.text)
        report = self.client.get(BOOKS, params={**selection, "vue": "balance"})
        self.assertEqual(report.status_code, 200)
        self.assertIn("Balance comptable", report.text)
        self.assertNotIn("VIR-FICTIF-02", self.client.get(BOOKS).text)
        snapshot = re.search(r'name="snapshot" value="([0-9a-f]{64})"', report.text)[1]
        request = {"vue": "balance", "snapshot": snapshot, **selection}
        self.assertEqual(self.post(BOOKS + "/export", **request).status_code, 403)
        permit = self.visa(owner_visa.BOOKS_EXPORT, snapshot=snapshot)
        with self.verify_owner():
            file = self.post(BOOKS + "/export", **request, **permit)
        self.assertEqual(file.status_code, 200)
        rows = list(csv.DictReader(file.content.decode("utf-8-sig").splitlines(), delimiter=";"))
        bank = next(item for item in rows if item["compte"] == "Banque")
        self.assertEqual((bank["ouverture_debit"], bank["mouvements_debit"], bank["cloture_debit"]),
                         ("25000", "35000", "60000"))
        for debit, credit in (("ouverture_debit", "ouverture_credit"), ("cloture_debit", "cloture_credit"),
                              ("mouvements_debit", "mouvements_credit")):
            self.assertEqual(sum(int(row[debit]) for row in rows), sum(int(row[credit]) for row in rows))

    def test_monthly_close_checks_bank_roll_forward_and_protects_snapshot(self):
        empty = self.client.get(CLOSE, params=self.selection)
        self.assertEqual(empty.status_code, 200)
        self.assertIn("Renseignez les soldes du relevé", empty.text)
        self.assertIn("Documentez les écarts", empty.text)
        self.assertIn("7 000 F CFA", empty.text)
        self.assertEqual(self.statement(166999).status_code, 200)
        note = "Écart fictif expliqué par les frais, la différence de montant et le crédit à identifier."
        self.assertEqual(self.post(CLOSE + "/note", **self.selection, note=note).status_code, 200)
        invalid = self.snapshot()
        with self.verify_owner():
            permit = self.visa(owner_visa.CLOSE_MONTH, snapshot=invalid)
            rejected = self.post(CLOSE + "/valider", **self.selection, snapshot=invalid, **permit)
            self.assertEqual(rejected.status_code, 409)
            self.assertIn("solde bancaire déclaré", rejected.text)
            balance = self.statement(167000)
            self.assertIn("Viser et clôturer le mois", balance.text)
            current = self.snapshot()
            self.assertEqual(self.post(CLOSE + "/valider", **self.selection, snapshot=current).status_code, 403)
            permit = self.visa(owner_visa.CLOSE_MONTH, snapshot=current)
            self.post(CLOSE + "/note", **self.selection, note=note + " Vérifié.")
            stale = self.post(CLOSE + "/valider", **self.selection, snapshot=current, **permit)
            self.assertEqual(stale.status_code, 409)
            current = self.snapshot()
            permit = self.visa(owner_visa.CLOSE_MONTH, snapshot=current)
            sealed = self.post(CLOSE + "/valider", **self.selection, snapshot=current, **permit)
            self.assertEqual(sealed.status_code, 200)
            self.assertIn("Période clôturée", sealed.text)
            self.assertEqual(self.post(CLOSE + "/valider", **self.selection, snapshot=current, **permit).status_code, 403)
            following = (self.end + timedelta(days=1)).isoformat()[:7]
            continuity = self.statement(166900, month=following, opening=166900)
            self.assertIn("Un solde bancaire d’ouverture diffère", continuity.text)
            self.assertEqual(self.upload("FICTIF-APRES-CLOTURE", self.end, 500).status_code, 409)
            self.assertEqual(self.statement(167000).status_code, 409)
            self.assertEqual(self.post(CLOSE + "/note", **self.selection, note="autre").status_code, 409)
            self.assertEqual(self.post(CLOSE + "/export", **self.selection, snapshot=current).status_code, 403)
            permit = self.visa(owner_visa.CLOSURE_EXPORT, snapshot=current)
            archived = self.post(CLOSE + "/export", **self.selection, snapshot=current, **permit)
            self.assertEqual(archived.status_code, 200)
            with ZipFile(BytesIO(archived.content)) as package:
                self.assertIsNone(package.testzip())
                self.assertIn("grand-livre.csv", package.namelist())
                self.assertIn("écart fictif".casefold(), package.read("revue.csv").decode("utf-8-sig").casefold())
                self.assertIn("67000;167000;0", package.read("releves-controles.csv").decode("utf-8-sig"))
                self.assertIn("Mouvement sans règlement actif", package.read("ecarts-bancaires.csv").decode("utf-8-sig"))
                self.assertIn("FICTIF-001", package.read("rapprochements.csv").decode("utf-8-sig"))
            with self.store.connect() as db:
                record = db.execute("SELECT id FROM accounting_closures WHERE mode = 'bank'").fetchone()["id"]
                movement = db.execute("SELECT id FROM bank_movements WHERE external_id = 'FICTIF-001'").fetchone()["id"]
                payment = db.execute("SELECT id FROM billing_simulated_receipts WHERE reference = 'VIR-FICTIF-01'").fetchone()["id"]
            match = self.visa(owner_visa.BANK_MATCH, opportunity=movement, draft=payment, version=1)
            self.assertEqual(self.post(f"{BANK}/mouvements/{movement}/rapprocher", payment=payment, **match).status_code, 409)
            self.assertEqual(self.post(CLOSE + "/reouvrir", record=record, reason="Test de reprise", **self.selection).status_code, 403)
            unlock = self.visa(owner_visa.REOPEN_MONTH, opportunity=record, draft=record, version=1)
            reopened = self.post(CLOSE + "/reouvrir", record=record, reason="Test de reprise", **self.selection, **unlock)
            self.assertEqual(reopened.status_code, 200)
            self.assertIn("Test de reprise", reopened.text)
            self.assertNotEqual(self.snapshot(), current)
        self.assertEqual(self.upload("FICTIF-APRES-CLOTURE", self.end, 500).status_code, 200)
        self.assertNotIn("Période clôturée", self.client.get(CLOSE).text)

    def test_statements_from_signed_archive_with_tax_and_partial_payment(self):
        pending = self.client.get(STATEMENTS, params=self.selection)
        self.assertEqual(pending.status_code, 200)
        self.assertIn("Aucune clôture visée", pending.text)
        self.assertNotIn("Viser et télécharger les états", pending.text)
        with self.store.connect() as db:
            db.execute("UPDATE billing_drafts SET tax_amount = 10800 WHERE mode = 'simulation'")
            db.execute("UPDATE billing_simulated_receipts SET amount = 15000 WHERE reference = 'VIR-FICTIF-02'")
        self.assertEqual(self.statement(167000).status_code, 200)
        self.assertEqual(self.post(CLOSE + "/note", **self.selection, note="Écart simulé et documenté pour le test.").status_code, 200)
        digest = self.snapshot()
        with self.verify_owner():
            signed = self.visa(owner_visa.CLOSE_MONTH, snapshot=digest)
            self.assertIn("Période clôturée", self.post(CLOSE + "/valider", **self.selection, snapshot=digest, **signed).text)
        page = self.client.get(STATEMENTS, params=self.selection)
        self.assertEqual(page.status_code, 200)
        self.assertIn("70 800 F CFA", page.text)
        self.assertIn("30 800 F CFA", page.text)
        self.assertIn("10 800 F CFA", page.text)
        result = self.client.get(STATEMENTS, params={**self.selection, "vue": "resultat"})
        self.assertIn("Abonnements comptabilisés hors taxes", result.text)
        self.assertIn("60 000 F CFA", result.text)
        cash = self.client.get(STATEMENTS, params={**self.selection, "vue": "tresorerie"})
        self.assertIn("40 000 F CFA", cash.text)
        self.assertIn("27 000 F CFA", cash.text)
        self.assertIn("Aucune clôture visée", self.client.get(STATEMENTS, params={"mode": "real", "month": self.month}).text)
        snapshot = re.search(r'name="snapshot" value="([0-9a-f]{64})"', page.text)[1]
        self.assertNotEqual(snapshot, digest)

        # Test data is intentionally changed outside the app to check that reports read the frozen archive.
        with self.store.connect() as db:
            db.execute("UPDATE billing_drafts SET tax_amount = 0 WHERE mode = 'simulation'")
            record = db.execute("SELECT id FROM accounting_closures WHERE mode = 'bank'").fetchone()["id"]
        self.assertIn("70 800 F CFA", self.client.get(STATEMENTS, params=self.selection).text)
        export = STATEMENTS + "/export"
        self.assertEqual(self.client.get(export).status_code, 405)
        self.assertEqual(self.post(export, **self.selection, snapshot=snapshot).status_code, 403)
        wrong = self.visa(owner_visa.CLOSURE_EXPORT, snapshot=snapshot)
        with self.verify_owner():
            self.assertEqual(self.post(export, **self.selection, snapshot=snapshot, **wrong).status_code, 403)
            permit = self.visa(owner_visa.STATEMENTS_EXPORT, snapshot=snapshot)
            downloaded = self.post(export, **self.selection, snapshot=snapshot, **permit)
            self.assertEqual(downloaded.status_code, 200)
            self.assertIn("simulation", downloaded.headers["Content-Disposition"])
            self.assertEqual(self.post(export, **self.selection, snapshot=snapshot, **permit).status_code, 403)
            with ZipFile(BytesIO(downloaded.content)) as archive:
                self.assertEqual(set(archive.namelist()), {
                    "bilan.csv", "compte-de-resultat.csv", "tableau-de-tresorerie.csv", "source.csv",
                })
                self.assertIn("Total actif;70800", archive.read("bilan.csv").decode("utf-8-sig"))
                self.assertIn("hors taxes;60000", archive.read("compte-de-resultat.csv").decode("utf-8-sig"))
                self.assertIn("à la clôture;40000", archive.read("tableau-de-tresorerie.csv").decode("utf-8-sig"))
            reopen = self.visa(owner_visa.REOPEN_MONTH, opportunity=record, draft=record, version=1)
            self.assertEqual(self.post(CLOSE + "/reouvrir", **self.selection, record=record,
                                       reason="Relecture fictive", **reopen).status_code, 200)
        self.assertIn("Aucune clôture visée", self.client.get(STATEMENTS, params=self.selection).text)
        self.assertEqual(self.post(export, **self.selection, snapshot=snapshot).status_code, 409)

    def test_statement_calculations_carry_retained_results_and_exclude_unclassified_receipts_from_cash(self):
        states = financial_statements({
            "clients": Balance(8000, 77000, 57000, 28000),
            "services": Balance(-30000, 0, 60000, -90000),
            "taxes": Balance(-10000, 0, 10000, -20000),
            "bank": Balance(20000, 40000, 7000, 53000),
            "mobile": Balance(5000, 12000, 0, 17000),
            "other": Balance(7000, 5000, 0, 12000),
        })
        self.assertIn(("Résultats cumulés", "Résultat cumulé avant la période", 30000), states["bilan"])
        self.assertIn(("Totaux", "Total actif", 110000), states["bilan"])
        self.assertIn(("Totaux", "Total passif et résultat", 110000), states["bilan"])
        self.assertIn(("Soldes", "Trésorerie comptabilisée à l’ouverture", 25000), states["tresorerie"])
        self.assertIn(("Totaux", "Variation nette de trésorerie", 45000), states["tresorerie"])
        self.assertEqual(states["cash"], 70000)

    def test_supplier_bill_flows_through_bank_review_and_signed_statements(self):
        sample = self.post(SUPPLIERS + "/simulation")
        self.assertEqual(sample.status_code, 200)
        self.assertIn("23 600 F CFA", sample.text)
        self.assertNotIn("Hébergeur fictif du Baobab", self.client.get(SUPPLIERS).text)
        path = sample.url.path
        bill_id = int(path.rsplit("/", 1)[1])
        journal_path = "/facturation/journal"
        dates = {"mode": "bank", "start": self.start.isoformat(), "end": self.end.isoformat()}
        self.assertNotIn("Hébergement Cabinet 360", self.client.get(journal_path, params=dates).text)
        self.assertEqual(self.post(path + "/comptabiliser", revision=1).status_code, 403)
        with self.verify_owner():
            visa = self.visa(owner_visa.SUPPLIER_POST, opportunity=bill_id, draft=bill_id, version=1)
            posted = self.post(path + "/comptabiliser", revision=1, **visa)
            self.assertIn("À payer", posted.text)
            self.assertEqual(self.post(path + "/comptabiliser", revision=1, **visa).status_code, 403)
            payment = {"channel": "bank", "amount": 10000, "paid_on": self.end.isoformat(),
                       "reference": "VIR-FOURN-TEST", "evidence": "Relevé fictif"}
            self.assertEqual(self.post(path + "/reglements", revision=2, **{**payment, "amount": 23601}).status_code, 409)
            self.assertIn("Brouillon de règlement à viser", self.post(path + "/reglements", revision=2, **payment).text)
            with self.store.connect() as db:
                payment_id = db.execute("SELECT id FROM supplier_payments WHERE bill_id = ?", (bill_id,)).fetchone()["id"]
            payment_path = f"{path}/reglements/{payment_id}/comptabiliser"
            self.assertEqual(self.post(payment_path, revision=3).status_code, 403)
            self.assertNotIn("VIR-FOURN-TEST", self.client.get(journal_path, params=dates).text)
            signed = self.visa(owner_visa.SUPPLIER_PAYMENT, opportunity=bill_id, draft=payment_id, version=3)
            settled = self.post(payment_path, revision=3, **signed)
            self.assertIn("Partiellement réglée", settled.text)
            self.assertIn("13 600 F CFA", settled.text)
            self.assertEqual(self.post(path + "/reglements", revision=4, **payment).status_code, 409)

            content = f"identifiant;date;libelle;montant;devise;reference\nFOURNISSEUR-1;{self.end};Test fournisseur;-10000;XOF;VIR-FOURN-TEST\n"
            bank_upload = self.client.post(BANK + "/importer", data={
                "token": "closing-test", "mode": "bank", "account": self.bank["label"],
            }, files={"file": ("fournisseur-fictif.csv", content, "text/csv")})
            self.assertEqual(bank_upload.status_code, 200)
            with self.store.connect() as db:
                movement = db.execute("SELECT id FROM bank_movements WHERE external_id = 'FOURNISSEUR-1'").fetchone()["id"]
            bank_path = BANK + f"/mouvements/{movement}"
            self.assertIn("Référence concordante.", self.client.get(bank_path).text)
            self.assertEqual(self.post(bank_path + "/rapprocher", payment=payment_id).status_code, 403)
            match_visa = self.visa(owner_visa.BANK_MATCH, opportunity=movement, draft=payment_id, version=1)
            matched = self.post(bank_path + "/rapprocher", payment=payment_id, **match_visa)
            self.assertIn("Mouvement rapproché", matched.text)
            self.assertIn(f'href="{path}"', matched.text)

            self.assertEqual(self.statement(157000).status_code, 200)
            self.post(CLOSE + "/note", **self.selection, note="Écart documenté sur la partie ventes du scénario fictif.")
            digest = self.snapshot()
            close = self.visa(owner_visa.CLOSE_MONTH, snapshot=digest)
            self.assertIn("Période clôturée", self.post(CLOSE + "/valider", **self.selection, snapshot=digest, **close).text)

        sheet = self.client.get(STATEMENTS, params=self.selection)
        self.assertIn("13 600 F CFA", sheet.text)
        self.assertIn("53 600 F CFA", sheet.text)
        self.assertIn("Taxes sur achats à récupérer", sheet.text)
        income = self.client.get(STATEMENTS, params={**self.selection, "vue": "resultat"})
        self.assertIn("Hébergement et infrastructure", income.text)
        self.assertIn("20 000 F CFA", income.text)
        self.assertIn("40 000 F CFA", income.text)
        cash = self.client.get(STATEMENTS, params={**self.selection, "vue": "tresorerie"})
        self.assertIn("-10 000 F CFA", cash.text)
        self.assertIn("50 000 F CFA", cash.text)
        self.assertIn("7 000 F CFA", cash.text)
        with self.store.connect() as db:
            snapshot = json.loads(db.execute("SELECT review FROM accounting_closures").fetchone()["review"])
        bank = snapshot["bank"]
        self.assertFalse(any(row["ref"] == "FOURNISSEUR-1" for row in bank["gaps"]))
        trace = next(row for row in bank["trace"] if row["external_id"] == "FOURNISSEUR-1")
        self.assertEqual((trace["origin"], trace["payment"]), ("fournisseur", payment_id))

    def test_expense_and_previously_recorded_cash_payment_can_be_corrected_with_visa(self):
        with self.store.connect() as db:
            product = db.execute("SELECT id FROM products WHERE name = 'Cabinet 360'").fetchone()["id"]
        today = date.today().isoformat()
        data = {"mode": "real", "product": product, "kind": "expense", "supplier": "Transporteur fictif",
                "reference": "EXP-001", "category": "travel", "label": "Déplacement fictif",
                "invoice_on": today, "due_on": today, "subtotal": 5000, "tax": 1000,
                "tax_handling": "cost", "evidence": "Reçu fictif"}
        draft = self.post(SUPPLIERS, **data)
        self.assertEqual(draft.status_code, 200)
        self.assertEqual(self.post(SUPPLIERS, **{**data, "supplier": " TRANSPORTEUR FICTIF "}).status_code, 409)
        path = draft.url.path
        bill_id = int(path.rsplit("/", 1)[1])
        with self.verify_owner():
            visa = self.visa(owner_visa.SUPPLIER_POST, opportunity=bill_id, draft=bill_id, version=1)
            self.assertEqual(self.post(path + "/comptabiliser", revision=1, **visa).status_code, 200)
            self.assertEqual(self.post(path + "/reglements", revision=2, channel="cash", amount=6000, paid_on=today,
                                       reference="CAISSE-TEST", evidence="Reçu fictif").status_code, 200)
            with self.store.connect() as db:
                payment_id = db.execute("SELECT id FROM supplier_payments WHERE bill_id = ?", (bill_id,)).fetchone()["id"]
            payment_path = f"{path}/reglements/{payment_id}"
            visa = self.visa(owner_visa.SUPPLIER_PAYMENT, opportunity=bill_id, draft=payment_id, version=3)
            self.assertIn("Réglée", self.post(payment_path + "/comptabiliser", revision=3, **visa).text)
            denied = self.visa(owner_visa.SUPPLIER_REVERSE, opportunity=bill_id, draft=bill_id, version=4)
            self.assertEqual(self.post(path + "/annuler", revision=4, reason="Test", **denied).status_code, 409)
            self.assertEqual(self.post(payment_path + "/corriger", revision=4, reason="Test").status_code, 403)
            correction = self.visa(owner_visa.SUPPLIER_PAYMENT_REVERSE, opportunity=bill_id, draft=payment_id, version=4)
            self.assertIn("6 000 F CFA", self.post(payment_path + "/corriger", revision=4, reason="Test", **correction).text)
            cancel = self.visa(owner_visa.SUPPLIER_REVERSE, opportunity=bill_id, draft=bill_id, version=5)
            self.assertIn("Annulée", self.post(path + "/annuler", revision=5, reason="Test", **cancel).text)
        ledger = self.client.get(BOOKS, params={"vue": "balance", "start": today, "end": today})
        self.assertIn("Déplacements", ledger.text)
        self.assertIn("Caisse", ledger.text)
        self.assertNotIn("Taxes sur achats à récupérer", ledger.text)
