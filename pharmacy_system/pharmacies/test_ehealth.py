import sqlite3
from contextlib import closing
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse

from .ehealth_gateway import EHealthError, redeem_prescription
from .ehealth_simulator import EHealthSimulator
from .models import BranchStock, ElectronicPrescription, Employee, Medicine, Reservation, SalesReceipt, StockMovement
from .reservations import prepare_pickup, reserve_medicine


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class EHealthPickupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.pharmacist = Employee.objects.get(user__username="demo_sykhiv_pharmacist")
        cls.medicine = Medicine.objects.get(code="AMX-500")
        cls.reservation = reserve_medicine(
            number="BR-TEST-EHEALTH", medicine_id=cls.medicine.pk, branch_id=cls.pharmacist.branch_id, quantity=2,
        )
        prepare_pickup(number=cls.reservation.reservation_number, branch_id=cls.pharmacist.branch_id)
        cls.stock_id = cls.reservation.lines.get().stock_id
        cls.number = "DEMO-RX-AMX-001"
        cls.code = "6428"

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.database = Path(directory) / "ehealth.sqlite3"
        simulator = self.enterContext(EHealthSimulator(("127.0.0.1", 0), self.database))
        thread = Thread(target=simulator.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(simulator.shutdown)
        self.enterContext(override_settings(EHEALTH_URL=f"http://127.0.0.1:{simulator.server_port}/"))
        self.client.force_login(self.pharmacist.user)
        self.issue_url = reverse("pharmacist-issue", args=[self.reservation.reservation_number])
        self.verify_url = reverse("pharmacist-verify-prescription", args=[self.reservation.reservation_number])

    def _verify(self, *, code=None, follow=False):
        return self.client.post(self.verify_url, {
            "prescription_number": self.number, "redemption_code": self.code if code is None else code,
        }, follow=follow)

    def _redemptions(self):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute("SELECT prescription_number, receipt_number FROM redemptions").fetchall()

    def test_amoxicillin_requires_verified_prescription_and_redeems_after_issue(self):
        self.assertContains(self.client.post(self.issue_url), "Підтвердь е-рецепт", status_code=409)
        self.assertFalse(SalesReceipt.objects.exists())
        self.assertContains(self._verify(follow=True), "Перевірено у тестовому eHealth.")
        self.assertEqual(self._redemptions(), [])
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.prescription.authorized_items, {"AMX-500": 2})

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.assertEqual(self.client.post(self.issue_url).status_code, 302)
            self.assertEqual(self._redemptions(), [])
        self.assertEqual(len(callbacks), 1)
        receipt = SalesReceipt.objects.get(reservation=self.reservation)
        self.assertEqual((receipt.total_amount, receipt.prescription.status), (Decimal("311.00"), "redeemed"))
        stock = BranchStock.objects.get(pk=self.stock_id)
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (2, 0))
        self.assertEqual(self._redemptions(), [(self.number, receipt.receipt_number)])
        with self.captureOnCommitCallbacks(execute=True):
            repeated = self.client.post(self.issue_url, follow=True)
        self.assertContains(repeated, "Погашено у тестовому eHealth.")
        self.assertEqual(SalesReceipt.objects.count(), 1)
        self.assertEqual(self._redemptions(), [(self.number, receipt.receipt_number)])

    def test_wrong_code_and_insufficient_authorized_quantity_block_sale(self):
        self.assertContains(self._verify(code="0000"), "Код погашення не збігається.", status_code=409)
        self.assertFalse(ElectronicPrescription.objects.exists())
        self.reservation.lines.update(quantity=3)
        BranchStock.objects.filter(pk=self.stock_id).update(reserved_quantity=3)
        self.assertContains(self._verify(), "Рецепт не покриває", status_code=409)
        self.assertEqual(self.client.post(self.issue_url).status_code, 409)
        self.assertFalse(SalesReceipt.objects.exists())
        self.assertEqual(self._redemptions(), [])

    def test_recipe_is_linked_to_only_one_active_reservation(self):
        self.assertEqual(self._verify().status_code, 302)
        other = reserve_medicine(
            number="BR-OTHER-EHEALTH", medicine_id=self.medicine.pk, branch_id=self.pharmacist.branch_id, quantity=1,
        )
        prepare_pickup(number=other.reservation_number, branch_id=other.branch_id)
        verify = reverse("pharmacist-verify-prescription", args=[other.reservation_number])
        payload = {"prescription_number": self.number, "redemption_code": self.code}
        self.assertContains(self.client.post(verify, payload), "іншого чинного бронювання", status_code=409)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(self.issue_url).status_code, 302)
        self.assertContains(self.client.post(verify, payload), "Рецепт уже використано", status_code=409)
        self.assertIsNone(Reservation.objects.get(pk=other.pk).prescription_id)

    def test_rollback_preserves_recipe_and_stock_until_a_receipt_is_committed(self):
        self.assertEqual(self._verify().status_code, 302)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with patch("pharmacies.sales.StockMovement.objects.create", side_effect=IntegrityError):
                with self.assertRaises(IntegrityError):
                    self.client.post(self.issue_url)
        self.assertEqual(callbacks, [])
        self.assertFalse(SalesReceipt.objects.exists())
        self.assertFalse(StockMovement.objects.filter(reason=StockMovement.Reason.SALE).exists())
        self.assertEqual(self._redemptions(), [])
        self.assertEqual(ElectronicPrescription.objects.get().status, ElectronicPrescription.Status.VERIFIED)
        stock = BranchStock.objects.get(pk=self.stock_id)
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (4, 2))

    def test_retry_after_lost_redemption_confirmation_uses_the_original_receipt(self):
        self.assertEqual(self._verify().status_code, 302)

        def lost_confirmation(**payload):
            redeem_prescription(**payload)
            raise EHealthError("Confirmation was lost.")

        with patch("pharmacies.sales.redeem_prescription", side_effect=lost_confirmation):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(self.issue_url)
        receipt = SalesReceipt.objects.get(reservation=self.reservation)
        self.assertEqual(receipt.prescription.status, ElectronicPrescription.Status.VERIFIED)
        desk = self.client.get(reverse("pharmacist-desk"), {"number": self.reservation.reservation_number})
        self.assertContains(desk, "Повторити погашення")
        self.assertEqual(self._redemptions(), [(self.number, receipt.receipt_number)])

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.issue_url)
        self.assertEqual(ElectronicPrescription.objects.get().status, ElectronicPrescription.Status.REDEEMED)
        self.assertEqual(SalesReceipt.objects.count(), 1)
        self.assertEqual(StockMovement.objects.filter(reason=StockMovement.Reason.SALE).count(), 1)
        self.assertEqual(self._redemptions(), [(self.number, receipt.receipt_number)])
