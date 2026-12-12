from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .management.commands.seed_demo import DEMO_PASSWORD
from .models import BranchStock, Employee, Medicine, Reservation, SalesReceipt, StockMovement
from .reservations import complete_pickup, reserve_medicine


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PickupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.center = Employee.objects.select_related("user").get(user__username="demo_center_pharmacist")
        cls.sykhiv = Employee.objects.select_related("user").get(user__username="demo_sykhiv_pharmacist")
        cls.medicine = Medicine.objects.get(code="PAR-500")
        cls.reservation = reserve_medicine(
            number="BR-CHECK-PICKUP", branch_id=cls.center.branch_id, medicine_id=cls.medicine.pk, quantity=3,
        )
        cls.stock_id = cls.reservation.lines.get().stock_id

    def desk(self):
        return self.client.get(reverse("pharmacist-desk"), {"number": self.reservation.reservation_number.lower()})

    def pickup_url(self, action):
        return reverse(f"pharmacist-{action}", args=[self.reservation.reservation_number])

    def test_uc4_and_uc5_prepare_then_issue_three_packs_with_one_receipt(self):
        self.assertEqual(self.client.post(reverse("pharmacist-login"), {
            "username": self.center.user.username, "password": DEMO_PASSWORD,
        }).url, reverse("pharmacist-desk"))
        self.assertContains(self.desk(), self.reservation.reservation_number)
        self.assertContains(self.desk(), "Партія PAR-A")
        for _ in range(2):
            prepared = self.client.post(self.pickup_url("prepare"), follow=True)
            self.assertContains(prepared, "Готове до видачі")
        stock = BranchStock.objects.get(pk=self.stock_id)
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (6, 3))
        self.assertFalse(SalesReceipt.objects.exists())
        self.assertFalse(StockMovement.objects.filter(reason=StockMovement.Reason.SALE).exists())

        Medicine.objects.filter(pk=self.medicine.pk).update(current_price=Decimal("99.00"))
        issued = self.client.post(self.pickup_url("issue"), follow=True)
        self.reservation.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(self.reservation.status, Reservation.Status.COMPLETED)
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (3, 0))
        receipt = SalesReceipt.objects.get(reservation=self.reservation)
        self.assertEqual(receipt.branch_id, self.center.branch_id)
        self.assertEqual(receipt.total_amount, Decimal("145.50"))
        self.assertContains(issued, receipt.receipt_number)
        self.assertContains(issued, "145,50&nbsp;грн")
        line = receipt.lines.get()
        self.assertEqual((line.stock_id, line.quantity, line.unit_price), (self.stock_id, 3, Decimal("48.50")))
        movement = StockMovement.objects.get(reason=StockMovement.Reason.SALE)
        self.assertEqual((movement.stock_id, movement.quantity_change), (self.stock_id, -3))
        result, = self.client.get(reverse("medicine-search"), {"q": "парацетамол"}).context["results"]
        self.assertEqual([row["quantity"] for row in result["branches"]], [7, 3])

        repeated = self.client.post(self.pickup_url("issue"), follow=True)
        self.assertContains(repeated, receipt.receipt_number)
        self.assertEqual(SalesReceipt.objects.count(), 1)
        self.assertEqual(StockMovement.objects.filter(reason=StockMovement.Reason.SALE).count(), 1)
        stock.refresh_from_db()
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (3, 0))

    def test_pharmacist_can_only_read_and_change_reservations_in_own_branch(self):
        self.assertRedirects(self.client.get(reverse("pharmacist-desk")), "/pharmacist/login/?next=/pharmacist/")
        self.assertEqual(self.client.post(self.pickup_url("prepare")).status_code, 302)
        self.client.force_login(self.sykhiv.user)
        result = self.desk()
        self.assertContains(result, "Бронювання з таким номером у цій аптеці не знайдено.")
        self.assertNotContains(result, "Партія PAR-A")
        for action in ("prepare", "issue"):
            self.assertEqual(self.client.post(self.pickup_url(action)).status_code, 404)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, Reservation.Status.ACTIVE)

    def test_other_roles_and_disabled_pharmacists_cannot_open_the_desk(self):
        manager = Employee.objects.get(role=Employee.Role.NETWORK_MANAGER)
        rejected = self.client.post(reverse("pharmacist-login"), {
            "username": manager.user.username, "password": DEMO_PASSWORD,
        })
        self.assertContains(rejected, "Скористайся активним обліковим записом фармацевта.")
        self.client.force_login(manager.user)
        self.assertEqual(self.client.get(reverse("pharmacist-desk")).status_code, 403)
        self.client.force_login(self.center.user)
        Employee.objects.filter(pk=self.center.pk).update(active=False)
        self.assertEqual(self.client.get(reverse("pharmacist-desk")).status_code, 403)
        self.assertEqual(self.client.post(self.pickup_url("prepare")).status_code, 403)

    def test_uc5_requires_readiness_and_releases_expired_reservations_without_a_sale(self):
        self.client.force_login(self.center.user)
        early = self.client.post(self.pickup_url("issue"))
        self.assertContains(early, "Спочатку познач бронювання як готове до видачі.", status_code=409)

        self.client.post(self.pickup_url("prepare"))
        Reservation.objects.filter(pk=self.reservation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        expired = self.client.post(self.pickup_url("issue"), follow=True)
        self.assertContains(expired, "Прострочене")
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, Reservation.Status.EXPIRED)
        stock = BranchStock.objects.get(pk=self.stock_id)
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (6, 0))
        self.assertFalse(SalesReceipt.objects.exists())

    def test_uc5_refuses_to_take_units_promised_to_another_reservation(self):
        self.client.force_login(self.center.user)
        self.client.post(self.pickup_url("prepare"))
        reserve_medicine(
            number="BR-OTHER-CUSTOMER", medicine_id=self.medicine.pk, branch_id=self.center.branch_id, quantity=2,
        )
        BranchStock.objects.filter(pk=self.stock_id).update(reserved_quantity=3)
        response = self.client.post(self.pickup_url("issue"))
        self.assertContains(response, "партія PAR-A", status_code=409)
        self.assertFalse(SalesReceipt.objects.exists())
        self.assertEqual(BranchStock.objects.get(pk=self.stock_id).physical_quantity, 6)

    def test_uc5_rolls_back_the_entire_issue_when_writing_stock_movement_fails(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(status=Reservation.Status.READY)
        with patch("pharmacies.sales.StockMovement.objects.create", side_effect=IntegrityError):
            with self.assertRaises(IntegrityError):
                complete_pickup(number=self.reservation.reservation_number, branch_id=self.center.branch_id)

        self.reservation.refresh_from_db()
        stock = BranchStock.objects.get(pk=self.stock_id)
        self.assertEqual(self.reservation.status, Reservation.Status.READY)
        self.assertEqual((stock.physical_quantity, stock.reserved_quantity), (6, 3))
        self.assertFalse(SalesReceipt.objects.exists())
